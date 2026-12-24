# ruff: noqa: F811 - the fixtures are imported, and pytest passes them by name
"""A draft payment request is never published (the user, 2026-12-24).

A draft was saved but nobody submitted it, so it must not become an invoice in Xero: the single
publish answers 409 and the bulk publish lists it under ``failed`` (409), both before anything is
sent to Xero. Found on prestaging: bill ``MBIXER-121845241226``, saved as a draft and never
submitted, went to Xero through ``POST /api/v1/bills/publish/``.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from bills.models import Bill
from bills.services.xero_publish_service import DRAFT_NOT_SUBMITTED
from bills.tests.test_bill_permissions import _auth, _make_bill, _set_role, api, entity, user  # noqa: F401
from bills.tests.test_xero_bulk_publish import (  # noqa: F401 - fixtures, used by name
    _bills,
    _publish,
    files_later,
    xero,
    xero_entity,
    xero_user,
    xero_user_entity,
)


@pytest.mark.django_db
@patch("bills.api.publish_bill_to_xero")
@patch("bills.api.resolve_xero_access_token_for_entity")
def test_publishing_a_draft_is_refused_and_nothing_is_sent(mock_token, mock_publish, api, user, entity):
    _set_role(user, entity, "accountant")
    bill = _make_bill(entity, user, status="draft")
    resp = api.post(f"/api/v1/bills/{bill.id}/publish/", **_auth(user, entity))
    assert resp.status_code == 409
    assert resp.json()["detail"] == DRAFT_NOT_SUBMITTED
    mock_publish.assert_not_called()
    mock_token.assert_not_called()
    bill.refresh_from_db()
    assert bill.published == Bill.PublishStatus.DRAFT and bill.status == "draft"


@pytest.mark.django_db
def test_bulk_publish_refuses_the_draft_and_publishes_the_rest(xero, files_later, xero_entity, xero_user,
                                                                xero_user_entity):
    submitted, draft = _bills(xero_entity, xero_user, 2)
    Bill.objects.filter(id=draft.id).update(status=Bill.Status.DRAFT)
    result = _publish([submitted, draft], xero_entity)
    assert result["published"] == [str(submitted.id)]
    assert result["failed"] == [{"id": str(draft.id), "detail": DRAFT_NOT_SUBMITTED, "status": 409}]
    sent = [i["InvoiceNumber"] for _, _, kw in xero.sent("PUT", "/Invoices") for i in kw["json"]["Invoices"]]
    assert sent == [submitted.reference], "the draft never reaches Xero"
    draft.refresh_from_db()
    assert draft.published == Bill.PublishStatus.DRAFT


@pytest.mark.django_db
def test_bulk_publish_of_only_drafts_sends_nothing(xero, files_later, xero_entity, xero_user, xero_user_entity):
    bills = _bills(xero_entity, xero_user, 2)
    Bill.objects.filter(id__in=[b.id for b in bills]).update(status=Bill.Status.DRAFT)
    result = _publish(bills, xero_entity)
    assert result["published"] == []
    assert [f["status"] for f in result["failed"]] == [409, 409]
    assert xero.calls == []
