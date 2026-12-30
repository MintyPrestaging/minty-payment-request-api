# Publishing a bill to Xero

A submitted payment request becomes an **ACCPAY invoice** in the company's Xero
organisation, with its attachments. Code: `bills/services/xero_publish_service.py`,
`bills/api.py::publish_bill_endpoint` (`POST /api/bills/{id}/publish/`, elevated roles),
the sync tables `xero_bill_sync`, `xero_bill_sync_line`, `xero_bill_sync_payload`,
`xero_bill_response_line` (`GET /api/bills/{id}/xero-syncs[/{sync_id}]` reads them), the
token side in [authentication.md](authentication.md).

## The flow (`publish_bill_to_xero`)

0. **Not a draft** (the user, 2026-12-24) — a bill whose `status` is `draft` was never submitted,
   so it is never an invoice in Xero: `POST /api/v1/bills/{id}/publish/` answers **409** "Submit
   this payment request before publishing it to Xero." (`DRAFT_NOT_SUBMITTED`) before the token, the
   books' checks or any Xero call, and the bulk publish lists it under `failed` with the same 409.
   Found on prestaging: `MBIXER-121845241226`, saved as a draft, went to Xero through the bulk
   publish (`test_publish_refuses_draft.py`).
1. **Token** — the connector's stored access token if unexpired, else Minty's internal
   token service; without one the endpoint returns *reconnect required*. A bill with no
   undeleted attachment is refused here too, before any Xero call: "Add the invoice
   attachment to publish this payment request." (owner, 2026-10-27).
2. **Which sync to build on** — `_select_successful_sync(bill, xero_org_id)` picks the
   last successful sync **for this organisation**: the org is read from the stored request
   headers (`xero_bill_sync_payload.request_headers["Xero-Tenant-Id"]`; an unrecorded org
   counts as a match on purpose). A sync that belongs to a *different* organisation — the
   company was reconnected elsewhere — is not republished against; the bill is reset for
   the new org (`_reset_for_new_org`) and published afresh. Otherwise a second publish
   into the same org would duplicate the invoice.
3. **Contact heal** — a bill saved without `xero_contact_id` gets it from the cached
   contact with the same name (case, spaces and punctuation ignored); a Minty-only supplier is found in
   Xero by name or made there as a supplier first (`xero_contact_for`, owner's decisions doc C1,
   2026-11-19).
4. **Currency and lock dates** — before anything is sent (2026-11-24), the company must have a
   currency (`require_entity_currency_code`, else 422 "Your entity has no currency set…") and
   one `GET /Organisation` (`_read_organisation`) is read for both:
   - its `BaseCurrency` must be the company's, else 422 "Xero uses USD for Acme Ltd, but this
     entity uses HKD in Minty, so nothing was sent. Disconnect Xero in Settings, change the
     entity's currency to USD, then connect again." (`CURRENCY_MISMATCH`; Xero can't change its
     base currency, so the sentence points at Minty's). Xero not answering, or no base currency
     in its answer, only logs - the invoice names its currency, so Xero itself refuses one its
     organisation doesn't use;
   - its period and end-of-year locks (`_lock_dates_of`; `fetch_lock_dates` reads them alone): a
     bill dated on or before either is sent as `DRAFT` (Xero refuses to AUTHORISE into a locked
     period), otherwise `AUTHORISED`.
5. **First publish** — `PUT /Invoices` with the payload from `_build_xero_invoice_payload`
   (contact, dates, reference, the line with its account code, and `CurrencyCode` - the
   company's, never the bill's stored code; until 2026-11-24 no currency was sent and Xero booked
   the amount in the organisation's own currency), each sync row
   carrying a fresh idempotency key; **republish** — `POST /Invoices/{InvoiceID}` to update
   in place, except when an AUTHORISED invoice must become DRAFT (the date moved into a
   locked period): then the old one is voided and a new one created. The request, headers
   (the `Authorization` stripped), response and response lines are stored on the sync row;
   `http_status_code`, `sync_status` (`success` / `failed`), `error_message`. A refusal is
   422 "Xero rejected the invoice: <Xero's words>", except one naming the currency
   (`XERO_CURRENCY`: "Xero doesn't use this entity's currency. Disconnect Xero in Settings,
   change the entity's currency to your Xero organisation's, then connect again."), or one naming
   an account code (below).
5a. **A republish Xero refuses is read back** (2026-12-24, Petty Cash's rule brought here; the
   bill page only): on a 400/404 to the update (or to the void before a new DRAFT) Minty reads
   `GET /Invoices/{id}` (`_after_refusal`, `_read_invoice`):
   - **paid in Xero** (`AmountPaid`/`AmountCredited`/`Payments`) **and unchanged** in Minty
     (`_same_invoice`: supplier, dates, numbers, currency, each line's description, account, tax and
     amount) - published as it is, a sync row recorded from Xero's copy and the audit "… is already
     in Xero as it is"; **paid and changed** - **409** `{"error": XERO_PAID, "code": "xero_paid"}`
     (Minty's sentence, never Xero's "not of valid status for modification");
   - **deleted or voided** (404, `DELETED`, `VOIDED`) - **409** `code` `xero_deleted`
     (`XERO_DELETED`); nothing is made again unasked (the old record stays). The bill page's
     **Republish** sends `{"recreate": true}` (the only other body accepted besides none and `{}`;
     anything else is 422, `BAD_PUBLISH_BODY`) and the bill is made again **once**: Xero is first
     asked for a live copy this bill already made (`find_live_bill`: by its invoice number, or
     without one by its supplier, day and total) and that copy is adopted; Xero not saying is
     `NOT_CHECKED`, nothing sent. A void refused because the bill is gone already asks the same way;
   - unpaid, here, changed, "not of valid status" - 422 `XERO_NOT_CHANGEABLE`; Xero not answering the
     read keeps Xero's own words.
   A first publish whose last create got no answer (`unanswered`) is looked for the same way before
   it is sent (`bills/tests/test_xero_republish_paid_deleted.py`).
6. **Attachments** — every bill attachment goes to the invoice through the **Files API**
   as a full replace (the previous FileIds are deleted first, then re-uploaded and
   associated); a payment's bank slips the same way ([payments.md](payments.md)).
7. On success `bill.published = published`, an audit line `published_to_xero`
   ("Published…" on the first, "Republished…" after), and the endpoint **re-reads the
   sync row** before answering 200 — a service that returned without a success row is a
   422 with the sync's error.

The Minty side of the same organisation (the petty-cash report's bank transactions) is
`Minty/docs/features/xero-integration.md`; the two never touch each other's objects.

## Xero's rate limit (2026-12-23)

Every call to Xero goes through `bills/services/xero_http.py` `send` (`minty_shared.ratelimit`):
a 429 is sent again after Xero's `Retry-After` when the wait is 3 s or less (once) - the publish
runs inside the request, so it never sits out a longer limit; the daily limit never. Still
refused, the publish answers **503** "Xero is busy just now. Wait a minute, then publish again."
(`XERO_BUSY`; the invoice create, update, void and recreate, and the supplier check) - never
"Xero rejected the invoice:" with a 429's empty body after the colon (2026-12-21). A supplier
search or create Xero refuses for it reads the same sentence.

**Files Xero is busy for** (2026-12-23: 9 of LOVE AND PEACE's bills went into Xero without their
files): a file whose upload or association Xero still refuses with 429 is handed to a background
thread (`_resend_attachments_later` -> `_resend_attachments`) once the publish has answered. It
waits as long as Xero says (`ratelimit.patient`: up to 60 s a wait, 180 s in all), uploads and
associates the file - or only associates it when Xero already took it (`XeroBusy.file_id`) - and
stores the FileId on its row. A row a later publish has sent meanwhile, or deleted, is left alone.
A file still refused stays unsent: an ERROR line and a `job_error` row (`xero_attachment_resend`);
the next publish of the bill sends every file again (full replace). Any other refusal (a bad file)
is not sent again. Bankslips are not re-sent: a busy one is logged and stays unsent.

**One budget per organisation (2026-12-24, minty-shared-py v0.43):** each call also takes its turn
in the organisation's budget, shared with Petty Cash's publish and accounts-api's sync
(`minty_shared.django.xero_gate`, the table `xero_rate_budget`: about 50 calls a minute and 4 at
once per organisation, below Xero's 60 and 5, on the gate's own connection). A call held back too
long reads as Xero's 429 with `Retry-After` of at least 5 s. Every 503 `XERO_BUSY` now carries a
**`Retry-After`** header (Xero's wait, else 20 s, `RETRY_AFTER_SECONDS`) so the web can publish the
bill again by itself. `MINTY_XERO_GATE` is required (True in `config/settings.py`, False in
`config/settings_test.py`).

**No duplicate invoice (2026-12-24):**
- One publish of a bill at a time: a session advisory lock `xero-publish:<bill>` (try only,
  Postgres only); a second answers **409** "This payment request is being published already."
- The invoice create, the recreate-as-DRAFT and the update send an `Idempotency-Key` (Xero keeps
  the answer for a repeated key). The key is the last sync's of the same type when that one FAILED
  without Xero's answer (no status, or 5xx) and sent the same payload; otherwise a new uuid. The
  void sends `void-<invoice id>`. Supplier creation sends none: Xero refuses a second contact of a
  name, and `xero_contact_for` searches Xero first.

**Reading a file from the bucket (2026-12-30):** `_download_from_s3` (the publish, Upload again and
the bank slips) reads a file again after a failure - a read timeout, a dropped connection - 3 tries,
1 s then 3 s apart (`BUCKET_PAUSES`, as Petty Cash's receipts); a file the bucket does not have
(`NoSuchKey`) is not asked for again. A read that still fails answers None (logged) and never raises:
the file is left missing (counted below) instead of the publish answering 500 after the invoice is
already in Xero (Dine at Venus 2, 30 Dec: a B2 read timeout escaped the old `ClientError`-only catch).

**Files missing in Xero (2026-12-24):** the bill's answer carries `xero_files_missing` - active,
non-duplicate attachments of a published bill with no Xero file id. **`POST
/api/v1/bills/{bill_id}/xero/attachments/`** ("Upload again", the publish's permission) lists the
invoice's files in Xero first; a missing file whose slot name (`<invoice number>_PAYMENTREQUEST[_n]`,
the publish's order) Xero already has, and that no other row holds, is only recorded; otherwise it
is uploaded and associated. It never deletes and never sends the invoice again (a paid bill keeps
its invoice). 200 with the bill, 409 not published / being published, 422, 503 `Retry-After` when
Xero is busy. An audit line names the files.

**The repair, `python manage.py upload_missing_xero_files` (2026-12-24; NOT run yet - after the next
release, on the owner's yes):** the published bills whose files never reached Xero before Upload
again existed (73 bills / 91 files on production by 23 Dec; the list keeps growing until the
release, so it is found when the command runs). Without `--apply` it only lists them, by company
and Payment No. with the invoice number and the count: no Xero call, nothing written. `--entity <id>`
(repeatable) narrows it. `--apply` runs Upload again's logic on each (an audit row with no user - a
system action), waiting out Xero's limit (`ratelimit.patient`) inside the organisation's budget. A
company not connected to Xero is listed and skipped; one whose connection Xero refuses is skipped
from that bill on. It ends in an error naming every file still not in Xero. On the 21 Dec copy
(`production-backup`): 41 bills / 41 files to send, and one disconnected company with 27 more.
Tests: `test_upload_missing_command.py`.

## Bulk publish in the background (2026-12-24)

**`POST /api/v1/bills/publish/`** `{"bill_ids": [...]}` (1-200 uuids; the publish's permission) answers
**202 at once** `{queued: [ids], failed: [{id, detail, status}]}` (`bills/services/publish_queue.py`):
each bill is checked at the door - not this company's 404, a draft 409, one already publishing (queued,
or a single publish holding its lock) 409 "This payment request is being published already." - and the
rest are queued for a job on a server thread (`run_job`, `ratelimit.patient`), so the person can leave
the page. The job runs `publish_bills` below, sends the bills Xero stayed busy for again
(`RETRY_AFTER_SECONDS` apart, `ROUNDS` = 3 tries, then refused with Xero's busy sentence), and writes
every refusal on its bill. No Xero sign-in still refuses the whole request (422); a sign-in lost
before the job runs refuses each bill with the reconnect sentence. A job that breaks records a
`job_error` and refuses what it didn't finish.

- **State, no schema change:** the bill's audit (free text in `bill_audit.action`, as
  `expected_files`): `publish_queued` at the door, `publish_refused` (Minty's sentence) from the job,
  and the outcome rows `published_to_xero` already writes. A bill is publishing while the newest of
  these is `publish_queued` and younger than `STALE` (10 min); older, the server was restarted under it
  (a deploy) and it reads "The publish was interrupted. Publish it again."
- **What the list and the bill read:** `publishing: bool` and `publish_refused_reason` (only while not
  published) on `GET /bills/` (one annotated query, `with_publish_state`) and on the bill's detail.
- **`in_xero: bool`** on the bill and each list row (2026-12-25, `bills_in_xero`, one query a list): a
  successful publish into the company's current Xero organisation exists - the sync a republish would
  update (`_select_successful_sync`; a sync with no recorded organisation counts). A bill Xero refused
  afterwards (paid or deleted there: 409 `xero_paid` / `xero_deleted`) reads `published = failed` but
  stays `in_xero`, so the web offers Republish, not Publish.
- A single publish (`POST /bills/{id}/publish/`) of a queued bill answers 409 with the same sentence;
  single publish stays synchronous.
- Tests: `test_publish_queue.py`.

### What the job does for each run (`publish_bills`)

`bills/services/xero_bulk_publish.py` `publish_bills` answers each bill's outcome:
`{published, restored_contacts, failed: [{id, detail, status, busy?, code?, contact?}],
files_uploading}` (`busy: true`: Xero was busy, the job sends those again). `status` is what a publish of that bill alone would have answered (404 not this company's,
409 a draft (never submitted, checked first) / being published / supplier archived in Xero (`code: contact_archived`) / name clash, 422 a
refusal, 503 busy or unreachable). No Xero sign-in refuses the whole request (422), as a single
publish does. What it does, for 20 new bills with about one file each about 26 Xero calls instead of
about 125:

- each bill takes its `xero-publish:<bill>` lock and passes `publish_refusal`, as a single publish;
- the organisation is read once (currency check, lock dates), and every supplier is checked in one
  `GET /Contacts?IDs=...&includeArchived=true` (`contact_service.xero_contacts_by_id`, 40 ids a
  call); a supplier archived there, or left out, is asked for by id as before (it names a merge's
  kept contact) - `restore_bill_contact(..., known=)`;
- a republish (the bill is in this organisation's Xero already) goes on its own, as before
  (`_update_bill_to_xero`, its files sent at once);
- the new invoices go 50 at a time (`BATCH_SIZE`) in one `PUT /Invoices?summarizeErrors=false` with
  one `Idempotency-Key`: Xero answers 200 with each invoice made or refused
  (`StatusAttributeString`/`ValidationErrors`), matched to its bill by invoice number (else by
  order). Each bill keeps its own sync row and payload row, as a single publish writes them (its
  `request_headers` name the organisation, `Xero-Tenant-Id`, so after a move to another organisation
  the bill reads as not in Xero and a Republish creates it fresh - TESTING 2026-12-25; bulk rows written
  before that have no organisation and count as the current one); a
  refused one reads `Publish failed: <Xero's words>` in its history. A whole batch refused (429 after
  the waits, another status, no answer) refuses each of its bills with that reason;
- **never twice:** a bill whose last create got no answer from Xero (no status or 5xx) is looked for
  first in one `GET /Invoices?InvoiceNumbers=...` (40 a call) and, when Xero holds a bill of that
  number for the same supplier not voided or deleted, adopted (a SUCCESS sync row from Xero's
  invoice, history "found in Xero: the last try's answer was lost") instead of sent. If that lookup
  fails, those bills are not sent ("Xero didn't say whether it has this payment request already").
  A bill without an invoice number is looked for by its supplier, day and total
  (`svc.find_live_bill`, 2026-12-24) - before, it was sent again blind;
- **a deleted bill is never made again here** (2026-12-24): a republish of a bill deleted or voided
  in Xero fails with `XERO_DELETED` ("… Republish it from its page to put it back"), and one paid in
  Xero and changed with `XERO_PAID` (each `failed` entry carries the `code`); only the bill page's
  Republish makes a deleted bill again;
- the new invoices' files and bank slips go after the answer, on a background thread
  (`send_files`, `ratelimit.patient`), bill by bill under its lock (a bill being published again
  meanwhile is left to that publish), without the file list and deletes a new invoice doesn't need
  (`_upload_bill_attachments_to_xero(fresh=True)`; a single first publish skips them too). A file
  still not in Xero shows "Upload again" on the bill.
- **One call per file on a new invoice (2026-12-24):** `PUT /Invoices/{id}/Attachments/{FileName}`
  with the raw bytes (`_attach_to_new_invoice`) - TESTING's check on the demo company found its
  `AttachmentID` IS the Files API FileId (`GET Files/{id}` 200, listed in the invoice's associations),
  and 3 MB and 5 MB PDFs accepted. The id is kept as before (`xero_attachment_id`). The same name sent
  again replaces the file there (and deletes the old one), so only the publish's unique slot names go
  (`{invoice}_PAYMENTREQUEST[_n].ext`). Refused (any status but 429), the Files API's upload +
  associate as before; 429 sends the file again in the background. Republish, Upload again and the
  repair command keep the Files API. 20 new bills with about one file each: about 26 Xero calls.

Xero's docs (its OpenAPI spec, 2026-12-24) confirm `summarizeErrors` and `Idempotency-Key` (128
characters at most); they are silent on the batch size (Xero's guidance is about 50). Checked on the
demo company (TESTING, 2026-12-24): batches of 29 and 6 with refusals, each refusal on its own bill.
**Not yet tried there:** a full batch of 50 and a resend with the same key.

A 429's empty body now reads "Xero's rate limit: too many calls for this organisation just now
(429)." on the sync row and in the history (`XERO_RATE_LIMITED`; TESTING on dev-*, 2026-12-24 saw
an empty error and "Publish failed: "). Tests: `test_xero_bulk_publish.py`,
`test_xero_rate_limit.py`.

## Chart of accounts and contacts

Minty syncs `entity_bill_account_xero` (the account-code picker) and `xero_contact_sync`
when a company connects; this service asks for a refresh through accounts-api's one sync
(`xero_sync.py`, `POST /api/internal/xero/sync`; see entity-configuration.md - failures are
logged, never raised). `GET /api/entity-bill-contacts/` returns the dropdown's contacts
with the same matching rules Minty uses (`contact_service.py`), `POST` creates a contact
in Xero and caches it.

## Tests

`bills/tests/test_xero_publish.py`, `test_xero_publish_org_switch.py`,
`test_xero_publish_contact_fallback.py`, `test_xero_publish_bankslip.py`,
`test_xero_token_service.py`, `test_xero_rate_limit.py` (Xero's 429: waits, busy, files sent again), `test_xero_publish_safety.py` (the key reused or new, the lock's 409, `Retry-After`, missing files counted and uploaded again), `test_contact_*.py`; for real, against a Demo Company,
`minty-payment-request-web/e2e/04_xero_publish.spec.ts` with `E2E_XERO=1`.

## An archived supplier at publish; an account gone from Xero (the owner, 2026-12-02; the user, 2026-12-11; A3, 2026-11-19)

- Before the publish (`bills/api.py`, `contact_service.restore_bill_contact`) the bill's supplier is made
  usable, replacing the decisions doc's C4 question (the owner, 2026-12-02 - Minty contacts work like
  Xero's: archived, never deleted):
  - archived in Minty only (`record_status`) -> active again, and the publish goes on; the answer is the
    bill plus `restored_contacts: [{id, name}]` (`PublishedBillOut`); the web says "Restored <name> to publish.";
  - linked to Xero, asked of Xero (`GET /Contacts/{id}`): merged in Xero -> relinked through accounts-api
    (no prompt, as before);
  - **Not picked for a bill (2026-12-30, as Petty Cash's line; TESTING 2026-12-29 found Petty Cash's line edit taking one):** a new bill (`POST /bills/`, `/bills/draft/`) or a bill moved onto a supplier archived in Xero (`PUT /bills/{id}`, `/{id}/draft`) is refused 422 "<Name> is archived in Xero. Pick another supplier, or restore it in Xero first." (`bill_service.refuse_archived_pick`); a bill already on it still saves its other details. The AI reader's pick is not checked there, as in Petty Cash.
  - **archived in Xero, no merge -> refused (the user, 2026-12-11; replaces the owner's 2026-12-02 "publish
    restores it in Xero")**: 409 `{detail, code: "contact_archived", contact: {id, name}}`
    (`ContactArchivedInXero`, rendered in `core/exceptions.py`), detail = "<Name> is archived in Xero, so
    this wasn't published. Restore it in Xero, or pick another contact, then publish again." Nothing is
    sent, Xero is not written (Minty never sets a contact's status in Xero - `set_contact_status` is gone)
    and nothing changes in Minty, even for a supplier archived in Minty too. The web shows a one-button
    dialog; bulk publish names it in its one summary toast.
  - A supplier with no Xero link (made offline) is put in Xero first (`xero_contact_for(..., publishing=)`):
    Xero's active contact of the name, else a new one - but when the live search (`_search_xero`, no extra
    call) finds only an ARCHIVED contact of that name, the same `contact_archived` refusal, never a second
    contact (Xero would refuse the name). **When Xero answers with a contact the company already holds
    as another row** (Xero gives its existing contact for a name it has, 2026-12-24 - Lazy Sunday's 500
    `uq_xcs_entity_contact`), the bill moves to that row (`contact_id`, its name) and publishes with its
    ContactID; the supplier made in Minty is left as it is, never given the same Xero id twice
    (`test_xero_publish_contact_fallback.py`).
  - Refused too, nothing sent and nothing changed in Minty: another active supplier has the Minty-archived
    one's name -> 409 "<Name> is archived and another contact has its name. Merge them in Settings, then
    publish."; Xero doesn't answer -> 503.
- The C4 map-now endpoints (`GET /entity-bill-contacts/xero/`, `POST /entity-bill-contacts/{id}/xero-link/`)
  and the 409 `archived_contacts` are gone (2026-12-02).
- A3: `books.stale_matches` refuses an account archived or removed in Xero, and a line saved by code alone after its account left
  Xero (no `account_id`) is held too.
- **An account that left Xero after the last sync (2026-12-11, Rebecca Company Limited's 461):**
  `stale_matches` reads Minty's copy (`xero_account`), which changes only when accounts-api's sync runs,
  so such a bill reaches Xero and Xero refuses it ("Account code '461' has been archived, or has been
  deleted."). On that refusal - first publish, void-and-recreate and update alike -
  `books.refused_accounts` starts accounts-api's full sync (`request_sync(force=True)`, background),
  asks Xero `GET /Accounts/{id}` for each account the bill holds with the refused code (the line's
  account, else the company's oldest with that Xero code) and writes Xero's status into the copy (404 =
  DELETED; ACTIVE or no answer leaves it to the sync, logged), so the next publish is held before Xero.
  The 422 is the same sentence as the pre-publish check's (the user's wording, 2026-12-11; was A3's
  "is archived in Xero. Please check it in Xero, then map..."): "<code> - <name> account code does not
  exist." per account, then on the next line "Please update account code to publish."; a code Minty
  doesn't hold keeps Xero's words. The web's toast shows line breaks as spaces. Tests:
  `test_xero_publish.py` (AN ACCOUNT XERO REFUSES).
- One contact list (C3): the picker's live Xero list leaves out a contact Minty deleted or merged away
  (`get_entity_bill_contacts`); Minty-made suppliers are appended as before. A bill already on an
  archived supplier keeps it; its publish brings back one archived in Minty and refuses one archived in
  Xero (above).
- Tests: `bills/tests/test_archived_contact.py`, `test_minty_on_its_own.py`, `test_entity_bill_contacts_create.py`,
  `test_contact_no_duplicates.py`.

## The duplicate reminder (the owner's decisions doc DUP1, 2026-11-19)

Every bill save - `POST /bills/`, `/bills/submit/`, `/bills/draft/`, `PUT /bills/{id}/draft`, `PUT /bills/{id}` -
looks for another bill (not voided, not itself) with the same date (`invoice_date`), supplier and exactly
the same amount, once all three are filled in (`bill_service.ask_about_duplicates`). Found: 409
`{detail: "This looks like a bill you already have: the same date, supplier and amount. Save it anyway?",
duplicates: [...]}` (`DuplicateBillsOut`, `core/exceptions.py`), nothing saved; the same body with
`"confirm_duplicate": true` saves it. It never blocks. The invoice-number refusal is unchanged.
Tests: `bills/tests/test_duplicate_reminder.py`.
