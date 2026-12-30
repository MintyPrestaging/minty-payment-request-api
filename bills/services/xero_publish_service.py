"""
Publish a bill to Xero as an ACCPAY invoice, log sync records, and upload attachments.
"""

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from botocore.exceptions import ClientError
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from minty_db.models import Entity, XeroContactSync
from minty_shared import images, logctx, names, ratelimit
from minty_shared.django import xero_gate
from minty_shared.django.ui_events import record_job_error

from bills.models import (
    Audit,
    Bill,
    BillAttachment,
    BillLine,
    EntityBillAccountXero,
    Payment,
    PaymentAttachment,
    XeroBillResponseLine,
    XeroBillSync,
    XeroBillSyncLine,
    XeroBillSyncPayload,
)
from bills.services import chart_view
from bills.services.attachment_service import _get_s3_client
from bills.services.audit_service import log_audit
from bills.services.contact_service import xero_org_scope
from bills.services.expected_files import MISSING, is_missing
from bills.services.xero_http import XERO_BUSY, XeroBusy, one_line, send
from bills.services.xero_token_service import resolve_xero_access_token_for_entity
from core.entity_currency import require_entity_currency_code
from core.exceptions import BillValidationError

logger = logging.getLogger("minty-api")

#: The job_error rows of a publish to Xero (ui_event, 2026-12-22): errors readable from the database alone.
PUBLISH_JOB = "xero_publish_bill"
#: A file the background re-send could not get into Xero (2026-12-23).
ATTACHMENT_JOB = "xero_attachment_resend"


class XeroRefused(Exception):
    """Xero answered a publish, update or void with a refusal (a job_error row's class; never raised).
    Its message is the status only: Xero's words name suppliers and stay on the sync row."""

    def __init__(self, status: int | None):
        super().__init__(f"Xero answered {status}")
        self.code = f"XERO_HTTP_{status}" if status else "XERO_REFUSED"


def _job_failed(bill, user_id, exc: BaseException) -> None:
    record_job_error(PUBLISH_JOB, exc, entity_id=bill.entity_id, user_id=user_id)


def _busy_if_rate_limited(status: int | None) -> None:
    """Xero still refusing for its rate limit after the waits: a 503 saying Xero is busy, never
    "Xero rejected the invoice:" with a 429's empty body after it (2026-12-21)."""
    if status == 429:
        from bills.services.contact_service import XeroUnreachable

        raise XeroUnreachable(XERO_BUSY)


#: Two people publishing the same bill at once (2026-12-24): the second is refused, never sent.
PUBLISHING_ALREADY = "This payment request is being published already. Give it a moment, then refresh."

#: A draft was never submitted, so it is never an invoice in Xero (the user, 2026-12-24): both
#: publish endpoints answer 409 before anything is sent.
DRAFT_NOT_SUBMITTED = "Submit this payment request before publishing it to Xero."


class PublishInProgress(BillValidationError):
    """Another request is publishing this bill (or sending its files) now - the endpoint answers 409."""


#: A republish Xero refused, read back from Xero (2026-12-24, Petty Cash's rule brought here): the
#: bill has a payment there and Minty's copy differs - Xero never changes a paid bill.
XERO_PAID = "This payment request has a payment in Xero, so Xero won't change it."
XERO_PAID_CODE = "xero_paid"
#: ... the bill was deleted or voided in Xero: made again only when the person asks (the bill page's
#: Republish, ``recreate``), never by a plain publish or a bulk one.
XERO_DELETED = "This payment request was deleted or voided in Xero. Republish it from its page to put it back."
XERO_DELETED_CODE = "xero_deleted"
#: ... Xero still holds it unpaid but won't take the change, in Minty's words, never Xero's raw text.
XERO_NOT_CHANGEABLE = "Xero won't change this payment request as it is now. Check it in Xero, then publish again."
#: A bill Xero may hold already is never sent again unchecked: Xero couldn't say.
NOT_CHECKED = "Xero didn't say whether it has this payment request already, so it wasn't sent again. Mind trying again?"
_GONE_STATUSES = {"DELETED", "VOIDED"}


class XeroBillRefused(BillValidationError):
    """A republish refused for what the bill is in Xero (``XERO_PAID_CODE`` / ``XERO_DELETED_CODE``):
    the endpoint answers 409 with the ``code``, the bill page's dialog reads it."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


@contextmanager
def publishing(bill_id) -> Iterator[None]:
    """One publish (or file re-send) of a bill at a time, across every worker: a session advisory
    lock taken without waiting; ``PublishInProgress`` when another holds it."""
    if connection.vendor != "postgresql":  # the SQLite test database has no advisory locks
        yield
        return
    key = f"xero-publish:{bill_id}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", [key])
        if not cursor.fetchone()[0]:
            raise PublishInProgress(PUBLISHING_ALREADY)
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", [key])


def _normalised(payload) -> str:
    return json.dumps(payload, sort_keys=True, default=str)


def _idempotency_key(bill, sync_type: str, payload) -> str:
    """The ``Idempotency-Key`` of an invoice create or update (2026-12-24): the key of this bill's
    last attempt of the same kind when that attempt got no answer from Xero (it could not be reached,
    timed out, or Xero failed with a 5xx) and sent exactly this payload - so a retry after a lost
    answer can never make a second invoice - else a new one."""
    last = (
        XeroBillSync.objects.filter(bill=bill, sync_type=sync_type)
        .select_related("payload")
        .order_by("-created_at")
        .first()
    )
    if (
        last is not None
        and last.idempotency_key
        and last.sync_status == XeroBillSync.SyncStatus.FAILED
        and (last.http_status_code is None or last.http_status_code >= 500)
    ):
        sent = getattr(last, "payload", None)
        if sent is not None and sent.request_json is not None and _normalised(sent.request_json) == _normalised(payload):
            logger.info("publish: bill %s sends again with the key of its unanswered attempt %s", bill.id, last.id)
            return last.idempotency_key
    return str(uuid.uuid4())

#: The organisation's base currency isn't the company's (2026-11-24): nothing is sent. Xero can't
#: change its base currency, so the sentence points at Minty's.
CURRENCY_MISMATCH = (
    "Xero uses {xero} for {org}, but this entity uses {minty} in Minty, so nothing was sent. "
    "Disconnect Xero in Settings, change the entity's currency to {xero}, then connect again."
)
#: Xero refusing the invoice over its currency (an organisation not using the company's).
XERO_CURRENCY = (
    "Xero doesn't use this entity's currency. Disconnect Xero in Settings, change the entity's "
    "currency to your Xero organisation's, then connect again."
)

XERO_API_BASE = "https://api.xero.com/api.xro/2.0"
XERO_FILES_API_BASE = "https://api.xero.com/files.xro/1.0"

# Characters Xero rejects as "Bad Request" when present in a filename.
# Source: developer.xero.com/documentation/api/accounting/attachments
_XERO_FORBIDDEN_FILENAME_CHARS = '<>:"/\\|?*'

# Fallback MIME type per common extension. Used when an Attachment row has
# no mime_type or a generic application/octet-stream — Xero's Files API
# rejects octet-stream uploads for known extensions like .png/.jpg/.pdf.
_EXT_TO_MIME = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "tif": "image/tiff",
    "tiff": "image/tiff",
    "heic": "image/heic",
    "heif": "image/heif",
    "svg": "image/svg+xml",
    "pdf": "application/pdf",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xlsm": "application/vnd.ms-excel.sheet.macroenabled.12",
    "csv": "text/csv",
}


def _sanitize_xero_filename(filename: str) -> str:
    """Strip characters Xero rejects from a filename.

    Inputs : the raw filename we want to send to Xero (e.g. ``INV001 / new.pdf``).
    Outputs: a safe filename with forbidden characters replaced by ``_`` and
             collapsed whitespace, e.g. ``INV001___new.pdf``.

    Xero returns 400 Bad Request when the filename contains < > : " / \\ | ? *.
    """
    if not filename:
        return "attachment"
    cleaned = filename
    for ch in _XERO_FORBIDDEN_FILENAME_CHARS:
        cleaned = cleaned.replace(ch, "_")
    cleaned = "_".join(cleaned.split())
    return cleaned or "attachment"


def _resolve_xero_content_type(mime_type: str, ext: str) -> str:
    """Resolve a sensible Content-Type for a Xero file upload.

    Inputs : the stored mime_type on the Attachment row and the file extension.
    Outputs: a non-generic MIME string Xero will accept.

    Xero rejects ``application/octet-stream`` for files with known image /
    document extensions, so we fall back to a per-extension lookup whenever
    the stored mime_type is missing or generic.
    """
    normalised = (mime_type or "").strip().lower()
    if normalised and normalised != "application/octet-stream":
        return normalised
    return _EXT_TO_MIME.get((ext or "").lower(), "application/octet-stream")


@logctx.log_step("xero.publish_bill")
def publish_bill_to_xero(bill_id: str, entity_id: str, user_id: str, access_token: str,
                         recreate: bool = False) -> dict:
    """Publish a bill to Xero, log sync data, and upload attachments. ``recreate`` (the bill page's
    Republish after ``XERO_DELETED``): a bill deleted or voided in Xero is made again - once, after
    asking Xero for a live copy this bill already made."""

    logger.info("publish_bill_to_xero: starting bill=%s entity=%s", bill_id, entity_id)

    # What is sent is the chart's now (the user's rule, 2026-11-24): the text copies follow the ids.
    chart_view.refresh_bill_text(_load_bill(bill_id, entity_id).id)
    bill = _load_bill(bill_id, entity_id)
    entity = _load_entity(entity_id)
    xero_org_id = entity.xero_org_id
    if not xero_org_id:
        raise BillValidationError("This entity isn't connected to Xero yet.")
    if not access_token:
        raise BillValidationError("The Xero connection needs reconnecting before I can publish.")
    _bill_ready(bill)
    # The invoice names the company's currency (2026-11-24): never a bill without one, and never
    # into an organisation using another - checked before anything is sent.
    currency = require_entity_currency_code(entity_id)
    organisation = _read_organisation(access_token, xero_org_id)
    _refuse_another_currency(organisation, currency, entity_id, xero_org_id)

    prior_sync = _contact_ready(bill, entity, access_token, xero_org_id)

    lock_dates = _lock_dates_of(organisation)

    if prior_sync and prior_sync.response_invoice_id:
        # Republish — update the existing Xero invoice via POST /Invoices/{InvoiceID}
        return _update_bill_to_xero(bill, entity, user_id, access_token, prior_sync, lock_dates,
                                    recreate=recreate)

    # First publish — create a new Xero invoice via PUT /Invoices
    payload = _build_xero_invoice_payload(bill, entity, lock_dates)
    if unanswered(bill):
        # the last create got no answer: Xero may have made it - adopted, never sent twice (2026-12-24)
        found = _find_or_fail(bill, user_id, payload, access_token, xero_org_id)
        if found is not None:
            return _adopt(bill, entity, user_id, payload, found, is_republish=False,
                          detail=f"Published to Xero. Invoice #{found.get('InvoiceNumber', '')} "
                                 "(found in Xero: the last try's answer was lost)")
    idempotency_key = _idempotency_key(bill, XeroBillSync.SyncType.CREATE_INVOICE, payload)
    sync = _create_sync_record(bill, user_id, idempotency_key, is_republish=False)

    request_headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Idempotency-Key": idempotency_key,
    }

    try:
        response = send(
            "put",
            f"{XERO_API_BASE}/Invoices",
            headers=request_headers,
            json=payload,
            timeout=30,
        )
    except requests.RequestException as exc:
        _handle_request_exception(sync, bill, user_id, payload, request_headers, exc)
        # Detail stays in the log: str(exc) on a RequestException carries the
        # full URL and connection detail, and this reaches a user as a 422.
        logger.warning("Xero API call failed: %s", exc)
        raise BillValidationError("I couldn't reach Xero just now. Mind trying again?")

    sync = _update_sync_with_response(sync, response, payload, request_headers)

    if sync.sync_status == XeroBillSync.SyncStatus.SUCCESS:
        bill.published = Bill.PublishStatus.PUBLISHED
        bill.save(update_fields=["published", "status", "updated_at"])
        _snapshot(bill)
        log_audit(
            bill, Audit.Action.PUBLISHED_TO_XERO, user_id,
            f"Published to Xero. Invoice #{sync.response_invoice_number}",
        )
        _upload_bill_attachments_to_xero(bill, sync, entity_id, user_id, xero_org_id, fresh=True)
        _upload_existing_bankslips_to_xero(bill, entity_id, xero_org_id, user_id)
    else:
        bill.published = Bill.PublishStatus.FAILED
        bill.save(update_fields=["published", "updated_at"])
        log_audit(
            bill, Audit.Action.PUBLISHED_TO_XERO, user_id,
            f"Publish failed: {sync.error_message[:200]}",
        )
        _job_failed(bill, user_id, XeroRefused(sync.http_status_code))
        _busy_if_rate_limited(sync.http_status_code)
        raise BillValidationError(_refused(bill, entity, access_token, "Xero rejected the invoice", sync.error_message))

    logger.info("publish_bill_to_xero: completed bill=%s sync=%s", bill_id, sync.id)
    return {"bill": bill, "sync_id": str(sync.id)}


def _bill_ready(bill: Bill) -> None:
    """The bill's own rules before anything goes to Xero (one publish or many)."""
    # A bill needs its invoice to be published (owner, 2026-10-27). Submit can't require
    # it - the files upload after the bill exists - so this is where the rule holds.
    if not any(not ba.attachment.is_deleted for ba in bill.bill_attachments.all()):
        raise BillValidationError("Add the invoice attachment to publish this payment request.")
    # nor while files a save expected never arrived - a published bill keeps its status, so this
    # is what holds it back (the user, 2026-12-11)
    if is_missing(bill):
        raise BillValidationError(MISSING)


def _contact_ready(bill: Bill, entity: Entity, access_token: str, xero_org_id) -> XeroBillSync | None:
    """The bill's supplier made a Xero contact of the connected organisation (one publish or many);
    answers the bill's last successful sync to this organisation, if any (a republish)."""
    # Was this bill previously published, and was that to THIS Xero org?
    #
    # This runs before the contact heal below on purpose: when the entity has
    # been reconnected to a different organisation, the cached contact id
    # belongs to the old one and must be dropped first so the heal re-resolves
    # it against the current org.
    prior_sync, foreign_org_sync = _select_successful_sync(str(bill.id), xero_org_id)

    if foreign_org_sync is not None and prior_sync is None:
        _reset_for_new_org(bill, foreign_org_sync, xero_org_id)

    # A supplier made while the company was offline (owner, 2026-11-12) has no Xero id, and
    # ``bill.xero_contact_id`` then falls back to its own row id - which Xero would be sent as the
    # ContactID. Put it in Xero first: Xero's contact of that name, else a new one.
    linked = XeroContactSync.objects.filter(id=bill.contact_id).first() if bill.contact_id else None
    if linked is not None and not linked.xero_contact_id:
        from bills.services.contact_service import (
            ContactArchivedInXero,
            take_xero_name,
            xero_contact_for,
        )

        try:
            contact_id, xero_name = xero_contact_for(entity, access_token, linked.name, publishing=linked)
        except ContactArchivedInXero:
            raise  # Xero's contact of the name is archived: refused as it is (the user, 2026-12-11)
        except BillValidationError as refused:
            raise BillValidationError(
                f"{linked.name} isn't in Xero yet, and Xero didn't take it: {refused}"
            ) from None
        holder = (
            XeroContactSync.objects.filter(entity_id=entity.id, xero_contact_id=contact_id)
            .exclude(id=linked.id)
            .first()
        )
        if holder is not None:
            # Xero answered with a contact the company already holds as another row (Xero gives its
            # existing contact for a name it has): that row is the supplier - the bill moves to it,
            # never the same Xero id written twice (500 `uq_xcs_entity_contact`, Lazy Sunday
            # 2026-12-24). The Minty-made row is left as it is.
            if holder.xero_org_id != str(xero_org_id):
                XeroContactSync.objects.filter(id=holder.id).update(xero_org_id=str(xero_org_id))
            bill.contact_id = holder.id
            bill.contact_name = holder.name[:100]
            bill._xero_contact_id_cache = None
            bill.save(update_fields=["contact_id", "contact_name", "updated_at"])
            logger.info(
                "publish: supplier %s is %s in Xero, already held as %s; bill %s moved to it",
                linked.id, contact_id, holder.id, bill.id,
            )
        else:
            XeroContactSync.objects.filter(id=linked.id).update(
                xero_contact_id=contact_id, xero_org_id=str(xero_org_id)
            )
            take_xero_name(entity.id, linked, xero_name)  # Xero's name at the link (the user, 2026-11-27)
            bill.contact_name = linked.name[:100]
            bill._xero_contact_id_cache = None
            logger.info("publish: supplier %s put in Xero as %s for bill %s", linked.id, contact_id, bill.id)

    # Heal missing xero_contact_id before building any payload
    if not bill.xero_contact_id:
        # the same name rule as everywhere (case, spaces and punctuation ignored)
        sync_row = next(
            (
                row
                for row in XeroContactSync.objects.filter(entity_id=bill.entity_id).filter(
                    xero_org_scope(xero_org_id)
                )
                if row.xero_contact_id and names.same_name(row.name, bill.contact)
            ),
            None,
        )
        if sync_row and sync_row.xero_contact_id:
            bill.xero_contact_id = sync_row.xero_contact_id  # resolves to contact_id
            bill.save(update_fields=["contact_id"])
        else:
            raise BillValidationError(
                f"Contact '{bill.contact}' could not be matched to a Xero contact. "
                "Please re-select the contact from the dropdown and save before publishing."
            )
    return prior_sync


def _update_bill_to_xero(
    bill: Bill, entity: Entity, user_id: str, access_token: str, prior_sync: XeroBillSync,
    lock_dates=(None, None), *, recreate: bool = False,
) -> dict:
    """Update an existing Xero invoice via POST /Invoices/{InvoiceID}.

    Special case: if the new target status is DRAFT but the prior sync was AUTHORISED,
    Xero will reject a direct status downgrade. Instead we VOID the existing invoice
    and create a brand-new DRAFT invoice, then record the new InvoiceID on the sync row.

    An update (or void) Xero refuses is read back from Xero (2026-12-24, ``_after_refusal``): paid
    and unchanged is published as it is; paid and changed is ``XERO_PAID``; deleted or voided is
    ``XERO_DELETED`` unless ``recreate``, which makes it again once.
    """

    xero_org_id = entity.xero_org_id
    invoice_id = prior_sync.response_invoice_id

    logger.info(
        "_update_bill_to_xero: updating invoice=%s bill=%s", invoice_id, bill.id,
    )

    payload = _build_xero_invoice_payload(bill, entity, lock_dates)
    target_status = payload["Invoices"][0]["Status"]

    request_headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    # If the invoice date has moved on or before a lock date the new status will be
    # DRAFT, but the existing Xero invoice is already AUTHORISED. Xero does not allow
    # a direct AUTHORISED → DRAFT transition, so we must VOID the old invoice first
    # and then create a fresh DRAFT invoice.
    if target_status == "DRAFT" and prior_sync.response_status == "AUTHORISED":
        logger.info(
            "_update_bill_to_xero: prior invoice=%s is AUTHORISED but new status is DRAFT "
            "— voiding and recreating bill=%s",
            invoice_id, bill.id,
        )

        # Step 1: VOID the existing AUTHORISED invoice.
        void_payload = {"Invoices": [{"InvoiceID": invoice_id, "Status": "VOIDED"}]}
        try:
            void_response = send(
                "post",
                f"{XERO_API_BASE}/Invoices/{invoice_id}",
                headers={**request_headers, "Idempotency-Key": f"void-{invoice_id}"},
                json=void_payload,
                timeout=30,
            )
        except requests.RequestException as exc:
            # Detail stays in the log: str(exc) on a RequestException carries the
            # full URL and connection detail, and this reaches a user as a 422.
            logger.warning("Xero VOID request failed: %s", exc)
            _job_failed(bill, user_id, exc)
            raise BillValidationError("I couldn't reach Xero just now. Mind trying again?")

        if void_response.status_code not in (200, 201):
            error_msg = _extract_xero_error(
                void_response.json() if void_response.text else {},
                void_response.text,
            )
            outcome = None
            if void_response.status_code in (400, 404):
                state, found = _read_invoice(access_token, xero_org_id, invoice_id)
                if state == "gone" and recreate:
                    # gone already (Minty's earlier void or the accountant's): straight on to the new draft
                    return _recreate(bill, entity, user_id, access_token, payload, invoice_id)
                if state == "gone":
                    outcome = XeroBillRefused(XERO_DELETED, XERO_DELETED_CODE)
                elif state == "here" and _paid(found):
                    outcome = XeroBillRefused(XERO_PAID, XERO_PAID_CODE)
            _fail(bill, user_id, f"Void failed: {(str(outcome) if outcome else error_msg)[:200]}")
            _job_failed(bill, user_id, XeroRefused(void_response.status_code))
            _busy_if_rate_limited(void_response.status_code)
            raise outcome or BillValidationError(_rejected("Xero rejected the VOID request", error_msg))

        logger.info(
            "_update_bill_to_xero: voided invoice=%s status=%s",
            invoice_id, void_response.status_code,
        )

        # Step 2: Create a brand-new DRAFT invoice (no InvoiceID in the body).
        return _put_new_invoice(
            bill, entity, user_id, access_token, payload,
            done="Voided AUTHORISED invoice and recreated as DRAFT #{number}",
            failed="Recreate as DRAFT failed", prefix="Xero rejected the new DRAFT invoice",
        )

    # Normal update path — status is AUTHORISED, or was already DRAFT in Xero.
    idempotency_key = _idempotency_key(bill, XeroBillSync.SyncType.UPDATE_INVOICE, payload)
    sync = _create_sync_record(bill, user_id, idempotency_key, is_republish=True)
    request_headers = {**request_headers, "Idempotency-Key": idempotency_key}

    try:
        response = send(
            "post",
            f"{XERO_API_BASE}/Invoices/{invoice_id}",
            headers=request_headers,
            json=payload,
            timeout=30,
        )
    except requests.RequestException as exc:
        _handle_request_exception(sync, bill, user_id, payload, request_headers, exc)
        # Detail stays in the log: str(exc) on a RequestException carries the
        # full URL and connection detail, and this reaches a user as a 422.
        logger.warning("Xero API call failed: %s", exc)
        raise BillValidationError("I couldn't reach Xero just now. Mind trying again?")

    sync = _update_sync_with_response(sync, response, payload, request_headers)

    if sync.sync_status == XeroBillSync.SyncStatus.SUCCESS:
        bill.published = Bill.PublishStatus.PUBLISHED
        bill.save(update_fields=["published", "status", "updated_at"])
        _snapshot(bill)
        log_audit(
            bill, Audit.Action.PUBLISHED_TO_XERO, user_id,
            f"Updated Xero invoice #{sync.response_invoice_number}",
        )
        _upload_bill_attachments_to_xero(bill, sync, str(entity.id), user_id, xero_org_id)
        _upload_existing_bankslips_to_xero(bill, str(entity.id), xero_org_id, user_id)
    else:
        outcome = None
        if sync.http_status_code in (400, 404):
            outcome = _after_refusal(bill, entity, user_id, access_token, payload, invoice_id,
                                     sync.error_message, recreate)
            if isinstance(outcome, dict):
                return outcome
        _fail(bill, user_id, f"Update failed: {(str(outcome) if outcome else sync.error_message)[:200]}")
        _job_failed(bill, user_id, XeroRefused(sync.http_status_code))
        _busy_if_rate_limited(sync.http_status_code)
        raise outcome or BillValidationError(
            _refused(bill, entity, access_token, "Xero rejected the update", sync.error_message))

    logger.info("_update_bill_to_xero: completed bill=%s sync=%s", bill.id, sync.id)
    return {"bill": bill, "sync_id": str(sync.id)}


def _after_refusal(bill, entity, user_id, access_token, payload, invoice_id, error: str, recreate: bool):
    """An update Xero refused, read back from Xero: a result (published as it is, or made again),
    the refusal to raise in Minty's words, or None - Xero's own words stand (it couldn't be read)."""
    state, found = _read_invoice(access_token, entity.xero_org_id, invoice_id)
    if state == "gone":
        if recreate:
            return _recreate(bill, entity, user_id, access_token, payload, invoice_id)
        logger.info("publish: bill %s's invoice %s is gone in Xero; asked before it's made again", bill.id, invoice_id)
        return XeroBillRefused(XERO_DELETED, XERO_DELETED_CODE)
    if state != "here":
        return None
    if _same_invoice(found, payload["Invoices"][0]):
        return _adopt(bill, entity, user_id, payload, found,
                      detail=f"Xero invoice #{found.get('InvoiceNumber', '')} is already in Xero as it is "
                             "(Xero won't change it; nothing to change)")
    if _paid(found):
        return XeroBillRefused(XERO_PAID, XERO_PAID_CODE)
    if "valid status" in (error or "").lower():
        return BillValidationError(XERO_NOT_CHANGEABLE)
    return None


def _recreate(bill, entity, user_id, access_token, payload, gone_id) -> dict:
    """The bill gone in Xero made again (asked for): a live copy this bill made already - an answer
    lost - is adopted instead, and nothing is sent when Xero can't say."""
    found = _find_or_fail(bill, user_id, payload, access_token, entity.xero_org_id, exclude_id=gone_id)
    if found is not None:
        return _adopt(bill, entity, user_id, payload, found,
                      detail=f"Published to Xero. Invoice #{found.get('InvoiceNumber', '')} "
                             "(found in Xero: made again before, the answer was lost)")
    logger.info("publish: bill %s's invoice %s is gone in Xero; made again (asked)", bill.id, gone_id)
    return _put_new_invoice(
        bill, entity, user_id, access_token, payload,
        done="Made again in Xero (it was deleted or voided there). Invoice #{number}",
        failed="Making it again failed", prefix="Xero rejected the invoice",
    )


def _put_new_invoice(bill, entity, user_id, access_token, payload, *, done: str, failed: str, prefix: str) -> dict:
    """A new invoice for a bill published before (``PUT /Invoices``), recorded as an update."""
    xero_org_id = entity.xero_org_id
    idempotency_key = _idempotency_key(bill, XeroBillSync.SyncType.UPDATE_INVOICE, payload)
    sync = _create_sync_record(bill, user_id, idempotency_key, is_republish=True)
    request_headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Idempotency-Key": idempotency_key,
    }
    try:
        response = send("put", f"{XERO_API_BASE}/Invoices", headers=request_headers, json=payload, timeout=30)
    except requests.RequestException as exc:
        _handle_request_exception(sync, bill, user_id, payload, request_headers, exc)
        # Detail stays in the log: str(exc) on a RequestException carries the
        # full URL and connection detail, and this reaches a user as a 422.
        logger.warning("Xero API call failed: %s", exc)
        raise BillValidationError("I couldn't reach Xero just now. Mind trying again?")

    sync = _update_sync_with_response(sync, response, payload, request_headers)
    if sync.sync_status != XeroBillSync.SyncStatus.SUCCESS:
        _fail(bill, user_id, f"{failed}: {sync.error_message[:200]}")
        _job_failed(bill, user_id, XeroRefused(sync.http_status_code))
        _busy_if_rate_limited(sync.http_status_code)
        raise BillValidationError(_refused(bill, entity, access_token, prefix, sync.error_message))

    bill.published = Bill.PublishStatus.PUBLISHED
    bill.save(update_fields=["published", "status", "updated_at"])
    _snapshot(bill)
    log_audit(bill, Audit.Action.PUBLISHED_TO_XERO, user_id, done.format(number=sync.response_invoice_number))
    _upload_bill_attachments_to_xero(bill, sync, str(entity.id), user_id, xero_org_id)
    _upload_existing_bankslips_to_xero(bill, str(entity.id), xero_org_id, user_id)
    logger.info("publish: bill=%s made a new invoice, sync=%s", bill.id, sync.id)
    return {"bill": bill, "sync_id": str(sync.id)}


def _adopt(bill, entity, user_id, payload, inv: dict, *, detail: str, is_republish: bool = True) -> dict:
    """Xero's bill read back taken as this publish's answer (nothing sent): recorded on its own sync
    row as a publish keeps it, then the bill's files follow as on any update."""
    sync = _create_sync_record(bill, user_id, str(uuid.uuid4()), is_republish=is_republish)
    sync.http_status_code = 200
    sync.responded_at = datetime.now(UTC)
    _apply_success(sync, inv, {"Invoices": [inv], "read_from_xero": True})
    sync.save()
    XeroBillSyncPayload.objects.create(
        xero_bill_sync=sync, request_json=payload, response_json={"Invoices": [inv], "read_from_xero": True},
        request_headers={"Xero-Tenant-Id": str(entity.xero_org_id)},
    )
    bill.published = Bill.PublishStatus.PUBLISHED
    bill.save(update_fields=["published", "status", "updated_at"])
    _snapshot(bill)
    log_audit(bill, Audit.Action.PUBLISHED_TO_XERO, user_id, detail)
    _upload_bill_attachments_to_xero(bill, sync, str(entity.id), user_id, entity.xero_org_id)
    _upload_existing_bankslips_to_xero(bill, str(entity.id), entity.xero_org_id, user_id)
    logger.info("publish: bill=%s took Xero's invoice %s as it is, sync=%s", bill.id, sync.response_invoice_id, sync.id)
    return {"bill": bill, "sync_id": str(sync.id)}


def _fail(bill: Bill, user_id: str, detail: str) -> None:
    bill.published = Bill.PublishStatus.FAILED
    bill.save(update_fields=["published", "updated_at"])
    log_audit(bill, Audit.Action.PUBLISHED_TO_XERO, user_id, detail)


def _xero_headers(access_token: str, xero_org_id) -> dict:
    return {"Authorization": f"Bearer {access_token}", "Xero-Tenant-Id": str(xero_org_id),
            "Accept": "application/json"}


def _read_invoice(access_token: str, xero_org_id, invoice_id: str) -> tuple[str, dict | None]:
    """``(state, bill)`` of a Xero invoice: ``gone`` (404, deleted or voided), ``here`` (with Xero's
    bill) or ``unknown`` (no answer: nothing is decided on it)."""
    try:
        resp = send("get", f"{XERO_API_BASE}/Invoices/{invoice_id}",
                    headers=_xero_headers(access_token, xero_org_id), timeout=30)
    except requests.RequestException as exc:
        logger.warning("publish: invoice %s could not be read back: %s", invoice_id, exc)
        return "unknown", None
    if resp.status_code == 404:
        return "gone", None
    if resp.status_code != 200:
        logger.warning("publish: reading invoice %s back answered %s", invoice_id, resp.status_code)
        return "unknown", None
    try:
        found = next(iter((resp.json() or {}).get("Invoices") or []), None)
    except ValueError:
        found = None
    if not isinstance(found, dict):
        return "unknown", None
    return ("gone" if found.get("Status") in _GONE_STATUSES else "here"), found


def _paid(found: dict | None) -> bool:
    return bool(found) and (found.get("Status") == "PAID" or _decimal(found.get("AmountPaid")) > 0
                            or _decimal(found.get("AmountCredited")) > 0 or bool(found.get("Payments")))


def _decimal(value) -> Decimal:
    try:
        return Decimal(str(value or 0)).quantize(Decimal("0.01"))
    except ArithmeticError:
        return Decimal("NaN")


def _same_id(a, b) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def _day(found: dict, key: str) -> str:
    """Xero's ``DateString`` / ``DueDateString`` (``2026-04-01T00:00:00``) as ``2026-04-01``."""
    return str(found.get(f"{key}String") or "")[:10]


def _total(lines) -> Decimal:
    return sum((_decimal(li.get("LineAmount")) for li in lines), Decimal("0.00"))


def _same_invoice(found: dict, sent: dict) -> bool:
    """Xero's bill is what Minty would send: the supplier, dates, numbers, currency and each line
    (its description, account, tax and amount) - its status and payments aside."""
    if not (_same_id((found.get("Contact") or {}).get("ContactID"), (sent.get("Contact") or {}).get("ContactID"))
            and _day(found, "Date") == sent.get("Date", "") and _day(found, "DueDate") == sent.get("DueDate", "")
            and (found.get("InvoiceNumber") or "") == (sent.get("InvoiceNumber") or "")
            and (found.get("Reference") or "") == (sent.get("Reference") or "")
            and (found.get("CurrencyCode") or "") == (sent.get("CurrencyCode") or "")):
        return False
    held, lines = found.get("LineItems") or [], sent.get("LineItems") or []
    if len(held) != len(lines):
        return False
    return all(
        (h.get("Description") or "") == (s.get("Description") or "")
        and (h.get("AccountCode") or "") == (s.get("AccountCode") or "")
        and (h.get("TaxType") or "NONE") == (s.get("TaxType") or "NONE")
        and _decimal(h.get("LineAmount")) == _decimal(s.get("LineAmount"))
        for h, s in zip(held, lines, strict=True)
    )


def unanswered(bill: Bill) -> bool:
    """Its last create got no answer from Xero (couldn't reach it, timed out, a 5xx): Xero may have
    made the invoice."""
    last = (XeroBillSync.objects.filter(bill=bill, sync_type=XeroBillSync.SyncType.CREATE_INVOICE)
            .order_by("-created_at").first())
    return (last is not None and last.sync_status == XeroBillSync.SyncStatus.FAILED
            and (last.http_status_code is None or last.http_status_code >= 500))


def find_live_bill(bill: Bill, payload: dict, access_token: str, xero_org_id, exclude_id: str = "") -> dict | None:
    """The live bill (not deleted or voided) Xero holds for ``bill``, made by an earlier try whose
    answer was lost - by its invoice number, or without one by its supplier, day and total - or None.
    Raises ``XeroUnreachable`` (busy, or no answer) and ``BillValidationError(NOT_CHECKED)`` (Xero
    refused the lookup): a bill Xero may hold is never sent again unchecked (2026-12-24)."""
    from bills.services.contact_service import XeroUnreachable

    sent = payload["Invoices"][0]
    contact = (sent.get("Contact") or {}).get("ContactID") or ""
    if bill.reference:
        params = {"InvoiceNumbers": bill.reference}
    else:
        where = 'Type=="ACCPAY"'
        if bill.invoice_date:
            d = bill.invoice_date
            where += f" AND Date==DateTime({d.year},{d.month:02d},{d.day:02d})"
        params = {"ContactIDs": contact, "where": where}
    try:
        resp = send("get", f"{XERO_API_BASE}/Invoices", params=params,
                    headers=_xero_headers(access_token, xero_org_id), timeout=30)
    except requests.RequestException as exc:
        logger.warning("publish: Xero invoice lookup failed: %s", exc)
        raise XeroUnreachable("I couldn't reach Xero just now. Mind trying again?") from exc
    if resp.status_code == 429:
        raise XeroUnreachable(XERO_BUSY)
    if resp.status_code != 200:
        logger.warning("publish: Xero invoice lookup answered %s", resp.status_code)
        raise BillValidationError(NOT_CHECKED)
    total = _total(sent.get("LineItems") or [])
    for inv in (resp.json() or {}).get("Invoices") or []:
        if not isinstance(inv, dict) or inv.get("Type") != "ACCPAY" or inv.get("Status") in _GONE_STATUSES:
            continue
        if exclude_id and _same_id(inv.get("InvoiceID"), exclude_id):
            continue
        if not _same_id((inv.get("Contact") or {}).get("ContactID"), contact):
            continue  # another supplier's bill of that number: not this one
        if bill.reference:
            if inv.get("InvoiceNumber") == bill.reference:
                return inv
        elif _decimal(inv.get("Total")) == total:
            return inv
    return None


def _find_or_fail(bill, user_id, payload, access_token, xero_org_id, exclude_id: str = "") -> dict | None:
    """``find_live_bill``; a lookup Xero didn't answer marks the publish failed before it's raised."""
    try:
        return find_live_bill(bill, payload, access_token, xero_org_id, exclude_id)
    except BillValidationError as unsure:
        _fail(bill, user_id, f"Publish failed: {str(unsure)[:200]}")
        raise


# ─── Helpers ──────────────────────────────────────────────────────────────


def _snapshot(bill: Bill) -> None:
    """What this publish sent, frozen (Xero optional, 2026-11-10): each line's account code and
    name, and the supplier's name - the record of what went to Xero, never shown (screens read the
    chart now, ``chart_view``; the user's rule, 2026-11-24). No sync or code change rewrites them,
    only the next successful publish."""
    Bill.objects.filter(id=bill.id).update(published_contact_name=bill.contact_name or None)
    for line in bill.line_items.all():
        BillLine.objects.filter(id=line.id).update(
            published_account_code=(line.account_code or "")[:10] or None,
            published_account_name=line.account_name or None,
        )


def _load_bill(bill_id: str, entity_id: str) -> Bill:
    try:
        return Bill.objects.prefetch_related(
            "line_items", "bill_attachments__attachment",
        ).get(id=bill_id, entity_id=entity_id)
    except (Bill.DoesNotExist, ValidationError, ValueError):  # a malformed id is not found either
        raise BillValidationError("I couldn't find that bill.")


def _load_entity(entity_id: str) -> Entity:
    try:
        return Entity.objects.get(id=entity_id)
    except Entity.DoesNotExist:
        raise BillValidationError("I couldn't find that entity.")


_HK_TZ = ZoneInfo("Asia/Hong_Kong")
_MS_DATE_RE = re.compile(r"/Date\((-?\d+)[+-]\d+\)/")


def _parse_xero_ms_date(raw):
    """Parse a Xero ``/Date(ms+offset)/`` string to a date in Asia/Hong_Kong."""
    if not raw:
        return None
    m = _MS_DATE_RE.search(str(raw))
    if not m:
        return None
    ms = int(m.group(1))
    return datetime.fromtimestamp(ms / 1000, tz=UTC).astimezone(_HK_TZ).date()


def _rejected(prefix: str, error: str) -> str:
    """The sentence for a Xero refusal: its own words after ``prefix``, except a refusal over the
    currency (2026-11-24), which says what to change."""
    if "currency" in (error or "").lower():
        return XERO_CURRENCY
    return f"{prefix}: {error}"


def _refused(bill: Bill, entity: Entity, access_token: str, prefix: str, error: str) -> str:
    """``_rejected``, except Xero refusing an account Minty's copy still held as active (2026-12-11):
    that account is refreshed and the sentence is Minty's (``books.refused_accounts``)."""
    from bills.services import books

    return (books.refused_accounts(entity.id, entity.xero_org_id, bill, error, access_token)
            or _rejected(prefix, error))


def _refuse_another_currency(organisation: dict | None, currency: str, entity_id, xero_org_id) -> None:
    """Refuse (``BillValidationError``) when the organisation's base currency isn't the company's.
    An organisation Xero couldn't tell the currency of only logs: the invoice names the company's
    currency, so Xero itself refuses one its organisation doesn't use."""
    xero = (organisation or {}).get("BaseCurrency")
    if not isinstance(xero, str) or not xero.strip():
        logger.warning("publish: no base currency read for org=%s entity=%s; the invoice's own currency guards it",
                       xero_org_id, entity_id)
        return
    xero = xero.strip().upper()
    if xero == currency.upper():
        return
    logger.warning("publish: entity=%s uses %s but org=%s uses %s; refused", entity_id, currency, xero_org_id, xero)
    name = organisation.get("Name")
    raise BillValidationError(CURRENCY_MISMATCH.format(
        xero=xero, minty=currency, org=name if isinstance(name, str) and name else "your Xero organisation"))


def _lock_dates_of(organisation: dict | None) -> tuple:
    """``(period_lock_date, end_of_year_lock_date)`` of an organisation read by ``_read_organisation``."""
    if not organisation:
        return None, None
    return (
        _parse_xero_ms_date(organisation.get("PeriodLockDate")),
        _parse_xero_ms_date(organisation.get("EndOfYearLockDate")),
    )


def fetch_lock_dates(access_token: str, xero_org_id: str) -> tuple:
    """``(period_lock_date, end_of_year_lock_date)`` from Xero's Organisation, each a
    ``date`` or None.

    Asked at publish time and never stored (decided 2026-09-16; the ``entities`` columns
    that cached them are gone): a lock moved in Xero applies to the very next publish. A
    failed lookup is logged and answers ``(None, None)``, which publishes AUTHORISED -
    exactly what an empty cache used to do.
    """
    return _lock_dates_of(_read_organisation(access_token, xero_org_id))


def _read_organisation(access_token: str, xero_org_id: str) -> dict | None:
    """Xero's ``Organisation`` for the publish - its lock dates and base currency - or None when
    Xero can't be asked (logged)."""
    try:
        resp = send(
            "get",
            f"{XERO_API_BASE}/Organisation",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Xero-Tenant-Id": str(xero_org_id),
                "Accept": "application/json",
            },
            timeout=15,
        )
        if resp.status_code != 200:
            logger.error(
                "organisation: Xero Organisation returned %s org=%s body=%s",
                resp.status_code, xero_org_id, one_line(resp.text, 300),
            )
            return None
        orgs = (resp.json() or {}).get("Organisations", [])
        org = next(
            (o for o in orgs if isinstance(o, dict) and o.get("OrganisationID") == str(xero_org_id)),
            orgs[0] if orgs else None,
        )
        if not isinstance(org, dict):
            logger.error("organisation: no organisation in Xero response org=%s", xero_org_id)
            return None
        return org
    except Exception as exc:  # noqa: BLE001 - a hiccup must not block a publish (the invoice names its currency)
        logger.error("organisation: lookup failed org=%s %s: %s", xero_org_id, type(exc).__name__, exc)
        return None


def _build_xero_invoice_payload(bill: Bill, entity: Entity, lock_dates=(None, None)) -> dict:
    """Build the Xero Invoices payload from bill data.

    ``lock_dates`` is ``fetch_lock_dates(...)``: a bill dated on or before either lock is
    sent as DRAFT (Xero refuses to AUTHORISE into a locked period); otherwise AUTHORISED.
    """
    period_lock_date, end_of_year_lock_date = lock_dates
    xero_status = "AUTHORISED"
    if bill.invoice_date:
        if period_lock_date and bill.invoice_date <= period_lock_date:
            xero_status = "DRAFT"
            logger.info(
                "bill=%s invoice_date=%s on/before period_lock_date=%s -> DRAFT",
                bill.id, bill.invoice_date, period_lock_date,
            )
        elif end_of_year_lock_date and bill.invoice_date <= end_of_year_lock_date:
            xero_status = "DRAFT"
            logger.info(
                "bill=%s invoice_date=%s on/before end_of_year_lock_date=%s -> DRAFT",
                bill.id, bill.invoice_date, end_of_year_lock_date,
            )

    line_items = []
    for li in bill.line_items.all().order_by("sort_order"):
        line_items.append({
            "Description": li.description or bill.description or "",
            "Quantity": float(li.quantity),
            "UnitAmount": float(li.unit_amount),
            "AccountCode": li.account_code or bill.xero_account_code or "",
            "TaxType": li.tax_type or "NONE",
            "LineAmount": float(li.line_amount),
        })

    if not line_items:
        line_items.append({
            "Description": bill.description or "",
            "Quantity": 1,
            "UnitAmount": float(bill.amount),
            "AccountCode": bill.xero_account_code or "",
            "TaxType": "NONE",
            "LineAmount": float(bill.amount),
        })

    invoice = {
        "Type": "ACCPAY",
        "Contact": {"ContactID": bill.xero_contact_id},
        "LineItems": line_items,
        "Date": bill.invoice_date.isoformat() if bill.invoice_date else "",
        "DueDate": bill.due_date.isoformat() if bill.due_date else "",
        "Reference": bill.description or "",
        "InvoiceNumber": bill.reference or "",
        "Status": xero_status,
        # The company's currency, never the bill's stored code (entity-configuration.md); without
        # one Xero booked the amount in the organisation's own currency (2026-11-24).
        "CurrencyCode": require_entity_currency_code(str(entity.id)),
    }

    return {"Invoices": [invoice]}


def _create_sync_record(
    bill: Bill, user_id: str, idempotency_key: str, *, is_republish: bool = False,
) -> XeroBillSync:
    """Create XeroBillSync + XeroBillSyncLine snapshot rows."""

    sync_type = (
        XeroBillSync.SyncType.UPDATE_INVOICE if is_republish
        else XeroBillSync.SyncType.CREATE_INVOICE
    )

    with transaction.atomic():
        sync = XeroBillSync.objects.create(
            bill=bill,
            sync_direction=XeroBillSync.SyncDirection.OUTBOUND,
            sync_type=sync_type,
            sync_status=XeroBillSync.SyncStatus.PENDING,
            request_type="ACCPAY",
            request_status="AUTHORISED",
            request_contact_id=bill.xero_contact_id or "",
            request_invoice_number=bill.reference or "",
            request_reference=bill.description or "",
            request_invoice_date=bill.invoice_date,
            request_due_date=bill.due_date,
            idempotency_key=idempotency_key,
            requested_by=user_id,
            requested_at=datetime.now(UTC),
        )

        for li in bill.line_items.all().order_by("sort_order"):
            XeroBillSyncLine.objects.create(
                xero_bill_sync=sync,
                bill_line=li,
                description=li.description,
                quantity=li.quantity,
                unit_amount=li.unit_amount,
                line_amount=li.line_amount,
                account_code=li.account_code or bill.xero_account_code or "",
                tax_type=li.tax_type or "NONE",
                sort_order=li.sort_order,
            )

    return sync


def _handle_request_exception(sync, bill, user_id, payload, request_headers, exc):
    """Persist failure when the HTTP request itself raised."""

    sync.sync_status = XeroBillSync.SyncStatus.FAILED
    sync.has_errors = True
    sync.error_message = str(exc)[:1000]
    sync.responded_at = datetime.now(UTC)
    sync.save()

    XeroBillSyncPayload.objects.create(
        xero_bill_sync=sync,
        request_json=payload,
        response_json={"error": str(exc)},
        request_headers=_sanitise_headers(request_headers),
    )

    bill.published = Bill.PublishStatus.FAILED
    bill.save(update_fields=["published", "updated_at"])
    log_audit(bill, Audit.Action.PUBLISHED_TO_XERO, user_id, f"Publish failed: {exc}")
    _job_failed(bill, user_id, exc)


def _update_sync_with_response(sync, response, request_payload, request_headers):
    """Parse the Xero response, update sync record, create payload + response-line rows."""

    now = datetime.now(UTC)
    response_headers_dict = dict(response.headers) if response.headers else {}

    try:
        response_json = response.json()
    except Exception:
        response_json = {"raw": response.text[:5000]}

    sync.http_status_code = response.status_code
    sync.responded_at = now

    if response.status_code in (200, 201):
        invoices = response_json.get("Invoices", [])
        if invoices:
            _apply_success(sync, invoices[0], response_json)
        else:
            sync.sync_status = XeroBillSync.SyncStatus.FAILED
            sync.has_errors = True
            sync.error_message = "No invoices returned in Xero response"
    else:
        sync.sync_status = XeroBillSync.SyncStatus.FAILED
        sync.has_errors = True
        sync.error_message = _refusal_text(response.status_code, response_json, response.text)

    sync.save()

    XeroBillSyncPayload.objects.create(
        xero_bill_sync=sync,
        request_json=request_payload,
        response_json=response_json,
        request_headers=_sanitise_headers(request_headers),
        response_headers=response_headers_dict,
    )

    return sync


def _apply_success(sync, inv: dict, response_json: dict):
    """Populate sync fields from a successful Xero invoice response."""

    sync.sync_status = XeroBillSync.SyncStatus.SUCCESS
    sync.response_invoice_id = inv.get("InvoiceID", "")
    sync.response_invoice_number = inv.get("InvoiceNumber", "")
    sync.response_status = inv.get("Status", "")
    sync.response_amount_due = Decimal(str(inv.get("AmountDue", 0)))
    sync.response_amount_paid = Decimal(str(inv.get("AmountPaid", 0)))
    sync.response_total = Decimal(str(inv.get("Total", 0)))
    sync.response_currency_code = inv.get("CurrencyCode", "")
    sync.xero_response_id = inv.get("InvoiceID", "")
    sync.xero_provider_name = response_json.get("ProviderName", "")
    sync.xero_datetime_utc = response_json.get("DateTimeUTC", "")
    sync.has_errors = False

    for xli in inv.get("LineItems", []):
        XeroBillResponseLine.objects.create(
            xero_bill_sync=sync,
            xero_line_item_id=xli.get("LineItemID", ""),
            description=xli.get("Description", ""),
            quantity=Decimal(str(xli.get("Quantity", 0))),
            unit_amount=Decimal(str(xli.get("UnitAmount", 0))),
            line_amount=Decimal(str(xli.get("LineAmount", 0))),
            tax_type=xli.get("TaxType", ""),
            tax_amount=Decimal(str(xli.get("TaxAmount", 0))),
            account_code=xli.get("AccountCode", ""),
            account_id=xli.get("AccountID", ""),
            validation_errors=xli.get("ValidationErrors"),
        )


def _extract_xero_error(response_json, raw_text: str) -> str:
    """Pull a human-readable error from the Xero response body."""

    if not isinstance(response_json, dict):
        return str(response_json)[:1000]

    parts: list[str] = []
    for elem in response_json.get("Elements", []):
        for ve in elem.get("ValidationErrors", []):
            parts.append(ve.get("Message", ""))
    if parts:
        return "; ".join(parts)

    return response_json.get("Message", raw_text[:1000])


#: A 429 comes with an empty body (TESTING on dev-*, 2026-12-24: the sync row's error was empty and the
#: history read "Publish failed: " with nothing after it).
XERO_RATE_LIMITED = "Xero's rate limit: too many calls for this organisation just now (429)."


def _refusal_text(status: int | None, response_json, raw_text: str) -> str:
    """Xero's words for a refusal, never empty: a 429 says it was the rate limit, any other empty
    answer names its status."""
    text = (_extract_xero_error(response_json, raw_text or "") or "").strip()
    if text:
        return text
    return XERO_RATE_LIMITED if status == 429 else f"Xero answered {status} with no message."


def _sanitise_headers(headers: dict) -> dict:
    return {k: v for k, v in headers.items() if k.lower() != "authorization"}


# ─── Attachment upload / sync (Xero Files API) ───────────────────────────


@logctx.log_step("xero.upload_attachments")
def _upload_bill_attachments_to_xero(bill, sync, entity_id, user_id, xero_org_id, *, fresh=False):
    """Authoritative full-replace sync of bill attachments to the Xero invoice.

    ``fresh``: the invoice was just created, so Xero has no file on it - steps 1 and 2 (the list and
    the deletes) are skipped (Step 2 of the bulk-publish fix, 2026-12-24).

    Uses the Xero Files API (files.xro/1.0) for upload, association, and deletion.

    Every publish/republish is treated as a clean slate:
      1. Query Xero directly for all files currently associated with the invoice
         (GET /files.xro/1.0/Files/Associations/{InvoiceId}).
      2. DELETE each file from Xero Files API (DELETE /files.xro/1.0/Files/{FileId}).
         This is authoritative — does not rely on local xero_attachment_id tracking,
         so deletions work correctly even when BillAttachment rows were hard-deleted
         between publishes.
      3. Reset xero_attachment_id and xero_filename to "" on all BillAttachment rows.
      4. For each current BillAttachment: download from S3, upload via Files API
         multipart POST, associate to the invoice, then store the FileId on the row.
    """

    invoice_id = sync.response_invoice_id
    if not invoice_id:
        return

    invoice_number = sync.response_invoice_number or ""
    access_token = resolve_xero_access_token_for_entity(entity_id, user_id)

    bill_attachments_qs = (
        bill.bill_attachments
        .select_related("attachment")
        .order_by("created_at")
    )

    # Step 1 & 2: Collect all FileIds that need to be removed from Xero.
    #
    # Two sources are merged so deletion is resilient to either one failing:
    #  a) Locally tracked FileIds on BillAttachment rows — fast, works even when
    #     the Xero Files/Associations endpoint returns 404 (which it does when no
    #     files have ever been associated to this invoice).
    #  b) The Xero Files API associations query — authoritative, catches orphaned
    #     files whose BillAttachment rows were hard-deleted between publishes.
    if not fresh:
        local_file_ids = {
            ba.xero_attachment_id
            for ba in bill_attachments_qs
            if ba.xero_attachment_id
        }

        xero_file_ids = {
            info["FileId"]
            for info in _get_xero_files_for_invoice(access_token, xero_org_id, invoice_id)
            if info.get("FileId")
        }

        all_file_ids_to_delete = local_file_ids | xero_file_ids
        logger.info(
            "Xero attachment sync: deleting %d file(s) from Xero for invoice=%s "
            "(local=%d xero_api=%d)",
            len(all_file_ids_to_delete), invoice_id,
            len(local_file_ids), len(xero_file_ids),
        )
        for file_id in all_file_ids_to_delete:
            _delete_xero_file(access_token, xero_org_id, file_id)

    # Step 3: Reset local tracking fields.
    bill_attachments_qs.update(xero_attachment_id="", xero_filename="")

    # If the bill has no attachments there is nothing left to upload.
    if not bill_attachments_qs.exists():
        return

    # Step 4: Re-fetch and upload each active attachment with a slot-based filename.
    bill_attachments = list(bill_attachments_qs.all())
    s3 = _get_s3_client()

    logger.info(
        "Xero attachment sync: %d bill_attachment row(s) found for invoice=%s",
        len(bill_attachments), invoice_id,
    )
    for ba in bill_attachments:
        logger.info(
            "Xero attachment sync: bill_attachment=%s attachment=%s name=%s path=%s",
            ba.id, ba.attachment_id, ba.attachment.original_name, ba.attachment.file_path,
        )

    busy: list[dict] = []  # files Xero refused for its rate limit: sent again in the background
    for ba, upload_idx in _attachment_slots(bill_attachments):
        att = ba.attachment
        prepared = _prepare_for_xero(s3, att, invoice_number, upload_idx)
        if prepared is None:
            continue
        xero_filename, file_bytes, content_type = prepared

        logger.info(
            "Xero attachment sync: uploading slot=%d file=%s content_type=%s size=%d bytes",
            upload_idx, xero_filename, content_type, len(file_bytes),
        )

        try:
            # a new invoice: one call (2026-12-24); refused, the Files API's two calls as before
            file_id = (_attach_to_new_invoice(access_token, xero_org_id, invoice_id, xero_filename, file_bytes,
                                              content_type) if fresh else None)
            if not file_id:
                file_id = _upload_and_associate_bill_attachment(
                    access_token, xero_org_id, invoice_id, xero_filename, file_bytes, content_type,
                )
        except XeroBusy as refused:
            busy.append({"bill_attachment_id": str(ba.id), "filename": xero_filename, "data": file_bytes,
                         "content_type": content_type, "file_id": refused.file_id})
            logger.warning("Xero attachment sync: Xero is busy for file=%s; sent again in the background",
                           xero_filename)
            continue

        if file_id:
            ba.xero_attachment_id = file_id
            ba.xero_filename = xero_filename
            ba.save(update_fields=["xero_attachment_id", "xero_filename", "updated_at"])
            logger.info(
                "Xero attachment sync: fully synced attachment=%s file_id=%s filename=%s",
                att.id, file_id, xero_filename,
            )
        else:
            logger.warning(
                "Xero attachment sync: upload FAILED for file=%s", xero_filename,
            )

    if busy:
        _resend_attachments_later(str(bill.id), invoice_id, str(entity_id), user_id, xero_org_id, busy)


def _attachment_slots(bill_attachments) -> list[tuple]:
    """The bill's files in the order and with the slot each gets in Xero's file names
    (``<invoice>_PAYMENTREQUEST[_n].<ext>``): oldest first, a file shared by two rows once, deleted
    files left out. One rule for the publish and for "Upload again" (2026-12-24)."""
    slots, seen = [], set()
    for ba in bill_attachments:
        att = ba.attachment
        if str(att.id) in seen:
            logger.warning("Xero attachment sync: skipping duplicate attachment=%s (already sent via another row)",
                           att.id)
            continue
        seen.add(str(att.id))
        if att.is_deleted:
            logger.info("Xero attachment sync: skipping deleted attachment=%s", att.id)
            continue
        slots.append((ba, len(slots)))
    return slots


def _slot_filename(invoice_number: str, slot: int, att) -> str:
    ext = att.file_extension or (att.original_name.rsplit(".", 1)[-1] if "." in att.original_name else "bin")
    suffix = f"_{slot}" if slot > 0 else ""
    return _sanitize_xero_filename(f"{invoice_number}_PAYMENTREQUEST{suffix}.{ext}")


def _prepare_for_xero(s3, att, invoice_number: str, slot: int):
    """``(xero_filename, bytes, content_type)`` of one file as Xero takes it, or None (logged) when it
    can't be read or made a JPEG."""
    file_bytes = _download_from_s3(s3, att)
    if file_bytes is None:
        logger.warning("Xero attachment sync: S3 download returned None attachment=%s path=%s", att.id, att.file_path)
        return None
    xero_filename = _slot_filename(invoice_number, slot, att)
    ext = xero_filename.rsplit(".", 1)[-1]
    content_type = _resolve_xero_content_type(att.mime_type, ext)
    try:
        # Xero takes no HEIC: an iPhone photo goes as .jpg, made now (the user, 2026-11-24)
        file_bytes, content_type, xero_filename = images.for_xero(file_bytes, content_type, xero_filename)
    except images.ImageError as exc:
        logger.error("Xero attachment sync: attachment=%s (HEIC) could not be made a JPEG: %s", att.id, exc)
        return None
    return xero_filename, file_bytes, content_type


def files_missing_in_xero(bill) -> int:
    """How many of a published bill's files Minty has no Xero file id for (2026-12-24: "Published,
    but 1 attachment didn't upload"). 0 for a bill not published."""
    if bill.published != Bill.PublishStatus.PUBLISHED:
        return 0
    rows = bill.bill_attachments.select_related("attachment").order_by("created_at")
    seen, missing = set(), 0
    for ba in rows:
        if ba.attachment.is_deleted or ba.attachment_id in seen:
            continue
        seen.add(ba.attachment_id)
        if not ba.xero_attachment_id:
            missing += 1
    return missing


def _xero_files_on_invoice(access_token: str, xero_org_id: str, invoice_id: str) -> dict[str, str]:
    """``{file name: FileId}`` of the files on the invoice in Xero. Unlike
    ``_get_xero_files_for_invoice`` it never reads a failure as "no files": ``XeroBusy`` on Xero's
    rate limit, ``BillValidationError`` on any other refusal - "Upload again" must not send a file
    twice because it could not see what Xero has."""
    url = f"{XERO_FILES_API_BASE}/Associations/{invoice_id}"
    headers = {"Authorization": f"Bearer {access_token}", "Xero-Tenant-Id": xero_org_id, "Accept": "application/json"}
    try:
        resp = send("get", url, headers=headers, timeout=30)
    except requests.RequestException as exc:
        logger.warning("Xero files list request failed invoice=%s: %s", invoice_id, exc)
        from bills.services.contact_service import XeroUnreachable

        raise XeroUnreachable("I couldn't reach Xero just now. Mind trying again?") from None
    if resp.status_code == 404:
        return {}
    if resp.status_code == 429:
        raise XeroBusy()
    if resp.status_code != 200:
        logger.warning("Xero files list failed invoice=%s status=%s", invoice_id, resp.status_code)
        raise BillValidationError("Xero didn't show the files on this invoice just now. Mind trying again?")
    files: dict[str, str] = {}
    for item in resp.json() or []:
        file_id = item.get("FileId") or item.get("Id") or ""
        name = item.get("Name") or item.get("FileName") or ""
        if file_id and name:
            files[name] = file_id
    return files


@logctx.log_step("xero.upload_missing_attachments")
def upload_missing_attachments(bill_id: str, entity_id: str, user_id: str) -> Bill:
    """"Upload again" (2026-12-24): put a published bill's files Minty has no Xero id for on its
    invoice, and nothing else - the invoice is not sent again (a paid bill stays as it is in Xero) and
    no file is deleted. Xero's files are read first: one already there under the name its slot gets
    (the file arrived, only its id was lost) is recorded, not sent twice. Raises ``XeroBusy`` on
    Xero's rate limit (the endpoint answers 503); a file that still fails stays missing."""
    bill = _load_bill(bill_id, entity_id)
    entity = _load_entity(entity_id)
    if bill.published != Bill.PublishStatus.PUBLISHED:
        raise BillValidationError("Publish this payment request first.")
    xero_org_id = entity.xero_org_id
    sync = _get_latest_successful_sync(str(bill.id), xero_org_id) if xero_org_id else None
    if sync is None or not sync.response_invoice_id:
        raise BillValidationError("This payment request isn't in the connected Xero organisation.")
    access_token = resolve_xero_access_token_for_entity(entity_id, user_id)
    if not access_token:
        raise BillValidationError("The Xero connection needs reconnecting before I can upload.")
    invoice_id, invoice_number = sync.response_invoice_id, sync.response_invoice_number or ""
    rows = bill.bill_attachments.select_related("attachment").order_by("created_at")
    slots = _attachment_slots(rows)
    if all(ba.xero_attachment_id for ba, _ in slots):
        return bill
    in_xero = _xero_files_on_invoice(access_token, xero_org_id, invoice_id)
    recorded = {ba.xero_attachment_id for ba in rows if ba.xero_attachment_id}
    s3 = None
    for ba, slot in slots:
        if ba.xero_attachment_id:
            continue
        name = _slot_filename(invoice_number, slot, ba.attachment)
        jpeg = name.rsplit(".", 1)[0] + ".jpg"
        found = next(
            ((n, in_xero[n]) for n in (name, jpeg) if n in in_xero and in_xero[n] not in recorded), None,
        )
        if found is not None:
            file_name, file_id = found
            logger.info("Upload again: bill=%s file=%s is in Xero already as %s; recorded", bill.id, file_name,
                        file_id)
        else:
            s3 = s3 or _get_s3_client()
            prepared = _prepare_for_xero(s3, ba.attachment, invoice_number, slot)
            if prepared is None:
                continue
            file_name, data, content_type = prepared
            file_id = _upload_and_associate_bill_attachment(
                access_token, xero_org_id, invoice_id, file_name, data, content_type,
            )
            if not file_id:
                logger.error("Upload again: file=%s of bill=%s is still not in Xero", file_name, bill.id)
                continue
        BillAttachment.objects.filter(id=ba.id).update(xero_attachment_id=file_id, xero_filename=file_name)
        recorded.add(file_id)
    log_audit(bill, Audit.Action.PUBLISHED_TO_XERO, user_id, "Attachments sent to Xero again")
    return _load_bill(bill_id, entity_id)


def _resend_attachments_later(bill_id, invoice_id, entity_id, user_id, xero_org_id, items) -> None:
    """``_resend_attachments`` on its own thread: the publish has answered, the files follow."""

    def _run():
        try:
            connection.close()
            _resend_attachments(bill_id, invoice_id, entity_id, user_id, xero_org_id, items)
        except Exception as exc:
            logger.exception("Xero attachment resend: failed for bill=%s", bill_id)
            record_job_error(ATTACHMENT_JOB, exc, entity_id=entity_id, user_id=user_id)
        finally:
            xero_gate.close()
            connection.close()

    threading.Thread(target=logctx.carry_context(_run), daemon=True).start()
    logger.info("Xero attachment resend: %d file(s) of bill=%s queued", len(items), bill_id)


def _resend_attachments(bill_id, invoice_id, entity_id, user_id, xero_org_id, items) -> None:
    """The files Xero refused for its rate limit during a publish (2026-12-23: 9 of LOVE AND PEACE's
    bills went in without theirs), sent again waiting as long as Xero says (``ratelimit.patient``):
    uploaded and associated, or only associated when Xero already took the file. A file a later
    publish has sent meanwhile is left alone. One still refused stays unsent: logged at ERROR and a
    job_error row (``ATTACHMENT_JOB``) - the next publish of the bill sends every file again."""
    access_token = resolve_xero_access_token_for_entity(entity_id, user_id)
    with ratelimit.patient():
        for item in items:
            row = BillAttachment.objects.filter(id=item["bill_attachment_id"]).first()
            if row is None or row.xero_attachment_id:
                logger.info("Xero attachment resend: file=%s gone or sent since; skipped", item["filename"])
                continue
            status = None
            try:
                if item["file_id"]:
                    file_id = item["file_id"] if _associate_file_to_xero_invoice(
                        access_token, xero_org_id, item["file_id"], invoice_id) else None
                else:
                    file_id = _upload_and_associate_bill_attachment(
                        access_token, xero_org_id, invoice_id, item["filename"], item["data"],
                        item["content_type"])
            except XeroBusy:
                file_id, status = None, 429
            if not file_id:
                logger.error("Xero attachment resend: file=%s of bill=%s is not in Xero; the next publish "
                             "sends it again", item["filename"], bill_id)
                record_job_error(ATTACHMENT_JOB, XeroRefused(status), entity_id=entity_id, user_id=user_id)
                continue
            BillAttachment.objects.filter(id=row.id).update(xero_attachment_id=file_id,
                                                            xero_filename=item["filename"])
            logger.info("Xero attachment resend: file=%s of bill=%s is in Xero as %s", item["filename"],
                        bill_id, file_id)


def _get_xero_files_for_invoice(
    access_token: str, xero_org_id: str, invoice_id: str,
) -> list[dict]:
    """GET /files.xro/1.0/Associations/{InvoiceId}.

    Returns a list of {FileId, Name} dicts for all files associated with the invoice.

    NOT /Files/Associations/{InvoiceId}, which this used to call: that route
    does not exist, so the request failed and the caller fell back to its
    locally-tracked ids alone -- exactly the case this query is meant to cover.
    """

    if not access_token:
        return []

    url = f"{XERO_FILES_API_BASE}/Associations/{invoice_id}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
        "Accept": "application/json",
    }

    try:
        resp = send("get", url, headers=headers, timeout=30)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list):
                result = []
                for item in data:
                    # Xero may return FileId or Id depending on endpoint version.
                    file_id = item.get("FileId") or item.get("Id") or ""
                    name = item.get("Name") or item.get("FileName") or ""
                    if file_id:
                        result.append({"FileId": file_id, "Name": name})
                return result
        if resp.status_code == 404:
            # Xero returns 404 (not an empty list) when the invoice has no
            # associated files yet. Treat it as an empty result, not an error.
            logger.info(
                "Xero files list invoice=%s returned 404 (no prior associations)",
                invoice_id,
            )
            return []
        logger.warning(
            "Xero files list failed invoice=%s status=%s body=%s",
            invoice_id, resp.status_code, one_line(resp.text, 300),
        )
        return []
    except requests.RequestException as exc:
        logger.error("Xero files list request failed invoice=%s: %s", invoice_id, exc)
        return []


def _attach_to_new_invoice(
    access_token: str,
    xero_org_id: str,
    invoice_id: str,
    filename: str,
    file_bytes: bytes,
    content_type: str,
) -> str | None:
    """One call for a file on a new invoice: ``PUT /Invoices/{id}/Attachments/{FileName}`` with the raw
    bytes (TESTING's check on the demo company, 2026-12-24: its AttachmentID is the Files API FileId,
    3 and 5 MB PDFs accepted). The same name again would replace the file, so only the publish's
    unique slot names are sent. Returns the id, or None (logged) for the Files API's two calls instead;
    raises ``XeroBusy`` on Xero's rate limit."""
    if not access_token:
        return None
    url = f"{XERO_API_BASE}/Invoices/{invoice_id}/Attachments/{quote(filename)}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
        "Accept": "application/json",
        "Content-Type": content_type,
    }
    try:
        resp = send("put", url, headers=headers, data=file_bytes, timeout=60)
    except requests.RequestException as exc:
        logger.warning("Xero attachment: one call failed filename=%s: %s", filename, exc)
        return None
    if resp.status_code == 429:
        raise XeroBusy
    if resp.status_code not in (200, 201):
        logger.warning("Xero attachment: one call refused filename=%s status=%s body=%s; the Files API next",
                       filename, resp.status_code, one_line(resp.text, 300))
        return None
    try:
        attachments = (resp.json() or {}).get("Attachments") or []
    except ValueError:
        attachments = []
    attachment_id = next((a.get("AttachmentID") for a in attachments if isinstance(a, dict)), None)
    if not attachment_id:
        logger.warning("Xero attachment: one call answered no AttachmentID filename=%s", filename)
        return None
    logger.info("Xero attachment: %s on invoice %s in one call (%s)", filename, invoice_id, attachment_id)
    return attachment_id


def _upload_and_associate_bill_attachment(
    access_token: str,
    xero_org_id: str,
    invoice_id: str,
    filename: str,
    file_bytes: bytes,
    content_type: str,
) -> str | None:
    """Upload a file to the Xero Files API and associate it with the invoice.

    Returns the FileId on success, or None on any failure. Raises ``XeroBusy`` (with the FileId
    when only the association was refused) on Xero's rate limit.
    """

    file_id = _upload_file_to_xero_files_api(
        access_token, xero_org_id, filename, file_bytes, content_type,
    )
    if not file_id:
        return None

    try:
        associated = _associate_file_to_xero_invoice(
            access_token, xero_org_id, file_id, invoice_id,
        )
    except XeroBusy:
        raise XeroBusy(file_id) from None
    if associated:
        return file_id

    logger.warning(
        "Xero attachment sync: association failed for file_id=%s invoice=%s",
        file_id, invoice_id,
    )
    return None


def _delete_xero_file(access_token: str, xero_org_id: str, file_id: str) -> None:
    """DELETE /files.xro/1.0/Files/{FileId} — removes the file from Xero entirely."""

    if not access_token or not file_id:
        return

    url = f"{XERO_FILES_API_BASE}/Files/{file_id}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
    }

    try:
        resp = send("delete", url, headers=headers, timeout=30)
        if resp.status_code in (200, 204):
            logger.info("Xero file deleted file_id=%s", file_id)
        else:
            logger.warning(
                "Xero file delete failed file_id=%s status=%s body=%s",
                file_id, resp.status_code, one_line(resp.text, 500),
            )
    except requests.RequestException as exc:
        logger.error("Xero file delete request failed file_id=%s: %s", file_id, exc)


def _upload_file_to_xero_files_api(
    access_token: str,
    xero_org_id: str,
    filename: str,
    file_bytes: bytes,
    content_type: str,
) -> str | None:
    """POST multipart file to /files.xro/1.0/Files and return the FileId."""

    if not access_token:
        logger.warning("Skipping Xero file upload — no access token")
        return None

    url = f"{XERO_FILES_API_BASE}/Files"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
        "Accept": "application/json",
    }
    # Xero Files API: part name must match the filename (including extension).
    files = {filename: (filename, file_bytes, content_type)}

    try:
        resp = send("post", url, headers=headers, files=files, timeout=60)
        if resp.status_code in (200, 201):
            data = resp.json()
            file_id = data.get("FileId") or data.get("Id") or ""
            if file_id:
                logger.info("Xero file uploaded filename=%s file_id=%s", filename, file_id)
                return file_id
            logger.warning(
                "Xero file upload succeeded but no FileId returned filename=%s body=%s",
                filename, one_line(resp.text, 500),
            )
            return None
        logger.warning(
            "Xero file upload failed filename=%s status=%s body=%s",
            filename, resp.status_code, one_line(resp.text, 500),
        )
        if resp.status_code == 429:
            raise XeroBusy
        return None
    except requests.RequestException as exc:
        logger.error("Xero file upload request failed filename=%s: %s", filename, exc)
        return None


def _associate_file_to_xero_invoice(
    access_token: str, xero_org_id: str, file_id: str, invoice_id: str,
) -> bool:
    """POST /files.xro/1.0/Files/{FileId}/Associations to link the file to an invoice."""

    if not access_token:
        logger.warning("Skipping Xero file association — no access token")
        return False

    url = f"{XERO_FILES_API_BASE}/Files/{file_id}/Associations"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    body = {
        "ObjectId": invoice_id,
        "ObjectGroup": "Invoice",
        "ObjectType": "ACCPAY",
    }

    try:
        resp = send("post", url, headers=headers, json=body, timeout=30)
        if resp.status_code in (200, 201):
            logger.info("Xero file associated file_id=%s invoice_id=%s", file_id, invoice_id)
            return True
        logger.warning(
            "Xero file association failed file_id=%s invoice_id=%s status=%s body=%s",
            file_id, invoice_id, resp.status_code, one_line(resp.text, 500),
        )
        if resp.status_code == 429:
            raise XeroBusy
        return False
    except requests.RequestException as exc:
        logger.error(
            "Xero file association request failed file_id=%s invoice_id=%s: %s",
            file_id, invoice_id, exc,
        )
        return False


#: Seconds between tries of a bucket read that failed: 3 tries in all (as Petty Cash's receipts).
BUCKET_PAUSES = (1, 3)
_NOT_IN_BUCKET = frozenset({"NoSuchKey", "404", "NotFound"})


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _download_from_s3(s3, attachment) -> bytes | None:
    """The file's bytes, read again after a failure (``BUCKET_PAUSES``); None (logged) when the bucket
    does not have it or still fails - never raises, so the publish leaves the file missing (counted by
    ``files_missing_in_xero``, sent by "Upload again") instead of answering 500 after the invoice is in
    Xero (2026-12-30: Dine at Venus 2, a B2 read timeout)."""
    for tries, pause in enumerate((*BUCKET_PAUSES, None), start=1):
        try:
            obj = s3.get_object(Bucket=settings.S3_BUCKET, Key=attachment.file_path)
            return obj["Body"].read()
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") in _NOT_IN_BUCKET:
                logger.error("S3 download failed attachment=%s path=%s: not in the bucket",
                             attachment.id, attachment.file_path)
                return None
            error: Exception = exc
        except Exception as exc:  # the bucket's own errors are many (a read timeout, a closed connection)
            error = exc
        if pause is None:
            logger.error("S3 download failed attachment=%s path=%s after %s tries: %s",
                         attachment.id, attachment.file_path, tries, error)
            return None
        logger.warning("S3 download failed attachment=%s path=%s (%s); trying again in %s s",
                       attachment.id, attachment.file_path, error, pause)
        _pause(pause)
    return None


# ─── Bank-slip upload to Xero ─────────────────────────────────────────────


def _sync_org(sync: XeroBillSync) -> str:
    """Xero org a sync was published to, or "" when unrecorded.

    There is no column for this. Every publish that reaches Xero stores its
    request headers on the sync's payload row (_update_sync_with_response,
    _handle_request_exception) and _sanitise_headers strips only
    Authorization, so Xero-Tenant-Id survives there. The payload is therefore
    the record of which organisation a sync targeted.
    """
    payload = getattr(sync, "payload", None)  # reverse OneToOne; may not exist
    headers = (payload.request_headers or {}) if payload else {}
    return headers.get("Xero-Tenant-Id") or ""


def bills_in_xero(entity_id, bill_ids) -> set[str]:
    """Which of ``bill_ids`` have an invoice in the company's current Xero organisation - a publish
    would update it, as ``_select_successful_sync`` picks (2026-12-25: a bill Xero then refused as
    paid or deleted reads ``published = failed``, yet the web should offer Republish). One query."""
    ids = [str(i) for i in bill_ids]
    if not ids:
        return set()
    org = Entity.objects.filter(id=entity_id).values_list("xero_org_id", flat=True).first()
    if not org:
        return set()
    rows = XeroBillSync.objects.filter(bill_id__in=ids, sync_status=XeroBillSync.SyncStatus.SUCCESS
                                       ).select_related("payload")
    return {str(s.bill_id) for s in rows if _sync_org(s) in ("", str(org))}


def _select_successful_sync(bill_id: str, xero_org_id):
    """Pick the sync to republish against.

    Returns ``(sync_for_this_org, sync_for_another_org)``.

    An entity can be reconnected to a different Xero organisation. An invoice
    id from a sync made under the old org does not exist in the new one, so
    reusing it sends a valid tenant header with a foreign invoice id: Xero
    rejects it and the bill can never be published again. Skipping the
    mismatched sync makes the caller fall through to the create path and
    publish the bill fresh into the current org.

    A sync with no recorded org ("") is treated as belonging to this one,
    preserving existing behaviour for rows written before the payload carried
    headers. Treating unknown as a mismatch would create a duplicate invoice
    in the SAME org, which is worse than the stuck state this guards against.
    """
    candidates = (
        XeroBillSync.objects
        .filter(bill_id=bill_id, sync_status=XeroBillSync.SyncStatus.SUCCESS)
        .select_related("payload")
        .order_by("-requested_at", "-created_at")
    )

    foreign = None
    for sync in candidates:
        sync_org = _sync_org(sync)
        if not sync_org or sync_org == str(xero_org_id):
            return sync, None
        if foreign is None:
            foreign = sync
    return None, foreign


def _get_latest_successful_sync(bill_id: str, xero_org_id) -> XeroBillSync | None:
    """Most recent successful sync for a bill in the given Xero org, or None."""
    sync, _foreign = _select_successful_sync(bill_id, xero_org_id)
    return sync


def _reset_for_new_org(bill: Bill, foreign_sync: XeroBillSync, xero_org_id) -> None:
    """Prepare a bill whose last publish went to a different Xero org.

    The bill is about to be created fresh in the current org, so anything on
    it naming an object in the old one has to go, or be checked first.
    """
    logger.info(
        "Bill %s was last published to Xero org %s but entity is now on %s; "
        "publishing fresh into the current org",
        bill.id, _sync_org(foreign_sync) or "unknown", xero_org_id,
    )

    if bill.contact_id:
        bill.contact_id = None
        bill.save(update_fields=["contact_id"])

    _assert_account_codes_exist(bill)


def _assert_account_codes_exist(bill: Bill) -> None:
    """Fail early when a bill names an account code the new org does not have.

    Account codes are copied onto the bill at save time (bill_service) and
    read straight back out by _build_xero_invoice_payload; nothing resolves
    them live. After an org switch they can name accounts that do not exist,
    and Xero's own rejection does not tell the user what to fix.

    Deliberately does NOT remap. Codes are user-defined strings that collide
    across organisations, so a same-numbered account in the new org may be
    something entirely different. A wrong ledger entry is worse than a
    blocked publish; the user re-selects the account.
    """
    codes = {
        (li.account_code or bill.xero_account_code or "").strip()
        for li in bill.line_items.all()
    }
    if not codes:
        codes = {(bill.xero_account_code or "").strip()}
    codes = {c for c in codes if c}
    if not codes:
        return

    valid = set(
        EntityBillAccountXero.objects
        .filter(entity_id=bill.entity_id, is_active=True, is_deleted=False)
        .values_list("account_code", flat=True)
    )
    missing = sorted(codes - valid)
    if missing:
        raise BillValidationError(
            "Account code {} does not exist in the Xero organisation this "
            "entity is now connected to. Re-select the account on this bill, "
            "then publish again.".format(", ".join(missing))
        )


@logctx.log_step("xero.upload_bankslip")
def upload_bankslip_to_xero(
    bill_id: str, payment_id: str, entity_id: str, user_id: str, access_token: str,
) -> dict:
    """Authoritative full-replace sync of a payment's bank-slip attachments
    to its Xero invoice.

    Every call is treated as a clean slate so repeated publishes/republishes do
    not pile duplicate copies of the same bank-slip file onto the invoice:

      1. Collect every Xero FileId previously uploaded for this payment from
         two sources — locally tracked PaymentAttachment.xero_attachment_id
         values and any file currently associated with the invoice whose name
         matches the ``*_BANKSLIP*`` pattern (defence in depth, in case the
         local tracking row was lost).  The filename filter prevents this step
         from ever deleting bill attachments uploaded in the same publish
         cycle by ``_upload_bill_attachments_to_xero``.
      2. DELETE each of those FileIds from the Xero Files API.
      3. Reset the local xero_attachment_id / xero_filename fields.
      4. For each current PaymentAttachment, download from S3, upload via the
         Files API, associate to the invoice, and persist the new FileId on
         the PaymentAttachment row so the next call can clean it up.
    """

    logger.info(
        "upload_bankslip_to_xero: starting bill=%s payment=%s", bill_id, payment_id,
    )

    bill = _load_bill(bill_id, entity_id)
    if bill.published != Bill.PublishStatus.PUBLISHED:
        raise BillValidationError("That bill hasn't been published to Xero yet.")

    entity = _load_entity(entity_id)
    xero_org_id = entity.xero_org_id
    if not xero_org_id:
        raise BillValidationError("This entity isn't connected to Xero yet.")
    if not access_token:
        raise BillValidationError("The Xero connection needs reconnecting before I can publish.")

    sync = _get_latest_successful_sync(bill_id, xero_org_id)
    if not sync or not sync.response_invoice_id:
        raise BillValidationError("No successful Xero sync found for this bill.")

    invoice_id = sync.response_invoice_id
    invoice_number = sync.response_invoice_number or bill.reference or "UNKNOWN"

    try:
        payment = Payment.objects.get(id=payment_id, bill_id=bill_id)
    except Payment.DoesNotExist:
        raise BillValidationError("Payment not found")

    payment_attachments_qs = (
        PaymentAttachment.objects
        .filter(payment=payment)
        .select_related("attachment")
        .order_by("created_at")
    )

    if not payment_attachments_qs.exists():
        raise BillValidationError("No attachments found on this payment.")

    idempotency_key = str(uuid.uuid4())
    bankslip_sync = _create_bankslip_sync_record(bill, user_id, idempotency_key, sync)

    # Step 1 & 2: collect prior bank-slip FileIds and delete them from Xero
    # before re-uploading.  Two sources are merged for resilience.
    local_file_ids = {
        pa.xero_attachment_id
        for pa in payment_attachments_qs
        if pa.xero_attachment_id
    }
    xero_file_ids = {
        info["FileId"]
        for info in _get_xero_files_for_invoice(access_token, xero_org_id, invoice_id)
        if info.get("FileId") and _is_bankslip_filename(info.get("Name", ""))
    }
    file_ids_to_delete = local_file_ids | xero_file_ids
    logger.info(
        "Xero bankslip sync: deleting %d prior bank-slip file(s) for invoice=%s "
        "(local=%d xero_api=%d)",
        len(file_ids_to_delete), invoice_id,
        len(local_file_ids), len(xero_file_ids),
    )
    for file_id in file_ids_to_delete:
        _delete_xero_file(access_token, xero_org_id, file_id)

    # Step 3: reset local tracking before uploading fresh copies.
    payment_attachments_qs.update(xero_attachment_id="", xero_filename="")

    # Step 4: re-upload each active attachment with a slot-based filename.
    payment_attachments = list(payment_attachments_qs.all())
    s3 = _get_s3_client()
    uploaded_count = 0

    upload_idx = 0
    for pa in payment_attachments:
        att = pa.attachment
        if att.is_deleted:
            logger.info("Xero bankslip sync: skipping deleted attachment=%s", att.id)
            continue

        file_bytes = _download_from_s3(s3, att)
        if file_bytes is None:
            logger.warning(
                "Xero bankslip sync: S3 download returned None attachment=%s path=%s",
                att.id, att.file_path,
            )
            continue

        ext = att.file_extension or (
            att.original_name.rsplit(".", 1)[-1]
            if att.original_name and "." in att.original_name
            else "pdf"
        )
        suffix = f"_{upload_idx}" if upload_idx > 0 else ""
        raw_filename = f"{invoice_number}_BANKSLIP{suffix}.{ext}"
        xero_filename = _sanitize_xero_filename(raw_filename)
        content_type = _resolve_xero_content_type(att.mime_type, ext)
        try:
            # Xero takes no HEIC: an iPhone photo goes as .jpg, made now (the user, 2026-11-24)
            file_bytes, content_type, xero_filename = images.for_xero(
                file_bytes, content_type, xero_filename,
            )
        except images.ImageError as exc:
            logger.error(
                "Xero bankslip sync: attachment=%s (HEIC) could not be made a JPEG: %s", att.id, exc,
            )
            continue

        logger.info(
            "Xero bankslip sync: uploading slot=%d file=%s content_type=%s size=%d bytes",
            upload_idx, xero_filename, content_type, len(file_bytes),
        )

        try:
            file_id = _upload_and_associate_bill_attachment(
                access_token, xero_org_id, invoice_id,
                xero_filename, file_bytes, content_type,
            )
        except XeroBusy:
            logger.warning("Xero bankslip sync: Xero is busy for file=%s", xero_filename)
            file_id = None

        upload_idx += 1

        if file_id:
            pa.xero_attachment_id = file_id
            pa.xero_filename = xero_filename
            pa.save(update_fields=["xero_attachment_id", "xero_filename", "updated_at"])
            uploaded_count += 1
            logger.info(
                "Xero bankslip sync: fully synced attachment=%s file_id=%s filename=%s",
                att.id, file_id, xero_filename,
            )
        else:
            logger.warning(
                "Xero bankslip sync: upload FAILED for file=%s", xero_filename,
            )

    _finalise_bankslip_sync(bankslip_sync, uploaded_count, bill, user_id)

    logger.info(
        "upload_bankslip_to_xero: completed bill=%s payment=%s uploaded=%s",
        bill_id, payment_id, uploaded_count,
    )
    return {"uploaded": uploaded_count, "sync_id": str(bankslip_sync.id)}


def _is_bankslip_filename(name: str) -> bool:
    """Return True when a Xero file name was uploaded by the bank-slip sync.

    Used to scope deletion in upload_bankslip_to_xero so it never accidentally
    removes bill attachments uploaded earlier in the same publish cycle by
    _upload_bill_attachments_to_xero (which uses the ``_PAYMENTREQUEST`` tag).
    Match is case-insensitive on the ``_BANKSLIP`` substring.
    """
    return "_bankslip" in (name or "").lower()


def _create_bankslip_sync_record(bill, user_id, idempotency_key, parent_sync):
    """Create a sync record for the bankslip attachment upload."""

    sync = XeroBillSync.objects.create(
        bill=bill,
        sync_direction=XeroBillSync.SyncDirection.OUTBOUND,
        sync_type=XeroBillSync.SyncType.UPDATE_INVOICE,
        sync_status=XeroBillSync.SyncStatus.PENDING,
        request_type="ATTACHMENT_BANKSLIP",
        request_status="",
        request_contact_id=bill.xero_contact_id or "",
        request_invoice_number=bill.reference or "",
        request_reference=bill.description or "",
        request_invoice_date=bill.invoice_date,
        request_due_date=bill.due_date,
        response_invoice_id=parent_sync.response_invoice_id,
        response_invoice_number=parent_sync.response_invoice_number,
        idempotency_key=idempotency_key,
        requested_by=user_id,
        requested_at=datetime.now(UTC),
    )
    return sync


def _finalise_bankslip_sync(sync, uploaded_count, bill, user_id):
    """Update the bankslip sync record with the result."""

    sync.responded_at = datetime.now(UTC)

    if uploaded_count > 0:
        sync.sync_status = XeroBillSync.SyncStatus.SUCCESS
        sync.has_errors = False
        sync.error_message = ""
        log_audit(
            bill, Audit.Action.ATTACHMENT_UPLOADED, user_id,
            f"Bank slip uploaded to Xero invoice #{sync.response_invoice_number}",
        )
    else:
        sync.sync_status = XeroBillSync.SyncStatus.FAILED
        sync.has_errors = True
        sync.error_message = "No bank slip files could be uploaded to Xero"
        log_audit(
            bill, Audit.Action.ATTACHMENT_UPLOADED, user_id,
            "Bank slip upload to Xero failed",
        )

    sync.save()

    XeroBillSyncPayload.objects.create(
        xero_bill_sync=sync,
        request_json={"action": "upload_bankslip", "invoice_id": sync.response_invoice_id},
        response_json={"uploaded_count": uploaded_count},
        request_headers={},
        response_headers={},
    )


def _upload_existing_bankslips_to_xero(bill, entity_id, xero_org_id, user_id):
    """After publishing, upload any existing payment attachments to Xero."""

    payments = Payment.objects.filter(bill=bill)
    if not payments.exists():
        return

    for payment in payments:
        pa_qs = PaymentAttachment.objects.filter(payment=payment).select_related("attachment")
        if not pa_qs.exists():
            continue

        try:
            fresh_token = resolve_xero_access_token_for_entity(entity_id, user_id)
            upload_bankslip_to_xero(
                bill_id=str(bill.id),
                payment_id=str(payment.id),
                entity_id=entity_id,
                user_id=user_id,
                access_token=fresh_token or "",
            )
        except Exception as exc:
            logger.warning(
                "Auto bankslip upload failed bill=%s payment=%s: %s",
                bill.id, payment.id, exc,
            )


def upload_bankslip_background(bill_id, payment_id, entity_id, user_id, access_token):
    """Fire-and-forget bankslip upload in a background thread."""

    def _run():
        try:
            connection.close()
            upload_bankslip_to_xero(bill_id, payment_id, entity_id, user_id, access_token)
        except Exception as exc:
            logger.warning(
                "Background bankslip upload failed bill=%s payment=%s: %s",
                bill_id, payment_id, exc,
            )
        finally:
            xero_gate.close()
            connection.close()

    # The copy of the request's context keeps its trace on the thread's lines.
    thread = threading.Thread(target=logctx.carry_context(_run), daemon=True)
    thread.start()
    logger.info(
        "upload_bankslip_background: spawned thread bill=%s payment=%s",
        bill_id, payment_id,
    )
