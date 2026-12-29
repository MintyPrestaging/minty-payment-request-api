import json
import logging

from botocore.exceptions import ClientError
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, IntegerField, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, StreamingHttpResponse
from minty_db.models import Entity, XeroContactSync
from minty_shared import images
from ninja import File, Query, Router
from ninja.files import UploadedFile

from bills.models import Audit, Bill, Payment, XeroBillSync
from bills.schemas import (
    BillAttachmentOut,
    BillCreateIn,
    BillDraftIn,
    BillExportIn,
    BillFilterQuery,
    BillListOut,
    BillOut,
    BillUpdateIn,
    DuplicateBillsOut,
    ErrorOut,
    ExpectedFilesIn,
    MessageOut,
    MissingAttachmentsOut,
    PublishedBillOut,
    PublishManyIn,
    PublishQueuedOut,
    ReturnBillIn,
    SuggestedReferenceOut,
)
from bills.services import bill_csv, chart_view, invoice_reader, publish_queue
from bills.services.attachment_service import (
    _get_s3_client,
    delete_attachment,
    generate_presigned_download_url,
    heic_preview,
    serialize_attachment,
    upload_attachment,
)
from bills.services.audit_service import log_audit
from bills.services.bill_reference_generator import generate_unique_bill_reference
from bills.services.bill_service import (
    NEEDS_FILE,
    create_bill,
    delete_bill,
    has_invoice_file,
    save_bill_draft,
    update_bill,
    update_bill_draft,
)
from bills.services.books import publish_refusal
from bills.services.expected_files import (
    MISSING,
    expect_files,
    missing_for_entity,
    outstanding,
    record_upload_failure,
)
from bills.services.payment_service import get_amount_due
from bills.services.xero_http import RETRY_AFTER_SECONDS, XeroBusy
from bills.services.xero_publish_service import (
    DRAFT_NOT_SUBMITTED,
    PublishInProgress,
    _delete_xero_file,
    bills_in_xero,
    files_missing_in_xero,
    publish_bill_to_xero,
    publishing,
    upload_missing_attachments,
)
from bills.services.xero_token_service import resolve_xero_access_token_for_entity
from core.exceptions import BillValidationError, error_body
from core.permissions import (
    check_bill_mutable,
    check_create_bill,
    check_delete_bill,
    check_edit_bill,
    check_mark_paid,
    check_not_system_superuser,
    check_publish_xero,
    check_return_bill,
)

logger = logging.getLogger("minty-api")

def _get_bill_or_404(bill_id: str, entity_id: str) -> Bill:
    try:
        return Bill.objects.get(id=bill_id, entity_id=entity_id)
    except (Bill.DoesNotExist, ValidationError, ValueError):  # a malformed id is not found either
        raise Http404("Bill not found")


def _bill_to_out(bill: Bill) -> dict:
    attachments = [
        {
            "id": str(ba.id),
            "attachment": serialize_attachment(ba.attachment),
            "attachment_role": ba.attachment_role,
            "sort_order": ba.sort_order,
            "note": ba.note,
            "created_at": ba.created_at,
        }
        for ba in bill.bill_attachments.select_related("attachment").all()
    ]

    # Accounts and the supplier as the chart shows them now (the user's rule, 2026-11-24).
    lines = list(bill.line_items.all())
    views = chart_view.accounts(li.account_id for li in lines)
    names = chart_view.contacts([bill.contact_id])
    line_items = [
        {
            "id": str(li.id),
            "description": li.description,
            "quantity": li.quantity,
            "unit_amount": li.unit_amount,
            "line_amount": li.line_amount,
            "account_id": str(views[li.account_id].id) if li.account_id in views else None,
            "account_code": chart_view.line_account(li, views)[0],
            "account_name": chart_view.line_account(li, views)[1],
            "tax_type": li.tax_type,
            "sort_order": li.sort_order,
            "note": li.note,
            "created_at": li.created_at,
            "updated_at": li.updated_at,
        }
        for li in lines
    ]

    return {
        "id": str(bill.id),
        "entity_id": str(bill.entity_id),
        "contact": chart_view.bill_contact(bill, names),
        "xero_contact_id": bill.xero_contact_id,
        # its supplier archived in Xero: the page asks for another before publish (the user, 2026-12-29)
        "contact_archived_in_xero": bool(chart_view.contacts_archived_in_xero([bill.contact_id])),
        "status": bill.status,
        "amount": bill.amount,
        "amount_due": get_amount_due(bill),
        "description": bill.description,
        "due_date": bill.due_date,
        "invoice_date": bill.invoice_date,
        "reference": bill.reference,
        "currency_code": bill.currency_code,
        "xero_account_code": chart_view.bill_account_code(bill, lines, views),
        "published": bill.published,
        "uploaded_by": bill.uploaded_by,  # str via the property
        "created_at": bill.created_at,
        "updated_at": bill.updated_at,
        "attachments": attachments,
        "line_items": line_items,
        "xero_files_missing": files_missing_in_xero(bill),
        "in_xero": str(bill.id) in bills_in_xero(bill.entity_id, [bill.id]),
        **dict(zip(("publishing", "publish_refused_reason"), publish_queue.for_bill(bill), strict=True)),
    }


# ═══════════════════════════════════════════════════════════════════════════
# BILLS
# ═══════════════════════════════════════════════════════════════════════════

bills_router = Router()


@bills_router.post(
    "/", response={201: BillOut, 409: DuplicateBillsOut, 422: ErrorOut}, summary="Create a new bill"
)
def create_bill_endpoint(request, payload: BillCreateIn):
    check_not_system_superuser(request, "create bills")
    check_create_bill(request.entity_role)
    bill = create_bill(payload, str(request.auth_user.id), request.entity_id)
    return 201, _bill_to_out(bill)


@bills_router.post(
    "/draft/",
    response={201: BillOut, 409: DuplicateBillsOut, 422: ErrorOut},
    summary="Save a new bill as draft (no validation)",
)
def save_draft_endpoint(request, payload: BillDraftIn):
    check_not_system_superuser(request, "save drafts")
    check_create_bill(request.entity_role)
    bill = save_bill_draft(payload, str(request.auth_user.id), request.entity_id)
    return 201, _bill_to_out(bill)


@bills_router.get(
    "/extract/status/",
    response={200: dict, 403: ErrorOut},
    summary="Whether the invoice reader is switched on, and the company's AI reads left",
)
def extract_status_endpoint(request):
    """``{"enabled": bool, reads_used, reads_limit, reads_left, blocked, resumes_at}`` - the new-bill
    form offers "Read with AI" only when ``ai_policy`` is usable and its ``invoice_reader_on`` is on; the
    invoice is read only on that press, and the company's reads are shared with Petty Cash (owner,
    2026-11-18). A switched-off reader sends ``{"enabled": false}`` alone. Asked by the same people
    as ``POST /extract/``."""
    check_not_system_superuser(request, "read invoices")
    check_create_bill(request.entity_role)
    return invoice_reader.reader_status(request.entity_id, str(request.auth_user.id))


@bills_router.post(
    "/attachments-missing/",
    response=list[MissingAttachmentsOut],
    summary="The company's payment requests whose attachments didn't all upload",
)
def missing_attachments_endpoint(request):
    """For the pop-up every member sees (the user, 2026-12-11): each bill (not void) that expected
    files that didn't arrive - an upload failed, or none came within two minutes. A POST because
    it settles them too: a submitted or returned one not on Xero goes back to Draft
    (``bills/services/expected_files.py``)."""
    return [
        {"id": bill.id, "reference": bill.reference}
        for bill in missing_for_entity(request.entity_id)
    ]


@bills_router.post(
    "/extract/",
    response={200: dict, 403: ErrorOut, 422: ErrorOut},
    summary="Read an invoice to suggest the new bill's fields",
)
def extract_invoice_endpoint(request, invoice: list[UploadedFile] = File(None)):
    """Multipart ``invoice`` -> the model's suggestions for the new-bill form
    (``services/invoice_reader.py``, on the engine shared with Petty Cash's receipt reader). Who
    may ask (403) and the file (one PDF / JPEG / PNG of at most 10 MB, by its bytes; 422) are
    refused; past those every outcome is 200 ``{suggestions, reason, reader}`` - switched off, the
    company's AI reads used up (``limit_reached``), too large, no accounts or suppliers, or any
    failure of the model is ``suggestions: null`` with a reason; ``reader`` is the allowance after
    the read. Nothing is written but the read's ``ai_read`` row."""
    check_not_system_superuser(request, "read invoices")
    check_create_bill(request.entity_role)
    data, mime = invoice_reader.checked_invoice(invoice)
    return invoice_reader.read_invoice(request.entity_id, str(request.auth_user.id), data, mime)


@bills_router.post(
    "/export.csv",
    response={404: ErrorOut, 422: ErrorOut},
    summary="Download the bills the list shows (ticked, or all the filters leave) as a CSV file",
)
def export_bills_csv(request, payload: BillExportIn):
    """``services/bill_csv.py``: the bills ``ids`` names (1 to 2,000, all this company's - else
    404), as the list shows them: ticked, or every bill the filters leave. Anyone who may list the
    bills may download them. ``text/csv``, one line per bill."""
    try:
        bills, filename = bill_csv.chosen_bills(request.entity_id, payload.ids)
    except bill_csv.NothingToExport as nothing:
        return 404, error_body(nothing.message)
    resp = HttpResponse(bill_csv.to_csv(bills), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f"attachment; filename={filename}"
    resp["Cache-Control"] = "no-store"
    return resp


@bills_router.put(
    "/{bill_id}/draft",
    response={200: BillOut, 404: ErrorOut, 409: DuplicateBillsOut, 422: ErrorOut},
    summary="Update an existing bill as draft (no validation)",
)
def update_draft_endpoint(request, bill_id: str, payload: BillDraftIn):
    check_not_system_superuser(request, "update drafts")
    bill = _get_bill_or_404(bill_id, request.entity_id)
    # Voided bills are fully immutable for all roles; check this first.
    if bill.status == "void":
        check_bill_mutable(bill.status)
    # Role check runs before the paid-immutability guard so elevated roles
    # (Accountant, Admin, Super Admin) can edit paid bills as per the spec.
    check_edit_bill(request.entity_role, bill.status)
    bill = update_bill_draft(bill, payload, str(request.auth_user.id))
    return _bill_to_out(bill)


@bills_router.get("/", response=list[BillListOut], summary="List bills")
def list_bills(request, filters: Query[BillFilterQuery]):
    from bills.services.xero_sync import request_sync

    # The accounts and contacts the bills choose from, refreshed in the background (debounced).
    request_sync(request.entity_id)

    completed_payment_date = Subquery(
        Payment.objects.filter(
            bill=OuterRef("pk"),
            payment_status=Payment.PaymentStatus.COMPLETED,
        )
        .order_by("-created_at")
        .values("payment_date")[:1]
    )
    # The supplier's name now (the user's rule, 2026-11-24): searched, filtered and sorted as shown.
    supplier = Coalesce(
        Subquery(XeroContactSync.objects.filter(id=OuterRef("contact_id")).values("name")[:1]),
        "contact_name",
    )
    qs = publish_queue.with_publish_state(Bill.objects.filter(entity_id=request.entity_id).annotate(
        paid_at=completed_payment_date, supplier_name=supplier,
    ))

    if filters.status:
        qs = qs.filter(status=filters.status)
    if filters.contact:
        qs = qs.filter(supplier_name__icontains=filters.contact)
    if filters.search and filters.search.strip():
        q = filters.search.strip()
        qs = qs.filter(Q(supplier_name__icontains=q) | Q(description__icontains=q))
    if filters.amount_min is not None:
        qs = qs.filter(amount__gte=filters.amount_min)
    if filters.amount_max is not None:
        qs = qs.filter(amount__lte=filters.amount_max)
    ALLOWED_DATE_FIELDS = {"invoice_date", "created_at"}
    df = (
        filters.date_field
        if filters.date_field in ALLOWED_DATE_FIELDS
        else "created_at"
    )
    if filters.date_from:
        qs = qs.filter(**{f"{df}__gte": filters.date_from})
    if filters.date_to:
        qs = qs.filter(**{f"{df}__lte": filters.date_to})

    allowed_sorts = {
        "created_at",
        "-created_at",
        "amount",
        "-amount",
        "due_date",
        "-due_date",
        "contact",
        "-contact",
        "status",
        "-status",
    }
    sort = filters.sort_by if filters.sort_by in allowed_sorts else "-created_at"
    qs = qs.order_by(sort.replace("contact", "supplier_name"))

    page_size = min(max(1, filters.page_size), 100)
    page = max(1, filters.page)
    offset = (page - 1) * page_size

    bills = list(qs[offset : offset + page_size].prefetch_related("line_items"))
    views = chart_view.accounts(li.account_id for b in bills for li in b.line_items.all())
    names = chart_view.contacts(b.contact_id for b in bills)
    in_xero = bills_in_xero(request.entity_id, [b.id for b in bills])
    return [
        {
            "id": str(b.id),
            "entity_id": str(b.entity_id),
            "contact": chart_view.bill_contact(b, names),
            "status": b.status,
            "amount": b.amount,
            "amount_due": get_amount_due(b),
            "description": b.description,
            "due_date": b.due_date,
            "invoice_date": b.invoice_date,
            "reference": b.reference,
            "currency_code": b.currency_code,
            "xero_account_code": chart_view.bill_account_code(b, list(b.line_items.all()), views),
            "published": b.published,
            "created_at": b.created_at,
            "uploaded_by": b.uploaded_by,
            "paid_at": b.paid_at,
            "in_xero": str(b.id) in in_xero,
            **dict(zip(("publishing", "publish_refused_reason"), publish_queue.state_of(b), strict=True)),
        }
        for b in bills
    ]


@bills_router.get(
    "/suggested-reference/",
    response={200: SuggestedReferenceOut},
    summary="Suggested bill number (MBI + 3 company-name letters + HK time/date, unique in entity)",
)
def suggested_bill_reference_endpoint(request):
    check_create_bill(request.entity_role)
    ref = generate_unique_bill_reference(request.entity_id)
    return {"reference": ref}


@bills_router.get(
    "/by-reference/{path:reference}",
    response={200: BillOut, 404: ErrorOut},
    summary="Get bill detail by its Payment No. (reference) - the web app's address uses it",
)
def get_bill_by_reference(request, reference: str):
    """The company's bill whose reference is ``reference`` (trimmed, case-insensitive).

    A reference is unique per company only among bills that are not void (an app check, no
    constraint), so a void bill can share one: a live bill wins, then the newest.
    """
    ref = reference.strip()
    bill = (
        Bill.objects.filter(entity_id=request.entity_id, reference__iexact=ref)
        .annotate(is_void=Case(When(status=Bill.Status.VOID, then=Value(1)), default=Value(0),
                               output_field=IntegerField()))
        .order_by("is_void", "-created_at")
        .first()
        if ref
        else None
    )
    if bill is None:
        raise Http404("Bill not found")
    return _bill_to_out(bill)


@bills_router.get(
    "/{bill_id}",
    response={200: BillOut, 404: ErrorOut},
    summary="Get bill detail",
)
def get_bill(request, bill_id: str):
    bill = _get_bill_or_404(bill_id, request.entity_id)
    return _bill_to_out(bill)


@bills_router.put(
    "/{bill_id}",
    response={200: BillOut, 404: ErrorOut, 409: DuplicateBillsOut, 422: ErrorOut},
    summary="Update a bill (response includes payment-synced status and amount_due—merge into UI state or refetch GET detail)",
)
def update_bill_endpoint(request, bill_id: str, payload: BillUpdateIn):
    check_not_system_superuser(request, "update bills")
    bill = _get_bill_or_404(bill_id, request.entity_id)
    # Voided bills are fully immutable for all roles; check this first.
    if bill.status == "void":
        check_bill_mutable(bill.status)
    # Role check runs before the paid-immutability guard so elevated roles
    # (Accountant, Admin, Super Admin) can edit paid bills as per the spec.
    check_edit_bill(request.entity_role, bill.status)
    if payload.status == "paid" and bill.status != "paid":
        check_mark_paid(request.entity_role)
    bill = update_bill(bill, payload, str(request.auth_user.id))
    return _bill_to_out(bill)


@bills_router.delete(
    "/{bill_id}",
    response={200: MessageOut, 404: ErrorOut},
    summary="Delete draft bill or void non-draft bill",
)
def delete_bill_endpoint(request, bill_id: str):
    check_not_system_superuser(request, "delete bills")
    bill = _get_bill_or_404(bill_id, request.entity_id)
    check_delete_bill(request.entity_role, bill.status)
    outcome = delete_bill(bill, str(request.auth_user.id))
    message = "Bill deleted" if outcome == "deleted" else "Bill voided"
    return {"message": message}


@bills_router.post(
    "/{bill_id}/return/",
    response={200: BillOut, 422: ErrorOut},
    summary="Return, un-return, or void a payment request",
)
def return_bill(request, bill_id: str, payload: ReturnBillIn):
    """
    Handles three status transitions based on payload.status:

    - "payment_requested": bill must be in 'submitted' status → sets to 'returned'
    - "returned":          bill must be in 'returned' status  → sets back to 'submitted'
    - "void":              bill must be in 'returned' status  → sets to 'void'

    Requires Accountant, Admin, or Super Admin role for all transitions.
    """
    check_not_system_superuser(request, "return bills")
    check_return_bill(request.entity_role)

    bill = _get_bill_or_404(bill_id, request.entity_id)

    action = (payload.status or "").strip().lower()

    if action == "void":
        if bill.status != Bill.Status.RETURNED:
            return 422, error_body(
                "Only bills in 'Returned' status can be voided via this action."
            )
        bill.status = Bill.Status.VOIDED

    elif action == "payment_requested":
        if bill.status != Bill.Status.SUBMITTED:
            return 422, error_body(
                "This action only applies to bills in 'Payment Requested' status. "
                f"Current status: '{bill.status}'."
            )
        bill.status = Bill.Status.RETURNED

    elif action == "returned":
        if bill.status != Bill.Status.RETURNED:
            return 422, error_body(
                "This action only applies to bills in 'Returned' status. "
                f"Current status: '{bill.status}'."
            )
        if not has_invoice_file(bill):
            return 422, error_body(NEEDS_FILE)
        if outstanding(bill):
            return 422, error_body(MISSING)
        bill.status = Bill.Status.SUBMITTED

    else:
        return 422, error_body(
            "Invalid status value. Accepted values: "
            "'payment_requested', 'returned', 'void'."
        )

    # each move leaves one history row, with the status (prestaging run-through, 2026-12-23:
    # Return left none, so History never said who sent a request back)
    audit_action, audit_detail = {
        "payment_requested": (Audit.Action.RETURNED, "Bill returned"),
        "returned": (Audit.Action.SUBMITTED, "Bill resubmitted after return"),
        "void": (Audit.Action.VOIDED, "Bill voided"),
    }[action]
    with transaction.atomic():
        bill.save(update_fields=["status", "updated_at"])
        log_audit(bill, audit_action, str(request.auth_user.id), audit_detail)
    logger.info(
        "return_bill: bill_id=%s action=%s new_status=%s user=%s",
        bill_id,
        action,
        bill.status,
        str(request.auth_user.id),
    )
    return _bill_to_out(bill)


@bills_router.post(
    "/publish/",
    response={202: PublishQueuedOut, 422: ErrorOut},
    summary="Publish many bills to Xero in the background",
)
def publish_many_endpoint(request, body: PublishManyIn, response: HttpResponse):
    """Bulk Publish in the background (2026-12-24): each bill is checked at the door and the rest are
    queued; a job on the server publishes them (batches of 50, Xero's busy waited out, files after) and
    writes each refusal on its bill - the person can leave the page (``services/publish_queue.py``)."""
    check_not_system_superuser(request, "publish bills")
    check_publish_xero(request.entity_role)
    user_id = str(request.auth_user.id)
    # no usable Xero sign-in refuses the whole request (422), as a single publish does
    resolve_xero_access_token_for_entity(request.entity_id, user_id)
    queued, failed = publish_queue.accept(body.bill_ids, str(request.entity_id), user_id)
    if queued:
        publish_queue.start(queued, str(request.entity_id), user_id)
    return 202, {"queued": queued, "failed": failed}


@bills_router.post(
    "/{bill_id}/publish/",
    response={200: PublishedBillOut, 404: ErrorOut, 409: ErrorOut, 422: ErrorOut, 503: ErrorOut},
    summary="Publish a bill to Xero",
)
def publish_bill_endpoint(request, bill_id: str, response: HttpResponse):
    """Build the Xero ACCPAY invoice, send it, upload attachments, and log everything. One publish of
    a bill at a time (409); a 503 (Xero busy or unreachable) says when to try again (``Retry-After``,
    2026-12-24 - Bulk Publish tries again by itself).

    The body is empty, ``{}`` or ``{"recreate": true}`` - the bill page's Republish after a 409
    ``xero_deleted``: a bill deleted or voided in Xero is made again (2026-12-24); any other body is a
    422. A bill paid or deleted in Xero answers 409 with ``code`` ``xero_paid`` / ``xero_deleted``
    (``core/exceptions.py``)."""
    check_not_system_superuser(request, "publish bills")
    recreate = _recreate_asked(request)
    check_publish_xero(request.entity_role)
    _get_bill_or_404(bill_id, request.entity_id)  # a malformed id is a 404 before the queue's lookup
    try:
        with publishing(bill_id):
            if publish_queue.is_queued(bill_id):  # a bulk publish has it (2026-12-24)
                return 409, error_body(publish_queue.QUEUED_ALREADY)
            return _publish(request, bill_id, response, recreate)
    except PublishInProgress as busy:
        return 409, error_body(str(busy))


BAD_PUBLISH_BODY = "That publish request didn't look right. Mind refreshing the page and trying again?"


def _recreate_asked(request) -> bool:
    """``recreate`` of a single publish's JSON body; anything but nothing, ``{}`` or
    ``{"recreate": bool}`` refuses (422) before anything is read or sent. A body that isn't JSON
    (a form post with no fields) asks nothing."""
    if request.content_type != "application/json":
        return False
    raw = (request.body or b"").strip()
    if not raw:
        return False
    try:
        body = json.loads(raw)
    except ValueError:
        raise BillValidationError(BAD_PUBLISH_BODY) from None
    if body == {}:
        return False
    if isinstance(body, dict) and set(body) == {"recreate"} and isinstance(body["recreate"], bool):
        return body["recreate"]
    raise BillValidationError(BAD_PUBLISH_BODY)


def _xero_503(response: HttpResponse, detail: str):
    response["Retry-After"] = str(RETRY_AFTER_SECONDS)
    return 503, error_body(detail)


def _publish(request, bill_id: str, response: HttpResponse, recreate: bool = False):
    check_publish_xero(request.entity_role)
    bill = _get_bill_or_404(bill_id, request.entity_id)
    if bill.status == Bill.Status.DRAFT:  # never submitted: never an invoice (the user, 2026-12-24)
        return 409, error_body(DRAFT_NOT_SUBMITTED)
    # Xero optional (2026-11-10): nowhere to publish to; Settings Phase 2 (2026-11-11): still
    # matching.
    if refusal := publish_refusal(request.entity_id, bill, token=lambda: resolve_xero_access_token_for_entity(
            request.entity_id, str(request.auth_user.id))):
        return 422, error_body(refusal)

    access_token = resolve_xero_access_token_for_entity(
        request.entity_id,
        str(request.auth_user.id),
    )
    # An archived supplier met at publish: archived in Minty only, active again and the publish goes
    # on (the owner, 2026-12-02 - replaces the decisions doc's C4 question); merged in Xero, it follows
    # the kept one. Archived in Xero (the user, 2026-12-11): ContactArchivedInXero, 409
    # ``contact_archived`` (core/exceptions.py), nothing sent; a name clash: 409, nothing sent.
    from bills.services.contact_service import (
        ContactRestoreRefused,
        XeroUnreachable,
        restore_bill_contact,
    )

    try:
        restored = restore_bill_contact(Entity.objects.get(id=request.entity_id), bill, access_token)
    except ContactRestoreRefused as refused:
        return 409, error_body(str(refused))
    except XeroUnreachable as unreachable:
        return _xero_503(response, str(unreachable))
    try:
        result = publish_bill_to_xero(
            bill_id=bill_id,
            entity_id=request.entity_id,
            user_id=str(request.auth_user.id),
            access_token=access_token or "",
            recreate=recreate,
        )
    except XeroUnreachable as unreachable:  # Xero busy (its rate limit) after the waits, 2026-12-23
        return _xero_503(response, str(unreachable))

    # Do not take the service's word for it. Every failure path in
    # publish_bill_to_xero raises today, but the endpoint returning 200 is
    # decided here, so confirm against the sync row that was actually written.
    sync_id = result.get("sync_id")
    if sync_id:
        sync = XeroBillSync.objects.filter(id=sync_id).first()
        if sync and sync.sync_status != XeroBillSync.SyncStatus.SUCCESS:
            raise BillValidationError(
                sync.error_message
                or "Xero did not confirm this publish. Please try again."
            )

    return {**_bill_to_out(result["bill"]), "restored_contacts": restored}


@bills_router.post(
    "/{bill_id}/xero/attachments/",
    response={200: BillOut, 404: ErrorOut, 409: ErrorOut, 422: ErrorOut, 503: ErrorOut},
    summary="Send a published bill's missing files to its Xero invoice",
)
def upload_missing_xero_files_endpoint(request, bill_id: str, response: HttpResponse):
    """"Upload again" (2026-12-24): the files of a published bill Minty has no Xero id for go onto its
    invoice; the invoice itself is not sent again, nothing is deleted, and a file Xero already has is
    recorded instead of sent twice. 503 + ``Retry-After`` while Xero is busy."""
    from bills.services.contact_service import XeroUnreachable

    check_not_system_superuser(request, "publish bills")
    check_publish_xero(request.entity_role)
    _get_bill_or_404(bill_id, request.entity_id)
    try:
        with publishing(bill_id):
            bill = upload_missing_attachments(bill_id, request.entity_id, str(request.auth_user.id))
    except PublishInProgress as busy:
        return 409, error_body(str(busy))
    except XeroBusy:
        return _xero_503(response, XERO_BUSY_UPLOAD)
    except XeroUnreachable as unreachable:
        return _xero_503(response, str(unreachable))
    return _bill_to_out(bill)


XERO_BUSY_UPLOAD = "Xero is busy just now. Wait a minute, then upload again."


# ═══════════════════════════════════════════════════════════════════════════
# ATTACHMENTS
# ═══════════════════════════════════════════════════════════════════════════

attachments_router = Router()


def _bill_attachment_to_out(bill_attachment) -> dict:
    """Serialize a BillAttachment to the BillAttachmentOut dict shape."""
    att = bill_attachment.attachment
    return {
        "id": str(bill_attachment.id),
        "attachment": serialize_attachment(att),
        "attachment_role": bill_attachment.attachment_role,
        "sort_order": bill_attachment.sort_order,
        "note": bill_attachment.note,
        "created_at": bill_attachment.created_at,
    }


@attachments_router.post(
    "/{bill_id}/attachments",
    response={201: list[BillAttachmentOut], 422: ErrorOut},
    summary="Upload one or more attachments to a bill",
)
def upload_attachment_endpoint(
    request, bill_id: str, files: list[UploadedFile] = File(...)
):
    """Accept one or multiple files in a single multipart/form-data request.

    The frontend should send the files under the ``files`` field name.
    Each file is validated, stored in S3, and linked to the bill.
    Returns the list of created BillAttachment objects.
    """
    check_not_system_superuser(request, "upload attachments")
    bill = _get_bill_or_404(bill_id, request.entity_id)
    if bill.status == "void":
        check_bill_mutable(bill.status)
    check_edit_bill(request.entity_role, bill.status)

    created = []
    for file in files:
        try:
            bill_attachment = upload_attachment(bill, file, str(request.auth_user.id))
        except Exception as exc:
            # every failed upload is on record (the user, 2026-12-11): the log line names the
            # bill, the file and the storage error; the bill's history says it didn't upload
            record_upload_failure(bill, file.name or "unnamed", _root_error(exc), str(request.auth_user.id))
            raise
        created.append(_bill_attachment_to_out(bill_attachment))

    return 201, created


def _root_error(exc: BaseException) -> str:
    """The first cause's words (B2's own error under our StorageError), else the error's."""
    root = exc
    while root.__cause__ is not None:
        root = root.__cause__
    return f"{type(root).__name__}: {root}"


@attachments_router.post(
    "/{bill_id}/attachments/expected",
    response={204: None, 422: ErrorOut},
    summary="Record the files a save is about to upload",
)
def expect_attachments_endpoint(request, bill_id: str, payload: ExpectedFilesIn):
    """Before the uploads (the user, 2026-12-11): one history entry per file, so a file that
    never arrives - the browser closed first - is known (``bills/services/expected_files.py``).
    Files re-sent for ones still outstanding add nothing."""
    check_not_system_superuser(request, "upload attachments")
    bill = _get_bill_or_404(bill_id, request.entity_id)
    if bill.status == "void":
        check_bill_mutable(bill.status)
    check_edit_bill(request.entity_role, bill.status)
    expect_files(bill, payload.names, str(request.auth_user.id))
    return 204, None


@attachments_router.get(
    "/{bill_id}/attachments",
    response=list[BillAttachmentOut],
    summary="List attachments for a bill",
)
def list_attachments(request, bill_id: str):
    bill = _get_bill_or_404(bill_id, request.entity_id)
    return [
        _bill_attachment_to_out(ba)
        for ba in bill.bill_attachments.select_related("attachment").all()
    ]


@attachments_router.delete(
    "/{bill_id}/attachments/{attachment_id}",
    response={200: MessageOut, 404: ErrorOut},
    summary="Delete an attachment",
)
def delete_attachment_endpoint(request, bill_id: str, attachment_id: str):
    check_not_system_superuser(request, "delete attachments")
    bill = _get_bill_or_404(bill_id, request.entity_id)
    if bill.status == "void":
        check_bill_mutable(bill.status)
    check_edit_bill(request.entity_role, bill.status)

    xero_attachment_id = delete_attachment(bill, attachment_id, str(request.auth_user.id))

    # If the bill is published and the attachment had a Xero file, delete it from
    # Xero immediately so it does not reappear on the next republish.
    if xero_attachment_id and bill.published == Bill.PublishStatus.PUBLISHED:
        try:
            entity = Entity.objects.get(id=bill.entity_id)
            access_token = resolve_xero_access_token_for_entity(
                str(request.entity_id),
                str(request.auth_user.id),
            )
            _delete_xero_file(access_token, entity.xero_org_id, xero_attachment_id)
        except Exception as exc:
            logger.warning(
                "Xero file delete on attachment removal failed "
                "bill=%s xero_attachment_id=%s: %s",
                bill_id,
                xero_attachment_id,
                exc,
            )

    return {"message": "Attachment deleted"}


@attachments_router.get(
    "/{bill_id}/attachments/{attachment_id}/download",
    response={200: dict, 404: ErrorOut},
    summary="Get a presigned download URL for a bill attachment",
)
def download_bill_attachment(request, bill_id: str, attachment_id: str):
    bill = _get_bill_or_404(bill_id, request.entity_id)
    try:
        ba = bill.bill_attachments.select_related("attachment").get(id=attachment_id)
    except Exception:
        from django.http import Http404

        raise Http404("Attachment not found")
    att = ba.attachment
    url = generate_presigned_download_url(att)
    return {
        "url": url,
        "original_name": att.original_name,
        "mime_type": att.mime_type,
        "file_size": att.file_size,
    }


@attachments_router.get(
    "/{bill_id}/attachments/{attachment_id}/preview/",
    summary="Proxy-stream a bill attachment from B2 storage (avoids cross-origin iframe blocks)",
)
def preview_bill_attachment(request, bill_id: str, attachment_id: str):
    """Fetch the attachment from B2 server-to-server and stream it to the browser.

    Uses a direct boto3 get_object call (not a presigned URL) so the browser
    always loads the file from the trusted Django API origin, bypassing
    browser policies that block cross-origin iframes to storage URLs.

    Content-Disposition is set to 'inline' so the browser renders the file
    (e.g. PDF plugin) rather than triggering a download.
    """
    bill = _get_bill_or_404(bill_id, request.entity_id)
    try:
        ba = bill.bill_attachments.select_related("attachment").get(id=attachment_id)
    except Exception:
        raise Http404("Attachment not found")

    att = ba.attachment
    s3 = _get_s3_client()
    try:
        s3_response = s3.get_object(Bucket=settings.S3_BUCKET, Key=att.file_path)
    except ClientError as e:
        logger.error(
            "S3 get_object failed for preview bill=%s att=%s: %s",
            bill_id,
            attachment_id,
            e,
        )
        raise Http404("File not found in storage")

    # ?as=jpeg: a HEIC for a browser that can't draw it (the user, 2026-11-24); anything else as it is
    if request.GET.get("as") == "jpeg" and images.is_heif(att.mime_type):
        return heic_preview(att, s3_response["Body"].read())

    content_type = att.mime_type or s3_response.get(
        "ContentType", "application/octet-stream"
    )
    filename = att.original_name or att.stored_name or "file"

    def _stream(body):
        chunk_size = 64 * 1024  # 64 KB
        while True:
            chunk = body.read(chunk_size)
            if not chunk:
                break
            yield chunk

    streaming_response = StreamingHttpResponse(
        _stream(s3_response["Body"]),
        content_type=content_type,
    )
    streaming_response["Content-Disposition"] = f'inline; filename="{filename}"'
    content_length = s3_response.get("ContentLength")
    if content_length is not None:
        streaming_response["Content-Length"] = str(content_length)
    # Allow the browser's PDF plugin to operate inside a same-origin iframe.
    streaming_response["X-Frame-Options"] = "SAMEORIGIN"
    return streaming_response
