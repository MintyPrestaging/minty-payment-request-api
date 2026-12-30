# Entity configuration — modules, account codes, contacts, currencies

The per-company reference data the payment module reads. Most of it is **written by
Minty** (the module switches, the synced chart and contacts); this service serves it and
edits the parts that belong to bills. Code: `bills/api_config.py`, `core/entitlements.py`,
`bills/services/contact_service.py`, `xero_sync.py`; models in `bills/models.py`
(`entity_function`, `entity_function_map`, `entity_bill_account_xero`, `currency_info`,
`entity_bill_currency`) — every table is `managed = False` here except the bills' own.

## Modules

`entity_function` is the catalogue (`PETTY_CASH`, `PAYMENT_REQUEST`) and
`entity_function_map` the per-company switch. `core/entitlements.py` mirrors Flask's
`_is_module_enabled`: the company's map row with `is_enabled`, and every unknown answers no (no
catalogue row, no map row). `module_state` adds the trial (2026-12-04): a free trial past
`trial_end` that subscription-api's hourly pass will expire is already off, and it says why -
the module gate on every company call (`docs/features/authentication.md`). `GET
/api/auth/entitlements` is the live answer the frontend uses to decide what it shows; the routers
`/api/entity-functions/*` and `/api/entity-function-maps/*` (`/functions` = the names
enabled for the entity) are **read-only**: their create / update / delete routes were removed
2026-11-03 (owner) - which modules a company has is the subscription service's to write, and
any admin of a company could switch a module on or off, or change the catalogue for everyone,
through them.

## Account codes (`/api/entity-bill-accounts/*`)

`entity_bill_account_xero` — the expense accounts the Add Payment dialog offers
(`account_code`, `account_name`, `account_type`, `is_active`, `sort_order`,
`xero_account_id`; **no default account code** since 2026-11-18 (owner): `is_default` is not
accepted, answered or written). Minty fills it from the Xero chart when a company connects and on every
sync accounts-api runs (`POST /api/internal/xero/sync`); this service lists it to cashier and up
(entity_base is refused, 2026-11-12) and lets elevated roles edit (`check_edit_bill_settings`;
`bills/tests/test_door_approval.py`). `GET /api/v1/entity-bill-accounts/rights` answers
`{can_edit, view_only}` from those same checks - minty-web's Payment Settings draws its controls
from it, never from a role read out of the token (owner, 2026-11-12). `GET /api/entities/` lists the
companies the caller may enter (all of them for a super admin, own only otherwise), never an
archived one (`archived_at` set; it replaced a dead `status != 'deleted'` filter, 2026-11-10).

**Live on Xero, no code is added or deleted here (the user, 2026-11-23):** while the company is live
(`books.live_on_xero`: `connected`, an organisation, `setup_mode` not `'minty'`), `POST /` and
`DELETE /{id}` answer 409 "This entity is connected to Xero, so accounts are added and changed in
Xero. Make the change there, and Minty follows." and write nothing. `PUT /{id}` (the tick) is a
setting, not the chart, and stays. No front end calls `POST` or `DELETE` today. Tests:
`test_entity_bill_accounts_update.py`.

`is_active` is the payment module's own tick (Payment Settings). `PUT /{id}` never touches
Petty Cash's `account_info.status` (Petty Cash's tick state; its publish refuses a non-ACTIVE
code), so the old "mirror into account_info" was removed on 2026-10-01 - it unticked codes in Petty
Cash. **The account's `account_module` PAYMENT_REQUEST row follows (2026-11-11):** `PUT /{id}` and
`DELETE /{id}` set its `is_active` (live and ticked), in the same transaction (`_mirror_module`), as onboarding's step 8 writes
both. The accounts are the `account_info` rows with this Xero id - several may share one (the owner,
2026-12-09; the one bill code stands for all of them) - else (a Minty company's own) the active one with
this code; a code added by hand has none and changes no module row. **At least one ticked:** a PUT that would untick the entity's last live
(`is_deleted=False`) code of a `BILL_SETTINGS_ACCOUNT_TYPES` type answers **409** "Keep at least
one account code ticked." and writes nothing (the entity's rows are locked `FOR UPDATE` in id
order, so two parallel unticks cannot both pass). minty-payment-request-web sends ticks ON before OFF so a
swap never trips it.

**One code per Xero account (2026-11-03).** The table's partial unique index
`uq_ebax_entity_xero_account` (`(entity_id, xero_account_id) WHERE xero_account_id <> ''`, minty-db
v0.4) stops Minty's syncs writing a code twice. `POST /` with a `xero_account_id` the company already
has answers **409** "That Xero account is already in your list of payment account codes." - also when
a sync stores it between the look-up and the insert. Codes added by hand (`xero_account_id` `""`)
are not covered. `bills/tests/test_xero_unique_keys.py`.

## Contacts (`/api/entity-bill-contacts/*`)

`GET` returns the entity's suppliers from `xero_contact_sync` scoped to the entity's
**current** Xero organisation (`xero_org_scope`; no org → no scoping, so the cached list
still works when Xero is down), matched the way Minty matches; `POST` creates the contact
in Xero and upserts the cache row (`create_entity_bill_contact_in_xero`); a name over 100
characters is refused (422 "Keep the supplier's name to 100 characters or fewer.", because
`Bill.contact_name` holds 100) before Xero is called. The answer carries `how` (Jayden, 2026-12-23: the page never says "added" when
nothing was made): `made` a new supplier, `found` one the company has (case, spaces and symbols
ignored - "_Forten Limited" is "Forten Limited"), `xero` Xero's contact of the name linked
(`_find_xero_contact`: stored copy, then live search; Xero's name), `back` a deleted one brought
back; the list leaves it empty. Duplicates and
exact-match rules: `bills/tests/test_contact_*.py`. One cache row per Xero contact per company
(`uq_xcs_entity_contact`, 2026-11-03): when Minty's sync stored the contact between the look-up
and the insert, that row is the contact (`bills/tests/test_xero_unique_keys.py`).

**A contact archived in Xero is off the list (2026-12-24, TESTING: "24 Locks" stayed offered).**
Xero's live list leaves archived contacts out, but the rows it didn't return were added back (a
contact just made can lag in Xero's list), so an archived one came back. accounts-api's sync notes
it on its copy (`xero_contact.status` = `ARCHIVED`), and `_not_archived_in_xero` leaves such rows
out of that add-back and of the database fallback. Its publish is refused anyway (the user,
2026-12-11); `POST` of its name still returns that supplier (`held_contact`), never a second one.
A bill's read says it while the bill is on such a supplier (`contact_archived_in_xero`, `BillOut`;
`chart_view.contacts_archived_in_xero`, a supplier merged away counting as the one kept; the user,
2026-12-29), so the page asks for another before publish.
Restored in Xero, the next sync sets the copy back to `ACTIVE` and it is listed again
(`test_a_contact_archived_in_xero_is_off_the_picker`).

**Of several rows of one name, the Xero-linked one is listed (2026-12-24, Lazy Sunday).** An
organisation change left a copy of every supplier with no Xero id (accounts-api, fixed there the
same day). The list sorted by name and then id, and kept the first of each name, so a copy whose row
uuid sorted before the Xero contact id hid the real contact; picked, the copy was saved on the bill
again and its publish failed (`uq_xcs_entity_contact`, fixed in `_contact_ready`). The sort now puts
a contact kept only in Minty after the linked one of its name, and `held_contact` (the "+ Add" name
match) answers the linked row when there is one. A supplier kept only in Minty with no twin is still
listed (`bills/tests/test_contact_linked_first.py`).

**Never blocked behind Xero, never a duplicate (owner, 2026-11-12).** `POST` returns the
company's active supplier of that name when it has one (case, spaces and punctuation ignored -
`minty_shared.names`, the user 2026-11-23: "7 Eleven" is "7-Eleven"), looked for - like a deleted
one brought back - only among its list's contacts (`xero_org_scope`: never one of an organisation
it was connected to before); with no
live connection (not connected, or still keeping its books in Minty) the supplier is the company's
own row, no Xero id; live, Xero's contact of that name is linked - from the stored copies
(`xero_contact`), then a live `GET /Contacts?searchTerm=` for the name's longest word (Xero's
search is a substring search) narrowed to the same name - before one is made there as a supplier (`IsSupplier: true`;
`xero_contact_for`; owner's decisions doc C5, 2026-11-19). `GET` lists those Minty-only suppliers
beside the live ones, and leaves archived and merged rows out. **Publish puts a Minty-only supplier
in Xero first** (`xero_publish_service`): it used to send the row's own id as the `ContactID`
(`bill.xero_contact_id` falls back to it); now Xero's contact of the name is linked, else made,
and a refusal names the supplier with Xero's reason, nothing published
(`bills/tests/test_xero_publish_contact_fallback.py`).

## Currencies

`currency_info` is the registry (ISO code, symbol, decimals) and `entity_bill_currency`
a company's allowed list; every amount the frontend shows uses the entity's currency
(`GET /api/auth/entity-currency` → `currency_code` and `decimal_places`, from
`currency_info`; `""` and 2 when none is set), never the bill's stored code. The frontend
sizes its amount inputs to `decimal_places` (JPY 0).

A bill's currency is set by the server from `entities.currency_id`
(`core/entity_currency.py`); the `currency_code` a client sends is ignored. An entity
with no currency cannot create a bill (create, draft and submit → 422 "Your company has no
currency set…"). An update fills a bill saved without one from the entity, and refuses a
submission only when neither has a currency, so older currency-less bills can still be
edited and voided.

A payment is in its bill's currency (the entity's when the bill has none; neither → 422),
set on create and never changed by an update; the client's `currency_code` is ignored here
too.

The publish sends the entity's currency as the invoice's `CurrencyCode` and refuses an
organisation whose base currency differs, before anything is sent (2026-11-24;
[xero-publish.md](xero-publish.md) step 4).

## Keeping the caches fresh

`xero_sync.py` asks accounts-api's one Xero sync (`POST /api/internal/xero/sync`, a 60-second
assertion scoped `xero-sync` naming the company; Phase 4 of the Flask retirement, 2026-11-06)
to refresh the accounts (`account_info`, which the Bill CoA list mirrors) and the contacts
together. The bill list (`GET /bills/`) and the Bill CoA settings (`include_inactive` or
`force_chart_sync`; `sync_chart=false` starts none - the hub reads a company's codes that way when
Xero isn't connected, owner 2026-11-12) start it on a background thread, debounced per company for 120 s
(`force_chart_sync` skips the wait); the screens render from the tables at once. Failures are
logged, never raised. It replaced three calls to Flask's `/api/entities/{id}/billing/sync-*`,
routes that checked only that the header began with `Bearer `.

## Tests

`bills/tests/test_entity_bill_accounts_list.py`, `test_entity_bill_accounts_update.py` (the
PUT leaves `account_info` alone, the 409, the function-map DELETE), `test_entity_bill_contacts_create.py`,
`test_contact_dedup.py`, `test_contact_list_exact_match.py`, `test_contact_list_parity.py`,
`test_contact_no_duplicates.py`, `test_account_restoration.py`, `test_depreciatn_account.py`,
`test_char_schema.py` and `test_schema_name.py` (the schema the models expect), `test_xero_sync.py`
(the sync call: its assertion, failures logged, the background debounce, the two screens that
start it).
