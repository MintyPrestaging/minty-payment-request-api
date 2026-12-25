# Authentication and permissions — minty-payment-request-api's half

This service **verifies**; it never signs anyone in. Minty (Flask) mints the token a
person arrives with; the system-wide picture — the sign-in paths, sessions, the hand-off
tokens, the Xero OAuth tokens — is `minty-accounts-api/docs/features/authentication.md`. This page is
what happens once a request reaches `/api/*` here.

## The bearer token

Every endpoint under `/api/` (Django Ninja, `config/urls.py`) is guarded by
`core/auth.BearerAuth`: `Authorization: Bearer <jwt>`, HS256 over the **shared
`SECRET_KEY`** (the same value as Minty's — a mismatch 401s everything and is logged with
a hash prefix of the key, never the key). The claims Minty puts in
(`_generate_module_token`): `user_id`, `entity_id`, `xero_org_id`, `role`, `system_role`,
`module`, `sid`, `billing_enabled`, `petty_cash_enabled`, `iat`, `exp` (30 minutes).

**The sign-in behind it (Phase 9, owner's S1-S2, 2026-11-19).** After the user is loaded,
`minty_shared.tokens.session_alive(sid, ACCOUNTS_API_URL, SECRET_KEY)` asks minty-accounts-api
(`POST /api/internal/session/touch`, at most once a minute per `sid` per process (minty-shared-py v0.45, the user 2026-12-25: a remembered "alive" is also checked against the sign-in's `django_session` row on every call - `minty_shared.django.sessions.still_open` - so a sign-out ends the token at once, not up to a minute later)) whether the
Minty sign-in still lives - the ask keeps it alive, so every call here is activity. Signed out
of Minty, or 60 minutes without activity: 401, and the web hands the person over again on the
same page. A token with no `sid` (minted before Phase 9) passes until it expires; accounts-api
unreachable is logged at ERROR and (minty-shared v0.9, owner 2026-11-19: "short grace, then refuse") the token is honoured only while that sign-in was confirmed alive in the last 5 minutes, then the request is refused 503 "Minty can't check your sign-in just now. Try again in a minute." (`SessionCheckUnavailableError`) - nobody is signed out by an outage, and a sign-in known to have ended stays ended (`{"error": ...}`, `core/exceptions.py`). The Terms (minty-shared v0.30, the T&C rework 2026-12-02, fail closed): the touch also says whether the person still owes Minty's Terms, and unless it says explicitly that they don't, the request is refused 403 `{"error": "Accept Minty's terms to continue.", "code": "terms_acceptance_required"}` (`TermsOwedError`, `core/exceptions.py`); the app sends the person to the acceptance panel. Only "alive and nothing owed" is remembered, so the first request after accepting passes. There is **no token refresh** any more:
the 8-hour `POST /api/auth/token/refresh` (and `BILLING_TOKEN_HOURS`) is gone (404), so
Payment Request signs out when Minty does. minty-accounts-api's authentication.md section 3.3
is the whole design.

**"Your session has expired" (owner, 2026-11-19).** When the sign-in has ENDED - the token still
valid, or run out too (`minty_shared.tokens.session_ended`: signature good, expiry ignored, its
`sid`'s sign-in gone) - the 401 is `{"error": "Unauthorized", "reason": "session_expired"}` (the shared error format; `detail` repeats it for one release)
(`core/exceptions.py`'s `AuthenticationError` handler; ninja's own body otherwise, unchanged), and
the web says the session has expired and sends the person to sign in instead of handing over
quietly. Any other 401 carries no reason (`bills/tests/test_session_end.py`).

For each request the class:
1. decodes the token and loads the `user` row (an unknown user is a 401);
2. resolves the **entity**: the `X-Entity-Id` header first, else the token's `entity_id`;
   with neither, the request is *unscoped* — authenticated as a person with no role
   (`_attach_unscoped`), which only the endpoints that opt into `SelfBearerAuth`
   (`require_entity_role = False`) accept: `/api/profile/*` and the person-level `/api/auth/*`
   ones (`/entitlements` - not `/xero-status`, which is the company's);
3. reads the person's **role on that entity from the database** (`user_entity.role`, an
   **approved** row only since 2026-11-12, as every other API - an unapproved one is no role) —
   never from the claim — and attaches `request.auth_user`, `request.entity_id`,
   `request.entity_role`, `request.is_entity_member`, `request.is_system_superuser`,
   `request.is_super_admin`. No row on the entity → 401 for every business endpoint.
   An **archived** company (`entities.archived_at`, owner 2026-11-10) is checked before the
   role: it is answered as a company the caller holds no role on - 401 on every business
   endpoint, a system superuser included, and the `SelfBearerAuth` endpoints carry on with no
   company at all (`core.auth.is_archived`; `bills/tests/test_archived_entity.py`).
5. **Payment Request is on** (2026-12-04; known gap 2026-12-02 - it used to be checked only by
   the web, on opening a screen, so a company kept working after its trial ended): once the role
   is known, every company call - requests, payments, attachments, Xero, the Payment Settings
   data - is refused while the module is off, a system superuser included
   (`core.entitlements.module_state`). A free trial is over at `trial_end` when subscription-api's
   hourly `close-trials` pass will expire it (`minty_shared.trials`: no payer, or a never-billed
   cancelled trial; one with a payer waits for the pass, which may convert it). The 403 is
   `{"error": <sentence>, "code": "module_off", "reason": "trial_ended" | "module_off"}` (+ `detail` for one release)
   (`core.exceptions.ModuleOffError`) - "Your Payment Request free trial has ended. An admin can
   subscribe in Module & Subscription." or "Payment Request isn't switched on for this entity. An
   admin can turn it on in Module & Subscription." The `SelfBearerAuth` endpoints still answer.
   Tests: `bills/tests/test_module_gate.py`; everywhere else `bills/tests/conftest.py` holds the
   gate open (the fixtures build companies with no module rows), `@pytest.mark.module_gate` runs it.

A system superuser (`system_role = superadmin`) with no row on the entity gets a virtual
`super_admin` role to **read**; every write endpoint calls
`check_not_system_superuser(request, "…")` first and refuses them with a clean 403
(`core/permissions.py`; `bills/tests/test_superuser_cross_entity.py`).

## Session endpoints (`/api/auth/*`, `core/api_session.py`)

| Endpoint | What |
|---|---|
| `GET /session` | the role and entity of the current token, from the DB |
| `GET /entitlements` | `petty_cash_enabled` / `billing_enabled` read **live** (`core/entitlements.py` `module_state`: `entity_function_map`, and a free trial past `trial_end` the hourly pass will expire is off) — the JWT's claims are hints only; `billing_off_reason` (2026-12-04) says why Payment Request is off, `trial_ended` or `module_off` (None while on), and the web opens its trial-ended dialog on it |
| `GET /xero-status` | whether the **company** is live on Xero (`xero_connection_live`, database only): a Xero org linked, `status` not `disconnected`, and a refresh token on the connector (`connected_by_user_id`) or the caller. `BearerAuth` - a role on the entity is required (2026-10-06; it used to read the person's own `user.refresh_token`, a column that had moved to `user_token`, swallowed the error and always said `false`) |
| `GET /entity-currency` | the entity's ISO currency code and its decimal places |
| `POST /logout` | clears the presence stamps Minty keeps (`signed_in_at`, `last_seen_at`), so leaving from here counts as leaving |

`GET /auth/me` was removed on 2026-10-01 together with `PUT /profile/me` (profile update) and
`DELETE /profile/me` (deactivation): their only caller was minty-payment-request-web's My Profile page,
which moved to minty-web - that page reads and saves the profile through Minty's
`/api/me/profile`. `GET /profile/me` (`bills/api_profile.py`) stays: the frontend's
`lib/useUserRole.ts` reads `is_view_only` and `member_entity_ids` from it. `is_view_only` is
Flask's `is_superuser_readonly`: a system super admin who is NOT a member of the company (it
ignored membership until 2026-10-20). Deactivating an
account is Minty's `DELETE /minty/api/users/me`.

## The permission matrix (`core/permissions.py`)

Roles come from `user_entity.role`: `cashier`, `shop_manager`, `accountant`, `admin`,
`super_admin` (`minty_db.enums.EntityRole`). "Elevated" = accountant and up; "every bill role" =
cashier and up - both on `minty_shared.policy`'s rank ladder (`is_elevated`, `is_bill_role`; v0.5,
one rule for every API since 2026-11-12, replacing this file's own role sets).

| Action | Allowed |
|---|---|
| create a bill; edit or delete a Draft/Submitted one | every bill role |
| edit or delete a Paid / Partially-paid bill | elevated |
| record, change or delete a payment (mark paid) | elevated |
| publish / republish to Xero | elevated |
| return, un-return, void | elevated |
| edit bill settings (account codes, contacts, currencies) | elevated |

The checks are `check_create_bill`, `check_edit_bill(role, status)`, `check_delete_bill`,
`check_mark_paid`, `check_publish_xero`, `check_return_bill`, `check_edit_bill_settings`,
plus `check_bill_mutable(status)` (a `void` bill accepts nothing). `PermissionDeniedError`
→ 403 with the message the check carries (`core/exceptions.py`).

## Xero tokens

This service **never refreshes** a Xero token. `bills/services/xero_token_service.py`
uses the stored bundle of the entity's connector (`entities.connected_by_user_id`, else
the caller's own) while it is unexpired, and otherwise asks Minty:
`POST {XERO_TOKEN_SERVICE_URL}` (always `{ACCOUNTS_API_URL}/api/internal/xero/token`) with a
60-second assertion JWT (`scope: xero-access-token`, the entity in the signed claims). A
409 from Minty means "reconnect" and surfaces as *Your Xero connection has expired*.
There are deliberately no Xero client credentials in this service's settings — holding them
would make it a second refresher and brick the connection.

## Configuration

`APP_ENV` (`development`, local only → `DEBUG`; `staging` (hosted) and `production` refuse the
placeholder `SECRET_KEY`; any other value refuses to boot - the user, 2026-12-22),
`SECRET_KEY` (shared), `ACCOUNTS_API_URL` (→ `XERO_TOKEN_SERVICE_URL`; required outside development, default
`http://localhost:8000` there; `XERO_TOKEN_SERVICE_TIMEOUT` is a 15-second constant), `PAYMENT_REQUEST_WEB_URL` / `ONBOARDING_WEB_URL` / `MINTY_WEB_URL` (CORS default; the hub holds Payment Settings since 2026-11-10;
`CORS_ALLOWED_ORIGINS` overrides), `?schema=` on `DATABASE_URL` → `DB_SCHEMA` (the `search_path`).
`PREVIEW_ORIGIN_REGEX` (optional, unset = off) adds a branch's preview-set origins (`https://pr-<slug>-<app>.dailyminty.com`) to CORS; minty-infra sets it on one environment only, and a value that could let in any other origin refuses to boot (`config/preview_origin.py`, the same file in all three APIs).

## Tests

`bills/tests/test_bill_permissions.py`, `test_superuser_cross_entity.py`,
`test_session_end.py` (the sign-in's end is a 401, no refresh route), `test_logout.py`,
`test_xero_token_service.py`; the frontend's
`e2e/01_handoff.spec.ts` proves the database entitlement, not the claim, decides what
shows.
