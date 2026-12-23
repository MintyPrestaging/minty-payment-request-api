"""Reading a supplier's invoice with the model, to fill the new-bill form (owner, 2026-11-04).

The Payment Request half of the document reader; the engine (the call, its retries, the switches,
cost and the one log line) is ``minty_shared.ai``, and the prompt is the owner's simple one
(2026-11-20; ``minty_shared.ai_prompt``, shared with minty-petty-cash-api's receipt reader): seven
fields plus the due date, the company's lists with short ids (``acc_01``, ``con_01``), JSON only,
no confidence - every value that passes the check is filled and marked for the person to check.
Minty supplies the company's bill accounts and suppliers; the person is the final authority -
nothing here writes any record, and every failure is "no suggestion" with a reason.

What is read: the supplier (from the company's own list - the bill form's, Minty-made suppliers
included), the invoice and due dates, the total, a short description and the bill account (by
code - bills store codes). Not read: the bill number, which is Minty's own ``MBI...`` reference.
A bill always takes the company's currency: an invoice in another one has its amount converted at
Frankfurter's rate (``minty_shared.fx``, owner 2026-11-19), and the bill keeps how
(``exchange``) while its amount is the converted one.

Configuration: the ``ai_policy`` row (owner, 2026-11-20) - ``invoice_reader_on`` is this reader's
switch, and the models, the timeout, the token budget, the thinking level
and the largest invoice are shared with the receipt reader (``ai_allowance.Policy.reader``). The
environment names only Vertex AI's project, ``GOOGLE_CLOUD_PROJECT``, with
``GOOGLE_APPLICATION_CREDENTIALS``.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from minty_db.models import Entity, XeroContactSync
from minty_shared import ai, ai_prompt, fx, names
from minty_shared.django import ai_allowance
from minty_shared.model_input import prepare_for_model
from minty_shared.time import DEFAULT_ENTITY_TIMEZONE, country_timezone, today_in

from bills.models import EntityBillAccountXero
from bills.services.contact_service import bill_contact_id, xero_org_scope
from core.entity_currency import entity_currency
from core.exceptions import BillValidationError

logger = logging.getLogger("minty-api")


_MAX_AMOUNT = Decimal("10000000")
_MAX_FOREIGN_AMOUNT = Decimal("999999999999")
_MAX_DESCRIPTION = 200
#: Payment terms longer than a year are taken as a misread (the user, 2026-11-27).
_MAX_TERMS_DAYS = 365


#: The reply's model: the owner's simple prompt plus the due date, period end and terms.
Reading = ai_prompt.InvoiceReading


def build_context(entity_id) -> dict | None:
    """The company's facts and the lists the new-bill form offers. Suppliers: the form's own list
    as the database holds it (``contact_service``'s fallback - never a live Xero call per read):
    active and not merged away, of the company's current Xero organisation or made in Minty (one
    contact list, owner's decisions doc C3), each by the id the form uses. Accounts: active, not
    deleted, of the bill types, by code. None when there is nothing to choose from. Nothing else
    is sent; ``ai_prompt`` puts both lists in a byte-stable order."""
    from bills.api_config import BILL_SETTINGS_ACCOUNT_TYPES

    entity = Entity.objects.filter(id=entity_id).first()
    if entity is None:
        return None
    accounts: dict[str, str] = {}
    for row in EntityBillAccountXero.objects.filter(
        entity_id=entity_id, is_deleted=False, is_active=True,
        account_type__in=BILL_SETTINGS_ACCOUNT_TYPES,
    ):
        code = (row.account_code or "").strip()
        if code and code not in accounts:
            accounts[code] = (row.account_name or "").strip()
    contacts: dict[str, str] = {}
    seen: set[str] = set()
    for row in XeroContactSync.objects.filter(
        entity_id=entity_id, record_status="active", merged_into__isnull=True
    ).filter(xero_org_scope(entity.xero_org_id)):
        contact_id = (bill_contact_id(row) or "").strip()
        if contact_id and contact_id.upper() not in seen:
            seen.add(contact_id.upper())
            contacts[contact_id] = (row.name or "").strip()
    if not accounts and not contacts:
        return None
    code, places = entity_currency(entity_id)
    return {
        "entity": {"id": str(entity.id), "name": entity.name or "",
                   "country": entity.country_code or "", "currency": code, "places": places},
        "accounts": sorted(({"code": c, "name": n} for c, n in accounts.items()),
                           key=lambda a: (a["code"], a["name"])),
        "contacts": sorted(({"id": i, "name": n} for i, n in contacts.items()),
                           key=lambda c: (c["name"].lower(), c["id"])),
    }


def prompt(context: dict) -> tuple[str, str, ai_prompt.Aliases]:
    """``(instruction, prefix, aliases)``: the owner's simple prompt (with the due date) over this
    company's lists, with short ids that ``aliases`` maps back to account codes and supplier ids."""
    entity = context["entity"]
    return ai_prompt.build(
        ai_prompt.INVOICE,
        {"name": entity["name"], "country": entity["country"], "currency": entity["currency"]},
        [(a["code"], a["code"], a["name"]) for a in context["accounts"]],
        [(c["id"], c["name"]) for c in context["contacts"]],
    )


def _iso_date(value: str) -> str:
    text = (value or "").strip()[:10]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def validate(parsed: Reading, context: dict, aliases: ai_prompt.Aliases) -> dict:
    """The reply is untrusted input: a short id is accepted only if it was in the lists sent with
    THIS request, and a value that fails a check is dropped, never repaired. There is no confidence
    (owner, 2026-11-20): every value that passes is filled and marked for the person to check."""
    accounts = {a["code"]: a for a in context["accounts"]}
    contacts = {c["id"]: c for c in context["contacts"]}

    # The name as printed (untrusted text: spaces collapsed, capped at the form's 100-character
    # name limit) - shown beside the chosen supplier so a wrong "similar" pick is easy to spot (the
    # user, 2026-11-23).
    name = " ".join((parsed.supplier_name or "").split())[:ai.NEW_SUPPLIER_MAX_NAME]
    read = {"read_name": name} if name else {}
    supplier_id = aliases.supplier(parsed.supplier_contact_id) or ""
    if supplier_id not in contacts:
        if (parsed.supplier_contact_id or "").strip():
            logger.info("invoice reader: dropped a supplier id not in the sent list")
        # the list's supplier of the same name (case, spaces, punctuation ignored) is that supplier,
        # never offered as a new one (the user, 2026-11-23)
        supplier_id = next((c["id"] for c in context["contacts"] if names.same_name(c["name"], name)), "")
    if supplier_id:
        contact = contacts[supplier_id]
        supplier = ai.checked(contact["name"], {"contact_id": contact["id"], **read})
    else:
        # The name read off the invoice, with `new_supplier_token` - the name signed for this
        # company - which saving the bill turns into its supplier (the user, 2026-11-23: a missing
        # contact is added automatically, at save, never here; bill_service.take_reader_contact).
        extra = {"contact_id": "", "detected_name": name, **read}
        if name:
            extra["new_supplier_token"] = ai.new_supplier_token(settings.SECRET_KEY,
                                                                context["entity"]["id"], name)
        supplier = ai.checked("", extra)

    code = aliases.account(parsed.account_id) or ""
    if code in accounts:
        account = accounts[code]
        account_field = ai.checked(f"{code} - {account['name']}" if account["name"] else code,
                                   {"code": code, "name": account["name"]})
    else:
        if (parsed.account_id or "").strip():
            logger.info("invoice reader: dropped an account id not in the sent list")
        account_field = ai.checked("", {"code": "", "name": ""})

    currency = (parsed.currency or "").strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        currency = ""
    # another currency: kept as read (2 places) and capped only once converted (fx.exchange_for);
    # rounding it to the company's places first would convert the wrong number
    foreign = bool(currency) and currency != context["entity"]["currency"]
    places = 2 if foreign else int(context["entity"].get("places", 2))
    amount_value = ""
    try:
        amount = Decimal(str(parsed.amount or 0)).quantize(Decimal(1).scaleb(-places))
        if Decimal("0") < amount <= (_MAX_FOREIGN_AMOUNT if foreign else _MAX_AMOUNT):
            amount_value = format(amount, "f")
    except (InvalidOperation, ValueError, TypeError):
        amount_value = ""

    invoice_date, due_field = _bill_dates(parsed)

    return {
        "supplier": supplier,
        "account": account_field,
        "amount": ai.checked(amount_value),
        "description": _description(parsed),
        "invoice_date": ai.checked(invoice_date),
        "due_date": due_field,
        "currency": currency,
        "entity_currency": context["entity"]["currency"],
        "document_count": parsed.document_count,
        "document_type": parsed.document_type,
    }


def _bill_dates(parsed: Reading) -> tuple[str, dict]:
    """The bill's dates (the user, 2026-11-27). Invoice date: the printed one, else a period's last
    day. Due date, never blank once there is an invoice date: the printed one (on or after the
    invoice date), else the invoice date + the payment terms' days, else the invoice date itself,
    marked ``fallback`` - the page asks for a check, as the bill may show overdue once saved."""
    invoice_date = _iso_date(parsed.date) or _iso_date(parsed.period_end)
    due_date = _iso_date(parsed.due_date)
    if not invoice_date:
        return "", ai.checked(due_date)
    if due_date and due_date >= invoice_date:
        return invoice_date, ai.checked(due_date)
    if due_date:
        logger.info("invoice reader: a due date before the invoice date was not used")
    days = parsed.payment_terms_days or 0
    if 0 < days <= _MAX_TERMS_DAYS:
        due = (date.fromisoformat(invoice_date) + timedelta(days=days)).isoformat()
        return invoice_date, ai.checked(due)
    return invoice_date, ai.checked(invoice_date, {"fallback": True})


def _description(parsed: Reading) -> dict:
    """What was bought (owner, 2026-11-23): inferred from the supplier and context when the
    invoice lists no items. An inferred one fills like any other, marked ``inferred`` - the page
    outlines it and the account "Please check" (the user, 2026-11-25)."""
    text = (parsed.description or "").strip()[:_MAX_DESCRIPTION]
    return ai.checked(text, {"inferred": bool(text) and parsed.description_inferred})


MAX_INVOICE_BYTES = 10 * 1024 * 1024


def checked_invoice(uploads) -> tuple[bytes, str]:
    """The one invoice to read, as bytes and the type its bytes say - or BillValidationError (422)
    with the sentence to show. The attachment allowlist is wider (Word, Excel, HTML...); the reader
    takes only what the model reads."""
    files = [f for f in uploads or [] if f is not None and (f.name or "").strip()]
    if not files:
        raise BillValidationError("Attach the invoice to read it.")
    if len(files) > 1:
        raise BillValidationError("Attach one invoice at a time.")
    upload = files[0]
    if upload.size == 0:
        raise BillValidationError("That file is empty. Attach the invoice again.")
    if upload.size > MAX_INVOICE_BYTES:
        raise BillValidationError("Attach a file of 10 MB or less.")
    upload.seek(0)
    data = upload.read()
    mime = ai.sniff_mime(data[:16])
    if mime is None:
        raise BillValidationError("Attach a PDF, JPEG or PNG file.")
    return data, mime


def reader_status(entity_id, user_id=None) -> dict:
    """The form's reader: whether "Read with AI" is offered, the company's reads left (shared with
    Petty Cash; owner, 2026-11-18) and, with the signed-in person, ``first_read_at``, which sizes
    the reading cat (2026-11-26)."""
    return ai_allowance.reader_status(ai_allowance.READER_INVOICE, entity_id, user_id)


def read_invoice(entity_id, user_id, data: bytes, mime: str) -> dict:
    """``_read_invoice``'s answer, with the person's ``first_read_at`` in a switched-on ``reader``
    (after this read, so a first read flips the reading cat to small on the next one)."""
    answer = _read_invoice(entity_id, user_id, data, mime)
    if answer["reader"].get("enabled"):
        answer["reader"]["first_read_at"] = ai_allowance.first_read_at(user_id)
    return answer


def _read_invoice(entity_id, user_id, data: bytes, mime: str) -> dict:
    """``{suggestions, reason, reader}`` (and ``read_id`` with suggestions) for an invoice the route has checked (who asks, one
    PDF/JPEG/PNG by its bytes, at most 10 MB). ``suggestions`` is null on every failure; ``reader``
    is the allowance after this read. A read is reserved before the model is called and counts
    only if a model answered (``ai_allowance``); a refusal before that point uses nothing."""
    policy = ai_allowance.load_policy()
    if policy is None:
        return {"suggestions": None, "reason": ai.REASON_NOT_CONFIGURED, "reader": {"enabled": False}}
    config = policy.reader(ai_allowance.READER_INVOICE)
    if not config.enabled:
        return {"suggestions": None, "reason": ai.REASON_DISABLED, "reader": {"enabled": False}}
    if len(data) > config.max_file_bytes:
        # the limit, so the page can say it (the user, 2026-11-26: "max 10 MB")
        return {**_no_read(ai.REASON_FILE_TOO_LARGE, entity_id, policy),
                "max_file_mb": config.max_file_mb}
    context = build_context(entity_id)
    if context is None:
        logger.info("invoice reader: no bill accounts or suppliers for entity=%s", entity_id)
        return _no_read(ai.REASON_NO_CONTEXT, entity_id, policy)
    read_id, allowance = ai_allowance.reserve(entity_id, user_id, ai_allowance.MODULE_PAYMENT_REQUEST, policy)
    if read_id is None:
        # the person's own speed limit (the user, 2026-12-02: 10 a minute), else the company's allowance
        if allowance.rate_limited:
            logger.info("invoice reader: rate limited user=%s entity=%s", user_id, entity_id)
        else:
            logger.info("invoice reader: allowance used up entity=%s", entity_id)
        reason = ai.REASON_RATE_LIMITED if allowance.rate_limited else ai.REASON_LIMIT_REACHED
        return {"suggestions": None, "reason": reason,
                "reader": {"enabled": True, **allowance.as_dict()}}
    result = ai.Extraction(reason=ai.REASON_PROVIDER_ERROR)
    try:
        document, document_mime = prepare_for_model(data, mime)
        instruction, prefix, aliases = prompt(context)
        result = ai.read(document, document_mime, config=config, instruction=instruction,
                         prefix_text=prefix, closing_text=ai_prompt.CLOSING, reply_model=Reading,
                         validate=lambda parsed: validate(parsed, context, aliases),
                         models=policy.models,
                         labels=ai.request_labels(entity_id, ai.FEATURE_PAYMENT_REQUEST),
                         # only an account sent (the user, 2026-11-26: a code like 6000_01_09
                         # came back in place of its short id and was dropped)
                         choices={"account_id": aliases.account_ids})
    finally:
        # Even if something here raised, the reserved read is closed (failed, so never counted).
        ai_allowance.finish(read_id, result, policy)
    ai.log_read(config, result, entity_id=entity_id, user_id=user_id)
    answer = result.answer()
    # what the file may be instead of an invoice (the user, 2026-11-24): a warning beside whatever
    # fills, refused reads included - never a refusal of its own
    suggestions = answer["suggestions"]
    warning = ai.document_warning(suggestions.pop("document_type", None)) if suggestions else None
    refusal = ai.evidence_refusal(suggestions) if suggestions else None
    if refusal:
        # several invoices in the file - the only refusal (the user, 2026-11-25): nothing is
        # filled and the page says why; the read still counts (a model answered)
        logger.info("invoice reader: refused reason=%s entity=%s", refusal, entity_id)
        answer = {"suggestions": None, "reason": refusal}
    elif answer["suggestions"]:
        # another currency: converted at Frankfurter's rate (owner, 2026-11-19) on the invoice's
        # day, else the day the bill is entered - after the read, outside the model's failover
        today = today_in(country_timezone(context["entity"]["country"]) or DEFAULT_ENTITY_TIMEZONE)
        answer["suggestions"] = fx.exchange_for(
            answer["suggestions"], report_date=today, today=today, places=int(context["entity"].get("places", 2)),
            max_amount=_MAX_AMOUNT, fetch=fx.frankfurter_rate, date_field="invoice_date",
        )
        # what the AI answered, kept to compare with the bill the person submits (the user,
        # 2026-12-23); the form sends read_id back with the bill
        ai_allowance.record_answer(read_id, entity_id, user_id, ai_allowance.MODULE_PAYMENT_REQUEST,
                                   answer["suggestions"])
        answer["read_id"] = str(read_id)
    return {**answer, "document_warning": warning,
            "reader": {"enabled": True, **ai_allowance.status(entity_id, policy).as_dict()}}


def _no_read(reason: str, entity_id, policy: ai_allowance.Policy) -> dict:
    return {"suggestions": None, "reason": reason,
            "reader": {"enabled": True, **ai_allowance.status(entity_id, policy).as_dict()}}
