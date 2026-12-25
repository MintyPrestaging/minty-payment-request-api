# ruff: noqa: F811 - the fixtures are imported, and pytest passes them by name
"""``in_xero``: the bill has an invoice in the company's current Xero organisation (2026-12-25).

A bill that was in Xero and whose next publish Xero refused (paid or deleted there: 409
``xero_paid`` / ``xero_deleted``) reads ``published = failed``, so the web offered "Publish" for a
bill that is in Xero. ``in_xero`` says whether a publish would update an invoice - the same choice
the republish makes (``_select_successful_sync``) - and the web offers "Republish" on it.
"""

from __future__ import annotations

import datetime
import uuid

import pytest

from bills.models import Bill, XeroBillSync, XeroBillSyncPayload
from bills.tests.test_bill_permissions import _auth, _make_bill, _set_role, api, entity, user  # noqa: F401

ORG = "6f1b0a0e-0000-4000-8000-0000000000aa"
OTHER_ORG = "6f1b0a0e-0000-4000-8000-0000000000bb"


def _sync(bill, org, *, status=XeroBillSync.SyncStatus.SUCCESS, with_payload=True):
    sync = XeroBillSync.objects.create(
        bill=bill,
        sync_direction=XeroBillSync.SyncDirection.OUTBOUND,
        sync_type=XeroBillSync.SyncType.CREATE_INVOICE,
        sync_status=status,
        request_type="ACCPAY",
        request_status="AUTHORISED",
        response_invoice_id=str(uuid.uuid4()),
        response_invoice_number="INV-0042",
        idempotency_key=f"key-{uuid.uuid4()}",
        requested_by=str(bill.uploaded_by_id) if getattr(bill, "uploaded_by_id", None) else None,
        requested_at=datetime.datetime(2026, 12, 24, 10, 0, tzinfo=datetime.UTC),
    )
    if with_payload:
        XeroBillSyncPayload.objects.create(xero_bill_sync=sync, request_json={}, response_json={},
                                           request_headers={"Xero-Tenant-Id": org}, response_headers={})
    return sync


def _in_xero(api, user, entity, bill) -> tuple[bool, bool]:
    detail = api.get(f"/api/v1/bills/{bill.id}", **_auth(user, entity))
    assert detail.status_code == 200, detail.content
    listed = api.get("/api/v1/bills/", **_auth(user, entity))
    assert listed.status_code == 200, listed.content
    body = listed.json()
    rows = body["items"] if isinstance(body, dict) else body
    row = next(r for r in rows if r["id"] == str(bill.id))
    return detail.json()["in_xero"], row["in_xero"]


@pytest.fixture
def connected(entity):
    type(entity).objects.filter(id=entity.id).update(xero_org_id=ORG)
    return entity


@pytest.mark.django_db
def test_a_bill_never_published_is_not_in_xero(api, user, connected):
    _set_role(user, connected, "accountant")
    bill = _make_bill(connected, user, status="submitted")
    assert _in_xero(api, user, connected, bill) == (False, False)


@pytest.mark.django_db
def test_a_bill_xero_refused_after_it_was_published_is_still_in_xero(api, user, connected):
    """The 409 case: published once, the next publish refused (paid or deleted in Xero)."""
    _set_role(user, connected, "accountant")
    bill = _make_bill(connected, user, status="submitted")
    _sync(bill, ORG)
    _sync(bill, ORG, status=XeroBillSync.SyncStatus.FAILED)
    Bill.objects.filter(id=bill.id).update(published=Bill.PublishStatus.FAILED)
    assert _in_xero(api, user, connected, bill) == (True, True)


@pytest.mark.django_db
def test_a_bill_published_to_another_organisation_is_not_in_this_one(api, user, connected):
    _set_role(user, connected, "accountant")
    bill = _make_bill(connected, user, status="submitted")
    _sync(bill, OTHER_ORG)
    assert _in_xero(api, user, connected, bill) == (False, False)


@pytest.mark.django_db
def test_a_sync_with_no_recorded_organisation_counts_as_this_one(api, user, connected):
    """As the republish reads it: an old row with no org is this organisation's."""
    _set_role(user, connected, "accountant")
    bill = _make_bill(connected, user, status="submitted")
    _sync(bill, ORG, with_payload=False)
    assert _in_xero(api, user, connected, bill) == (True, True)
