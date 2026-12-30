"""A supplier archived in Xero can't be picked for a bill (TESTING 2026-12-29 found Petty Cash's line
edit accepting one; Payment Request's save did too - the two apps work alike, the user 2026-12-29). A
bill already on it still saves - its publish says it is archived (the user, 2026-12-11) - but a new bill
with it, or a bill moved onto it, is refused 422 with the supplier's name, draft or not."""

from __future__ import annotations

import json

import pytest
from minty_db.models import Entity, XeroContact, XeroContactSync

from bills.models import Bill

ORG = "org-1"
SAID = "Acme Ltd is archived in Xero. Pick another supplier, or restore it in Xero first."


@pytest.fixture
def acme_archived(test_entity):
    """Acme Ltd (cid-acme): its copy in the company's organisation reads ARCHIVED (accounts-api's sync)."""
    Entity.objects.filter(id=test_entity.id).update(xero_org_id=ORG, status="connected", setup_mode="xero")
    XeroContactSync.objects.create(entity_id=test_entity.id, name="Acme Ltd", xero_contact_id="cid-acme",
                                   xero_org_id=ORG)
    XeroContact.objects.create(entity_id=test_entity.id, xero_org_id=ORG, xero_guid="cid-acme", name="Acme Ltd",
                               status="ARCHIVED")


def _send(api_client, auth_headers, method, path, **body):
    return getattr(api_client, method)(path, data=json.dumps(body), content_type="application/json",
                                       **auth_headers)


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["/api/v1/bills/draft/", "/api/v1/bills/"])
def test_a_new_bill_on_a_supplier_archived_in_xero_is_refused(api_client, auth_headers, test_user_entity,
                                                              acme_archived, path):
    resp = _send(api_client, auth_headers, "post", path, contact="Acme Ltd", xero_contact_id="cid-acme",
                 amount="120.00", invoice_date="2026-12-01", description="Flyers")
    assert resp.status_code == 422, resp.content
    assert resp.json()["detail"] == SAID
    assert not Bill.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("suffix", ["/draft", ""])
def test_a_bill_moved_onto_a_supplier_archived_in_xero_is_refused(api_client, auth_headers, test_user_entity,
                                                                  draft_bill, acme_archived, suffix):
    resp = _send(api_client, auth_headers, "put", f"/api/v1/bills/{draft_bill.id}{suffix}", contact="Acme Ltd",
                 xero_contact_id="cid-acme")
    assert resp.status_code == 422, resp.content
    assert resp.json()["detail"] == SAID
    assert Bill.objects.get(id=draft_bill.id).contact_id is None


@pytest.mark.django_db
@pytest.mark.parametrize("suffix", ["/draft", ""])
def test_a_bill_already_on_it_still_saves(api_client, auth_headers, test_user_entity, draft_bill, acme_archived,
                                          suffix):
    acme = XeroContactSync.objects.get(xero_contact_id="cid-acme")
    Bill.objects.filter(id=draft_bill.id).update(contact_name="Acme Ltd", contact_id=acme.id)
    resp = _send(api_client, auth_headers, "put", f"/api/v1/bills/{draft_bill.id}{suffix}", contact="Acme Ltd",
                 xero_contact_id="cid-acme", description="Posters")
    assert resp.status_code == 200, resp.content
    assert Bill.objects.get(id=draft_bill.id).description == "Posters"
