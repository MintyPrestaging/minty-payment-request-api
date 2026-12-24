# ruff: noqa: F811 - the publish tests' fixtures are imported, and pytest passes them by name
"""Xero's rate limit (429) in Payment Request (2026-12-23).

2026-12-21 and 2026-12-23: a run of publishes spent Xero's 60 calls a minute for the organisation.
Refused publishes read "Xero rejected the invoice:" with nothing after the colon, and 9 of LOVE AND
PEACE's bills went into Xero without their files (an upload or association refused with 429 was
never sent again). Now every Xero call waits out a short limit (``minty_shared.ratelimit``), a
publish still refused says Xero is busy (503), and a file still refused is sent again on a
background thread that waits as long as Xero says.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from bills.models import Bill, BillAttachment
from bills.services import xero_http
from bills.services import xero_publish_service as svc
from bills.services.contact_service import XeroUnreachable, xero_contact_status
from bills.tests.test_xero_publish import (  # noqa: F401 - fixtures, used by name
    _PUT_PATH,
    _UPLOAD_ATTACHMENTS_PATH,
    _UPLOAD_BANKSLIPS_PATH,
    FAKE_ACCESS_TOKEN,
    FAKE_ORG_ID,
    FAKE_USER_ID,
    _make_successful_sync,
    authorised_bill,
    xero_entity,
    xero_user,
    xero_user_entity,
)

_TOKEN_PATH = "bills.services.xero_publish_service.resolve_xero_access_token_for_entity"


@pytest.fixture
def slept(monkeypatch) -> list:
    from minty_shared import ratelimit

    waits: list = []
    monkeypatch.setattr(ratelimit, "sleep", waits.append)
    return waits


def _limited(seconds, problem="minute") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 429
    resp.headers = {"Retry-After": str(seconds), "X-Rate-Limit-Problem": problem}
    resp.text = ""
    resp.json.return_value = {}
    return resp


def _ok(status, body) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.text = "{}"
    resp.json.return_value = body
    return resp


def _the_file(bill) -> BillAttachment:
    return BillAttachment.objects.filter(bill=bill).select_related("attachment").first()


# ---- the Files API ----------------------------------------------------------------------------


def test_a_short_limit_on_a_file_upload_is_waited_out(slept):
    with patch("requests.post", side_effect=[_limited(2), _ok(201, {"FileId": "f-1"})]):
        assert svc._upload_file_to_xero_files_api(FAKE_ACCESS_TOKEN, FAKE_ORG_ID, "a.pdf", b"x",
                                                  "application/pdf") == "f-1"
    assert slept == [2.0]


def test_an_upload_xero_keeps_refusing_is_busy(slept):
    with patch("requests.post", return_value=_limited(40)), pytest.raises(xero_http.XeroBusy) as busy:
        svc._upload_file_to_xero_files_api(FAKE_ACCESS_TOKEN, FAKE_ORG_ID, "a.pdf", b"x", "application/pdf")
    assert busy.value.file_id is None and slept == []


def test_an_association_xero_keeps_refusing_is_busy_and_names_the_uploaded_file(slept):
    with (patch("requests.post", side_effect=[_ok(201, {"FileId": "f-9"}), _limited(40)]),
          pytest.raises(xero_http.XeroBusy) as busy):
        svc._upload_and_associate_bill_attachment(FAKE_ACCESS_TOKEN, FAKE_ORG_ID, "inv-1", "a.pdf", b"x",
                                                  "application/pdf")
    assert busy.value.file_id == "f-9"


# ---- the invoice ------------------------------------------------------------------------------


@pytest.mark.django_db
def test_an_invoice_xero_keeps_refusing_says_busy_never_rejected(authorised_bill, xero_entity, xero_user_entity,
                                                                 slept):
    with patch(_PUT_PATH, return_value=_limited(40)), patch(_UPLOAD_ATTACHMENTS_PATH), patch(_UPLOAD_BANKSLIPS_PATH):
        with pytest.raises(XeroUnreachable) as refused:
            svc.publish_bill_to_xero(str(authorised_bill.id), xero_entity.id, FAKE_USER_ID, FAKE_ACCESS_TOKEN)
    assert str(refused.value) == xero_http.XERO_BUSY
    authorised_bill.refresh_from_db()
    assert authorised_bill.published == Bill.PublishStatus.FAILED


@pytest.mark.django_db
def test_a_429_says_so_on_the_sync_row_and_the_history(authorised_bill, xero_entity, xero_user_entity, slept):
    """TESTING on dev-*, 2026-12-24: a 429's empty body left the sync row's error empty and the
    history read "Publish failed: " with nothing after it."""
    from bills.models import Audit, XeroBillSync

    with patch(_PUT_PATH, return_value=_limited(40)), patch(_UPLOAD_ATTACHMENTS_PATH), patch(_UPLOAD_BANKSLIPS_PATH):
        with pytest.raises(XeroUnreachable):
            svc.publish_bill_to_xero(str(authorised_bill.id), xero_entity.id, FAKE_USER_ID, FAKE_ACCESS_TOKEN)
    sync = XeroBillSync.objects.get(bill=authorised_bill)
    assert sync.error_message == svc.XERO_RATE_LIMITED
    audit = Audit.objects.filter(bill=authorised_bill).order_by("-created_at").first()
    assert audit.detail == f"Publish failed: {svc.XERO_RATE_LIMITED}"


@pytest.mark.django_db
def test_a_short_limit_on_the_invoice_is_waited_out(authorised_bill, xero_entity, xero_user_entity, slept):
    from bills.tests.test_xero_publish import _xero_200

    with (patch(_PUT_PATH, side_effect=[_limited(2), _xero_200()]), patch(_UPLOAD_ATTACHMENTS_PATH),
          patch(_UPLOAD_BANKSLIPS_PATH)):
        svc.publish_bill_to_xero(str(authorised_bill.id), xero_entity.id, FAKE_USER_ID, FAKE_ACCESS_TOKEN)
    authorised_bill.refresh_from_db()
    assert authorised_bill.published == Bill.PublishStatus.PUBLISHED and slept == [2.0]


@pytest.mark.django_db
def test_a_republish_xero_keeps_refusing_says_busy(authorised_bill, xero_entity, xero_user_entity, slept):
    _make_successful_sync(authorised_bill)
    with (patch("bills.services.xero_publish_service.requests.post", return_value=_limited(40)),
          patch(_UPLOAD_ATTACHMENTS_PATH), patch(_UPLOAD_BANKSLIPS_PATH)):
        with pytest.raises(XeroUnreachable) as refused:
            svc.publish_bill_to_xero(str(authorised_bill.id), xero_entity.id, FAKE_USER_ID, FAKE_ACCESS_TOKEN)
    assert str(refused.value) == xero_http.XERO_BUSY


@pytest.mark.django_db
def test_a_contact_check_xero_keeps_refusing_says_busy(slept):
    with patch("requests.get", return_value=_limited(40)), pytest.raises(XeroUnreachable) as refused:
        xero_contact_status(FAKE_ORG_ID, FAKE_ACCESS_TOKEN, "con-1")
    assert str(refused.value) == xero_http.XERO_BUSY


# ---- files sent again -------------------------------------------------------------------------


def _sync(bill):
    from bills.models import XeroBillSync

    sync = _make_successful_sync(bill, invoice_id="inv-1")
    return XeroBillSync.objects.get(id=sync.id)


@pytest.mark.django_db
def test_a_file_xero_is_busy_for_is_handed_to_the_background_resend(authorised_bill, xero_entity, xero_user_entity):
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=b"PDFDATA"))}
    with (patch(_TOKEN_PATH, return_value=FAKE_ACCESS_TOKEN), patch.object(svc, "_get_s3_client", return_value=s3),
          patch.object(svc, "_get_xero_files_for_invoice", return_value=[]),
          patch.object(svc, "_upload_and_associate_bill_attachment", side_effect=xero_http.XeroBusy("f-3")),
          patch.object(svc, "_resend_attachments_later") as later):
        svc._upload_bill_attachments_to_xero(authorised_bill, _sync(authorised_bill), xero_entity.id, FAKE_USER_ID,
                                             FAKE_ORG_ID)

    (args, _), = later.call_args_list
    bill_id, invoice_id, entity_id, user_id, org, items = args
    ba = _the_file(authorised_bill)
    assert (bill_id, invoice_id, org) == (str(authorised_bill.id), "inv-1", FAKE_ORG_ID)
    assert [(i["bill_attachment_id"], i["file_id"], i["data"]) for i in items] == [(str(ba.id), "f-3", b"PDFDATA")]
    assert items[0]["filename"].endswith("_PAYMENTREQUEST.pdf")
    assert ba.xero_attachment_id == ""


@pytest.mark.django_db
def test_a_refusal_that_is_not_the_rate_limit_is_not_sent_again(authorised_bill, xero_entity, xero_user_entity):
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=b"PDFDATA"))}
    with (patch(_TOKEN_PATH, return_value=FAKE_ACCESS_TOKEN), patch.object(svc, "_get_s3_client", return_value=s3),
          patch.object(svc, "_get_xero_files_for_invoice", return_value=[]),
          patch.object(svc, "_upload_and_associate_bill_attachment", return_value=None),
          patch.object(svc, "_resend_attachments_later") as later):
        svc._upload_bill_attachments_to_xero(authorised_bill, _sync(authorised_bill), xero_entity.id, FAKE_USER_ID,
                                             FAKE_ORG_ID)
    later.assert_not_called()


def _item(ba, file_id=None):
    return {"bill_attachment_id": str(ba.id), "filename": "INV-0042_PAYMENTREQUEST.pdf", "data": b"PDFDATA",
            "content_type": "application/pdf", "file_id": file_id}


@pytest.mark.django_db
def test_the_resend_waits_as_long_as_xero_says_and_keeps_the_file(authorised_bill, xero_entity, xero_user_entity,
                                                                  slept):
    ba = _the_file(authorised_bill)
    with (patch(_TOKEN_PATH, return_value=FAKE_ACCESS_TOKEN),
          patch("requests.post", side_effect=[_limited(20), _ok(201, {"FileId": "f-2"}), _limited(30),
                                              _ok(200, {})]) as post):
        svc._resend_attachments(str(authorised_bill.id), "inv-1", xero_entity.id, FAKE_USER_ID, FAKE_ORG_ID,
                                [_item(ba)])

    ba.refresh_from_db()
    assert (ba.xero_attachment_id, ba.xero_filename) == ("f-2", "INV-0042_PAYMENTREQUEST.pdf")
    assert slept == [20.0, 30.0] and post.call_count == 4


@pytest.mark.django_db
def test_a_file_already_uploaded_is_only_associated(authorised_bill, xero_entity, xero_user_entity, slept):
    ba = _the_file(authorised_bill)
    with patch(_TOKEN_PATH, return_value=FAKE_ACCESS_TOKEN), patch("requests.post", return_value=_ok(200, {})) as post:
        svc._resend_attachments(str(authorised_bill.id), "inv-1", xero_entity.id, FAKE_USER_ID, FAKE_ORG_ID,
                                [_item(ba, file_id="f-7")])

    (call,) = post.call_args_list
    assert call.args[0].endswith("/Files/f-7/Associations")
    ba.refresh_from_db()
    assert ba.xero_attachment_id == "f-7"


@pytest.mark.django_db
def test_a_file_xero_still_refuses_is_a_job_error_and_stays_unsent(authorised_bill, xero_entity, xero_user_entity,
                                                                   slept, caplog):
    ba = _the_file(authorised_bill)
    with (patch(_TOKEN_PATH, return_value=FAKE_ACCESS_TOKEN), patch("requests.post", return_value=_limited(5, "day")),
          patch.object(svc, "record_job_error") as recorded, caplog.at_level("ERROR")):
        svc._resend_attachments(str(authorised_bill.id), "inv-1", xero_entity.id, FAKE_USER_ID, FAKE_ORG_ID,
                                [_item(ba)])

    ba.refresh_from_db()
    assert ba.xero_attachment_id == ""
    (args, kwargs), = recorded.call_args_list
    assert args[0] == svc.ATTACHMENT_JOB and kwargs["entity_id"] == xero_entity.id
    assert "not in Xero" in caplog.text


@pytest.mark.django_db
def test_a_file_a_later_publish_already_sent_is_left_alone(authorised_bill, xero_entity, xero_user_entity, slept):
    ba = _the_file(authorised_bill)
    BillAttachment.objects.filter(id=ba.id).update(xero_attachment_id="f-other", xero_filename="other.pdf")
    with patch(_TOKEN_PATH, return_value=FAKE_ACCESS_TOKEN), patch("requests.post") as post:
        svc._resend_attachments(str(authorised_bill.id), "inv-1", xero_entity.id, FAKE_USER_ID, FAKE_ORG_ID,
                                [_item(ba)])
    post.assert_not_called()
    ba.refresh_from_db()
    assert ba.xero_attachment_id == "f-other"


# ---- a new invoice's files (Step 2, 2026-12-24) -------------------------------------------------


@pytest.mark.django_db
def test_a_new_invoice_s_files_go_without_listing_or_deleting(authorised_bill, xero_entity, xero_user_entity):
    """A first publish's invoice has no files in Xero yet: the files are sent without asking Xero
    for its list or deleting anything (2 calls a file instead of 2 + 1 a bill)."""
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=b"PDFDATA"))}
    with (patch(_TOKEN_PATH, return_value=FAKE_ACCESS_TOKEN), patch.object(svc, "_get_s3_client", return_value=s3),
          patch.object(svc, "_get_xero_files_for_invoice") as listed,
          patch.object(svc, "_delete_xero_file") as deleted,
          patch.object(svc, "_upload_and_associate_bill_attachment", return_value="f-new")):
        svc._upload_bill_attachments_to_xero(authorised_bill, _sync(authorised_bill), xero_entity.id, FAKE_USER_ID,
                                             FAKE_ORG_ID, fresh=True)
    listed.assert_not_called()
    deleted.assert_not_called()
    assert _the_file(authorised_bill).xero_attachment_id == "f-new"


@pytest.mark.django_db
def test_a_first_publish_sends_its_files_as_a_new_invoice_s(authorised_bill, xero_entity, xero_user_entity):
    from bills.tests.test_xero_publish import _xero_200

    with (patch(_PUT_PATH, return_value=_xero_200()), patch(_UPLOAD_ATTACHMENTS_PATH) as files,
          patch(_UPLOAD_BANKSLIPS_PATH)):
        svc.publish_bill_to_xero(str(authorised_bill.id), xero_entity.id, FAKE_USER_ID, FAKE_ACCESS_TOKEN)
    assert files.call_args.kwargs == {"fresh": True}
