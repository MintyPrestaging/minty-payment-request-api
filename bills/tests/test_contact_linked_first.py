"""A supplier's linked row wins over a copy of the same name (Lazy Sunday, 2026-12-24).

Each Xero organisation change left a copy of every supplier with no Xero id. The picker sorted by
(name, id) and kept the first per name, so a copy whose row uuid sorted before the Xero contact id
hid the real contact; picking it saved the copy again and the publish failed. The picker, and the
"add supplier" look-up (``held_contact``), now keep the row linked to Xero.
"""

import uuid
from unittest.mock import MagicMock, patch

import pytest
from minty_db.models import XeroContactSync

from bills.services.contact_service import get_entity_bill_contacts, held_contact
from bills.tests.conftest import give_xero_token

#: the copy's row id sorts before the Xero contact id - the order that hid the real contact
COPY_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
LINKED_ROW_ID = uuid.UUID("ffffffff-0000-4000-8000-000000000002")
XERO_ID = "cce87b41-0000-4000-8000-000000000003"
NAME = "Tung Ngar Air-Condition & Steel Holdings Ltd."


@pytest.fixture
def connected_entity(db, test_entity):
    test_entity.status = "connected"
    test_entity.xero_org_id = "929832d9-0000-4000-8000-000000000000"
    test_entity.save()
    return test_entity


def _copy_and_linked(entity):
    XeroContactSync.objects.create(id=COPY_ID, entity_id=entity.id, xero_contact_id=None, xero_org_id=None,
                                   name=NAME, source="xero")
    XeroContactSync.objects.create(id=LINKED_ROW_ID, entity_id=entity.id, xero_contact_id=XERO_ID,
                                   xero_org_id=entity.xero_org_id, name=NAME, source="xero")


def _named(contacts):
    return [c for c in contacts if c["name"] == NAME]


@pytest.mark.django_db
def test_the_live_list_keeps_the_xero_contact_not_a_copy_of_its_name(connected_entity, test_user,
                                                                    test_user_entity):
    give_xero_token(test_user, "fake-xero-token")
    _copy_and_linked(connected_entity)
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"Contacts": [{"ContactID": XERO_ID, "Name": NAME}]}
    with patch("bills.services.contact_service.requests.get", return_value=resp):
        contacts = get_entity_bill_contacts(entity_id=connected_entity.id, jwt_user_id=test_user.id)
    assert [c["id"] for c in _named(contacts)] == [XERO_ID]


@pytest.mark.django_db
def test_the_saved_list_keeps_the_linked_row_not_a_copy_of_its_name(connected_entity, test_user):
    _copy_and_linked(connected_entity)
    # no Xero token: the list comes from the saved rows
    contacts = get_entity_bill_contacts(entity_id=connected_entity.id, jwt_user_id=test_user.id)
    assert [c["id"] for c in _named(contacts)] == [XERO_ID]


@pytest.mark.django_db
def test_a_supplier_kept_only_in_minty_is_still_listed(connected_entity, test_user):
    XeroContactSync.objects.create(id=COPY_ID, entity_id=connected_entity.id, xero_contact_id=None,
                                   xero_org_id=None, name="Only In Minty", source="user")
    contacts = get_entity_bill_contacts(entity_id=connected_entity.id, jwt_user_id=test_user.id)
    assert [c["id"] for c in contacts if c["name"] == "Only In Minty"] == [str(COPY_ID)]


@pytest.mark.django_db
def test_held_contact_answers_the_linked_row_of_the_name(connected_entity):
    _copy_and_linked(connected_entity)
    assert held_contact(str(connected_entity.id), NAME).id == LINKED_ROW_ID
