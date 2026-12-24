# ruff: noqa: F811 - the publish tests' fixtures are imported, and pytest passes them by name
"""Bulk publish without losing a bill or a file (2026-12-24, Step 1).

* a retry after Xero's answer was lost sends the same ``Idempotency-Key`` (never a second invoice);
* two people publishing one bill at once: the second gets 409, nothing sent;
* a published bill says how many of its files Minty has no Xero id for, and "Upload again" puts only
  those on the invoice - a file Xero already has is recorded, not sent twice; the invoice itself is
  never sent again;
* a 503 for Xero tells the front end when to try again (``Retry-After``);
* every Xero call takes its turn in the organisation's shared budget (``xero_gate``).
"""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from minty_db.models import Entity

from bills.models import Attachment, Bill, BillAttachment, XeroBillSync, XeroBillSyncPayload
from bills.services import xero_http
from bills.services import xero_publish_service as svc
from bills.tests.conftest import attach_invoice
from bills.tests.test_xero_publish import (  # noqa: F401 - fixtures, used by name
    FAKE_ACCESS_TOKEN,
    FAKE_USER_ID,
    _xero_200,
    authorised_bill,
    xero_entity,
    xero_user,
    xero_user_entity,
)

ORG = "a6481110-b014-4d1b-a957-437455e73510"
INVOICE = "inv-777"
NUMBER = "INV-0777"


def _answer(status, body=None, headers=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = headers or {}
    resp.text = "{}" if body is not None else ""
    resp.json.return_value = body if body is not None else {}
    return resp


@pytest.fixture
def live(test_entity):
    Entity.objects.filter(id=test_entity.id).update(
        xero_org_id=ORG, status="connected", setup_mode="xero"
    )
    return Entity.objects.get(id=test_entity.id)


@pytest.fixture
def published(live, draft_bill):
    """A published bill with one file on its Xero invoice and one Minty has no Xero id for."""
    sent = attach_invoice(draft_bill, "invoice.pdf")
    BillAttachment.objects.filter(id=sent.id).update(
        xero_attachment_id="file-0", xero_filename=f"{NUMBER}_PAYMENTREQUEST.pdf"
    )
    lost = attach_invoice(draft_bill, "receipt.pdf")
    BillAttachment.objects.filter(id=lost.id).update(
        created_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=5)
    )
    Bill.objects.filter(id=draft_bill.id).update(
        published=Bill.PublishStatus.PUBLISHED, status="submitted"
    )
    sync = XeroBillSync.objects.create(
        bill=draft_bill,
        sync_direction=XeroBillSync.SyncDirection.OUTBOUND,
        sync_type=XeroBillSync.SyncType.CREATE_INVOICE,
        sync_status=XeroBillSync.SyncStatus.SUCCESS,
        response_invoice_id=INVOICE,
        response_invoice_number=NUMBER,
        idempotency_key="k-1",
        requested_at=datetime.datetime(2026, 12, 23, tzinfo=datetime.UTC),
    )
    XeroBillSyncPayload.objects.create(xero_bill_sync=sync, request_headers={"Xero-Tenant-Id": ORG})
    bill = Bill.objects.get(id=draft_bill.id)
    bill.lost_file = lost
    return bill


# ---- Idempotency-Key ------------------------------------------------------------------------------


def _failed_attempt(bill, payload, *, status=None, key="key-lost"):
    sync = XeroBillSync.objects.create(
        bill=bill,
        sync_direction=XeroBillSync.SyncDirection.OUTBOUND,
        sync_type=XeroBillSync.SyncType.CREATE_INVOICE,
        sync_status=XeroBillSync.SyncStatus.FAILED,
        http_status_code=status,
        idempotency_key=key,
    )
    XeroBillSyncPayload.objects.create(xero_bill_sync=sync, request_json=payload)
    return sync


@pytest.mark.django_db
def test_a_retry_after_an_unanswered_attempt_sends_the_same_key(draft_bill):
    payload = {"Invoices": [{"Total": "100.00"}]}
    _failed_attempt(draft_bill, payload)  # timed out: no answer from Xero
    assert (
        svc._idempotency_key(draft_bill, XeroBillSync.SyncType.CREATE_INVOICE, payload)
        == "key-lost"
    )
    _failed_attempt(draft_bill, payload, status=502, key="key-502")  # Xero failed itself: same
    assert (
        svc._idempotency_key(draft_bill, XeroBillSync.SyncType.CREATE_INVOICE, payload) == "key-502"
    )


@pytest.mark.django_db
def test_a_new_key_when_the_bill_changed_or_xero_refused(draft_bill):
    _failed_attempt(draft_bill, {"Invoices": [{"Total": "100.00"}]})
    assert (
        svc._idempotency_key(
            draft_bill, XeroBillSync.SyncType.CREATE_INVOICE, {"Invoices": [{"Total": "90.00"}]}
        )
        != "key-lost"
    )
    _failed_attempt(draft_bill, {"Invoices": [{"Total": "90.00"}]}, status=400, key="key-400")
    assert (
        svc._idempotency_key(
            draft_bill, XeroBillSync.SyncType.CREATE_INVOICE, {"Invoices": [{"Total": "90.00"}]}
        )
        != "key-400"
    )


@pytest.mark.django_db
def test_the_invoice_is_sent_with_its_key(authorised_bill, xero_entity, xero_user_entity):
    bill, entity = authorised_bill, xero_entity
    with (
        patch("bills.services.xero_publish_service.requests.put", return_value=_xero_200()) as put,
        patch("bills.services.xero_publish_service._upload_bill_attachments_to_xero"),
        patch("bills.services.xero_publish_service._upload_existing_bankslips_to_xero"),
    ):
        svc.publish_bill_to_xero(str(bill.id), entity.id, FAKE_USER_ID, FAKE_ACCESS_TOKEN)
    sent = put.call_args.kwargs["headers"]["Idempotency-Key"]
    sync = XeroBillSync.objects.get(bill=bill)
    assert sent == sync.idempotency_key and len(sent) <= 128


# ---- one publish of a bill at a time --------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_a_second_publish_of_the_same_bill_is_refused_and_nothing_sent(
    api_client, auth_headers, test_user_entity, draft_bill
):
    if connection.vendor != "postgresql":
        pytest.skip("advisory locks are Postgres's")
    import psycopg2

    other = psycopg2.connect(**connection.get_connection_params())
    other.autocommit = True
    try:
        with other.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                [f"xero-publish:{draft_bill.id}"],
            )
        with patch("bills.api.publish_bill_to_xero", side_effect=AssertionError("sent")):
            resp = api_client.post(f"/api/v1/bills/{draft_bill.id}/publish/", **auth_headers)
            again = api_client.post(
                f"/api/v1/bills/{draft_bill.id}/xero/attachments/", **auth_headers
            )
        assert resp.status_code == 409 and resp.json()["detail"] == svc.PUBLISHING_ALREADY
        assert again.status_code == 409
    finally:
        other.close()
    with (
        connection.cursor() as cur
    ):  # the request let go of nothing it did not hold, and holds nothing
        cur.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        )
        assert cur.fetchone()[0] == 0


# ---- a 503 says when to try again -----------------------------------------------------------------


@pytest.mark.django_db
def test_a_busy_publish_answers_503_with_retry_after(
    api_client, auth_headers, test_user_entity, submitted_bill, live
):
    from bills.services.contact_service import XeroUnreachable

    with (
        patch("bills.api.publish_refusal", return_value=None),
        patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"),
        patch("bills.services.contact_service.restore_bill_contact", return_value=[]),
        patch("bills.api.publish_bill_to_xero", side_effect=XeroUnreachable(xero_http.XERO_BUSY)),
    ):
        resp = api_client.post(f"/api/v1/bills/{submitted_bill.id}/publish/", **auth_headers)
    assert resp.status_code == 503, resp.content
    assert resp["Retry-After"] == str(xero_http.RETRY_AFTER_SECONDS)
    assert resp.json()["detail"] == xero_http.XERO_BUSY


# ---- files Minty has no Xero id for ---------------------------------------------------------------


@pytest.mark.django_db
def test_a_published_bill_counts_its_files_not_in_xero(published, draft_bill):
    assert svc.files_missing_in_xero(published) == 1
    shared = BillAttachment.objects.create(
        bill=published, attachment=published.lost_file.attachment, attachment_role="invoice"
    )
    assert svc.files_missing_in_xero(published) == 1, "a file shared by two rows counts once"
    Attachment.objects.filter(id=published.lost_file.attachment_id).update(is_deleted=True)
    assert svc.files_missing_in_xero(published) == 0, "a deleted file is not missing"
    assert shared.id
    Bill.objects.filter(id=published.id).update(published=Bill.PublishStatus.DRAFT)
    assert svc.files_missing_in_xero(Bill.objects.get(id=published.id)) == 0


def _s3_with(data=b"%PDF"):
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=data))}
    return s3


def _upload_again(api_client, auth_headers, bill):
    return api_client.post(f"/api/v1/bills/{bill.id}/xero/attachments/", **auth_headers)


@pytest.mark.django_db
def test_upload_again_records_a_file_xero_already_has_without_sending_it(
    api_client, auth_headers, test_user_entity, published
):
    in_xero = [
        {"FileId": "file-0", "Name": f"{NUMBER}_PAYMENTREQUEST.pdf"},
        {"FileId": "file-1", "Name": f"{NUMBER}_PAYMENTREQUEST_1.pdf"},
    ]
    with (
        patch(
            "bills.services.xero_publish_service.resolve_xero_access_token_for_entity",
            return_value="tok",
        ),
        patch("requests.get", return_value=_answer(200, in_xero)),
        patch("requests.post", side_effect=AssertionError("a file sent twice")),
        patch("requests.put", side_effect=AssertionError("the invoice sent again")),
    ):
        resp = _upload_again(api_client, auth_headers, published)
    assert resp.status_code == 200, resp.content
    assert resp.json()["xero_files_missing"] == 0
    row = BillAttachment.objects.get(id=published.lost_file.id)
    assert (row.xero_attachment_id, row.xero_filename) == (
        "file-1",
        f"{NUMBER}_PAYMENTREQUEST_1.pdf",
    )


@pytest.mark.django_db
def test_upload_again_sends_a_missing_file_and_touches_nothing_else(
    api_client, auth_headers, test_user_entity, published
):
    posts = [
        _answer(201, {"FileId": "file-new"}),
        _answer(201, {}),
    ]  # upload, then link to the invoice
    with (
        patch(
            "bills.services.xero_publish_service.resolve_xero_access_token_for_entity",
            return_value="tok",
        ),
        patch("bills.services.xero_publish_service._get_s3_client", return_value=_s3_with()),
        patch("requests.get", return_value=_answer(404)),
        patch("requests.post", side_effect=posts) as post,
        patch("requests.put", side_effect=AssertionError("the invoice sent again")),
        patch("requests.delete", side_effect=AssertionError("a file deleted")),
    ):
        resp = _upload_again(api_client, auth_headers, published)
    assert resp.status_code == 200, resp.content
    assert resp.json()["xero_files_missing"] == 0
    assert BillAttachment.objects.get(id=published.lost_file.id).xero_attachment_id == "file-new"
    assert BillAttachment.objects.get(xero_attachment_id="file-0"), "the file already there is kept"
    assert post.call_args_list[1].args[0].endswith("/Files/file-new/Associations")


@pytest.mark.django_db
def test_upload_again_while_xero_is_busy_answers_503_and_keeps_the_file_missing(
    api_client, auth_headers, test_user_entity, published, monkeypatch
):
    from minty_shared import ratelimit

    monkeypatch.setattr(ratelimit, "sleep", lambda s: None)
    busy = _answer(429, headers={"Retry-After": "40"})
    with (
        patch(
            "bills.services.xero_publish_service.resolve_xero_access_token_for_entity",
            return_value="tok",
        ),
        patch("requests.get", return_value=busy),
    ):
        resp = _upload_again(api_client, auth_headers, published)
    assert resp.status_code == 503
    assert resp["Retry-After"] == str(xero_http.RETRY_AFTER_SECONDS)
    assert not BillAttachment.objects.get(id=published.lost_file.id).xero_attachment_id


@pytest.mark.django_db
def test_upload_again_refuses_a_bill_not_published(
    api_client, auth_headers, test_user_entity, draft_bill, live
):
    resp = _upload_again(api_client, auth_headers, draft_bill)
    assert resp.status_code == 422


@pytest.mark.django_db
def test_upload_again_never_reads_a_failed_file_list_as_empty(published):
    with (
        patch(
            "bills.services.xero_publish_service.resolve_xero_access_token_for_entity",
            return_value="tok",
        ),
        patch("requests.get", return_value=_answer(500, {})),
        patch("requests.post", side_effect=AssertionError("sent without knowing what Xero has")),
    ):
        with pytest.raises(svc.BillValidationError):
            svc.upload_missing_attachments(str(published.id), published.entity_id, "u-1")


# ---- the shared budget ----------------------------------------------------------------------------


def test_every_xero_call_takes_its_turn_in_the_organisations_budget(settings, monkeypatch):
    from contextlib import contextmanager

    from minty_shared.django import xero_gate

    settings.MINTY_XERO_GATE = True
    turns = []

    @contextmanager
    def turn(org):
        turns.append(org)
        yield

    monkeypatch.setattr(xero_gate, "turn", turn)
    with patch("requests.get", return_value=_answer(200, {})):
        xero_http.send(
            "get", "https://api.xero.com/api.xro/2.0/Organisation", headers={"Xero-Tenant-Id": ORG}
        )
        xero_http.send(
            "get", "https://api.xero.com/connections", headers={"Authorization": "Bearer t"}
        )
    assert turns == [ORG], "the connections list is not an organisation's call"


def test_a_call_the_budget_holds_back_reads_as_xero_busy(settings, monkeypatch):
    from contextlib import contextmanager

    from minty_shared.django import xero_gate

    settings.MINTY_XERO_GATE = True

    @contextmanager
    def turn(org):
        raise xero_gate.GateBusy(org, 30)
        yield

    monkeypatch.setattr(xero_gate, "turn", turn)
    with patch("requests.post", side_effect=AssertionError("sent")):
        with pytest.raises(xero_http.XeroBusy):
            svc._upload_file_to_xero_files_api("tok", ORG, "a.pdf", b"x", "application/pdf")


def test_the_browser_may_read_when_to_publish_again(api_client, settings):
    """A 503's Retry-After is not a CORS-safelisted header: without this the web never sees it."""
    resp = api_client.get("/api/v1/bills/", HTTP_ORIGIN=settings.PAYMENT_REQUEST_WEB_URL)
    assert "retry-after" in resp["Access-Control-Expose-Headers"].lower()
