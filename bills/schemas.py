from datetime import date, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from ninja import Schema
from pydantic import BeforeValidator, StringConstraints
from pydantic import Field as PydanticField

#: An id on the wire is text. The columns are uuid since C8, and Django hands back
#: ``uuid.UUID`` - which pydantic will not coerce to ``str`` on its own; this does.
IdStr = Annotated[str, BeforeValidator(lambda v: str(v) if v is not None else v)]
IdStrOrNone = Annotated[str | None, BeforeValidator(lambda v: str(v) if v is not None else v)]

# ---------------------------------------------------------------------------
# Generic
# ---------------------------------------------------------------------------


class MessageOut(Schema):
    message: str


class ErrorOut(Schema):
    """The shared error format (``core.exceptions.error_body``, 2026-12-25); ``detail`` is the same
    sentence, sent for one release while live's old web reads only it."""

    error: str
    detail: str


class ExpectedFilesIn(Schema):
    """The files a save is about to upload, by name (bills/services/expected_files.py)."""

    names: list[Annotated[str, StringConstraints(min_length=1, max_length=255)]] = PydanticField(
        min_length=1, max_length=20
    )


class MissingAttachmentsOut(Schema):
    """A bill missing attachments, for the pop-up: its id and Payment No."""

    id: IdStr
    reference: str


class DuplicateBillOut(Schema):
    id: IdStr
    reference: str
    contact: str
    amount: Decimal
    invoice_date: date | None


class DuplicateBillsOut(Schema):
    """A save asked about first: another bill has the same date, supplier and amount (DUP1)."""

    error: str
    detail: str  # the same sentence, for one release (ErrorOut)
    duplicates: list[DuplicateBillOut] = []


class RestoredContactOut(Schema):
    id: str
    name: str


class SuggestedReferenceOut(Schema):
    reference: str


# ---------------------------------------------------------------------------
# Line Items
# ---------------------------------------------------------------------------


class LineItemIn(Schema):
    description: str = ""
    quantity: Decimal = Decimal("1")
    unit_amount: Decimal = Decimal("0")
    line_amount: Decimal = Decimal("0")
    account_code: str = ""
    account_name: str = ""
    tax_type: str = ""
    sort_order: int = 0
    note: str = ""


class LineItemOut(Schema):
    id: IdStr
    description: str
    quantity: Decimal
    unit_amount: Decimal
    line_amount: Decimal
    #: The line's account in the chart now (a merged one's kept account); None for a line with none.
    account_id: IdStr | None = None
    account_code: str
    account_name: str
    tax_type: str
    sort_order: int
    note: str
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


class AttachmentOut(Schema):
    id: IdStr
    original_name: str
    mime_type: str
    file_size: int
    file_extension: str
    storage_provider: str
    created_at: datetime
    download_url: str = ""


class BillAttachmentOut(Schema):
    id: IdStr
    attachment: AttachmentOut
    attachment_role: str
    sort_order: int
    note: str
    created_at: datetime


class PaymentAttachmentOut(Schema):
    id: IdStr
    attachment: AttachmentOut
    attachment_role: str
    sort_order: int
    note: str
    created_at: datetime


# ---------------------------------------------------------------------------
# Bills
# ---------------------------------------------------------------------------


class BillCreateIn(Schema):
    contact: str = ""
    xero_contact_id: str = ""
    description: str = ""
    amount: Decimal = Decimal("0")
    due_date: date | None = None
    invoice_date: date | None = None
    reference: str = ""
    currency_code: str = ""  # ignored: the server uses the entity's currency
    xero_account_code: str = ""
    line_items: list[LineItemIn] = []
    # DUP1 (owner's decisions doc, 2026-11-19): save it though it repeats another bill
    confirm_duplicate: bool = False
    # how an AI-read amount in another currency was converted - the six fx.COLUMNS, checked
    # against the amount (owner, 2026-11-19); absent = none
    exchange: dict[str, str] | None = None
    # the invoice reader's signed supplier name, added as the bill's supplier when no
    # xero_contact_id is chosen (the user, 2026-11-23; bill_service.take_reader_contact)
    new_contact_token: str = ""
    # the invoice reader's read the bill was filled from (the user, 2026-12-23: what the AI
    # answered is kept beside what is submitted; bill_service.keep_reading)
    ai_read_id: UUID | None = None


class BillDraftIn(Schema):
    contact: str | None = None
    xero_contact_id: str | None = None
    description: str | None = None
    amount: Decimal | None = None
    due_date: date | None = None
    invoice_date: date | None = None
    reference: str | None = None
    currency_code: str | None = None  # ignored: the server uses the entity's currency
    xero_account_code: str | None = None
    line_items: list[LineItemIn] | None = None
    # DUP1 (owner's decisions doc, 2026-11-19): save it though it repeats another bill
    confirm_duplicate: bool = False
    # a converted amount's six details; absent with a changed amount clears the bill's
    exchange: dict[str, str] | None = None
    # the invoice reader's signed supplier name (bill_service.take_reader_contact)
    new_contact_token: str = ""
    # the invoice reader's read (bill_service.keep_reading)
    ai_read_id: UUID | None = None


class ReturnBillIn(Schema):
    status: str  # "payment_requested" → transition to returned | "returned" → back to submitted | "void" → void


class BillUpdateIn(Schema):
    contact: str | None = None
    xero_contact_id: str | None = None
    description: str | None = None
    amount: Decimal | None = None
    status: str | None = None
    due_date: date | None = None
    invoice_date: date | None = None
    reference: str | None = None
    currency_code: str | None = None  # ignored: the server uses the entity's currency
    xero_account_code: str | None = None
    line_items: list[LineItemIn] | None = None
    # DUP1 (owner's decisions doc, 2026-11-19): save it though it repeats another bill
    confirm_duplicate: bool = False
    # a converted amount's six details; absent with a changed amount clears the bill's
    exchange: dict[str, str] | None = None
    # the invoice reader's signed supplier name (bill_service.take_reader_contact)
    new_contact_token: str = ""
    # the invoice reader's read (bill_service.keep_reading)
    ai_read_id: UUID | None = None


class BillOut(Schema):
    id: IdStr
    entity_id: IdStr
    contact: str
    xero_contact_id: str
    status: str
    amount: Decimal
    amount_due: Decimal
    description: str
    due_date: date | None
    invoice_date: date | None
    reference: str
    currency_code: str
    xero_account_code: str
    published: str
    uploaded_by: IdStrOrNone = None  # NULL for an unattended (system) write
    created_at: datetime
    updated_at: datetime
    attachments: list[BillAttachmentOut] = []
    line_items: list[LineItemOut] = []
    # a published bill's files with no Xero file id (2026-12-24: "Published, but 1 attachment
    # didn't upload" + Upload again); 0 when not published
    xero_files_missing: int = 0
    publishing: bool = False
    publish_refused_reason: str | None = None
    #: an invoice in the company's current Xero organisation (2026-12-25): the web offers Republish
    in_xero: bool = False
    #: the supplier is archived in Xero (its copy reads ARCHIVED): change it before publish (2026-12-29)
    contact_archived_in_xero: bool = False


class PublishedBillOut(BillOut):
    """A published bill, with the supplier the publish restored first, if any (the owner, 2026-12-02)."""

    restored_contacts: list[RestoredContactOut] = []


class PublishManyIn(Schema):
    """Bulk Publish (Step 2, 2026-12-24): the bills to publish, in one request."""

    bill_ids: list[UUID] = PydanticField(min_length=1, max_length=200)


class PublishRefusedOut(Schema):
    """One bill a bulk publish did not publish: the API's sentence and the status a publish of it alone
    would have answered; ``busy`` - Xero was busy, send it again after ``Retry-After``; ``code`` and
    ``contact`` - its supplier is archived in Xero (``contact_archived``)."""

    id: str
    detail: str
    status: int
    busy: bool = False
    code: str | None = None
    contact: RestoredContactOut | None = None


class PublishQueuedOut(Schema):
    """Bulk publish in the background (2026-12-24): the bills queued for the job, and those refused at
    the door (not found, a draft, already publishing)."""

    queued: list[str]
    failed: list[PublishRefusedOut] = []


class PublishManyOut(Schema):
    published: list[str]
    restored_contacts: list[RestoredContactOut] = []
    failed: list[PublishRefusedOut] = []
    #: bills whose files are still going to Xero in the background
    files_uploading: int = 0


class BillListOut(Schema):
    id: IdStr
    entity_id: IdStr
    contact: str
    status: str
    amount: Decimal
    amount_due: Decimal
    description: str
    due_date: date | None
    invoice_date: date | None
    reference: str
    currency_code: str
    xero_account_code: str
    published: str
    created_at: datetime
    uploaded_by: IdStrOrNone = None  # NULL for an unattended (system) write
    paid_at: date | None
    #: bulk publish in the background (2026-12-24): queued and not done yet, or why the job refused it
    publishing: bool = False
    publish_refused_reason: str | None = None
    #: an invoice in the company's current Xero organisation (2026-12-25): the web offers Republish
    in_xero: bool = False


class BillExportIn(Schema):
    """``POST /bills/export.csv``: the ids of the bills the list shows - the ticked ones, or every
    bill the filters leave (``services/bill_csv.py``)."""

    ids: list[str]


class BillFilterQuery(Schema):
    status: str | None = None
    contact: str | None = None
    search: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    date_field: str | None = None  # "invoice_date" | "created_at"
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    sort_by: str = "-created_at"
    page: int = 1
    page_size: int = 20


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------


class PaymentCreateIn(Schema):
    payment_date: date | None = None
    amount: Decimal = Decimal("0")
    currency_code: str = ""  # ignored: the server uses the bill's currency
    payment_method: str = ""
    payment_status: str = "completed"
    reference_no: str = ""
    note: str = ""
    xero_payment_id: str = ""


class PaymentUpdateIn(Schema):
    payment_date: date | None = None
    amount: Decimal | None = None
    currency_code: str | None = None  # ignored: the server uses the bill's currency
    payment_method: str | None = None
    payment_status: str | None = None
    reference_no: str | None = None
    note: str | None = None
    xero_payment_id: str | None = None


class PaymentOut(Schema):
    id: IdStr
    bill_id: IdStr
    payment_date: date | None
    amount: Decimal
    currency_code: str
    payment_method: str
    payment_status: str
    reference_no: str
    note: str
    xero_payment_id: str
    created_by: IdStrOrNone = None  # NULL for an unattended (system) write
    created_at: datetime
    updated_at: datetime
    attachments: list[PaymentAttachmentOut] = []


class PaymentListOut(Schema):
    id: IdStr
    bill_id: IdStr
    bill_reference: str = ""
    bill_status: str = ""
    payment_date: date | None
    amount: Decimal
    payment_method: str
    payment_status: str
    reference_no: str
    created_by: IdStrOrNone = None  # NULL for an unattended (system) write
    created_by_name: str = ""
    created_at: datetime


class PaymentListResponse(Schema):
    paid_total: Decimal
    payments: list[PaymentListOut]


class BankSlipsIn(Schema):
    """``POST /bills/bank-slips/``: the bills on the list's screen (1 to 100). A missing ``ids`` is
    none, so it gets the route's own sentence (TESTING 2026-12-29)."""

    ids: list[str] = []


class BankSlipPaymentOut(PaymentListOut):
    """A bill's payment as the payments list gives it, with its files."""

    attachments: list[PaymentAttachmentOut]


class BankSlipBillOut(Schema):
    bill_id: IdStr
    payments: list[BankSlipPaymentOut]


class BankSlipsOut(Schema):
    bills: list[BankSlipBillOut]


class PaymentFilterQuery(Schema):
    payment_status: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    sort_by: str = "-payment_date"
    page: int = 1
    page_size: int = 20


# ---------------------------------------------------------------------------
# Entity Functions
# ---------------------------------------------------------------------------


class EntityFunctionOut(Schema):
    id: UUID
    function_code: str
    function_name: str
    description: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Entity Function Maps
# ---------------------------------------------------------------------------


class EntityFunctionMapOut(Schema):
    entity_id: UUID
    entity_function_id: UUID
    is_enabled: bool
    enabled_at: datetime | None
    disabled_at: datetime | None
    settings_json: dict | None
    created_by: UUID | None
    created_at: datetime
    updated_at: datetime


class EntityFunctionNameOut(Schema):
    function_name: str


# ---------------------------------------------------------------------------
# Entity Bill Account Xero
# ---------------------------------------------------------------------------


class EntityBillAccountXeroCreateIn(Schema):
    account_code: str
    account_name: str = ""
    account_type: str = ""
    is_active: bool = True
    is_deleted: bool = False
    xero_account_id: str = ""
    sort_order: int = 0


class EntityBillAccountXeroUpdateIn(Schema):
    account_code: str | None = None
    account_name: str | None = None
    account_type: str | None = None
    is_active: bool | None = None
    is_deleted: bool | None = None
    xero_account_id: str | None = None
    sort_order: int | None = None


class EntityBillAccountXeroOut(Schema):
    id: IdStr
    entity_id: IdStr
    account_code: str
    account_name: str
    account_type: str
    is_active: bool
    is_deleted: bool
    xero_account_id: str
    sort_order: int
    created_by: IdStrOrNone = None  # NULL for an unattended (system) write
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Entity Bill Contacts (from xero_contact_sync, managed by Flask)
# ---------------------------------------------------------------------------


class EntityBillContactOut(Schema):
    id: IdStr
    entity_id: IdStr
    xero_contact_id: str
    xero_org_id: str | None = None
    name: str
    category: str | None = None
    # the add's answer only: made / found / xero / back (Jayden, 2026-12-23) - the list leaves it out
    how: str | None = None


class EntityBillContactCreateIn(Schema):
    name: str


# ---------------------------------------------------------------------------
# Currency Info
# ---------------------------------------------------------------------------


class CurrencyInfoCreateIn(Schema):
    currency_code: str
    currency_name: str
    symbol: str = ""
    decimal_places: int = 2
    is_active: bool = True


class CurrencyInfoUpdateIn(Schema):
    currency_code: str | None = None
    currency_name: str | None = None
    symbol: str | None = None
    decimal_places: int | None = None
    is_active: bool | None = None


class CurrencyInfoOut(Schema):
    id: UUID
    currency_code: str
    currency_name: str
    symbol: str
    decimal_places: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Entity Bill Currency
# ---------------------------------------------------------------------------


class EntityBillCurrencyCreateIn(Schema):
    currency_info_id: str
    is_default: bool = False
    is_enabled: bool = True
    sort_order: int = 0


class EntityBillCurrencyUpdateIn(Schema):
    is_default: bool | None = None
    is_enabled: bool | None = None
    sort_order: int | None = None


class EntityBillCurrencyOut(Schema):
    id: IdStr
    entity_id: IdStr
    currency_info_id: UUID
    is_default: bool
    is_enabled: bool
    sort_order: int
    created_by: IdStrOrNone = None  # NULL for an unattended (system) write
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Xero Bill Sync
# ---------------------------------------------------------------------------


class XeroBillSyncLineOut(Schema):
    id: IdStr
    bill_line_item_id: str | None
    description: str
    quantity: Decimal
    unit_amount: Decimal
    line_amount: Decimal
    account_code: str
    tax_type: str
    sort_order: int
    response_line_item_id: str
    response_account_id: str
    response_tax_amount: Decimal | None
    created_at: datetime


class XeroBillSyncPayloadOut(Schema):
    id: IdStr
    request_json: dict | None
    response_json: dict | None
    request_headers: dict | None
    response_headers: dict | None
    created_at: datetime
    updated_at: datetime


class XeroBillResponseLineOut(Schema):
    id: IdStr
    xero_line_item_id: str
    description: str
    quantity: Decimal
    unit_amount: Decimal
    line_amount: Decimal
    tax_type: str
    tax_amount: Decimal
    account_code: str
    account_id: str
    validation_errors: dict | None
    created_at: datetime


class XeroBillSyncOut(Schema):
    id: IdStr
    bill_id: IdStr
    sync_direction: str
    sync_type: str
    sync_status: str
    request_type: str
    request_status: str
    request_contact_id: str
    request_invoice_number: str
    request_reference: str
    request_invoice_date: date | None
    request_due_date: date | None
    response_invoice_id: str
    response_invoice_number: str
    response_status: str
    response_amount_due: Decimal | None
    response_amount_paid: Decimal | None
    response_total: Decimal | None
    response_currency_code: str
    xero_response_id: str
    xero_provider_name: str
    xero_datetime_utc: str
    http_status_code: int | None
    idempotency_key: str
    retry_count: int
    last_retry_at: datetime | None
    has_errors: bool
    error_message: str
    requested_by: IdStrOrNone = None  # NULL for an unattended (system) write
    requested_at: datetime | None
    responded_at: datetime | None
    created_at: datetime
    updated_at: datetime
    sync_lines: list[XeroBillSyncLineOut] = []
    payload: XeroBillSyncPayloadOut | None = None
    response_lines: list[XeroBillResponseLineOut] = []


class XeroBillSyncListOut(Schema):
    id: IdStr
    bill_id: IdStr
    sync_direction: str
    sync_type: str
    sync_status: str
    has_errors: bool
    http_status_code: int | None
    created_at: datetime


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


class AuditOut(Schema):
    id: IdStr
    bill_id: IdStr
    action: str
    detail: str
    date: datetime
    user_id: IdStrOrNone = None  # NULL for an unattended (system) write
    user_name: str = ""
    user_email: str = ""


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------


class ProfileOut(Schema):
    id: IdStr
    email: str
    first_name: str
    last_name: str
    username: str
    is_view_only: bool = False
    member_entity_ids: list[str] = []
