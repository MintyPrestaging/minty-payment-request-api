import logging
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from minty_db.models import Entity
from minty_shared import ai, fx
from minty_shared.django import ai_allowance
from minty_shared.time import DEFAULT_ENTITY_TIMEZONE, country_timezone, today_in

from bills.models import Audit, Bill, BillLineItem, EntityBillAccountXero
from bills.services import chart_view
from bills.services.audit_service import log_audit
from bills.services.bill_reference_generator import generate_unique_bill_reference
from bills.services.expected_files import MISSING, outstanding
from bills.services.payment_service import sync_bill_status_from_payments
from core.entity_currency import entity_currency, entity_currency_code, require_entity_currency_code
from core.exceptions import BillValidationError

logger = logging.getLogger("minty-api")

_FIELD_LABELS = {
    "contact": "Contact",
    "description": "Description",
    "amount": "Amount",
    "due_date": "Due date",
    "invoice_date": "Invoice date",
    "reference": "Reference",
    "currency_code": "Currency",
    "status": "Status",
    "xero_contact_id": "Xero contact",
}

_STATUSES_EXCLUDED_FROM_REFERENCE_UNIQUENESS = (Bill.Status.VOID,)


def _reference_unchanged_for_bill(bill: Bill, reference: str | None) -> bool:
    """True if the incoming reference is the same as the bill's (trim + case-insensitive)."""
    return (reference or "").strip().lower() == (bill.reference or "").strip().lower()


def _ensure_reference_unique(
    entity_id: str,
    reference: str | None,
    *,
    exclude_bill_id: str | None = None,
) -> None:
    """Reject duplicate invoice/bill reference within the entity (case-insensitive). Skips empty refs."""
    ref = (reference or "").strip()
    if not ref:
        return
    qs = (
        Bill.objects.filter(entity_id=entity_id)
        .exclude(status__in=_STATUSES_EXCLUDED_FROM_REFERENCE_UNIQUENESS)
        .filter(reference__iexact=ref)
    )
    if exclude_bill_id:
        qs = qs.exclude(pk=exclude_bill_id)
    if qs.exists():
        logger.warning(
            "Duplicate bill reference rejected entity_id=%s reference=%s exclude=%s",
            entity_id,
            ref,
            exclude_bill_id,
        )
        raise BillValidationError(
            "A bill with this invoice number already exists for this entity."
        )


def _final_reference_for_create(
    entity_id: str, user_id: str, incoming: str | None
) -> str:
    """Use explicit reference if provided; otherwise generate MBI + company letters + timestamp
    (unique per entity)."""
    ref = (incoming or "").strip()
    if ref:
        _ensure_reference_unique(entity_id, ref)
        return ref
    return generate_unique_bill_reference(entity_id)


def _fmt(value) -> str:
    """Return a human-friendly string for an audit field value."""
    if value is None or value == "":
        return "(empty)"
    if isinstance(value, Decimal):
        return f"{value:,.2f}"
    return str(value)


def _collect_field_changes(bill: Bill, data, fields: tuple[str, ...]) -> list[str]:
    """Compare current bill fields to incoming data, return list of change descriptions."""
    changes: list[str] = []
    for field in fields:
        new_val = getattr(data, field, None)
        if new_val is None:
            continue
        old_val = getattr(bill, field)
        if isinstance(old_val, Decimal):
            new_val = Decimal(str(new_val))
        if str(old_val) != str(new_val):
            label = _FIELD_LABELS.get(field, field.replace("_", " ").title())
            changes.append(f"{label}: {_fmt(old_val)} → {_fmt(new_val)}")
    return changes


def _collect_line_item_changes(bill: Bill, data) -> list[str]:
    """Detect meaningful changes in line items (account code / account name)."""
    if data.line_items is None:
        return []
    old_lines = list(bill.line_items.all().order_by("sort_order"))
    new_lines = list(data.line_items)
    changes: list[str] = []
    for idx, new_li in enumerate(new_lines):
        if idx < len(old_lines):
            old_li = old_lines[idx]
            if (new_li.account_code or "") != (old_li.account_code or ""):
                old_label = f"{old_li.account_code} - {old_li.account_name}".strip(" -")
                new_label = f"{new_li.account_code} - {getattr(new_li, 'account_name', '')}".strip(
                    " -"
                )
                changes.append(f"Account code: {_fmt(old_label)} → {_fmt(new_label)}")
    if len(new_lines) != len(old_lines):
        changes.append(f"Line items: {len(old_lines)} → {len(new_lines)}")
    return changes


def _build_change_detail(changes: list[str], fallback: str = "Bill updated") -> str:
    if not changes:
        return fallback
    return "; ".join(changes)


READER_CONTACT_GONE = "The suggested supplier has expired. Choose a supplier from the list or add it."


#: A supplier archived in Xero picked for a bill (as Petty Cash's line, TESTING 2026-12-29).
SUPPLIER_ARCHIVED = "{name} is archived in Xero. Pick another supplier, or restore it in Xero first."


def refuse_archived_pick(entity_id, data, bill: Bill | None = None) -> None:
    """A bill's chosen supplier archived in Xero is refused (422) when it is a new pick: a bill already
    on it still saves and its publish says it is archived (the user, 2026-12-11). Petty Cash's line
    is refused alike (``archived_pick``). The AI reader's pick is not checked here, as in Petty Cash."""
    pick = (getattr(data, "xero_contact_id", None) or "").strip()
    if not pick:
        return
    row_id = _contact_row_id(entity_id, pick)
    if row_id is None or (bill is not None and bill.contact_id == row_id):
        return
    if row_id in chart_view.contacts_archived_in_xero([row_id]):
        from minty_db.models import XeroContactSync

        name = XeroContactSync.objects.filter(id=row_id).values_list("name", flat=True).first() or ""
        raise BillValidationError(SUPPLIER_ARCHIVED.format(name=name))


def take_reader_contact(entity_id, data, user_id: str) -> None:
    """The supplier the invoice reader read and the company does not have, as the bill's (the user,
    2026-11-23: a missing contact is added automatically when the bill is saved - draft, create,
    submit or edit - even by someone who may not add contacts by hand; never by the read). Only a
    name the reader signed for this company counts (``new_contact_token``, ``minty_shared.ai``); a
    chosen ``xero_contact_id`` wins. The supplier is the company's of that name, else one added as
    ``POST /entity-bill-contacts/`` adds it (C5). Called once the save's own checks have passed;
    a later refusal (a reference already used) keeps the supplier, and the retry finds it."""
    token = getattr(data, "new_contact_token", "") or ""
    if not token or getattr(data, "xero_contact_id", None):
        return
    name = ai.new_supplier_name(settings.SECRET_KEY, token, entity_id)
    if name is None:
        raise BillValidationError(READER_CONTACT_GONE)
    from bills.services.contact_service import create_entity_bill_contact_in_xero

    row = create_entity_bill_contact_in_xero(str(entity_id), jwt_user_id=user_id, name=name)
    data.xero_contact_id = row["xero_contact_id"]
    data.contact = row["name"]


#: A payment request is never "Payment Requested" without its invoice file (the user, 2026-12-11):
#: the web saves a draft, uploads, then submits; every move to submitted checks it.
NEEDS_FILE = "Add the invoice attachment before you submit this payment request."


def has_invoice_file(bill: Bill) -> bool:
    """At least one of the bill's files is still there (a deleted one doesn't count)."""
    return bill.bill_attachments.filter(attachment__is_deleted=False).exists()


def validate_for_submission(data, bill: Bill):
    errors = []
    if not (getattr(data, "contact", None) or bill.contact):
        errors.append("Contact is required.")

    amount = getattr(data, "amount", None)
    if amount is None:
        amount = bill.amount
    if amount is None or amount <= 0:
        errors.append("Amount must be greater than zero.")

    if not (getattr(data, "invoice_date", None) or bill.invoice_date):
        errors.append("Invoice date is required.")

    if not (getattr(data, "due_date", None) or bill.due_date):
        errors.append("Due date is required.")

    if not has_invoice_file(bill):
        errors.append(NEEDS_FILE)
    elif outstanding(bill):
        # files a save expected that haven't arrived (the user, 2026-12-11)
        errors.append(MISSING)

    if errors:
        raise BillValidationError("; ".join(errors))


def _fill_missing_currency(bill: Bill, *, required: bool) -> None:
    """A bill's currency is the entity's, never the client's. Give a bill saved
    without one the entity's code; refuse when ``required`` and neither has one."""
    if bill.currency_id:
        return
    if required:
        bill.currency_code = require_entity_currency_code(bill.entity_id)
    else:
        code = entity_currency_code(bill.entity_id)
        if code:
            bill.currency_code = code


def _exchange(data, entity_id, amount) -> dict | None:
    """How an AI-read amount in another currency was converted (owner, 2026-11-19): the six details
    the save sent, checked against ``amount`` (``fx.saved_exchange``), or None when it sent none."""
    sent = getattr(data, "exchange", None)
    if not sent:
        return None
    code, places = entity_currency(entity_id)
    country = Entity.objects.filter(id=entity_id).values_list("country_code", flat=True).first()
    today = today_in(country_timezone(country) or DEFAULT_ENTITY_TIMEZONE)
    try:
        return fx.saved_exchange(sent, amount=Decimal(str(amount or 0)), company_currency=code, places=places,
                                 today=today)
    except fx.ExchangeRefusedError:
        raise BillValidationError(fx.exchange_refused("invoice")) from None


def _exchange_change(bill: Bill, data) -> dict | None:
    """An update's six details: new ones replace the bill's; an amount changed without them
    clears them (they no longer describe it); None leaves them as they are."""
    amount = data.amount if getattr(data, "amount", None) is not None else bill.amount
    exchange = _exchange(data, bill.entity_id, amount)
    if exchange is None and Decimal(str(amount)) != Decimal(str(bill.amount)):
        return dict.fromkeys(fx.COLUMNS)
    return exchange


def keep_reading(bill: Bill, data, user_id: str, *, submitted: bool) -> None:
    """Inside the save's transaction: what the invoice reader answered, kept beside the bill (the
    user, 2026-12-23). A save carrying ``ai_read_id`` links that read to the bill (a draft read
    again moves the link); the save that SUBMITS the bill also keeps what was submitted - the same
    keys as the reader's suggestions - on the bill's read, even one a colleague read, and only the
    first submission. A read that is not this person's for this company is logged; the bill saves."""
    values = submitted_values(bill) if submitted else None
    reading = getattr(data, "ai_read_id", None)
    if reading is not None:
        ai_allowance.link_answer(reading, entity_id=bill.entity_id, user_id=user_id,
                                 module=ai_allowance.MODULE_PAYMENT_REQUEST, record_id=bill.id, submitted=values)
    if values is not None:
        ai_allowance.stamp_submitted(entity_id=bill.entity_id, module=ai_allowance.MODULE_PAYMENT_REQUEST,
                                     record_id=bill.id, submitted=values)


def submitted_values(bill: Bill) -> dict:
    """The bill as submitted, under the invoice reader's keys (``invoice_reader.validate``)."""
    code = (bill.xero_account_code or "").strip()
    name = ""
    if code:
        name = (EntityBillAccountXero.objects.filter(entity_id=bill.entity_id, account_code=code, is_deleted=False)
                .values_list("account_name", flat=True).first() or "").strip()
    columns = {column: getattr(bill, column) for column in fx.COLUMNS}
    return {
        "supplier": {"value": bill.contact, "contact_id": bill.xero_contact_id},
        "account": {"value": f"{code} - {name}" if name else code, "code": code, "name": name},
        "amount": {"value": format(Decimal(bill.amount or 0), "f")},
        "description": {"value": bill.description or ""},
        "invoice_date": {"value": bill.invoice_date.isoformat() if bill.invoice_date else ""},
        "due_date": {"value": bill.due_date.isoformat() if bill.due_date else ""},
        "currency": columns["original_currency"] or bill.currency_code or "",
        "exchange": ai_allowance.submitted_exchange(columns),
    }


def save_bill_draft(data, user_id: str, entity_id: str) -> Bill:
    refuse_archived_pick(entity_id, data)
    take_reader_contact(entity_id, data, user_id)
    ask_about_duplicates(entity_id, data)
    currency_code = require_entity_currency_code(entity_id)
    exchange = _exchange(data, entity_id, data.amount)
    ref = _final_reference_for_create(
        entity_id, user_id, getattr(data, "reference", None)
    )
    with transaction.atomic():
        bill = Bill.objects.create(
            entity_id=entity_id,
            contact=data.contact or "",
            xero_contact_id=data.xero_contact_id or "",
            description=data.description or "",
            amount=data.amount or 0,
            due_date=data.due_date,
            invoice_date=data.invoice_date,
            reference=ref,
            currency_code=currency_code,
            xero_account_code=getattr(data, "xero_account_code", None) or "",
            uploaded_by=user_id,
            status=Bill.Status.DRAFT,
            **(exchange or {}),
        )

        for idx, item in enumerate(data.line_items or []):
            BillLineItem.objects.create(
                bill=bill,
                description=item.description,
                quantity=item.quantity,
                unit_amount=item.unit_amount,
                line_amount=item.line_amount,
                account_code=item.account_code,
                account_name=item.account_name,
                tax_type=item.tax_type,
                sort_order=item.sort_order or idx,
                note=item.note,
            )

        keep_reading(bill, data, user_id, submitted=False)
        log_audit(bill, Audit.Action.CREATED, user_id, "Saved as draft")
        logger.info("Draft bill saved id=%s entity=%s", bill.id, entity_id)
    return bill


def _one_line_follows_description(bill: Bill, data) -> None:
    """A one-line bill's line says what the bill says: the line is what reaches Xero.

    2026-11-03: an edited description reached Xero with the old words, because the edit sent the
    line's saved text back. A bill of several lines keeps each line its own.
    """
    description = getattr(data, "description", None)
    if description is None:
        return
    lines = list(bill.line_items.all()[:2])
    if len(lines) == 1 and lines[0].description != description:
        lines[0].description = description
        lines[0].save(update_fields=["description"])


#: DUP1 (the owner's decisions doc, 2026-11-19): asked before a save; "save anyway" always saves.
DUPLICATE_BILL = "This looks like a bill you already have: the same date, supplier and amount. Save it anyway?"


class DuplicateBill(Exception):
    """A save that repeats another bill - answered 409 with the ``found`` bills (``core.exceptions``)."""

    def __init__(self, found: list[dict]):
        super().__init__(DUPLICATE_BILL)
        self.found = found


def _contact_row_id(entity_id, value):
    """The supplier row a bill names (its Xero id, else - a supplier made in Minty - its own id)."""
    import uuid as _uuid

    from minty_db.models import XeroContactSync

    value = (value or "").strip()
    if not value:
        return None
    row = XeroContactSync.objects.filter(entity_id=entity_id, xero_contact_id=value).values_list("id", flat=True)
    if row.exists():
        return row.first()
    try:
        _uuid.UUID(value)
    except ValueError:
        return None
    return XeroContactSync.objects.filter(entity_id=entity_id, id=value).values_list("id", flat=True).first()


def ask_about_duplicates(entity_id, data, bill: Bill | None = None) -> None:
    """DUP1: another bill (not voided, not this one) with the same date, supplier and exactly the same
    amount is asked about before the save - only once all three are filled in, so a draft saved half
    done never is. ``confirm_duplicate`` saves it anyway."""
    if getattr(data, "confirm_duplicate", False):
        return
    if bill is not None and all(getattr(data, f, None) is None for f in ("xero_contact_id", "invoice_date", "amount")):
        return  # a change that touches none of the three (a status, a description) is never asked about
    pick = getattr(data, "xero_contact_id", None)
    contact_id = _contact_row_id(entity_id, pick) if pick else (bill.contact_id if bill else None)
    invoice_date = getattr(data, "invoice_date", None) or (bill.invoice_date if bill else None)
    amount = getattr(data, "amount", None)
    if amount is None and bill is not None:
        amount = bill.amount
    if not (contact_id and invoice_date and amount):
        return
    rows = Bill.objects.filter(entity_id=entity_id, contact_id=contact_id, invoice_date=invoice_date,
                               amount=amount).exclude(status=Bill.Status.VOIDED)
    if bill is not None:
        rows = rows.exclude(id=bill.id)
    rows = list(rows.order_by("created_at")[:5])
    names = chart_view.contacts(b.contact_id for b in rows)  # the supplier's name now
    found = [{"id": str(b.id), "reference": b.reference or "", "contact": chart_view.bill_contact(b, names),
              "amount": b.amount, "invoice_date": b.invoice_date} for b in rows]
    if found:
        raise DuplicateBill(found)


def update_bill_draft(bill: Bill, data, user_id: str) -> Bill:
    if bill.status == Bill.Status.VOIDED:
        raise BillValidationError("You can't edit a voided bill.")
    refuse_archived_pick(bill.entity_id, data, bill)
    take_reader_contact(bill.entity_id, data, user_id)
    ask_about_duplicates(bill.entity_id, data, bill)
    draft_fields = (
        "contact",
        "xero_contact_id",
        "description",
        "amount",
        "due_date",
        "invoice_date",
        "reference",
        "xero_account_code",
    )
    if getattr(
        data, "reference", None
    ) is not None and not _reference_unchanged_for_bill(bill, data.reference):
        _ensure_reference_unique(
            bill.entity_id, data.reference, exclude_bill_id=str(bill.pk)
        )
    changes = _collect_field_changes(bill, data, draft_fields)
    changes.extend(_collect_line_item_changes(bill, data))
    exchange = _exchange_change(bill, data)

    with transaction.atomic():
        for field in draft_fields:
            new_val = getattr(data, field, None)
            if new_val is not None:
                setattr(bill, field, new_val)
        for field, value in (exchange or {}).items():
            setattr(bill, field, value)

        bill.status = Bill.Status.DRAFT
        _fill_missing_currency(bill, required=False)

        if data.line_items is not None:
            bill.line_items.all().delete()
            for idx, item in enumerate(data.line_items):
                BillLineItem.objects.create(
                    bill=bill,
                    description=item.description,
                    quantity=item.quantity,
                    unit_amount=item.unit_amount,
                    line_amount=item.line_amount,
                    account_code=item.account_code,
                    account_name=item.account_name,
                    tax_type=item.tax_type,
                    sort_order=item.sort_order or idx,
                    note=item.note,
                )
        _one_line_follows_description(bill, data)

        bill.save()
        keep_reading(bill, data, user_id, submitted=False)
        log_audit(
            bill,
            Audit.Action.EDITED,
            user_id,
            _build_change_detail(changes, "Draft updated"),
        )

    logger.info("Draft bill updated id=%s by user=%s", bill.id, user_id)
    return bill


def create_bill(data, user_id: str, entity_id: str) -> Bill:
    refuse_archived_pick(entity_id, data)
    take_reader_contact(entity_id, data, user_id)
    ask_about_duplicates(entity_id, data)
    currency_code = require_entity_currency_code(entity_id)
    exchange = _exchange(data, entity_id, data.amount)
    ref = _final_reference_for_create(
        entity_id, user_id, getattr(data, "reference", None)
    )
    with transaction.atomic():
        bill = Bill.objects.create(
            entity_id=entity_id,
            contact=data.contact,
            xero_contact_id=data.xero_contact_id,
            description=data.description,
            amount=data.amount,
            due_date=data.due_date,
            invoice_date=data.invoice_date,
            reference=ref,
            currency_code=currency_code,
            xero_account_code=getattr(data, "xero_account_code", "") or "",
            uploaded_by=user_id,
            status=Bill.Status.DRAFT,
            **(exchange or {}),
        )

        for idx, item in enumerate(data.line_items):
            BillLineItem.objects.create(
                bill=bill,
                description=item.description,
                quantity=item.quantity,
                unit_amount=item.unit_amount,
                line_amount=item.line_amount,
                account_code=item.account_code,
                account_name=item.account_name,
                tax_type=item.tax_type,
                sort_order=item.sort_order or idx,
                note=item.note,
            )

        keep_reading(bill, data, user_id, submitted=bill.status == Bill.Status.SUBMITTED)
        log_audit(bill, Audit.Action.CREATED, user_id, "Bill created")
        logger.info("Bill created id=%s entity=%s", bill.id, entity_id)
    return bill


def update_bill(bill: Bill, data, user_id: str) -> Bill:
    if bill.status == Bill.Status.VOIDED:
        raise BillValidationError("You can't edit a voided bill.")
    updatable_fields = (
        "contact",
        "xero_contact_id",
        "description",
        "amount",
        "status",
        "due_date",
        "invoice_date",
        "reference",
        "xero_account_code",
    )
    if getattr(data, "status", None) == "submitted" and bill.status != "submitted":
        validate_for_submission(data, bill=bill)
    refuse_archived_pick(bill.entity_id, data, bill)
    take_reader_contact(bill.entity_id, data, user_id)
    ask_about_duplicates(bill.entity_id, data, bill)

    if getattr(
        data, "reference", None
    ) is not None and not _reference_unchanged_for_bill(bill, data.reference):
        _ensure_reference_unique(
            bill.entity_id, data.reference, exclude_bill_id=str(bill.pk)
        )

    old_status = bill.status
    changes = _collect_field_changes(bill, data, updatable_fields)
    changes.extend(_collect_line_item_changes(bill, data))
    exchange = _exchange_change(bill, data)

    with transaction.atomic():
        for field in updatable_fields:
            new_val = getattr(data, field, None)
            if new_val is not None:
                setattr(bill, field, new_val)
        for field, value in (exchange or {}).items():
            setattr(bill, field, value)

        if data.line_items is not None:
            bill.line_items.all().delete()
            for idx, item in enumerate(data.line_items):
                BillLineItem.objects.create(
                    bill=bill,
                    description=item.description,
                    quantity=item.quantity,
                    unit_amount=item.unit_amount,
                    line_amount=item.line_amount,
                    account_code=item.account_code,
                    account_name=item.account_name,
                    tax_type=item.tax_type,
                    sort_order=item.sort_order or idx,
                    note=item.note,
                )
        _one_line_follows_description(bill, data)

        _fill_missing_currency(bill, required=bill.status == Bill.Status.SUBMITTED)
        bill.save()
        # Paid / partially_paid must stay aligned with completed payments when
        # amount changes (e.g. paid bill total increased → partially_paid).
        sync_bill_status_from_payments(bill, user_id="")

        new_status = bill.status
        keep_reading(
            bill, data, user_id,
            submitted=old_status != Bill.Status.SUBMITTED and new_status == Bill.Status.SUBMITTED,
        )
        if old_status != new_status:
            _STATUS_ACTION_MAP = {
                "submitted": Audit.Action.SUBMITTED,
                "paid": Audit.Action.MARKED_PAID,
                "void": Audit.Action.VOIDED,
            }
            action = _STATUS_ACTION_MAP.get(new_status, Audit.Action.STATUS_CHANGED)
            detail = _build_change_detail(
                changes, f"Status changed from {old_status} to {new_status}"
            )
            log_audit(bill, action, user_id, detail)
        else:
            detail = _build_change_detail(changes, "Bill updated")
            log_audit(bill, Audit.Action.EDITED, user_id, detail)

    logger.info("Bill updated id=%s by user=%s", bill.id, user_id)
    return bill


def _hard_delete_draft_bill(bill: Bill, user_id: str) -> None:
    """Remove storage and DB rows for a draft bill (no voided tombstone)."""
    from bills.services.attachment_service import (
        delete_attachment,
        delete_payment_attachment,
    )

    bill_id = bill.id
    logger.info("Hard-deleting draft bill id=%s by user=%s", bill_id, user_id)

    for payment in list(bill.payments.all()):
        for pa_id in list(
            payment.payment_attachments.values_list("id", flat=True),
        ):
            delete_payment_attachment(payment, str(pa_id), user_id)

    for ba_id in list(bill.bill_attachments.values_list("id", flat=True)):
        delete_attachment(bill, str(ba_id), user_id)

    bill.delete()
    logger.info("Draft bill id=%s hard-deleted", bill_id)


def delete_bill(bill: Bill, user_id: str) -> str:
    """Draft bills are hard-deleted; all other deletable statuses become voided."""
    if bill.status == Bill.Status.DRAFT:
        with transaction.atomic():
            _hard_delete_draft_bill(bill, user_id)
        return "deleted"

    with transaction.atomic():
        bill.status = Bill.Status.VOID
        bill.save(update_fields=["status", "updated_at"])
        log_audit(bill, Audit.Action.VOIDED, user_id, "Bill voided")
    logger.info("Bill voided id=%s by user=%s", bill.id, user_id)
    return "voided"  # the outcome word the API answers with, not the status
