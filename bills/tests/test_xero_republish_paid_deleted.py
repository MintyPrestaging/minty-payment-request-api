# ruff: noqa: F811 - the publish tests' fixtures are imported, and pytest passes them by name
"""A republish of a bill Xero holds paid, or no longer holds (deleted or voided there) - 2026-12-24,
Petty Cash's rule brought here (the user): the update Xero refuses is read back from Xero.

- paid in Xero and unchanged in Minty: published as it is (nothing to change);
- paid and changed: refused, 409 ``xero_paid``, with Minty's sentence (never Xero's raw text);
- deleted or voided: refused, 409 ``xero_deleted``; made again only with ``recreate`` (the bill
  page's Republish), and never twice - Xero is asked first for a live copy this bill already made;
- a void (the bill moved into a locked period) Xero refuses because the bill is already gone goes
  straight on to the new draft instead of failing every time;
- a bulk publish never makes a bill again, and never sends twice a bill whose answer was lost, with
  or without an invoice number.
"""

import datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from bills.models import Audit, Bill, XeroBillSync
from bills.services import xero_bulk_publish as bulk
from bills.services import xero_publish_service as svc
from bills.tests.test_xero_publish import (  # noqa: F401 - fixtures
    FAKE_ACCESS_TOKEN,
    FAKE_INVOICE_ID,
    FAKE_USER_ID,
    _make_successful_sync,
    _xero_200,
    authorised_bill,
    xero_entity,
    xero_user,
    xero_user_entity,
)
from core.exceptions import BillValidationError, error_body

pytestmark = pytest.mark.django_db

_PUT = "bills.services.xero_publish_service.requests.put"
_POST = "bills.services.xero_publish_service.requests.post"
_FILES = "bills.services.xero_publish_service._upload_bill_attachments_to_xero"
_SLIPS = "bills.services.xero_publish_service._upload_existing_bankslips_to_xero"

NOT_MODIFIABLE = "Invoice not of valid status for modification"


def _refusal(message=NOT_MODIFIABLE, status=400) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.text = message
    resp.json.return_value = {"Elements": [{"ValidationErrors": [{"Message": message}]}]}
    return resp


def _held(bill, entity, invoice_id=FAKE_INVOICE_ID, **over) -> dict:
    """The bill as Xero answers ``GET /Invoices/{id}``: what Minty sends now, unless ``over`` says
    otherwise."""
    sent = svc._build_xero_invoice_payload(bill, entity)["Invoices"][0]
    held = {**sent, "InvoiceID": invoice_id, "Status": "AUTHORISED", "AmountPaid": 0, "AmountCredited": 0,
            "Total": float(bill.amount), "AmountDue": float(bill.amount),
            "DateString": f"{sent['Date']}T00:00:00", "DueDateString": f"{sent['DueDate']}T00:00:00",
            "Date": "/Date(1775001600000+0000)/"}
    held.pop("DueDate")
    held.update(over)
    return held


def _publish(bill, entity, *, recreate=False, post=None, put=None):
    with (patch(_POST, **(post or {"return_value": _refusal()})) as posted,
          patch(_PUT, **(put or {"return_value": _xero_200(invoice_id="inv-new", invoice_number="INV-NEW")})) as put_,
          patch(_FILES), patch(_SLIPS)):
        try:
            result = svc.publish_bill_to_xero(str(bill.id), entity.id, FAKE_USER_ID, FAKE_ACCESS_TOKEN,
                                              recreate=recreate)
        except BillValidationError as refused:
            result = refused
    return result, posted, put_


def _good_syncs(bill):
    return list(XeroBillSync.objects.filter(bill=bill, sync_status=XeroBillSync.SyncStatus.SUCCESS)
                .order_by("created_at").values_list("response_invoice_id", flat=True))


# ---- paid in Xero ----------------------------------------------------------------------------


def test_a_bill_paid_in_xero_and_unchanged_in_minty_is_published_as_it_is(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = _held(
        authorised_bill, xero_entity, Status="PAID", AmountPaid=500.0, AmountDue=0)

    result, posted, put = _publish(authorised_bill, xero_entity)

    assert not isinstance(result, Exception), result
    authorised_bill.refresh_from_db()
    assert authorised_bill.published == Bill.PublishStatus.PUBLISHED
    assert put.call_count == 0 and posted.call_count == 1
    assert _good_syncs(authorised_bill)[-1] == FAKE_INVOICE_ID
    assert Audit.objects.filter(bill=authorised_bill, detail__contains="already in Xero as it is").exists()


def test_a_bill_paid_in_xero_and_changed_in_minty_is_refused_in_mintys_words(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = _held(
        authorised_bill, xero_entity, Status="PAID", AmountPaid=500.0, AmountDue=0)
    Bill.objects.filter(id=authorised_bill.id).update(amount=Decimal("450.00"))

    result, _, put = _publish(authorised_bill, xero_entity)

    assert isinstance(result, svc.XeroBillRefused) and result.code == svc.XERO_PAID_CODE
    assert str(result) == svc.XERO_PAID and "valid status" not in str(result)
    assert put.call_count == 0
    authorised_bill.refresh_from_db()
    assert authorised_bill.published == Bill.PublishStatus.FAILED


def test_a_bill_xero_still_holds_but_wont_change_says_so_in_mintys_words(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = _held(authorised_bill, xero_entity, Total=1.0,
                                                                    LineItems=[])

    result, _, put = _publish(authorised_bill, xero_entity)

    assert isinstance(result, BillValidationError) and str(result) == svc.XERO_NOT_CHANGEABLE
    assert put.call_count == 0


def test_xero_not_answering_the_read_keeps_the_refusal_as_before(authorised_bill, xero_entity, xero_user_entity):
    _make_successful_sync(authorised_bill)  # no GET answer: 503
    result, _, put = _publish(authorised_bill, xero_entity, post={"return_value": _refusal("Contact not found")})
    assert isinstance(result, BillValidationError) and "Contact not found" in str(result)
    assert put.call_count == 0


# ---- deleted or voided in Xero ---------------------------------------------------------------


@pytest.mark.parametrize("gone", ["DELETED", "VOIDED", 404])
def test_a_bill_deleted_in_xero_asks_first_and_is_never_made_again_unasked(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation, gone):
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = (
        gone if isinstance(gone, int) else _held(authorised_bill, xero_entity, Status=gone))

    result, _, put = _publish(authorised_bill, xero_entity)

    assert isinstance(result, svc.XeroBillRefused) and result.code == svc.XERO_DELETED_CODE
    assert str(result) == svc.XERO_DELETED
    assert put.call_count == 0
    assert _good_syncs(authorised_bill) == [FAKE_INVOICE_ID]  # the record keeps the old id


def test_republish_makes_a_deleted_bill_again_once_and_then_updates_the_new_one(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = _held(authorised_bill, xero_entity, Status="DELETED")

    result, _, put = _publish(authorised_bill, xero_entity, recreate=True)

    assert not isinstance(result, Exception), result
    assert put.call_count == 1
    assert _good_syncs(authorised_bill)[-1] == "inv-new"
    assert xero_organisation["bills"]["asked"][-1][1] == {"InvoiceNumbers": authorised_bill.reference}

    # Republish pressed again: the new bill is updated in place, never made a third time
    result, posted, put = _publish(authorised_bill, xero_entity, recreate=True,
                                   post={"return_value": _xero_200(invoice_id="inv-new")})
    assert not isinstance(result, Exception), result
    assert put.call_count == 0
    assert posted.call_args.args[0].endswith("/Invoices/inv-new")


def test_republish_adopts_the_copy_xero_made_when_the_answer_was_lost(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = _held(authorised_bill, xero_entity, Status="DELETED")
    xero_organisation["bills"]["found"] = [
        _held(authorised_bill, xero_entity, Status="DELETED"),  # the old one: never adopted
        _held(authorised_bill, xero_entity, invoice_id="inv-made", InvoiceNumber=authorised_bill.reference),
    ]

    result, _, put = _publish(authorised_bill, xero_entity, recreate=True)

    assert not isinstance(result, Exception), result
    assert put.call_count == 0
    assert _good_syncs(authorised_bill)[-1] == "inv-made"


def test_republish_sends_nothing_when_xero_cant_say_whether_it_holds_a_copy(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = 404
    xero_organisation["bills"]["found"] = 500

    result, _, put = _publish(authorised_bill, xero_entity, recreate=True)

    assert isinstance(result, BillValidationError) and str(result) == svc.NOT_CHECKED
    assert put.call_count == 0


def test_a_bill_without_a_number_is_looked_for_by_supplier_day_and_total(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    Bill.objects.filter(id=authorised_bill.id).update(reference="")
    authorised_bill.refresh_from_db()
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = 404
    xero_organisation["bills"]["found"] = [
        _held(authorised_bill, xero_entity, invoice_id="inv-other", Total=99.0),  # another bill that day
        _held(authorised_bill, xero_entity, invoice_id="inv-made"),
    ]

    result, _, put = _publish(authorised_bill, xero_entity, recreate=True)

    assert not isinstance(result, Exception), result
    assert put.call_count == 0 and _good_syncs(authorised_bill)[-1] == "inv-made"
    params = xero_organisation["bills"]["asked"][-1][1]
    assert params["ContactIDs"] == authorised_bill.xero_contact_id
    assert 'Date==DateTime(2026,04,01)' in params["where"]


# ---- the void when a bill moves into a locked period -----------------------------------------


def test_a_void_xero_refuses_because_the_bill_is_gone_asks_then_republish_makes_the_draft(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    """Before, a void that went through followed by a failed draft left every later republish
    voiding the voided bill again, refused for good. Gone in Xero - by Minty's earlier void or an
    accountant's, which can't be told apart - it is asked about like any deleted bill."""
    sync = _make_successful_sync(authorised_bill)
    XeroBillSync.objects.filter(id=sync.id).update(response_status="AUTHORISED")
    xero_organisation["PeriodLockDate"] = "/Date(1777507200000+0000)/"  # 30 Apr 2026: the bill is locked
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = _held(authorised_bill, xero_entity, Status="VOIDED")

    result, _, put = _publish(authorised_bill, xero_entity)
    assert isinstance(result, svc.XeroBillRefused) and result.code == svc.XERO_DELETED_CODE
    assert put.call_count == 0

    result, posted, put = _publish(authorised_bill, xero_entity, recreate=True)

    assert not isinstance(result, Exception), result
    assert posted.call_count == 1  # the void, refused
    assert put.call_count == 1 and put.call_args.kwargs["json"]["Invoices"][0]["Status"] == "DRAFT"
    assert _good_syncs(authorised_bill)[-1] == "inv-new"


def test_a_void_xero_refuses_because_the_bill_is_paid_says_paid(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation):
    sync = _make_successful_sync(authorised_bill)
    XeroBillSync.objects.filter(id=sync.id).update(response_status="AUTHORISED")
    xero_organisation["PeriodLockDate"] = "/Date(1777507200000+0000)/"
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = _held(
        authorised_bill, xero_entity, Status="PAID", AmountPaid=500.0)

    result, _, put = _publish(authorised_bill, xero_entity)

    assert isinstance(result, svc.XeroBillRefused) and result.code == svc.XERO_PAID_CODE
    assert put.call_count == 0


# ---- the route -------------------------------------------------------------------------------


def _route(api_client, auth_headers, bill_id, body=None):
    kwargs = {"content_type": "application/json", "data": body} if body is not None else {}
    return api_client.post(f"/api/v1/bills/{bill_id}/publish/", **kwargs, **auth_headers)


@pytest.fixture
def routed(monkeypatch, submitted_bill, test_user_entity):
    seen = {}

    def fake_publish(bill_id, entity_id, user_id, access_token, recreate=False):
        seen["recreate"] = recreate
        raise svc.XeroBillRefused(svc.XERO_DELETED, svc.XERO_DELETED_CODE)

    import bills.api as api_module

    monkeypatch.setattr(api_module, "publish_refusal", lambda *a, **k: None)
    monkeypatch.setattr(api_module, "resolve_xero_access_token_for_entity", lambda *a, **k: "tok")
    monkeypatch.setattr("bills.services.contact_service.restore_bill_contact", lambda *a, **k: [])
    monkeypatch.setattr(api_module, "publish_bill_to_xero", fake_publish)
    return seen


def test_the_route_takes_recreate_and_answers_409_with_the_code(api_client, auth_headers, submitted_bill, routed):
    resp = _route(api_client, auth_headers, submitted_bill.id, {"recreate": True})
    assert resp.status_code == 409, resp.content
    assert resp.json() == error_body(svc.XERO_DELETED, code=svc.XERO_DELETED_CODE)
    assert routed["recreate"] is True

    assert _route(api_client, auth_headers, submitted_bill.id).status_code == 409
    assert routed["recreate"] is False


@pytest.mark.parametrize("body", [{"recreate": "yes"}, {"all": True}, [True]])
def test_the_route_refuses_any_other_body(api_client, auth_headers, submitted_bill, routed, body):
    resp = _route(api_client, auth_headers, submitted_bill.id, body)
    assert resp.status_code == 422, resp.content
    assert "recreate" not in routed


# ---- bulk ------------------------------------------------------------------------------------


def _bulk(bills, entity):
    return bulk.publish_bills([str(b.id) for b in bills], str(entity.id), FAKE_USER_ID, FAKE_ACCESS_TOKEN)


def test_a_bulk_publish_never_makes_a_deleted_bill_again(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation, monkeypatch):
    monkeypatch.setattr(bulk, "publish_refusal", lambda *a, **k: None)
    monkeypatch.setattr(bulk, "_suppliers_of", lambda *a, **k: {})
    monkeypatch.setattr(bulk, "restore_bill_contact", lambda *a, **k: [])
    _make_successful_sync(authorised_bill)
    xero_organisation["bills"]["invoices"][FAKE_INVOICE_ID] = _held(authorised_bill, xero_entity, Status="DELETED")

    with patch(_POST, return_value=_refusal()), patch(_PUT) as put, patch(_FILES), patch(_SLIPS):
        result = _bulk([authorised_bill], xero_entity)

    assert result["published"] == [] and result["failed"][0]["detail"] == svc.XERO_DELETED
    assert put.call_count == 0
    authorised_bill.refresh_from_db()
    assert authorised_bill.published == Bill.PublishStatus.FAILED


def test_a_bulk_retry_of_a_bill_without_a_number_is_looked_for_never_sent_twice(
        authorised_bill, xero_entity, xero_user_entity, xero_organisation, monkeypatch):
    monkeypatch.setattr(bulk, "publish_refusal", lambda *a, **k: None)
    monkeypatch.setattr(bulk, "_suppliers_of", lambda *a, **k: {})
    monkeypatch.setattr(bulk, "restore_bill_contact", lambda *a, **k: [])
    monkeypatch.setattr(bulk, "_send_files_later", lambda *a, **k: None)
    Bill.objects.filter(id=authorised_bill.id).update(reference="")
    authorised_bill.refresh_from_db()
    # the last create got no answer: Xero may have made it
    XeroBillSync.objects.create(
        bill=authorised_bill, sync_direction=XeroBillSync.SyncDirection.OUTBOUND,
        sync_type=XeroBillSync.SyncType.CREATE_INVOICE, sync_status=XeroBillSync.SyncStatus.FAILED,
        request_type="ACCPAY", request_status="AUTHORISED", idempotency_key="lost", requested_by=FAKE_USER_ID,
        requested_at=datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC), http_status_code=None)
    xero_organisation["bills"]["found"] = [_held(authorised_bill, xero_entity, invoice_id="inv-made")]

    with patch(_PUT) as put:
        result = _bulk([authorised_bill], xero_entity)

    assert result["published"] == [str(authorised_bill.id)], result
    assert put.call_count == 0
    assert _good_syncs(authorised_bill) == ["inv-made"]
