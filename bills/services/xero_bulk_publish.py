"""Bulk Publish to Xero in batches (Step 2 of the bulk-publish fix, 2026-12-24).

Xero allows an organisation 60 calls a minute, and a bill published on its own spends about 6
(organisation, contact check, invoice, file list, upload, link). Publishing many bills at once:

- the organisation is read once, and every bill's supplier is checked in one call
  (``xero_contacts_by_id``);
- the first publishes go ``BATCH_SIZE`` at a time in one ``PUT /Invoices?summarizeErrors=false``, so
  one refused bill never stops the others, and each bill keeps its own sync row with Xero's answer
  for it;
- a bill whose last attempt got no answer from Xero is looked for in Xero by its number first
  (``GET /Invoices?InvoiceNumbers=``) - without a number by its supplier, day and total
  (``svc.find_live_bill``) - and adopted when Xero made it - never sent twice;
- a republish of a bill deleted or voided in Xero is refused (``XERO_DELETED``): only the bill
  page's Republish makes it again (2026-12-24);
- the new invoices' files go after the answer, on a background thread waiting as long as Xero says
  (``ratelimit.patient``), without the file list or deletes a new invoice doesn't need;
- a republish (the bill is in Xero already) goes as before, one at a time.

20 new bills with about one file each: about 26 calls instead of about 125.
"""

from __future__ import annotations

import logging
import threading
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime

import requests
from django.db import connection
from minty_db.models import Entity
from minty_shared import logctx, ratelimit
from minty_shared.django import xero_gate
from minty_shared.django.ui_events import record_job_error

from bills.models import Audit, Bill, XeroBillSync, XeroBillSyncPayload
from bills.services import chart_view
from bills.services import xero_publish_service as svc
from bills.services.audit_service import log_audit
from bills.services.books import publish_refusal
from bills.services.contact_service import (
    CONTACT_ARCHIVED_CODE,
    ContactArchivedInXero,
    ContactRestoreRefused,
    XeroUnreachable,
    restore_bill_contact,
    xero_contacts_by_id,
)
from bills.services.xero_http import RETRY_AFTER_SECONDS, XERO_BUSY, send
from core.entity_currency import require_entity_currency_code
from core.exceptions import BillValidationError

logger = logging.getLogger("minty-api")

#: Invoices sent in one ``PUT /Invoices`` (Xero's guidance: up to about 50 a call).
BATCH_SIZE = 50
#: Invoice numbers asked for in one ``GET /Invoices?InvoiceNumbers=``.
NUMBERS_PER_CALL = 40
#: The most bills one bulk publish takes (the web sends more in turns).
MOST_BILLS = 200

NOT_FOUND = "This payment request wasn't found."
NOT_REACHED = "I couldn't reach Xero just now. Mind trying again?"
NOT_CONFIRMED = "Xero didn't confirm this payment request. Publish it again to check."
NOT_CHECKED = svc.NOT_CHECKED
#: Xero's "nothing made" id on an invoice it refused in a batch.
_NO_ID = "00000000-0000-0000-0000-000000000000"
_GONE_STATUSES = svc._GONE_STATUSES


def _failure(bill_id, detail: str, status: int = 422, **extra) -> dict:
    return {"id": str(bill_id), "detail": detail, "status": status, **extra}


def _busy(bill_id, detail: str = XERO_BUSY) -> dict:
    return _failure(bill_id, detail, 503, busy=True)


@logctx.log_step("xero.publish_bills")
def publish_bills(bill_ids: list[str], entity_id: str, user_id: str, access_token: str | None) -> dict:
    """Publish ``bill_ids`` of ``entity_id`` to Xero. Answers ``{published, restored_contacts, failed,
    files_uploading}``: ``failed`` holds ``{id, detail, status}`` per bill not published (``busy``: Xero
    was busy, worth sending again after ``RETRY_AFTER_SECONDS``; ``code``/``contact``: the supplier is
    archived in Xero). Nothing is raised for one bill's refusal."""
    entity = Entity.objects.get(id=entity_id)
    published: list[str] = []
    restored: list[dict] = []
    failed: list[dict] = []
    created: list[tuple] = []  # (bill_id, sync_id): files sent after the answer

    with ExitStack() as held:
        ready: list[Bill] = []
        for bill_id in dict.fromkeys(str(b) for b in bill_ids):
            bill = Bill.objects.filter(id=bill_id, entity_id=entity_id).first()
            if bill is None:
                failed.append(_failure(bill_id, NOT_FOUND, 404))
                continue
            if bill.status == Bill.Status.DRAFT:  # never submitted: never an invoice (the user, 2026-12-24)
                failed.append(_failure(bill_id, svc.DRAFT_NOT_SUBMITTED, 409))
                continue
            try:
                held.enter_context(svc.publishing(bill_id))
            except svc.PublishInProgress as busy:
                failed.append(_failure(bill_id, str(busy), 409))
                continue
            refusal = publish_refusal(entity_id, bill, token=lambda: access_token)
            if refusal:
                failed.append(_failure(bill_id, refusal))
                continue
            ready.append(bill)
        if not ready:
            return _answer(published, restored, failed, 0)

        try:
            org = _organisation_for(entity, access_token)
            known = _suppliers_of(entity, ready, access_token)
        except XeroUnreachable as unreachable:
            failed += [_busy(b.id, str(unreachable)) for b in ready]
            return _answer(published, restored, failed, 0)
        except BillValidationError as refused:
            failed += [_failure(b.id, str(refused)) for b in ready]
            return _answer(published, restored, failed, 0)
        lock_dates = svc._lock_dates_of(org)

        to_create: list[Bill] = []
        for bill in ready:
            try:
                restored += restore_bill_contact(entity, bill, access_token, known)
                chart_view.refresh_bill_text(bill.id)
                bill = svc._load_bill(str(bill.id), entity_id)
                svc._bill_ready(bill)
                prior = svc._contact_ready(bill, entity, access_token, entity.xero_org_id)
                if prior and prior.response_invoice_id:
                    svc._update_bill_to_xero(bill, entity, user_id, access_token, prior, lock_dates)
                    published.append(str(bill.id))
                    continue
            except ContactArchivedInXero as archived:
                failed.append(_failure(bill.id, str(archived), 409, code=CONTACT_ARCHIVED_CODE,
                                       contact=archived.contact))
                continue
            except ContactRestoreRefused as refused:
                failed.append(_failure(bill.id, str(refused), 409))
                continue
            except XeroUnreachable as unreachable:
                failed.append(_busy(bill.id, str(unreachable)))
                continue
            except svc.XeroBillRefused as refused:  # paid or deleted in Xero (never made again here)
                failed.append(_failure(bill.id, str(refused), 409, code=refused.code))
                continue
            except BillValidationError as refused:
                failed.append(_failure(bill.id, str(refused)))
                continue
            to_create.append(bill)

        for start in range(0, len(to_create), BATCH_SIZE):
            batch = to_create[start:start + BATCH_SIZE]
            done, refused = _create_batch(batch, entity, user_id, access_token, lock_dates)
            published += [bill_id for bill_id, _ in done]
            created += done
            failed += refused

    # the locks are let go before the files go, so the thread can take each bill's own
    if created:
        _send_files_later(created, str(entity.id), user_id, str(entity.xero_org_id))
    return _answer(published, restored, failed, len(created))


def _answer(published, restored, failed, files_uploading) -> dict:
    seen, contacts = set(), []
    for contact in restored:
        if contact["id"] not in seen:
            seen.add(contact["id"])
            contacts.append(contact)
    return {"published": published, "restored_contacts": contacts, "failed": failed,
            "files_uploading": files_uploading}


def _organisation_for(entity: Entity, access_token: str | None) -> dict | None:
    """The connected organisation, read once for every bill; its currency must be the company's."""
    if not entity.xero_org_id:
        raise BillValidationError("This entity isn't connected to Xero yet.")
    if not access_token:
        raise BillValidationError("The Xero connection needs reconnecting before I can publish.")
    currency = require_entity_currency_code(str(entity.id))
    org = svc._read_organisation(access_token, entity.xero_org_id)
    svc._refuse_another_currency(org, currency, str(entity.id), entity.xero_org_id)
    return org


def _suppliers_of(entity: Entity, bills: list[Bill], access_token: str) -> dict:
    from minty_db.models import XeroContactSync

    guids = XeroContactSync.objects.filter(
        id__in=[b.contact_id for b in bills if b.contact_id], merged_into__isnull=True,
    ).exclude(xero_contact_id__isnull=True).exclude(xero_contact_id="").values_list("xero_contact_id", flat=True)
    return xero_contacts_by_id(str(entity.xero_org_id), access_token, guids) if guids else {}


def _headers(access_token: str, org) -> dict:
    return {"Authorization": f"Bearer {access_token}", "Xero-Tenant-Id": str(org),
            "Content-Type": "application/json", "Accept": "application/json"}


_unanswered = svc.unanswered


def _invoices_in_xero(numbers: list[str], access_token: str, org) -> dict[str, dict]:
    """``{invoice number: Xero's bill}`` of the numbers Xero holds as a bill not voided or deleted.
    Raises ``XeroUnreachable`` (busy, or no answer) and ``BillValidationError`` (refused): a bill
    Xero may hold is never sent again unchecked."""
    found: dict[str, dict] = {}
    for start in range(0, len(numbers), NUMBERS_PER_CALL):
        chunk = numbers[start:start + NUMBERS_PER_CALL]
        try:
            resp = send("get", f"{svc.XERO_API_BASE}/Invoices", params={"InvoiceNumbers": ",".join(chunk)},
                        headers=_headers(access_token, org), timeout=30)
        except requests.RequestException as exc:
            logger.warning("bulk publish: Xero invoice lookup failed: %s", exc)
            raise XeroUnreachable(NOT_REACHED) from exc
        if resp.status_code == 429:
            raise XeroUnreachable(XERO_BUSY)
        if resp.status_code != 200:
            logger.warning("bulk publish: Xero invoice lookup answered %s", resp.status_code)
            raise BillValidationError(NOT_CHECKED)
        for inv in (resp.json() or {}).get("Invoices") or []:
            if (inv.get("Type") == "ACCPAY" and inv.get("Status") not in _GONE_STATUSES
                    and inv.get("InvoiceNumber")):
                found[inv["InvoiceNumber"]] = inv
    return found


def _create_batch(bills: list[Bill], entity: Entity, user_id: str, access_token: str, lock_dates):
    """One ``PUT /Invoices`` for ``bills``: answers ``(done, failed)`` - ``done`` the
    ``(bill_id, sync_id)`` published, ``failed`` the refusals."""
    org = entity.xero_org_id
    done: list[tuple] = []
    failed: list[dict] = []

    # a bill Xero may have made already is adopted, not sent again
    unsure = [b for b in bills if _unanswered(b)]
    numbered = [b for b in unsure if b.reference]
    adopt: dict[str, dict] = {}
    if numbered:
        try:
            in_xero = _invoices_in_xero([b.reference for b in numbered], access_token, org)
        except XeroUnreachable as unreachable:
            failed += [_busy(b.id, str(unreachable)) for b in numbered]
            in_xero, bills = {}, [b for b in bills if b not in numbered]
        except BillValidationError as refused:
            failed += [_failure(b.id, str(refused)) for b in numbered]
            in_xero, bills = {}, [b for b in bills if b not in numbered]
        for bill in [b for b in bills if b.reference in in_xero]:
            inv = in_xero[bill.reference]
            if (inv.get("Contact") or {}).get("ContactID", "").lower() != str(bill.xero_contact_id).lower():
                continue  # another supplier's bill of that number: not this one
            adopt[str(bill.id)] = inv
    for bill in [b for b in unsure if not b.reference]:
        # no number to look for: Xero's bills of its supplier that day, by total (2026-12-24)
        try:
            inv = svc.find_live_bill(bill, svc._build_xero_invoice_payload(bill, entity, lock_dates),
                                     access_token, org)
        except XeroUnreachable as unreachable:
            failed.append(_busy(bill.id, str(unreachable)))
            bills = [b for b in bills if b is not bill]
            continue
        except BillValidationError as refused:
            failed.append(_failure(bill.id, str(refused)))
            bills = [b for b in bills if b is not bill]
            continue
        if inv is not None:
            adopt[str(bill.id)] = inv
    if adopt:
        for bill in [b for b in bills if str(b.id) in adopt]:
            inv = adopt[str(bill.id)]
            payload = svc._build_xero_invoice_payload(bill, entity, lock_dates)
            sync = svc._create_sync_record(bill, user_id, str(uuid.uuid4()))
            _record(sync, org, 200, inv, payload, {"Invoices": [inv], "adopted": True}, {})
            _published(bill, sync, user_id, f"Published to Xero. Invoice #{sync.response_invoice_number} "
                                            "(found in Xero: the last try's answer was lost)")
            logger.info("bulk publish: bill %s adopted Xero's invoice %s", bill.id, sync.response_invoice_id)
            done.append((str(bill.id), str(sync.id)))
        bills = [b for b in bills if str(b.id) not in {d[0] for d in done}]
    if not bills:
        return done, failed

    key = str(uuid.uuid4())
    payloads = [svc._build_xero_invoice_payload(b, entity, lock_dates) for b in bills]
    syncs = [svc._create_sync_record(b, user_id, key) for b in bills]
    headers = {**_headers(access_token, org), "Idempotency-Key": key}
    body = {"Invoices": [p["Invoices"][0] for p in payloads]}
    try:
        resp = send("put", f"{svc.XERO_API_BASE}/Invoices", params={"summarizeErrors": "false"},
                    headers=headers, json=body, timeout=60)
    except requests.RequestException as exc:
        logger.warning("bulk publish: Xero didn't answer a batch of %d: %s", len(bills), exc)
        for bill, sync, payload in zip(bills, syncs, payloads, strict=True):
            svc._handle_request_exception(sync, bill, user_id, payload, svc._sanitise_headers(headers), exc)
            failed.append(_failure(bill.id, NOT_REACHED, 503))
        return done, failed

    try:
        answer = resp.json()
    except ValueError:
        answer = {"raw": (resp.text or "")[:5000]}
    if resp.status_code not in (200, 201):
        error = svc._refusal_text(resp.status_code, answer, resp.text)
        for bill, sync, payload in zip(bills, syncs, payloads, strict=True):
            _record(sync, org, resp.status_code, None, payload, answer, dict(resp.headers or {}), error=error)
            _refused(bill, sync, user_id)
            failed.append(_busy(bill.id) if resp.status_code == 429 else
                          _failure(bill.id, svc._refused(bill, entity, access_token, "Xero rejected the invoice",
                                                         error)))
        return done, failed

    returned = [i for i in (answer.get("Invoices") or []) if isinstance(i, dict)]
    by_number = {i.get("InvoiceNumber"): i for i in returned if i.get("InvoiceNumber")}
    for n, (bill, sync, payload) in enumerate(zip(bills, syncs, payloads, strict=True)):
        sent_number = payload["Invoices"][0]["InvoiceNumber"]
        inv = by_number.get(sent_number) if sent_number else None
        if inv is None and len(returned) == len(bills):
            inv = returned[n]  # Xero answers in the order sent
        if inv is None:
            _record(sync, org, None, None, payload, answer, dict(resp.headers or {}), error=NOT_CONFIRMED)
            _refused(bill, sync, user_id)
            failed.append(_failure(bill.id, NOT_CONFIRMED, 503))
            continue
        errors = [e.get("Message", "") for e in inv.get("ValidationErrors") or [] if isinstance(e, dict)]
        if (inv.get("HasErrors") or str(inv.get("StatusAttributeString", "")).upper() == "ERROR"
                or not inv.get("InvoiceID") or inv.get("InvoiceID") == _NO_ID):
            error = "; ".join(e for e in errors if e) or "Xero refused this invoice."
            _record(sync, org, resp.status_code, None, payload, {"Invoices": [inv]}, dict(resp.headers or {}), error=error)
            _refused(bill, sync, user_id)
            failed.append(_failure(bill.id, svc._refused(bill, entity, access_token, "Xero rejected the invoice",
                                                         error)))
            continue
        _record(sync, org, resp.status_code, inv, payload,
                {"Invoices": [inv], "ProviderName": answer.get("ProviderName", ""),
                 "DateTimeUTC": answer.get("DateTimeUTC", "")}, dict(resp.headers or {}))
        _published(bill, sync, user_id, f"Published to Xero. Invoice #{sync.response_invoice_number}")
        done.append((str(bill.id), str(sync.id)))
    logger.info("bulk publish: a batch of %d sent; %d published", len(bills), len(done))
    return done, failed


def _record(sync, org, status, inv, payload, response_json, response_headers, *, error: str = "") -> None:
    """Xero's answer for one bill on its own sync row, as a single publish keeps it - with the
    organisation it went to (``Xero-Tenant-Id``, which ``_sync_org`` reads; TESTING 2026-12-25)."""
    sync.http_status_code = status
    sync.responded_at = datetime.now(UTC)
    if inv is not None:
        svc._apply_success(sync, inv, response_json)
    else:
        sync.sync_status = XeroBillSync.SyncStatus.FAILED
        sync.has_errors = True
        sync.error_message = error[:1000]
    sync.save()
    XeroBillSyncPayload.objects.create(xero_bill_sync=sync, request_json=payload, response_json=response_json,
                                       request_headers={"Xero-Tenant-Id": str(org),
                                                        "Idempotency-Key": sync.idempotency_key},
                                       response_headers=response_headers)


def _published(bill: Bill, sync, user_id: str, detail: str) -> None:
    bill.published = Bill.PublishStatus.PUBLISHED
    bill.save(update_fields=["published", "status", "updated_at"])
    svc._snapshot(bill)
    log_audit(bill, Audit.Action.PUBLISHED_TO_XERO, user_id, detail)


def _refused(bill: Bill, sync, user_id: str) -> None:
    bill.published = Bill.PublishStatus.FAILED
    bill.save(update_fields=["published", "updated_at"])
    log_audit(bill, Audit.Action.PUBLISHED_TO_XERO, user_id, f"Publish failed: {sync.error_message[:200]}")
    svc._job_failed(bill, user_id, svc.XeroRefused(sync.http_status_code))


# ─── the files, after the answer ─────────────────────────────────────────────────────────────────


def _send_files_later(created: list[tuple], entity_id: str, user_id: str, xero_org_id: str) -> None:
    """``send_files`` on its own thread: the person has their answer, the files follow - also when
    they leave the page."""

    def _run():
        try:
            connection.close()
            send_files(created, entity_id, user_id, xero_org_id)
        except Exception as exc:
            logger.exception("bulk publish: the files of %d bill(s) failed", len(created))
            record_job_error(svc.ATTACHMENT_JOB, exc, entity_id=entity_id, user_id=user_id)
        finally:
            xero_gate.close()
            connection.close()

    threading.Thread(target=logctx.carry_context(_run), daemon=True).start()
    logger.info("bulk publish: the files of %d bill(s) queued", len(created))


def send_files(created: list[tuple], entity_id: str, user_id: str, xero_org_id: str) -> None:
    """The new invoices' files and bank slips, bill by bill, waiting as long as Xero says. A bill
    someone is publishing again meanwhile is left to that publish (it sends every file). A file
    still refused stays missing: the bill shows "Upload again"."""
    with ratelimit.patient():
        for bill_id, sync_id in created:
            try:
                with svc.publishing(bill_id):
                    bill = Bill.objects.get(id=bill_id)
                    sync = XeroBillSync.objects.get(id=sync_id)
                    svc._upload_bill_attachments_to_xero(bill, sync, entity_id, user_id, xero_org_id, fresh=True)
                    svc._upload_existing_bankslips_to_xero(bill, entity_id, xero_org_id, user_id)
            except svc.PublishInProgress:
                logger.info("bulk publish: bill %s is being published again; its files go with that", bill_id)
            except Exception as exc:  # noqa: BLE001 - one bill's files never stop the next bill's
                logger.exception("bulk publish: the files of bill %s failed", bill_id)
                record_job_error(svc.ATTACHMENT_JOB, exc, entity_id=entity_id, user_id=user_id)


__all__ = ["BATCH_SIZE", "MOST_BILLS", "RETRY_AFTER_SECONDS", "publish_bills", "send_files"]
