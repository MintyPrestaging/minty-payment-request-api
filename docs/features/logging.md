# Logging

Every line this service writes, like every other Minty backend's (Flask included), has one format,
defined once in [`minty-shared-py`](https://github.com/minty-live/minty-shared-py)
(`minty_shared.logctx`, pinned in `requirements.txt`; since 2026-10-22):

```
2026-10-22T08:42:15.123Z INFO [trace=a1b2c3d4] [user=<uuid>|entity=<uuid>|step=xero.publish_bill] message
```

An answer from Xero (or accounts-api) quoted in a line is flattened to one line first (`bills/services/xero_http.py` `one_line`: whitespace made single spaces, then cut; 2026-12-29, as Petty Cash - Xero pretty-prints its JSON, and one refusal took about 20 lines).

`-` stands for anything not known. `config/settings.py` builds the `LOGGING` dict with
`logging_config`:

| Logger | Writes | File |
|---|---|---|
| `minty-api` | everything the service logs | `logs/core.log` |
| `minty-api.http` | one access line per request, `METHOD path status ms` (does not propagate) | `logs/api.log` |
| `minty-shared` | minty-shared-py's own lines: the invoice reader's one line per read (`minty_shared.ai`: numbers only, never a value off the invoice) and storage's upload retries (`minty_shared.storage`). Added 2026-11-04 - without it their INFO lines were written nowhere | `logs/core.log` |
| `minty_shared` | minty-shared-py's other loggers: the Xero gate's budget waits (`minty_shared.xero_gate`, INFO since v0.48), Xero 429 waits (`minty_shared.ratelimit`), tokens, the service client, ui_events. Added 2026-12-25 (TESTING) - without it Python printed their warnings bare (no time, level or trace) and dropped their INFO lines | `logs/core.log` |

Both also go to stderr, which is what Render keeps.

- **trace**: `core.middleware.RequestLoggingMiddleware` opens one per request. An incoming
  `X-Request-ID` of 8-32 lowercase hex digits is kept; anything else (missing, uppercase, a
  newline, a forged `[user=...]`) is replaced with 8 fresh digits. The id is echoed on the
  response as `X-Request-ID` and kept on `request.request_id`.
- **user / entity**: bound only once they are verified. `core.auth.BearerAuth` binds the user and the company once the caller's role on it is settled; a person-level route reached with a company they hold no role on binds the user only.
- **step**: the route's URL name (ninja names every operation) unless code names one with
  `with logctx.log_step("area.action"):` or `@logctx.log_step(...)`. `bills/services/xero_publish_service.py` names `xero.publish_bill`, `xero.upload_attachments` and `xero.upload_bankslip`.
- **Calls to Flask** send the trace (`logctx.outgoing_headers()`), so Flask's lines for the same
  request share it: `bills/services/xero_sync.py` (accounts-api's Xero sync) and `bills/services/xero_token_service.py` (Flask's token service). Calls to Xero and Stripe never do.
- **Every upload** (`attachment_service._upload_file_to_s3`, bills and payments) logs
  `Upload started name=… type=… bytes=…` first and `Upload stored key=… bytes_in=…
  bytes_stored=… prepare_ms=… store_ms=…` after (2026-12-11): a request killed by the worker
  time limit then still shows what it was sending. The worker limit is gunicorn's
  `--timeout 120` (Dockerfile); B2 calls give up well inside it (minty-shared v0.35: 5 s
  connect, 20 s read, no hidden retries, so `put_file`'s 3 tries end within about 78 s).
- **A failed upload** logs `Upload failed bill=… name=… error=<type>: <B2's error>` at ERROR
  (`expected_files.record_upload_failure`), after minty-shared's own retry lines.
- **The background bankslip upload** starts its thread through `logctx.carry_context`, so its lines keep the request's trace, user and company.
- **Context is cleared** at the end of each request (`logctx.reset()`), so a reused worker never
  prints the previous caller.

- **A designed state is INFO, not WARNING** (production, 2026-12-03): a disconnected company's token
  ask logs `Xero: entity … is disconnected (organisation kept); no token` at INFO, and the contact list
  (`contact_service.get_entity_bill_contacts`) asks for a token only when the live Xero list would use
  it (connected, no category filter) - a disconnected company's list is its own contacts, no WARNING.

Tests: `bills/tests/test_logging.py`. When you add a log call, keep ids the line already carries out of the message;
a row id (`bill=…`, `link=…`) still belongs in it.

## Error rows in `ui_event` (2026-12-22)

Besides the log line, a failed request or job is a row in `pettycashv3.ui_event`, so errors can be
read from the database alone (minty-accounts-api `docs/features/ui-events.md` is the whole design).
`ApiErrorEventMiddleware` (`minty_shared.django.ui_events`, `MINTY_UI_EVENT_SERVICE = "payment-request-api"`)
writes an `api_error` for every 5xx and every 4xx except 401 and 404, with the route template,
the request id (`X-Request-ID`, read or made, echoed back; CORS allows it and `X-Minty-Session`),
the scrubbed first line of the error and who asked. `job_error` rows: `xero_publish_bill` (`bills/services/xero_publish_service.py`: Xero unreachable or refusing - `XERO_HTTP_<status>` - and each "Xero rejected" refusal) and `xero_sync_request` (`bills/services/xero_sync.py`, accounts-api unreachable). A row that cannot be
written is one ERROR line and never changes the answer; more than 20 a minute for one failure are
folded into the next minute's `props.repeat_count`. Tests: `bills/tests/test_ui_events.py`, `bills/tests/test_xero_publish.py`.
