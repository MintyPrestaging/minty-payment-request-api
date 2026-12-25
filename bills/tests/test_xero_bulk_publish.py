# ruff: noqa: F811 - the publish tests' fixtures are imported, and pytest passes them by name
"""Bulk Publish in batches (Step 2 of the bulk-publish fix, 2026-12-24).

* the organisation is read once and the suppliers checked in one call, whatever the number of bills;
* the new invoices go in one ``PUT /Invoices?summarizeErrors=false`` per 50, each bill keeping its own
  sync row; one refused bill never stops the others;
* an archived supplier refuses its bill only;
* Xero busy for a batch: every bill of it is "busy" (the web sends them again), the sync rows say why;
* a batch whose answer was lost: the next publish finds the invoices in Xero by number and adopts
  them - nothing is sent twice;
* a republish goes on its own, as before;
* the files follow on a background thread, without listing or deleting anything.
"""

from __future__ import annotations

import datetime
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import requests

from bills.models import Bill, XeroBillSync
from bills.services import xero_bulk_publish as bulk
from bills.services import xero_http
from bills.services import xero_publish_service as svc
from bills.tests.conftest import attach_invoice
from bills.tests.test_xero_publish import (  # noqa: F401 - fixtures, used by name
    FAKE_ACCESS_TOKEN,
    FAKE_USER_ID,
    _make_successful_sync,
    xero_entity,
    xero_user,
    xero_user_entity,
)


def _resp(status, body=None, headers=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = headers or {}
    resp.text = json.dumps(body) if body is not None else ""
    resp.json.return_value = body if body is not None else {}
    return resp


class FakeXero:
    """Xero as the bulk publish meets it: records every call; ``invoices`` answers each sent invoice
    (``None``: made; a string: refused with that message); ``contacts`` the suppliers' status."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.refuse: dict[str, str] = {}  # invoice number -> Xero's message
        self.archived: set[str] = set()  # contact ids archived in Xero
        self.put_answer = None  # a response or an exception for PUT /Invoices
        self.held: dict[str, dict] = {}  # invoice number -> invoice Xero holds already

    def get(self, url, *args, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url.endswith("/Organisation"):
            org = (kwargs.get("headers") or {}).get("Xero-Tenant-Id")
            return _resp(200, {"Organisations": [{"OrganisationID": org, "BaseCurrency": "HKD", "Name": "Acme"}]})
        if url.endswith("/Contacts"):
            ids = kwargs["params"]["IDs"].split(",")
            return _resp(200, {"Contacts": [
                {"ContactID": i, "ContactStatus": "ARCHIVED" if i in self.archived else "ACTIVE"} for i in ids]})
        if "/Contacts/" in url:
            guid = url.rsplit("/", 1)[-1]
            return _resp(200, {"Contacts": [
                {"ContactID": guid, "ContactStatus": "ARCHIVED" if guid in self.archived else "ACTIVE"}]})
        if url.endswith("/Invoices"):
            numbers = kwargs["params"]["InvoiceNumbers"].split(",")
            return _resp(200, {"Invoices": [self.held[n] for n in numbers if n in self.held]})
        raise AssertionError(f"unexpected GET {url}")

    def put(self, url, *args, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        assert url.endswith("/Invoices"), url
        if isinstance(self.put_answer, Exception):
            raise self.put_answer
        if self.put_answer is not None:
            return self.put_answer
        out = []
        for n, inv in enumerate(kwargs["json"]["Invoices"]):
            number = inv["InvoiceNumber"]
            if number in self.refuse:
                out.append({"InvoiceNumber": number, "InvoiceID": bulk._NO_ID, "HasErrors": True,
                            "StatusAttributeString": "ERROR",
                            "ValidationErrors": [{"Message": self.refuse[number]}]})
            else:
                out.append({"InvoiceNumber": number, "InvoiceID": f"inv-{number}", "Status": "AUTHORISED",
                            "StatusAttributeString": "OK", "Total": 100 + n, "AmountDue": 100 + n,
                            "AmountPaid": 0, "CurrencyCode": "HKD", "LineItems": []})
        return _resp(200, {"Invoices": out, "ProviderName": "Minty Test"})

    def sent(self, verb, ending):
        return [c for c in self.calls if c[0] == verb and c[1].endswith(ending)]


@pytest.fixture
def xero(monkeypatch):
    fake = FakeXero()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "put", fake.put)
    monkeypatch.setattr(bulk, "publish_refusal", lambda *a, **k: None)
    return fake


@pytest.fixture
def files_later(monkeypatch):
    queued: list = []
    monkeypatch.setattr(bulk, "_send_files_later", lambda created, *rest: queued.append((created, rest)))
    return queued


def _bills(entity, user, n, start=1) -> list[Bill]:
    out = []
    for i in range(start, start + n):
        bill = Bill.objects.create(
            entity_id=entity.id, contact=f"Supplier {i}", xero_contact_id=f"con-{i}",
            status=Bill.Status.SUBMITTED, amount=Decimal("100.00"), description=f"Bill {i}",
            reference=f"MB-{i:03d}", invoice_date=datetime.date(2026, 12, 1), due_date=datetime.date(2026, 12, 31),
            currency_code="HKD", xero_account_code="200", uploaded_by=user.id,
        )
        attach_invoice(bill)
        out.append(bill)
    return out


def _publish(bills, entity):
    return bulk.publish_bills([str(b.id) for b in bills], str(entity.id), FAKE_USER_ID, FAKE_ACCESS_TOKEN)


@pytest.mark.django_db
def test_many_new_bills_go_in_one_invoices_call(xero, files_later, xero_entity, xero_user, xero_user_entity):
    bills = _bills(xero_entity, xero_user, 3)
    result = _publish(bills, xero_entity)

    assert result["published"] == [str(b.id) for b in bills] and result["failed"] == []
    assert result["files_uploading"] == 3
    (put,) = xero.sent("PUT", "/Invoices")
    assert put[2]["params"] == {"summarizeErrors": "false"}
    assert [i["InvoiceNumber"] for i in put[2]["json"]["Invoices"]] == ["MB-001", "MB-002", "MB-003"]
    assert put[2]["headers"]["Idempotency-Key"]
    assert len(xero.sent("GET", "/Organisation")) == 1 and len(xero.sent("GET", "/Contacts")) == 1
    assert not [c for c in xero.calls if "/Contacts/" in c[1]], "no supplier is asked for on its own"
    for bill in bills:
        bill.refresh_from_db()
        assert bill.published == Bill.PublishStatus.PUBLISHED
        sync = XeroBillSync.objects.get(bill=bill)
        assert sync.sync_status == XeroBillSync.SyncStatus.SUCCESS
        assert sync.response_invoice_id == f"inv-{bill.reference}"
        assert sync.payload.request_json["Invoices"][0]["InvoiceNumber"] == bill.reference
    (created, _), = files_later
    assert [b for b, _ in created] == [str(b.id) for b in bills]


@pytest.mark.django_db
def test_one_refused_bill_never_stops_the_others(xero, files_later, xero_entity, xero_user, xero_user_entity):
    bills = _bills(xero_entity, xero_user, 3)
    xero.refuse["MB-002"] = "Account code '999' is not a valid code for this document."

    result = _publish(bills, xero_entity)

    assert result["published"] == [str(bills[0].id), str(bills[2].id)]
    (refused,) = result["failed"]
    assert refused["id"] == str(bills[1].id) and refused["status"] == 422 and not refused.get("busy")
    assert "Account code '999'" in refused["detail"]
    bills[1].refresh_from_db()
    assert bills[1].published == Bill.PublishStatus.FAILED
    sync = XeroBillSync.objects.get(bill=bills[1])
    assert sync.sync_status == XeroBillSync.SyncStatus.FAILED and "999" in sync.error_message


@pytest.mark.django_db
def test_an_archived_supplier_refuses_its_bill_only(xero, files_later, xero_entity, xero_user, xero_user_entity):
    bills = _bills(xero_entity, xero_user, 3)
    xero.archived.add("con-2")

    result = _publish(bills, xero_entity)

    assert result["published"] == [str(bills[0].id), str(bills[2].id)]
    (refused,) = result["failed"]
    assert refused["status"] == 409 and refused["code"] == "contact_archived"
    assert refused["contact"]["name"] == "Supplier 2"
    (put,) = xero.sent("PUT", "/Invoices")
    assert [i["InvoiceNumber"] for i in put[2]["json"]["Invoices"]] == ["MB-001", "MB-003"]


@pytest.mark.django_db
def test_a_busy_batch_makes_each_bill_busy_and_says_why(xero, files_later, xero_entity, xero_user,
                                                       xero_user_entity, monkeypatch):
    from minty_shared import ratelimit

    monkeypatch.setattr(ratelimit, "sleep", lambda s: None)
    bills = _bills(xero_entity, xero_user, 2)
    xero.put_answer = _resp(429, None, {"Retry-After": "40", "X-Rate-Limit-Problem": "minute"})

    result = _publish(bills, xero_entity)

    assert result["published"] == [] and result["files_uploading"] == 0
    assert [(f["status"], f["busy"], f["detail"]) for f in result["failed"]] == [
        (503, True, xero_http.XERO_BUSY)] * 2
    for bill in bills:
        assert XeroBillSync.objects.get(bill=bill).error_message == svc.XERO_RATE_LIMITED
    assert files_later == []


@pytest.mark.django_db
def test_a_lost_answer_is_found_in_xero_and_never_sent_twice(xero, files_later, xero_entity, xero_user,
                                                             xero_user_entity):
    bills = _bills(xero_entity, xero_user, 2)
    xero.put_answer = requests.ConnectionError("connection reset")
    first = _publish(bills, xero_entity)
    assert [f["status"] for f in first["failed"]] == [503, 503]
    assert all(XeroBillSync.objects.get(bill=b).http_status_code is None for b in bills)

    # Xero made the first one before the answer was lost
    xero.held["MB-001"] = {"InvoiceNumber": "MB-001", "InvoiceID": "inv-made", "Type": "ACCPAY",
                           "Status": "AUTHORISED", "Contact": {"ContactID": "con-1"}, "Total": 100,
                           "AmountDue": 100, "AmountPaid": 0, "CurrencyCode": "HKD", "LineItems": []}
    xero.put_answer = None
    xero.calls.clear()
    second = _publish(bills, xero_entity)

    assert second["published"] == [str(bills[0].id), str(bills[1].id)] and second["failed"] == []
    (lookup,) = xero.sent("GET", "/Invoices")
    assert lookup[2]["params"] == {"InvoiceNumbers": "MB-001,MB-002"}
    (put,) = xero.sent("PUT", "/Invoices")
    assert [i["InvoiceNumber"] for i in put[2]["json"]["Invoices"]] == ["MB-002"], "MB-001 was not sent again"
    adopted = XeroBillSync.objects.filter(bill=bills[0], sync_status=XeroBillSync.SyncStatus.SUCCESS).get()
    assert adopted.response_invoice_id == "inv-made"


@pytest.mark.django_db
def test_a_bill_xero_may_hold_is_not_sent_when_the_lookup_fails(xero, files_later, xero_entity, xero_user,
                                                                xero_user_entity, monkeypatch):
    (bill,) = _bills(xero_entity, xero_user, 1)
    xero.put_answer = requests.ConnectionError("reset")
    _publish([bill], xero_entity)
    xero.put_answer = None
    real_get = xero.get
    monkeypatch.setattr(requests, "get", lambda url, *a, **k: _resp(500, {"Message": "oops"})
                        if url.endswith("/Invoices") else real_get(url, *a, **k))
    xero.calls.clear()

    result = _publish([bill], xero_entity)

    assert result["published"] == [] and result["failed"][0]["detail"] == bulk.NOT_CHECKED
    assert xero.sent("PUT", "/Invoices") == []


@pytest.mark.django_db
def test_batches_hold_at_most_batch_size(xero, files_later, xero_entity, xero_user, xero_user_entity,
                                         monkeypatch):
    monkeypatch.setattr(bulk, "BATCH_SIZE", 2)
    bills = _bills(xero_entity, xero_user, 5)
    result = _publish(bills, xero_entity)
    assert len(result["published"]) == 5
    assert [len(c[2]["json"]["Invoices"]) for c in xero.sent("PUT", "/Invoices")] == [2, 2, 1]
    assert len(xero.sent("GET", "/Organisation")) == 1


@pytest.mark.django_db
def test_a_republish_goes_on_its_own(xero, files_later, xero_entity, xero_user, xero_user_entity):
    new, old = _bills(xero_entity, xero_user, 2)
    _make_successful_sync(old, invoice_id="inv-old")
    with patch.object(svc, "_update_bill_to_xero") as updated:
        result = _publish([new, old], xero_entity)
    assert result["published"] == [str(old.id), str(new.id)]
    assert updated.call_args.args[0].id == old.id
    (put,) = xero.sent("PUT", "/Invoices")
    assert [i["InvoiceNumber"] for i in put[2]["json"]["Invoices"]] == [new.reference]
    assert [b for b, _ in files_later[0][0]] == [str(new.id)], "a republish sends its own files"


@pytest.mark.django_db
def test_a_bill_of_another_entity_is_not_found(xero, files_later, xero_entity, xero_user, xero_user_entity):
    import uuid

    result = bulk.publish_bills([str(uuid.uuid4())], str(xero_entity.id), FAKE_USER_ID, FAKE_ACCESS_TOKEN)
    assert result["failed"][0]["status"] == 404 and xero.calls == []


@pytest.mark.django_db
def test_a_refusal_from_the_books_refuses_that_bill_before_xero(xero, files_later, xero_entity, xero_user,
                                                                xero_user_entity, monkeypatch):
    bills = _bills(xero_entity, xero_user, 2)
    monkeypatch.setattr(bulk, "publish_refusal",
                        lambda entity_id, bill, token=None: "Match the accounts first." if bill.id == bills[0].id
                        else None)
    result = _publish(bills, xero_entity)
    assert result["published"] == [str(bills[1].id)]
    assert result["failed"] == [{"id": str(bills[0].id), "detail": "Match the accounts first.", "status": 422}]


# ---- the files ---------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_files_go_bill_by_bill_as_new_invoices_and_one_failure_stops_nothing(xero_entity, xero_user,
                                                                                   xero_user_entity):
    bills = _bills(xero_entity, xero_user, 2)
    syncs = [_make_successful_sync(b, invoice_id=f"inv-{b.reference}") for b in bills]
    seen = []

    def files(bill, sync, entity_id, user_id, org, *, fresh=False):
        seen.append((bill.id, fresh))
        if bill.id == bills[0].id:
            raise RuntimeError("B2 hiccup")

    with (patch.object(svc, "_upload_bill_attachments_to_xero", side_effect=files),
          patch.object(svc, "_upload_existing_bankslips_to_xero") as slips,
          patch.object(bulk, "record_job_error") as job_error):
        bulk.send_files([(str(b.id), str(s.id)) for b, s in zip(bills, syncs, strict=True)], str(xero_entity.id),
                        FAKE_USER_ID, "org")
    assert seen == [(bills[0].id, True), (bills[1].id, True)]
    assert slips.call_count == 1 and job_error.call_count == 1


# ---- the endpoint ------------------------------------------------------------------------------------


# the endpoint's 202 and its door: test_publish_queue.py (bulk publish in the background, 2026-12-24)


@pytest.mark.django_db
def test_the_endpoint_refuses_bad_ids_and_too_many(api_client, auth_headers, test_user_entity):
    import uuid

    bad = api_client.post("/api/v1/bills/publish/", data=json.dumps({"bill_ids": ["nope"]}),
                          content_type="application/json", **auth_headers)
    many = api_client.post("/api/v1/bills/publish/",
                           data=json.dumps({"bill_ids": [str(uuid.uuid4()) for _ in range(201)]}),
                           content_type="application/json", **auth_headers)
    assert bad.status_code == 422 and many.status_code == 422


@pytest.mark.django_db
def test_a_bulk_published_bill_records_its_xero_organisation(xero, files_later, xero_entity, xero_user,
                                                             xero_user_entity):
    """TESTING 2026-12-25: bulk publish stored only the Idempotency-Key, so a bill published in bulk read
    as in whatever organisation the company had later. Created and adopted rows both name the org."""
    bills = _bills(xero_entity, xero_user, 2)
    xero.held["MB-001"] = {"InvoiceNumber": "MB-001", "InvoiceID": "inv-made", "Type": "ACCPAY",
                           "Status": "AUTHORISED", "Contact": {"ContactID": "con-1"}, "Total": 100,
                           "AmountDue": 100, "AmountPaid": 0, "CurrencyCode": "HKD", "LineItems": []}
    xero.put_answer = requests.ConnectionError("connection reset")
    _publish(bills, xero_entity)  # MB-001 becomes "may be in Xero"
    xero.put_answer = None
    result = _publish(bills, xero_entity)
    assert result["failed"] == []

    for bill in bills:
        sync = XeroBillSync.objects.get(bill=bill, sync_status=XeroBillSync.SyncStatus.SUCCESS)
        assert sync.payload.request_headers["Xero-Tenant-Id"] == str(xero_entity.xero_org_id)
        assert svc._sync_org(sync) == str(xero_entity.xero_org_id)


@pytest.mark.django_db
def test_after_a_move_to_another_organisation_a_bulk_published_bill_is_not_in_xero(
        xero, files_later, xero_entity, xero_user, xero_user_entity):
    """The republish path: after the company moves to another Xero organisation, a bill published in bulk
    under the old one is not in Xero (no false 409 'deleted in Xero'); its sync is the other org's."""
    (bill,) = _bills(xero_entity, xero_user, 1)
    _publish([bill], xero_entity)
    old_org = str(xero_entity.xero_org_id)
    assert svc.bills_in_xero(xero_entity.id, [bill.id]) == {str(bill.id)}

    new_org = "00000000-0000-4000-8000-0000000000aa"
    type(xero_entity).objects.filter(id=xero_entity.id).update(xero_org_id=new_org)

    assert svc.bills_in_xero(xero_entity.id, [bill.id]) == set()
    mine, foreign = svc._select_successful_sync(str(bill.id), new_org)
    assert mine is None and foreign is not None and svc._sync_org(foreign) == old_org
