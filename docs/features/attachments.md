# Attachments

The invoice a payment request is for, and any supporting document, live in the shared
Backblaze B2 bucket (S3 API; one `S3_URL`, parsed by `config/s3url.py` into the `S3_*`
settings in `config/settings.py`; **the API refuses to start without it** since 2026-10-05 - an
unset `S3_URL` used to start fine and answer 500 "Invalid bucket name" on every invoice and
bank-slip upload, which a `.env` still on the old `S3_BUCKET`/`S3_KEY`/... names did) with one
`attachment` row each and
a `bill_attachment` link (role `invoice` / `supporting_document` / `receipt`); a payment's
bank slips are `payment_attachment` rows ([payments.md](payments.md)). Code:
`bills/services/attachment_service.py` (it stores through `minty_shared.storage.put_file`), the attachment routers in
`bills/api.py` and `bills/api_payments.py`.

## Endpoints (`/api/bills/{bill_id}/attachments`)

| Verb | What |
|---|---|
| `POST` (multipart, one or more files, `attachment_role`) | upload; refused on a `void` bill; 10 MB per file (`MAX_FILE_SIZE`); a photo stored compressed (the user, 2026-11-26, replacing the owner's 2026-11-04 "exactly as uploaded") - `minty_shared.images.for_storage`: JPEG, HEIC, WebP, BMP, TIFF as an upright JPEG of at most 2048 px, quality 85, no EXIF (`stored_name`, `file_extension`, `mime_type` and `original_name` become `.jpg`/`image/jpeg`), a PNG only when the JPEG is smaller, every other file as uploaded; a photo that won't open is 422; ContentType set, two retries; an audit line `attachment_uploaded` |
| `GET` | the list, each with a presigned download URL |
| `DELETE …/{attachment_id}` | removes the object and the row (`attachment_deleted`) |
| `GET …/{attachment_id}/download` | a 15-minute presigned URL |
| `GET …/{attachment_id}/preview/` | the bytes streamed **through this service** — the browser's preview iframe cannot load a cross-origin B2 URL directly. `?as=jpeg` turns a HEIC into an upright JPEG on the fly (below); any other file comes back as it is |

Keys: `attachments/<entity_id>/<bill_id>/<name>`; the stored name and MIME type describe
the bytes actually stored, which are the uploaded bytes. `storage_provider` is `s3`.

## iPhone HEIC (the user, 2026-11-24)

A HEIC/HEIF photo is known by its bytes whatever it was called (`minty_shared.images.sniff_heif`;
a HEIC named `photo.jpg` is stored as `image/heic`), must open (else 422 "This photo can't be
opened. Attach it again as a JPEG or PNG."), and since 2026-11-26 is stored as an upright JPEG
(above). One stored 2026-11-24..26 is still HEIC in B2, so for those a JPEG is made on the fly where HEIC can't be used:

- **preview** - the web asks `…/preview/?as=jpeg` when the browser can't draw HEIC (Safari 17+
  can; Chrome, Edge, Firefox and Android can't); `heic_preview` answers `image/jpeg`,
  `<name>.jpg`, or 422 "This photo can't be shown here." if a stored one no longer opens. The
  presigned URLs (list, `/download`) are unchanged and give the HEIC itself;
- **Xero** - bill attachments and bank slips go through `minty_shared.images.for_xero`:
  `<invoice>_PAYMENTREQUEST[_n].jpg` / `_BANKSLIP[_n].jpg`, `image/jpeg` (Xero takes no HEIC);
  every other type is sent as it is;
- **the invoice reader** - `minty_shared.ai.sniff_mime` knows HEIC and `model_input` sends the
  model a JPEG, as for any photo.

Tests: `bills/tests/test_heic_attachments.py` (fixture `bills/tests/fixtures/tiny.heic`).

## What Confirm needs

Since 2026-12-11 the API requires an undeleted attachment for the move to submitted
(`has_invoice_file` in `bill_service.validate_for_submission`, and `return` `returned`), so
Confirm saves a draft, uploads the files, then PUTs `status=submitted`; a failed upload
leaves the draft unsubmitted. `delete_attachment` refuses the last file of a bill that is not
a draft. Publishing still refuses a bill with no undeleted attachment (`publish_bill_to_xero`,
owner 2026-10-27). A file whose download link can't be made is logged ("Download link failed
attachment=… key=…") and served with an empty `download_url`; the web shows it as "couldn't
load". The API
tests cover the upload with the storage stubbed (`bills/tests/test_attachment.py`,
`test_attachment_types.py`, `test_payment_attachment_upload.py`). Against a real bucket
the browser does it in `minty-payment-request-web/e2e/04_xero_publish.spec.ts` (`E2E_XERO=1`).

## To Xero

On publish every bill attachment is pushed to the invoice through the Files API as a full
replace; the FileIds come back onto the rows (`xero_attachment_id`) so the next publish
can clean up ([xero-publish.md](xero-publish.md)). A file Xero refuses for its rate limit (429) is sent again on a background thread after the publish answers (2026-12-23; xero-publish.md, "Xero's rate limit"). A published bill counts the files Xero still lacks (`xero_files_missing`), and `POST /api/v1/bills/{bill_id}/xero/attachments/` uploads only those, adopting a file Xero already has under its slot name (2026-12-24; xero-publish.md, "Files missing in Xero").
