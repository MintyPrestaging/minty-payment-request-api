# Error copy

What this API sends when something fails, and why. The copy standard is shared
across Minty, minty-payment-request-api, minty-payment-request-web and the onboarding apps; the canonical
write-up lives in the Minty repo as `docs/features/ERROR_MESSAGE_LEAKS.md`.

Everything here reaches a payer's screen: minty-payment-request-web renders the sentence
directly when it reads as a sentence.

**The shared error format (2026-12-25):** every refusal answers `minty_shared.django.errors`'
envelope, `{"error": <sentence>, "fields"?: {<field>: <sentence>}, ...extra}` - routing keys
(`code`, `reason`, `contact`, `duplicates`) ride along. Build it with `core.exceptions.error_body`
(handlers and `return <status>, error_body(...)` alike; the `ErrorOut` schemas declare it). **For ONE
release `detail` repeats the sentence** (`SEND_DETAIL_TOO`, the user 2026-12-25): the release deploys
this API minutes before the webs, and live's old Payment Request web reads only `detail`. In the
release after, set `SEND_DETAIL_TOO = False` and drop `detail` from `ErrorOut` / `DuplicateBillsOut`.
A bulk publish's `failed[].detail` is a field of a successful answer, not an error, and stays.

## The standard

> `I couldn't <do the specific thing>. <Short next step>?`

Under two sentences; first person; name the specific thing; no codes or stack
text in the visible string; sentence case. Validation and limits skip the
apology and state the rule instead -- `Files need to be under 10MB.`

House fallback: `Something went wrong on my end. Mind trying again?`

## The handlers

`core/exceptions.py`, registered from `config/urls.py`. This is **django-ninja,
not DRF** -- do not reach for DRF idioms.

| Exception | Status | Body |
|---|---|---|
| `SchemaValidationError` (ninja's `ValidationError`) | 422 | `validation_message(exc.errors)` + `fields` (`field_messages`), both minty-shared-py's |
| `BillValidationError` | 422 | `str(exc)` -- authored at the raise site |
| `PermissionDeniedError` | 403 | `str(exc)` -- authored at the raise site |
| `Http404` | 404 | its message ("Bill not found"), else "I couldn't find that." |
| `HttpError` (incl. ninja's 403/429) | its status | `str(exc)` |
| `AuthenticationError` | 401 | "Unauthorized" (+ `reason: session_expired`) |
| `Exception` | 500 | the house fallback; detail is logged |

### Why the schema handler exists

Registering a handler for `Exception` does **not** shadow ninja's more specific
built-in handlers. Without a `ValidationError` handler of our own, ninja's
default answered with `detail: [{type, loc, msg}, ...]` (ninja's own key) -- a list, not a string
-- and the browser rendered it as serialised JSON. A payer submitting a bill
with a missing field saw:

    {"type":"missing","loc":["body","email"],"msg":"Field required"}

`validation_message` (minty-shared-py's `minty_shared.django.errors`, since 2026-12-25; this API's
copy was the same) flattens that into one sentence naming the fields. Its behaviour is pinned by
`bills/tests/test_validation_messages.py`, the envelope by `bills/tests/test_error_envelope.py`.

## When you raise

`BillValidationError` and `PermissionDeniedError` messages are shown to the user
verbatim. Write them as copy, not as diagnostics:

```python
# No: developer register, and it names our internals
raise BillValidationError("Attachment not found on this bill")
# Yes:
raise BillValidationError("I couldn't find that attachment on this bill.")
```

**Never interpolate an exception into the message.** `str(exc)` on a
`requests.RequestException` carries the full URL and connection detail, and this
is a user-facing body:

```python
# No:
raise BillValidationError(f"Xero API call failed: {exc}")
# Yes:
logger.warning("Xero API call failed: %s", exc)
raise BillValidationError("I couldn't reach Xero just now. Mind trying again?")
```

**Xero's currency refusals** (2026-11-24, `bills/services/xero_publish_service.py`) state the
rule and what to change rather than apologise: Xero can't change an organisation's base
currency, so both point at the company's currency in Minty - `CURRENCY_MISMATCH` ("Xero uses
USD for Acme Ltd, but this entity uses HKD in Minty, so nothing was sent. Disconnect Xero in
Settings, change the entity's currency to USD, then connect again.") before anything is sent,
and `XERO_CURRENCY` for a refusal Xero itself gives (`_rejected`). Xero refusing an account code
("Account code '461' has been archived, or has been deleted") answers Minty's own sentence for each
account Minty holds with that code (`_refused` -> `books.refused_accounts`, 2026-12-11) - the same
one the pre-publish check gives (`ARCHIVED_ACCOUNT` per account, then `UPDATE_CODE` on the next
line, the user's wording 2026-12-11; "is archived in Xero" as Petty Cash says it since 2026-12-29, the
user: "use 'is archived in Xero' in both"): "Printing & Stationery (461) is archived in Xero.
<new line> Please update account code to publish."; every
other refusal keeps "Xero rejected the invoice: <Xero's words>".

Some tests assert on this copy (`test_xero_publish.py`,
`test_entity_bill_contacts_create.py`). That is deliberate -- it stops a message
regressing silently. Update the assertion along with the copy.
