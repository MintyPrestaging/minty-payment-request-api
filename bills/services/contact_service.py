"""Fetch contacts for the bill contact dropdown.

Mirrors Module 1 (Petty Cash) behaviour:
  1. If entity is connected → call Xero Contacts API (live, full list), then merge in
     any ``xero_contact_sync`` rows for the same entity whose ``xero_contact_id`` is
     not in the live response (Xero list can lag right after POST create). Dedupe by
     ``xero_contact_id``; category filter matches the DB path when applied.
  2. If Xero fails or entity is disconnected → fall back to xero_contact_sync DB only.
  3. DB reads are scoped to the entity's CURRENT Xero org, plus legacy rows
     written before xero_org_id was populated. An entity that is reconnected
     to a different Xero organisation keeps its old contact rows, and those
     contact ids do not exist in the new org.
  4. Xero token: `xero_token_service.resolve_xero_access_token_for_entity` (owner/JWT +
     refresh-if-expired, same as Module 1).
  5. Before returning, contacts are deduped by Xero ContactID, then by normalized
     display name (Xero often returns multiple contact records with the same name).
"""

import logging
import uuid

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from minty_db.models import Entity, XeroContact, XeroContactSync
from minty_shared import names

from bills.services.books import minty_on_its_own
from bills.services.xero_http import XERO_BUSY, one_line, send
from bills.services.xero_token_service import resolve_xero_access_token_for_entity
from core.exceptions import BillValidationError

logger = logging.getLogger("minty-api")


def _xero_api_base() -> str:
    # Imported lazily: xero_publish_service imports this module at load time.
    from bills.services.xero_publish_service import XERO_API_BASE

    return XERO_API_BASE


def _fetch_contacts_from_xero(access_token: str, xero_org_id: str) -> list[dict]:
    """Call Xero GET /Contacts with pagination. Returns raw Xero contact dicts."""
    all_contacts: list[dict] = []
    page = 1

    while True:
        url = (
            f"{_xero_api_base()}/Contacts"
            f"?page={page}&pageSize=1000&order=Name%20ASC"
        )
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Xero-Tenant-Id": str(xero_org_id),
            "Accept": "application/json",
        }
        try:
            resp = send("get", url, headers=headers, timeout=30)
        except requests.RequestException as exc:
            logger.warning("Xero contacts request failed: %s", exc)
            break

        if resp.status_code != 200:
            logger.warning(
                "Xero contacts API returned %s: %s",
                resp.status_code,
                one_line(resp.text, 500),
            )
            break

        contacts = resp.json().get("Contacts", [])
        if not contacts:
            break

        all_contacts.extend(contacts)
        if len(contacts) < 1000:
            break
        page += 1

    return all_contacts


def _xero_to_bill_contact(contact: dict, entity_id: str, xero_org_id: str) -> dict:
    """Normalise a Xero API contact dict to EntityBillContactOut shape."""
    return {
        "id": contact.get("ContactID", ""),
        "entity_id": entity_id,
        "xero_contact_id": contact.get("ContactID", ""),
        "xero_org_id": xero_org_id,
        "name": contact.get("Name", ""),
        "category": None,
    }


def bill_contact_id(row: XeroContactSync) -> str:
    """The id the bill form knows a supplier by: its Xero id, or - a supplier kept only in Minty
    (Xero optional, 2026-11-10) has none - its row id."""
    return row.xero_contact_id or str(row.id)


def _db_to_bill_contact(row: XeroContactSync) -> dict:
    """Normalise a DB row to EntityBillContactOut shape."""
    public = bill_contact_id(row)
    return {
        "id": public,
        "entity_id": str(row.entity_id) if row.entity_id else None,  # uuid column since C5
        "xero_contact_id": public,
        "xero_org_id": row.xero_org_id or None,
        "name": row.name,
        "category": row.category,
    }


def _dedupe_bill_contacts_by_xero_contact_id(contacts: list[dict]) -> list[dict]:
    """Keep the first row per non-empty xero_contact_id (strip, case-insensitive)."""
    seen: set[str] = set()
    out: list[dict] = []
    for c in contacts:
        raw = (c.get("xero_contact_id") or "").strip()
        if raw:
            key = raw.upper()
            if key in seen:
                continue
            seen.add(key)
        out.append(c)
    return out


def _normalize_contact_name_for_dedupe(name: str | None) -> str:
    """Collapse whitespace; casefold for stable comparison."""
    return " ".join((name or "").split()).casefold()


def _dedupe_bill_contacts_by_normalized_name(contacts: list[dict]) -> list[dict]:
    """Keep the first row per normalized display name (Xero often has multiple cards per name).

    Runs after ID dedupe. Rows with an empty normalized name are kept (unchanged order).
    """
    seen: set[str] = set()
    out: list[dict] = []
    for c in contacts:
        norm = _normalize_contact_name_for_dedupe(c.get("name"))
        if not norm:
            out.append(c)
            continue
        if norm in seen:
            continue
        seen.add(norm)
        out.append(c)
    return out


def xero_org_scope(xero_org_id) -> Q:
    """Match xero_contact_sync rows belonging to ``xero_org_id``.

    Rows with no org recorded are included: the column was added after some
    rows were written, and both writers stamp it now, so an empty value means
    "legacy" rather than "another org". Excluding them would hide contacts
    that are almost certainly still valid.

    When the entity itself has no org (never connected, or disconnected) there
    is nothing to scope against, so everything matches. Scoping to "" there
    would empty the DB fallback, which exists precisely for when Xero cannot
    be reached.
    """
    if not xero_org_id:
        return Q()
    return (
        Q(xero_org_id=str(xero_org_id))
        | Q(xero_org_id="")
        | Q(xero_org_id__isnull=True)
    )


def _not_archived_in_xero(qs):
    """``qs`` less the contacts archived in Xero: accounts-api's sync notes one on its copy
    (``xero_contact.status``), since Xero's list leaves it out (TESTING, 2026-12-24: "24 Locks" stayed
    offered). Its publish is refused anyway (the user, 2026-12-11); ``held_contact`` still finds it, so
    "+ Add" of its name is that supplier, never a second one."""
    archived = XeroContact.objects.filter(entity_id=OuterRef("entity_id"), xero_org_id=OuterRef("xero_org_id"),
                                          xero_guid=OuterRef("xero_contact_id"), status="ARCHIVED")
    return qs.filter(~Exists(archived))


def _merge_db_contacts_missing_from_live(
    live_contacts: list[dict],
    entity_id: str,
    category: str | None,
    xero_org_id: str | None = None,
) -> list[dict]:
    """Append ``xero_contact_sync`` rows not returned by live Xero GET.

    Newly created contacts are written to the DB immediately; Xero's list
    endpoint can lag behind, so a live-only list would hide them until refresh.
    """
    seen = {
        (c.get("xero_contact_id") or "").strip().upper()
        for c in live_contacts
        if (c.get("xero_contact_id") or "").strip()
    }
    qs = _not_archived_in_xero(
        XeroContactSync.objects.filter(entity_id=entity_id, record_status="active", merged_into__isnull=True))
    if xero_org_id is not None:
        # None means "caller did not scope this" and keeps the unfiltered
        # behaviour; the production caller always passes the entity org.
        qs = qs.filter(xero_org_scope(xero_org_id))
    if category:
        categories = [c.strip() for c in category.split(",") if c.strip()]
        qs = qs.filter(category__in=categories)
    extras: list[dict] = []
    for row in qs.order_by("name"):
        cid = (row.xero_contact_id or "").strip().upper()
        if not cid:
            # the company's own supplier, made while offline (owner, 2026-11-12): listed too; the
            # next live sync, or this bill's publish, puts it in Xero
            extras.append(_db_to_bill_contact(row))
        elif cid not in seen:
            seen.add(cid)
            extras.append(_db_to_bill_contact(row))
    if not extras:
        return live_contacts
    return live_contacts + extras


def get_entity_bill_contacts(
    entity_id: str,
    *,
    jwt_user_id: str,
    category: str | None = None,
) -> list[dict]:
    """Return contacts for the add-bill dropdown, matching Module 1 logic.

    When a category filter is requested we always use the DB path because Xero
    contacts carry no category field — the live fetch would silently return an
    empty list after the post-filter.
    """
    entity = Entity.objects.filter(id=entity_id).first()
    is_connected = entity and entity.status == "connected" and entity.xero_org_id
    xero_org_id = entity.xero_org_id if entity else ""

    contacts: list[dict] | None = None

    # Skip live Xero fetch when a category filter is requested: Xero contacts
    # have no category field, so fetching from Xero and then filtering by
    # category would always produce an empty result. A token is asked for only
    # when the live list would use it: a disconnected company (Minty-only) never
    # needs one (production, 2026-12-03: two WARNINGs on its every load).
    access_token = None
    if is_connected and not category:
        try:
            access_token = resolve_xero_access_token_for_entity(entity_id, jwt_user_id)
        except BillValidationError as exc:
            logger.warning(
                "Xero token unavailable for contact fetch, falling back to DB: %s", exc
            )

    use_live_xero = is_connected and access_token and not category

    if use_live_xero:
        logger.info(
            "Entity %s is connected, fetching contacts from Xero API", entity_id
        )
        xero_contacts = _fetch_contacts_from_xero(access_token, xero_org_id)
        # one contact list (owner's decisions doc C3, M1, 2026-11-19): a contact Minty deleted or
        # merged away is never offered, though Xero still lists it
        retired = set(
            XeroContactSync.objects.filter(entity_id=entity_id, xero_contact_id__isnull=False)
            .filter(Q(record_status="archived") | Q(merged_into__isnull=False))
            .values_list("xero_contact_id", flat=True)
        )
        contacts = [
            _xero_to_bill_contact(c, entity_id, xero_org_id)
            for c in xero_contacts
            if c.get("ContactID") not in retired
        ]
        contacts = _merge_db_contacts_missing_from_live(
            contacts, entity_id, category, xero_org_id
        )
        logger.info(
            "Entity %s: %d from Xero API, %d total after DB merge",
            entity_id,
            len(xero_contacts),
            len(contacts),
        )

    if contacts is None:
        logger.info("Falling back to DB contacts for entity %s", entity_id)
        qs = _not_archived_in_xero(XeroContactSync.objects.filter(
            entity_id=entity_id, record_status="active", merged_into__isnull=True
        )).filter(xero_org_scope(xero_org_id))
        if category:
            categories = [c.strip() for c in category.split(",") if c.strip()]
            qs = qs.filter(category__in=categories)
        contacts = [_db_to_bill_contact(row) for row in qs.order_by("name")]
        logger.info(
            "Loaded %d contacts from DB for entity %s", len(contacts), entity_id
        )

    # Of several rows of one name the Xero-linked one is kept, never a row kept only in Minty
    # (Lazy Sunday, 2026-12-24: a copy an organisation change left behind, whose row id sorted
    # first, hid the real contact - picked, it was saved again and the publish failed).
    minty_only = {
        str(row_id)
        for row_id in XeroContactSync.objects.filter(entity_id=entity_id)
        .filter(Q(xero_contact_id__isnull=True) | Q(xero_contact_id=""))
        .values_list("id", flat=True)
    }
    contacts.sort(
        key=lambda c: (
            (c.get("name") or "").lower(),
            c.get("id") in minty_only,
            c.get("xero_contact_id") or "",
        )
    )
    contacts = _dedupe_bill_contacts_by_xero_contact_id(contacts)
    contacts = _dedupe_bill_contacts_by_normalized_name(contacts)
    return contacts


def held_contact(entity_id: str, name: str) -> XeroContactSync | None:
    """The company's active supplier of that name (case, spaces and punctuation ignored -
    ``minty_shared.names``, the user 2026-11-23) on its list - never one of an organisation it was
    connected to before (``xero_org_scope``) - if any: the one linked to Xero when there is one, never
    a copy of its name kept only in Minty (Lazy Sunday, 2026-12-24)."""
    org = Entity.objects.filter(id=entity_id).values_list("xero_org_id", flat=True).first()
    same = [
        row
        for row in XeroContactSync.objects.filter(
            entity_id=entity_id, record_status="active", merged_into__isnull=True
        ).filter(xero_org_scope(org))
        if names.same_name(row.name, name)
    ]
    return next((row for row in same if row.xero_contact_id), same[0] if same else None)


def _kept_in_minty(entity: Entity, name: str) -> dict:
    """No live connection (owner, 2026-11-12; was: only a company keeping its books in Minty): the
    supplier is the company's own row, with no Xero call - the reconnect's matching asks about it. One
    holding an organisation (disconnected) marks it (``minty_changed_at``; the user, 2026-11-27)."""
    entity_id = entity.id
    row = XeroContactSync.objects.create(entity_id=entity_id, name=" ".join(name.split()), source="user",
                                         minty_changed_at=timezone.now() if entity.xero_org_id else None)
    logger.info("Supplier %s kept in Minty for company %s", row.id, entity_id)
    return _db_to_bill_contact(row)


def _xero_refusal(resp, fallback: str = "Xero rejected the new contact. Check the name and try again.") -> str:
    """Xero's own reason for a refused contact, as a sentence for the person; ``XERO_BUSY`` for its
    rate limit (2026-12-23)."""
    if getattr(resp, "status_code", None) == 429:
        return XERO_BUSY
    try:
        err_json = resp.json()
        msg = err_json.get("Detail") or err_json.get("Message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
        elements = err_json.get("Elements")
        if isinstance(elements, list) and elements and isinstance(elements[0], dict):
            ve = elements[0].get("ValidationErrors")
            if isinstance(ve, list) and ve and isinstance(ve[0], dict):
                m = ve[0].get("Message")
                if isinstance(m, str) and m.strip():
                    return m.strip()
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    return fallback


def _search_xero(xero_org_id: str, access_token: str, name: str, held: set) -> list[dict]:
    """Xero's contacts named ``name`` (case, spaces and punctuation ignored) the company doesn't hold
    yet, active or archived, searched live: ``GET /Contacts?searchTerm=`` is Xero's loose
    case-insensitive substring search (the accounting API spec's ``getContacts``), so it is asked for
    the name's longest word (``names.search_term``: "7 Eleven" finds "7-Eleven") and only the same
    name counts. Raises ``BillValidationError`` when Xero can't be asked."""
    if not names.name_key(name):
        return []
    headers = {"Authorization": f"Bearer {access_token}", "Xero-Tenant-Id": xero_org_id, "Accept": "application/json"}
    try:
        resp = send(
            "get",
            f"{_xero_api_base()}/Contacts",
            headers=headers,
            params={"searchTerm": names.search_term(name), "page": 1},
            timeout=30,
        )
    except requests.RequestException as exc:
        logger.warning("Xero contact search failed: %s", exc)
        raise BillValidationError("Could not reach Xero to look for the contact. Try again.") from exc
    if resp.status_code != 200:
        logger.warning("Xero contact search returned %s: %s", resp.status_code, one_line(resp.text, 500))
        raise BillValidationError(_xero_refusal(resp))
    try:
        contacts = (resp.json() or {}).get("Contacts") or []
    except ValueError:
        raise BillValidationError("Xero replied in a shape I didn't expect. Mind trying again?") from None
    return [
        c
        for c in contacts
        if c.get("ContactID") and names.same_name(c.get("Name"), name) and c["ContactID"] not in held
    ]


def _status(contact: dict) -> str:
    """Xero's ``ContactStatus`` of ``contact``, upper case (``ACTIVE`` when Xero leaves it out)."""
    return str(contact.get("ContactStatus") or "ACTIVE").upper()


def take_xero_name(entity_id, contact: XeroContactSync, xero_name) -> None:
    """A supplier linked to a Xero contact takes Xero's name at the link (the user, 2026-11-27: linked
    contacts are changed in Xero and Minty follows), and the bills on it follow at once."""
    from bills.models import Bill

    name = (xero_name or "").strip()[:150]
    if not name or name == contact.name:
        return
    XeroContactSync.objects.filter(id=contact.id).update(name=name)
    contact.name = name
    Bill.objects.filter(entity_id=entity_id, contact_id=contact.id).exclude(contact_name=name[:100]).update(
        contact_name=name[:100])


def _find_xero_contact(entity: Entity, access_token: str, name: str) -> tuple[tuple[str, str] | None, list[dict]]:
    """``((ContactID, Xero's name) or None, Xero's matches)``: the stored active Xero contact of
    ``name`` the company doesn't hold yet, else Xero's active one searched live (the matches, active
    or archived, are the search's). Raises ``BillValidationError`` when Xero can't be asked."""
    xero_org_id = str(entity.xero_org_id)
    held = set(
        XeroContactSync.objects.filter(entity_id=entity.id, xero_contact_id__isnull=False).values_list(
            "xero_contact_id", flat=True
        )
    )
    copy = next(
        (
            c
            for c in XeroContact.objects.filter(entity_id=entity.id, xero_org_id=xero_org_id, status="ACTIVE")
            if names.same_name(c.name, name) and c.xero_guid not in held
        ),
        None,
    )
    # Xero's own name: a contact takes it at the link (the user, 2026-11-27), never a silent flip at
    # the next sync
    if copy is not None:
        return (copy.xero_guid, (copy.name or " ".join(name.split()))[:150]), []
    matches = _search_xero(xero_org_id, access_token, name, held)
    found = next((c for c in matches if _status(c) == "ACTIVE"), None)
    if found is not None:
        return (found["ContactID"], (found.get("Name") or " ".join(name.split())).strip()[:150]), matches
    return None, matches


def xero_contact_for(
    entity: Entity, access_token: str, name: str, *, publishing: XeroContactSync | None = None
) -> tuple[str, str]:
    """``(ContactID, name)`` in the company's Xero for ``name`` - never a duplicate there (owner's
    decisions doc C1/C5, 2026-11-19): the stored Xero contact of that name the company doesn't hold
    yet, else Xero's searched live, else one made there as a supplier. Raises
    ``BillValidationError`` with Xero's reason. The "+ Add" and the publish share it; the publish
    passes the supplier it puts in Xero (``publishing``), and when Xero's only contact of the name is
    archived it is refused with ``ContactArchivedInXero`` - never restored, never a second one made
    (the user, 2026-12-11)."""
    found, matches = _find_xero_contact(entity, access_token, name)
    if found is not None:
        return found
    if publishing is not None and any(_status(c) == "ARCHIVED" and not c.get("MergedToContactID") for c in matches):
        raise ContactArchivedInXero(publishing)
    return _make_xero_contact(entity, access_token, name)


def _make_xero_contact(entity: Entity, access_token: str, name: str) -> tuple[str, str]:
    """``name`` made in the company's Xero as a supplier: ``(ContactID, Xero's name)``. Raises
    ``BillValidationError`` with Xero's reason."""
    xero_org_id = str(entity.xero_org_id)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": xero_org_id,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    try:
        resp = send(
            "post",
            f"{_xero_api_base()}/Contacts",
            headers=headers,
            json={"Contacts": [{"Name": name, "IsCustomer": False, "IsSupplier": True}]},
            timeout=30,
        )
    except requests.RequestException as exc:
        logger.warning("Xero create contact request failed: %s", exc)
        raise BillValidationError("Could not reach Xero to create the contact. Try again.") from exc
    if resp.status_code != 200:
        logger.warning("Xero create contact returned %s: %s", resp.status_code, one_line(resp.text, 500))
        raise BillValidationError(_xero_refusal(resp))
    try:
        payload = resp.json()
    except ValueError:
        raise BillValidationError("Xero replied in a shape I didn't expect. Mind trying again?") from None
    xero_contacts = payload.get("Contacts") or []
    xc = xero_contacts[0] if xero_contacts else {}
    contact_id = (xc.get("ContactID") or "").strip()
    if not contact_id:
        raise BillValidationError("Xero didn't confirm that contact. Mind trying again?")
    return contact_id, (xc.get("Name") or name).strip()[:150]


# ---- an archived contact met at publish (the owner, 2026-12-02; replaces C4's question; archived ---
# ---- in Xero refuses since the user's 2026-12-11 rule) ----------------------------------------------

#: accounts-api's relink - its own scope (``xero/views.internal_contact_relink``).
RELINK_SCOPE = "xero-contact-relink"
RELINK_TIMEOUT = (5, 30)
RELINK_UNREACHABLE = "I couldn't reach the contacts just now. Mind trying again in a moment?"
XERO_NO_ANSWER = "Xero didn't answer just now. Mind trying again in a moment?"
NAME_TAKEN = "{name} is archived and another contact has its name. Merge them in Settings, then publish."
#: The user's sentence (2026-12-11), shared with minty-petty-cash-api.
ARCHIVED_IN_XERO = (
    "{name} is archived in Xero, so this wasn't published. Restore it in Xero, or pick another contact, "
    "then publish again."
)
#: The refusal's ``code`` - minty-payment-request-web opens its one-button dialog on it.
CONTACT_ARCHIVED_CODE = "contact_archived"


class XeroUnreachable(BillValidationError):
    """Xero didn't answer - the publish answers 503."""


class ContactRestoreRefused(BillValidationError):
    """The contact archived in Minty can't be brought back (another active supplier has its name) -
    the publish answers 409 and nothing is sent."""


class ContactArchivedInXero(BillValidationError):
    """The bill's supplier is archived in Xero (the user, 2026-12-11): the publish answers 409 with
    ``CONTACT_ARCHIVED_CODE`` and the supplier (``core/exceptions.py``), nothing is sent and Xero is
    not written - the person restores it in Xero or picks another contact."""

    def __init__(self, row: XeroContactSync):
        self.contact = {"id": str(row.id), "name": row.name}
        super().__init__(ARCHIVED_IN_XERO.format(name=row.name))


def xero_contact_status(xero_org_id: str, access_token: str, guid: str) -> dict | None:
    """Xero's contact ``guid`` (``ContactStatus``, ``MergedToContactID`` - returned when a contact is
    fetched by its id), or None when Xero no longer has it. Raises ``BillValidationError``."""
    try:
        resp = send(
            "get",
            f"{_xero_api_base()}/Contacts/{guid}",
            headers={"Authorization": f"Bearer {access_token}", "Xero-Tenant-Id": xero_org_id, "Accept": "application/json"},
            timeout=30,
        )
    except requests.RequestException as exc:
        logger.warning("Xero contact check failed: %s", exc)
        raise XeroUnreachable(XERO_NO_ANSWER) from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        logger.warning("Xero contact check returned %s for %s", resp.status_code, guid)
        raise XeroUnreachable(XERO_BUSY if resp.status_code == 429 else XERO_NO_ANSWER)
    try:
        contacts = (resp.json() or {}).get("Contacts") or []
    except ValueError:
        raise BillValidationError("Xero replied in a shape I didn't expect. Mind trying again?") from None
    return contacts[0] if contacts else None


#: Contact ids asked for in one ``GET /Contacts?IDs=`` (the URL stays short).
CONTACTS_PER_CALL = 40


def xero_contacts_by_id(xero_org_id: str, access_token: str, guids) -> dict[str, dict]:
    """Xero's contacts ``guids`` read in one call per ``CONTACTS_PER_CALL`` (Bulk Publish, Step 2 of
    the bulk-publish fix, 2026-12-24: once per batch instead of once per bill), archived ones
    included: ``{guid: contact}``. A contact Xero leaves out is not in the answer (its bill is checked
    on its own, as before). Raises ``XeroUnreachable`` when Xero is busy or can't be reached; any
    other refusal is logged and answers ``{}`` - every bill is then checked on its own."""
    wanted = sorted({str(g) for g in guids if g})
    found: dict[str, dict] = {}
    for start in range(0, len(wanted), CONTACTS_PER_CALL):
        chunk = wanted[start:start + CONTACTS_PER_CALL]
        try:
            resp = send(
                "get",
                f"{_xero_api_base()}/Contacts",
                params={"IDs": ",".join(chunk), "includeArchived": "true"},
                headers={"Authorization": f"Bearer {access_token}", "Xero-Tenant-Id": str(xero_org_id),
                         "Accept": "application/json"},
                timeout=30,
            )
        except requests.RequestException as exc:
            logger.warning("Xero contacts check failed: %s", exc)
            raise XeroUnreachable(XERO_NO_ANSWER) from exc
        if resp.status_code == 429:
            raise XeroUnreachable(XERO_BUSY)
        if resp.status_code != 200:
            logger.warning("Xero contacts check returned %s; each bill's supplier is checked on its own",
                           resp.status_code)
            return {}
        try:
            contacts = (resp.json() or {}).get("Contacts") or []
        except ValueError:
            logger.warning("Xero contacts check answered no JSON; each bill's supplier is checked on its own")
            return {}
        for contact in contacts:
            if isinstance(contact, dict) and contact.get("ContactID"):
                found[str(contact["ContactID"]).lower()] = contact
    return found


def relink(entity_id: str, contact_id, guid: str, reason: str, user_id=None) -> dict:
    """The supplier pointed at Xero contact ``guid`` - merged into the supplier already holding it,
    if any - through accounts-api, the one implementation. Raises ``BillValidationError``."""
    from minty_shared import tokens

    claims = {"user_id": str(user_id)} if user_id else {}
    assertion = tokens.service_assertion(settings.SECRET_KEY, RELINK_SCOPE, entity_id, **claims)
    try:
        resp = requests.post(
            f"{settings.ACCOUNTS_API_URL}/api/internal/xero/contacts/{contact_id}/relink",
            headers=tokens.assertion_headers(assertion),
            json={"xero_contact_id": guid, "reason": reason},
            timeout=RELINK_TIMEOUT,
        )
    except requests.RequestException as exc:
        logger.error("Contact relink: accounts-api unreachable for contact %s: %s", contact_id, exc)
        raise BillValidationError(RELINK_UNREACHABLE) from None
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200:
        logger.error("Contact relink: accounts-api answered %s for contact %s", resp.status_code, contact_id)
        raise BillValidationError(body.get("error") if resp.status_code in (400, 404, 409) and body.get("error")
                                  else RELINK_UNREACHABLE)
    return body


def restore_bill_contact(entity: Entity, bill, access_token: str | None, known: dict | None = None) -> list[dict]:
    """The bill's supplier made usable before the publish: archived in Minty only, it is active again
    (the owner, 2026-12-02); one Xero merged into another follows it through accounts-api's relink, as
    before. Archived in Xero, the publish is refused (the user, 2026-12-11 - Minty never sets it
    ACTIVE there). Returns the restored ``[{id, name}]``. Raises ``ContactArchivedInXero``,
    ``ContactRestoreRefused`` (another active supplier has its name) and ``XeroUnreachable``; nothing
    changes in Minty before Xero has answered. ``known``: ``xero_contacts_by_id``'s answer for a bulk
    publish - a supplier it holds as not archived needs no call of its own; one archived or left out
    is asked for by id, which also names the contact a merge kept."""
    row = XeroContactSync.objects.filter(id=bill.contact_id).first() if bill.contact_id else None
    if row is None or row.merged_into_id:
        return []
    archived_here = row.record_status == "archived"
    if archived_here and any(
        names.same_name(other.name, row.name)
        for other in XeroContactSync.objects.filter(entity_id=entity.id, record_status="active")
        .filter(xero_org_scope(entity.xero_org_id))
        .exclude(id=row.id)
    ):
        raise ContactRestoreRefused(NAME_TAKEN.format(name=row.name))
    already = (known or {}).get(str(row.xero_contact_id).lower()) if row.xero_contact_id else None
    if already is not None and _status(already) != "ARCHIVED":
        pass  # active in Xero: read with the batch
    elif row.xero_contact_id and access_token:
        found = xero_contact_status(str(entity.xero_org_id), access_token, row.xero_contact_id)
        if found is not None and _status(found) == "ARCHIVED":
            target = found.get("MergedToContactID")
            if target:
                relink(str(entity.id), row.id, target, "merged_in_xero")
                logger.info("publish: supplier %s followed Xero's merge into %s", row.id, target)
                return []
            logger.info("publish: supplier %s is archived in Xero (%s); bill %s not published", row.id,
                        row.xero_contact_id, bill.id)
            raise ContactArchivedInXero(row)
    if archived_here:
        XeroContactSync.objects.filter(id=row.id).update(record_status="active")
        logger.info("publish: supplier %s restored in Minty for bill %s", row.id, bill.id)
        return [{"id": str(row.id), "name": row.name}]
    return []


def _brought_back(entity: Entity, name: str, offline: bool, token_for) -> XeroContactSync | None:
    """The supplier the company archived with this name, brought back (onboarding-api's chart rule,
    owner 2026-11-12): its archived row active again, or Xero's archived contact of the name linked
    again as it stands - the publish refuses while Xero keeps it archived (the user, 2026-12-11)."""
    gone = sorted(
        (
            row
            for row in XeroContactSync.objects.filter(
                entity_id=entity.id, record_status="archived", merged_into__isnull=True
            ).filter(xero_org_scope(entity.xero_org_id))
            if names.same_name(row.name, name)
        ),
        key=lambda row: not row.xero_contact_id,
    )
    if gone:
        row = gone[0]
        # the row comes back here; if Xero still has it archived, the publish refuses until it is
        # restored there (the user, 2026-12-11)
        XeroContactSync.objects.filter(id=row.id).update(record_status="active")
        row.record_status = "active"
        logger.info("Supplier %s brought back for company %s", row.id, entity.id)
        return row
    if offline:
        return None
    held = set(
        XeroContactSync.objects.filter(entity_id=entity.id, xero_contact_id__isnull=False).values_list(
            "xero_contact_id", flat=True
        )
    )
    copy = next(
        (
            c
            for c in XeroContact.objects.filter(entity_id=entity.id, xero_org_id=str(entity.xero_org_id)).exclude(
                status="ACTIVE"
            )
            if names.same_name(c.name, name) and c.xero_guid not in held
        ),
        None,
    )
    if copy is None:
        return None
    # linked as it stands; the publish refuses while Xero keeps it archived (the user, 2026-12-11)
    row = XeroContactSync.objects.create(
        entity_id=entity.id,
        name=copy.name[:150],
        xero_contact_id=copy.xero_guid,
        xero_org_id=str(entity.xero_org_id),
        xero_contact_link_id=copy.id,
    )
    logger.info("Supplier %s brought back from Xero's archive for company %s", row.id, entity.id)
    return row


#: What an add did, said in its answer as ``how`` (Jayden, 2026-12-23: the name matching stays; the
#: page never says "added" when nothing was made): a new supplier; one the company has; Xero's
#: contact of the name linked; a deleted one brought back. onboarding-api's ``find_or_make_contact``
#: names, the same as petty-cash-api's.
MADE, FOUND, XERO, BACK = "made", "found", "xero", "back"


def _answer(row: XeroContactSync, how: str) -> dict:
    return {**_db_to_bill_contact(row), "how": how}


def create_entity_bill_contact_in_xero(
    entity_id: str,
    *,
    jwt_user_id: str,
    name: str,
) -> dict:
    """The company's supplier of ``name`` (owner, 2026-11-12: never blocked behind Xero, never a
    duplicate): the one it has (live on Xero, one kept only in Minty is put in Xero too - C5); else,
    live on Xero, Xero's of that name or a new one made there; else its own Minty row. Returns the
    list items' shape (``EntityBillContactOut``) with ``how`` (``MADE`` / ``FOUND`` / ``XERO`` /
    ``BACK``)."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise BillValidationError("I'll need a contact name here.")
    if len(cleaned) > 100:  # Bill.contact_name is CharField(max_length=100)
        raise BillValidationError("Keep the supplier's name to 100 characters or fewer.")

    entity = Entity.objects.filter(id=entity_id).first()
    if not entity:
        raise BillValidationError("I couldn't find that entity.")
    offline = minty_on_its_own(entity_id) or entity.status != "connected" or not entity.xero_org_id

    def token_for() -> str:
        access_token = resolve_xero_access_token_for_entity(entity_id, jwt_user_id)
        if not access_token:
            raise BillValidationError("The Xero connection needs reconnecting before I can do that.")
        return access_token

    held = held_contact(entity_id, cleaned)
    if held is not None:
        if held.xero_contact_id or offline:
            return _answer(held, FOUND)
        # the company's own supplier, kept only in Minty, added again while live: put in Xero too
        # (owner's decisions doc C5, 2026-11-20, as onboarding-api's chart) - the same row, linked
        # to Xero's contact of its name or one made there; another row holding it is the supplier
        contact_id, xero_name = xero_contact_for(entity, token_for(), held.name)
        holder = XeroContactSync.objects.filter(entity_id=entity_id, xero_contact_id=contact_id).first()
        if holder is not None:
            return _answer(holder, FOUND)
        XeroContactSync.objects.filter(id=held.id).update(xero_contact_id=contact_id,
                                                         xero_org_id=str(entity.xero_org_id))
        held.xero_contact_id, held.xero_org_id = contact_id, str(entity.xero_org_id)
        take_xero_name(entity_id, held, xero_name)
        return _answer(held, FOUND)

    back = _brought_back(entity, cleaned, offline, token_for)
    if back is not None:
        return _answer(back, BACK)
    if offline:
        return {**_kept_in_minty(entity, cleaned), "how": MADE}

    access_token = token_for()
    xero_org_id = str(entity.xero_org_id)
    found, _matches = _find_xero_contact(entity, access_token, cleaned)
    how = XERO if found is not None else MADE
    contact_id, contact_name = found or _make_xero_contact(entity, access_token, cleaned)

    row = XeroContactSync.objects.filter(entity_id=entity_id, xero_contact_id=contact_id).first()
    if row is None:
        try:
            with transaction.atomic():
                row = XeroContactSync.objects.create(
                    id=str(uuid.uuid4()),
                    entity_id=entity_id,
                    xero_contact_id=contact_id,
                    xero_org_id=xero_org_id,
                    name=contact_name,
                    category=None,
                )
        except IntegrityError:
            # the sync stored the same contact since the look-up (uq_xcs_entity_contact,
            # 2026-11-03): that row is this contact.
            row = XeroContactSync.objects.get(entity_id=entity_id, xero_contact_id=contact_id)
    if (row.name, row.xero_org_id) != (contact_name, xero_org_id):
        row.name = contact_name
        row.xero_org_id = xero_org_id
        row.save(update_fields=["name", "xero_org_id"])

    return _answer(row, how)
