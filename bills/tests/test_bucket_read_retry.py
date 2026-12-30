"""A bill's file read from the bucket that fails is read again, and never answers 500 (2026-12-30).

30 Dec 08:19 HKT, Dine at Venus 2 (production): one bill's file read from B2 timed out
(``botocore ReadTimeoutError``) inside the publish's attachment step. ``_download_from_s3`` caught
only ``ClientError``, so the publish answered 500 after the invoice was already in Xero, and the bill
read published without its file. Now, as Petty Cash's receipts (petty-cash-api ``642e04e``):

* a bucket read that fails (a timeout, a dropped connection) is read again - 3 tries, 1 s then 3 s
  apart;
* a file the bucket does not have is not asked for again;
* a read that still fails answers None (logged), so the file is left missing - the bill's
  ``xero_files_missing`` counts it and "Upload again" sends it - and nothing raises.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

from bills.services import xero_publish_service as svc

TIMEOUT = ReadTimeoutError(endpoint_url="https://s3.example/bill.png")
CLOSED = EndpointConnectionError(endpoint_url="https://s3.example/bill.png")
NOT_THERE = ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")
ATT = SimpleNamespace(id="att-1", file_path="bills/bill.png")


@pytest.fixture
def slept(monkeypatch):
    pauses: list[float] = []
    monkeypatch.setattr(svc, "_pause", pauses.append)
    return pauses


def _bucket(*answers):
    """A client whose ``get_object`` answers in turn: an exception is raised, ``("body", exc)`` raises
    while the body is read, anything else is the file's bytes."""
    queue = list(answers)
    s3 = MagicMock()

    def get_object(Bucket, Key):  # noqa: N803 - boto3's names
        answer = queue.pop(0) if queue else b"file-bytes"
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, tuple):
            return {"Body": MagicMock(read=MagicMock(side_effect=answer[1]))}
        return {"Body": MagicMock(read=MagicMock(return_value=answer))}

    s3.get_object.side_effect = get_object
    return s3


def test_a_read_that_times_out_once_is_read_again(slept):
    s3 = _bucket(TIMEOUT)

    assert svc._download_from_s3(s3, ATT) == b"file-bytes"
    assert s3.get_object.call_count == 2 and slept == [1]


def test_a_body_read_that_times_out_is_read_again(slept):
    s3 = _bucket(("body", TIMEOUT))

    assert svc._download_from_s3(s3, ATT) == b"file-bytes"
    assert s3.get_object.call_count == 2 and slept == [1]


def test_a_read_that_keeps_failing_answers_none_and_never_raises(slept):
    s3 = _bucket(TIMEOUT, CLOSED, TIMEOUT)

    assert svc._download_from_s3(s3, ATT) is None
    assert s3.get_object.call_count == 3 and slept == [1, 3]


def test_a_file_the_bucket_does_not_have_is_not_asked_for_again(slept):
    s3 = _bucket(NOT_THERE)

    assert svc._download_from_s3(s3, ATT) is None
    assert s3.get_object.call_count == 1 and slept == []


def test_a_file_read_at_once_waits_for_nothing(slept):
    s3 = _bucket()

    assert svc._download_from_s3(s3, ATT) == b"file-bytes"
    assert s3.get_object.call_count == 1 and slept == []


def test_the_publish_step_leaves_a_file_it_cannot_read_missing_instead_of_raising(slept):
    """``_prepare_for_xero`` (the publish's and "Upload again"'s read) answers None for it."""
    att = SimpleNamespace(id="att-1", file_path="bills/bill.png", file_extension="png", original_name="bill.png",
                          mime_type="image/png")
    s3 = _bucket(TIMEOUT, TIMEOUT, TIMEOUT)

    assert svc._prepare_for_xero(s3, att, "MBI-1", 0) is None
