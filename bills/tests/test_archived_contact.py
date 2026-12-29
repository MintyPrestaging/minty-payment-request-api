"""An archived supplier met at publish. Archived in Minty only (the owner, 2026-12-02): the row is
active again and the publish goes on; the answer lists it (``restored_contacts``). Archived in Xero
(the user, 2026-12-11 - replaces the owner's 2026-12-02 "publish restores it in Xero"): the publish
is refused, 409 ``contact_archived`` with the sentence and the supplier, nothing sent and Xero not
written. One Xero merged into another still follows it. A name another active supplier now has stops
the publish (409) with nothing sent; Xero not answering is 503. The C4 map-now endpoints are gone."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests
from minty_db.models import Entity, XeroContact, XeroContactSync

from bills.models import Bill
from core.exceptions import error_body

ORG = "org-1"


@pytest.fixture
def live(test_entity):
    Entity.objects.filter(id=test_entity.id).update(xero_org_id=ORG, status="connected", setup_mode="xero")
    return test_entity


def _supplier(entity, name="Acme Ltd", guid="cid-acme", **extra):
    return XeroContactSync.objects.create(entity_id=entity.id, name=name, xero_contact_id=guid, xero_org_id=ORG,
                                          **extra)


def _xero_says(contact, status=200):
    answer = MagicMock(status_code=status)
    answer.json.return_value = {"Contacts": [contact]}
    return answer


def _publish(api_client, auth_headers, bill):
    return api_client.post(f"/api/v1/bills/{bill.id}/publish/", **auth_headers)


def _sent(draft_bill):
    return patch("bills.api.publish_bill_to_xero",
                 side_effect=lambda **k: {"bill": Bill.objects.get(id=draft_bill.id), "sync_id": None})


ARCHIVED_IN_XERO = ("Acme Ltd is archived in Xero, so this wasn't published. Restore it in Xero, or pick another "
                    "contact, then publish again.")


@pytest.mark.django_db
@pytest.mark.parametrize("in_minty", ["active", "archived"])
def test_a_supplier_archived_in_xero_stops_the_publish_and_xero_is_not_written(
    api_client, auth_headers, test_user_entity, submitted_bill, live, in_minty
):
    acme = _supplier(live, record_status=in_minty)
    copy = XeroContact.objects.create(entity_id=live.id, xero_org_id=ORG, xero_guid="cid-acme", name="Acme Ltd",
                                      status="ARCHIVED")
    Bill.objects.filter(id=submitted_bill.id).update(contact_id=acme.id)
    archived = _xero_says({"ContactID": "cid-acme", "ContactStatus": "ARCHIVED"})
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", return_value=archived),
        patch("bills.services.contact_service.requests.post", side_effect=AssertionError("Xero written")),
        patch("bills.api.publish_bill_to_xero", side_effect=AssertionError("sent")),
    ):
        resp = _publish(api_client, auth_headers, submitted_bill)

    assert resp.status_code == 409, resp.content
    assert resp.json() == error_body(ARCHIVED_IN_XERO, code="contact_archived", contact={"id": str(acme.id), "name": "Acme Ltd"})
    copy.refresh_from_db()
    assert copy.status == "ARCHIVED"
    acme.refresh_from_db()
    assert acme.record_status == in_minty, "nothing changes in Minty"
    submitted_bill.refresh_from_db()
    assert submitted_bill.published != Bill.PublishStatus.PUBLISHED


@pytest.mark.django_db
def test_a_supplier_xero_merged_follows_it_with_no_restore(api_client, auth_headers, test_user_entity, submitted_bill,
                                                           live):
    acme = _supplier(live)
    Bill.objects.filter(id=submitted_bill.id).update(contact_id=acme.id)
    merged = _xero_says({"ContactID": "cid-acme", "ContactStatus": "ARCHIVED", "MergedToContactID": "cid-kept"})
    relinked = []
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", return_value=merged),
        patch("bills.services.contact_service.requests.post", side_effect=AssertionError("restored")),
        patch("bills.services.contact_service.relink", side_effect=lambda *a, **k: relinked.append(a) or {}),
        _sent(submitted_bill) as sent,
    ):
        resp = _publish(api_client, auth_headers, submitted_bill)

    assert resp.status_code == 200, resp.content
    assert relinked == [(str(live.id), acme.id, "cid-kept", "merged_in_xero")]
    assert resp.json()["restored_contacts"] == []
    sent.assert_called_once()


@pytest.mark.django_db
def test_a_supplier_archived_in_minty_is_active_again_and_the_publish_goes_on(
    api_client, auth_headers, test_user_entity, submitted_bill, live
):
    acme = _supplier(live, record_status="archived")
    Bill.objects.filter(id=submitted_bill.id).update(contact_id=acme.id)
    active = _xero_says({"ContactID": "cid-acme", "ContactStatus": "ACTIVE"})
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", return_value=active),
        patch("bills.services.contact_service.requests.post", side_effect=AssertionError("Xero has it active")),
        _sent(submitted_bill) as sent,
    ):
        resp = _publish(api_client, auth_headers, submitted_bill)

    assert resp.status_code == 200, resp.content
    assert resp.json()["restored_contacts"] == [{"id": str(acme.id), "name": "Acme Ltd"}]
    acme.refresh_from_db()
    assert acme.record_status == "active"
    sent.assert_called_once()


@pytest.mark.django_db
def test_an_archived_supplier_whose_name_another_has_stops_the_publish(
    api_client, auth_headers, test_user_entity, submitted_bill, live
):
    acme = _supplier(live, record_status="archived")
    _supplier(live, name="ACME ltd.", guid="cid-other")
    Bill.objects.filter(id=submitted_bill.id).update(contact_id=acme.id)
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", side_effect=AssertionError("asked Xero")),
        patch("bills.api.publish_bill_to_xero", side_effect=AssertionError("sent")),
    ):
        resp = _publish(api_client, auth_headers, submitted_bill)

    assert resp.status_code == 409, resp.content
    assert resp.json() == error_body("Acme Ltd is archived and another contact has its name. "
                                     "Merge them in Settings, then publish.")
    acme.refresh_from_db()
    assert acme.record_status == "archived"


@pytest.mark.django_db
def test_xero_not_answering_the_check_is_503(api_client, auth_headers, test_user_entity, submitted_bill, live):
    acme = _supplier(live)
    Bill.objects.filter(id=submitted_bill.id).update(contact_id=acme.id)
    with (
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.requests.get", side_effect=requests.ConnectionError("down")),
        patch("bills.api.publish_bill_to_xero", side_effect=AssertionError("sent")),
    ):
        resp = _publish(api_client, auth_headers, submitted_bill)

    assert resp.status_code == 503, resp.content
    assert resp.json()["detail"] == "Xero didn't answer just now. Mind trying again in a moment?"


@pytest.mark.django_db
def test_the_c4_map_now_endpoints_are_gone(api_client, auth_headers, test_user_entity, live):
    acme = _supplier(live)
    assert api_client.get("/api/v1/entity-bill-contacts/xero/", **auth_headers).status_code in (404, 405)
    linked = api_client.post(f"/api/v1/entity-bill-contacts/{acme.id}/xero-link/",
                             data={"xero_contact_id": "cid-x"}, content_type="application/json", **auth_headers)
    assert linked.status_code in (404, 405)


@pytest.mark.django_db
def test_a_bill_on_a_supplier_archived_in_xero_says_so_until_xero_lists_it_again(
    api_client, auth_headers, test_user_entity, submitted_bill, live
):
    """Tonari's "Cash Memo" (the user, 2026-12-29): the bill's read says its supplier is archived in
    Xero (its copy reads ARCHIVED, accounts-api's sync), so the page asks for another before publish;
    a supplier merged away follows the kept one. Xero listing it again clears it."""
    acme = _supplier(live)
    copy = XeroContact.objects.create(entity_id=live.id, xero_org_id=ORG, xero_guid="cid-acme", name="Acme Ltd",
                                      status="ARCHIVED")
    old = _supplier(live, name="Acme", guid="cid-old", record_status="archived", merged_into_id=acme.id)
    Bill.objects.filter(id=submitted_bill.id).update(contact_id=old.id)

    read = api_client.get(f"/api/v1/bills/{submitted_bill.id}", **auth_headers)
    assert read.status_code == 200, read.content
    assert read.json()["contact_archived_in_xero"] is True

    XeroContact.objects.filter(id=copy.id).update(status="ACTIVE")
    assert api_client.get(f"/api/v1/bills/{submitted_bill.id}", **auth_headers).json()[
        "contact_archived_in_xero"] is False
