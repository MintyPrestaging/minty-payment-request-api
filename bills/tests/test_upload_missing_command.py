# ruff: noqa: F811 - the safety tests' fixtures are imported, and pytest passes them by name
"""``manage.py upload_missing_xero_files`` (2026-12-24): the one-off repair for published bills whose
files never reached Xero (73 bills / 91 files on production by 23 Dec, more until the release).

* without ``--apply`` it only lists: no Xero call, nothing written;
* with ``--apply`` each bill goes through "Upload again" (a file Xero already has is recorded, a
  missing one uploaded, the invoice never sent again);
* a company not connected to Xero is skipped with its reason; Xero still busy leaves the file
  missing and the command ends in an error naming it.
"""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from minty_db.models import Entity

from bills.models import Bill, BillAttachment, BillAudit
from bills.tests.test_xero_publish_safety import (  # noqa: F401 - fixtures, used by name
    NUMBER,
    _answer,
    _s3_with,
    live,
    published,
)

TOKEN = "bills.services.xero_publish_service.resolve_xero_access_token_for_entity"
REF = "PR-0042"


@pytest.fixture(autouse=True)
def _named(request):
    """The bill listed by its Payment No."""
    if "published" in request.fixturenames:
        bill = request.getfixturevalue("published")
        Bill.objects.filter(id=bill.id).update(reference=REF)


def _run(*args) -> str:
    out = StringIO()
    call_command("upload_missing_xero_files", *args, stdout=out)
    return out.getvalue()


def _no_xero():
    return (
        patch("requests.get", side_effect=AssertionError("Xero asked")),
        patch("requests.post", side_effect=AssertionError("Xero asked")),
        patch("requests.put", side_effect=AssertionError("Xero asked")),
    )


@pytest.mark.django_db
def test_without_apply_it_only_lists(published):
    get, post, put = _no_xero()
    with get, post, put:
        out = _run()
    assert f"{REF}  invoice {NUMBER}  1 file" in out
    assert "1 bill, 1 file" in out and "Nothing was sent" in out
    assert BillAttachment.objects.get(id=published.lost_file.id).xero_attachment_id == ""
    assert not BillAudit.objects.filter(bill_id=published.id).exists()


@pytest.mark.django_db
def test_apply_uploads_a_missing_file(published):
    posts = [_answer(201, {"FileId": "file-new"}), _answer(201, {})]
    with (
        patch(TOKEN, return_value="tok"),
        patch("bills.services.xero_publish_service._get_s3_client", return_value=_s3_with()),
        patch("requests.get", return_value=_answer(404)),
        patch("requests.post", side_effect=posts),
        patch("requests.put", side_effect=AssertionError("the invoice sent again")),
    ):
        out = _run("--apply")
    assert BillAttachment.objects.get(id=published.lost_file.id).xero_attachment_id == "file-new"
    assert "1 file now in Xero" in out
    audit = BillAudit.objects.get(bill_id=published.id)
    assert audit.user_id is None  # a system action, not a person's


@pytest.mark.django_db
def test_apply_records_a_file_xero_already_has(published):
    in_xero = [{"FileId": "file-1", "Name": f"{NUMBER}_PAYMENTREQUEST_1.pdf"}]
    with (
        patch(TOKEN, return_value="tok"),
        patch("requests.get", return_value=_answer(200, in_xero)),
        patch("requests.post", side_effect=AssertionError("a file sent twice")),
    ):
        _run("--apply")
    assert BillAttachment.objects.get(id=published.lost_file.id).xero_attachment_id == "file-1"


@pytest.mark.django_db
def test_a_company_not_connected_is_skipped_with_its_reason(published, live):
    Entity.objects.filter(id=live.id).update(status="disconnected")
    get, post, put = _no_xero()
    with get, post, put:
        out = _run("--apply")
    assert "not connected to Xero" in out and "skipped" in out
    assert BillAttachment.objects.get(id=published.lost_file.id).xero_attachment_id == ""


@pytest.mark.django_db
def test_entity_narrows_the_list(published, live):
    out = _run("--entity", "00000000-0000-0000-0000-000000000001")
    assert REF not in out and "0 bills, 0 files" in out
    assert REF in _run("--entity", str(live.id))


@pytest.mark.django_db
def test_xero_still_busy_leaves_the_file_missing_and_fails_loudly(published, monkeypatch):
    from minty_shared import ratelimit

    monkeypatch.setattr(ratelimit, "sleep", lambda s: None)
    with (
        patch(TOKEN, return_value="tok"),
        patch("requests.get", return_value=_answer(429, headers={"Retry-After": "90"})),
        pytest.raises(CommandError, match="1 file still not in Xero"),
    ):
        _run("--apply")
    assert BillAttachment.objects.get(id=published.lost_file.id).xero_attachment_id == ""


@pytest.mark.django_db
def test_xero_refusing_the_connection_skips_the_rest_of_that_company(published):
    with (
        patch(TOKEN, return_value="tok"),
        patch("requests.get", return_value=_answer(403, {})),
        pytest.raises(CommandError),
    ):
        out = StringIO()
        try:
            call_command("upload_missing_xero_files", "--apply", stdout=out)
        finally:
            assert "skipped" in out.getvalue()
