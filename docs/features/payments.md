# Payments and bank slips

Recording that a bill was paid — in full, in parts, by which method — and getting the
bank slip onto the Xero invoice. Code: `bills/api_payments.py`, `bills/services/payment_service.py`,
the `Payment` and `PaymentAttachment` models (`payment`, `payment_attachment`), and the
bank-slip half of `bills/services/xero_publish_service.py`.

## Recording a payment

`POST /api/bills/{bill_id}/payments` (elevated roles — `check_mark_paid`):
`payment_date`, `amount`, `payment_method` (free text: bank transfer, cheque, …),
`payment_status` (`pending` / `partial` / `completed` / `failed`), `reference_no`.
`PUT …/payments/{id}` and `DELETE …/payments/{id}` (elevated) edit or remove one;
`GET …/payments` lists the supplier's payments across all their bills;
`GET …/payments/{id}` one.
`POST /api/bills/bank-slips/` `{ids}` (2026-12-29; TESTING: the list read payments once per row, then each payment's files) is the list's Bank Slip column in one read: each named bill of this company with its OWN payments, newest first, and each payment's files (`bills`: `[{bill_id, payments: [... the payments list's fields, attachments]}]`). An id that is not one of this company's bills is left out; an empty list, a malformed id or more than 100 ids is 422. Anyone who may list the bills may read it; a fixed number of queries however many bills (`test_bank_slips_batch.py`).

Rules:
- **A payment is money paid**: a new one with an amount of 0 or less (or none) is refused,
  422 "The payment amount is still zero. Add the amount that was paid to continue."
  (`create_payment`, 2026-11-03). Until then the web's bank slip upload made a 0.00 payment
  with no date to hold a slip when the bill had no payment yet; the web now keeps that slip
  for the payment it records next. The existing ones are repaired by the load and a
  minty-db patch (see Minty `docs/schema/README.md`).
- **No overpayment**: pending + completed payments may not exceed `bill.amount`
  (`_check_payment_within_bill_total`, a 422 that says so).
- The bill's status follows its **completed** payments: their sum ≥ `amount` → `paid`,
  above zero → `partially_paid` (`_update_bill_status`, run after every create / update /
  delete, with a `status_changed` audit line). When an edited or deleted payment leaves a
  paid / partially paid bill with nothing completed, it goes back to `submitted` (owner,
  2026-10-27). A bill edit re-runs the same check (`sync_bill_status_from_payments`) but
  never reopens: an elevated role may mark a bill paid by hand with no payment recorded.
- `bill.amount_paid` is the sum of completed payments, rewritten on every payment change
  (pending payments are not paid money). `get_amount_due` is what the list and the detail
  page show: what is left, and **nothing on a voided bill** (2026-11-03; it used to show the
  whole amount as still to pay).
- Payments are recorded in Minty only - nothing is posted to Xero's Payments API (owner,
  2026-10-27); a payment's bank slips go onto the Xero invoice (below).
- The list's `created_by_name` is the person who recorded each payment; one of Minty's own team
  (`@oliveandvinehk.com` / `@dailyminty.com`) is "Minty Support" to a customer viewer (the owner,
  2026-12-21; `minty_shared.staff.shown_person`, `bills/tests/test_audit_history.py`), except
  the entity's subscriber, shown by name (the owner, 2026-12-22).
- Every payment action is audited (`payment_created` / `payment_updated` /
  `payment_deleted`, `marked_paid`).

## Bank slips

A payment carries its own attachments (`payment_attachment`, role `bank_slip`):
`POST /api/bills/{bill}/payments/{payment}/attachments` (multipart), `GET` list,
`DELETE …/attachments/{id}`, `…/download` (a 15-minute presigned URL) and
`…/preview/` (proxied through the service so the browser can show it inline without a
cross-origin block). Keys are `attachments/payments/<bill>/<payment>/…` in the shared B2 bucket (bill
attachments sit under `attachments/<entity>/<bill>/…`),
a photo stored as a 2048 px JPEG, any other file as uploaded (the user, 2026-11-26), 10 MB cap. A HEIC bank slip
stored before that previews with `?as=jpeg` and goes to Xero as JPEG, made on the fly ([attachments.md](attachments.md#iphone-heic-the-user-2026-11-24)).

`POST /api/xero/upload-bankslip` (`bills/api_xero_actions.py`) pushes a payment's slips to
the Xero invoice as a **full replace** (`upload_bankslip_to_xero`): every FileId this
payment uploaded before — tracked on the row, plus anything on the invoice named
`*_BANKSLIP*` as defence in depth — is deleted from the Files API, then each current slip
is downloaded from S3, uploaded and associated, and its new FileId stored. So repeated
publishes never pile duplicate slips onto the invoice, and the pattern filter keeps it
from ever deleting the bill's own invoice attachments. `upload_bankslip_background` runs
the same thing in a thread when a publish triggers it.

## Tests

`bills/tests/test_payment_isolation.py`, `test_payment_attachment_upload.py`,
`test_xero_publish_bankslip.py`, `test_attachment_types.py`; the frontend's Record
Payment modal and bank-slip modal exercise these endpoints in the browser.
