"""Return, un-return and void-after-return each leave a row in the request's history.

Prestaging run-through (2026-12-23): Return moved a request back with no ``bill_audit`` row, so
its History went from "submitted" straight to "edited" with nothing saying who sent it back.
Each of ``POST /bills/<id>/return/``'s three moves now writes one row, in the same transaction
as the status (``bill_audit.action`` is free text - no schema change).
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from bills.models import Audit, Bill


def _return(api_client, auth_headers, bill, action):
    return api_client.post(
        f"/api/v1/bills/{bill.id}/return/",
        data=json.dumps({"status": action}),
        content_type="application/json",
        **auth_headers,
    )


def _actions(bill):
    rows = Audit.objects.filter(bill=bill).order_by("created_at").values_list("action", "user_id")
    return [(action, str(user_id)) for action, user_id in rows]


@pytest.mark.django_db
class TestReturnIsAudited:
    @patch("bills.services.attachment_service._get_s3_client")
    def test_return_writes_a_returned_row(
        self, mock_s3, api_client, auth_headers, draft_bill_with_attachment, test_user, test_user_entity
    ):
        mock_s3.return_value = MagicMock(**{"generate_presigned_url.return_value": "https://s3.test/x"})
        bill = draft_bill_with_attachment
        Bill.objects.filter(pk=bill.pk).update(status=Bill.Status.SUBMITTED)

        resp = _return(api_client, auth_headers, bill, "payment_requested")

        assert resp.status_code == 200
        assert resp.json()["status"] == "returned"
        assert _actions(bill) == [("returned", str(test_user.id))]

    @patch("bills.services.attachment_service._get_s3_client")
    def test_un_return_writes_a_submitted_row(
        self, mock_s3, api_client, auth_headers, draft_bill_with_attachment, test_user, test_user_entity
    ):
        mock_s3.return_value = MagicMock(**{"generate_presigned_url.return_value": "https://s3.test/x"})
        bill = draft_bill_with_attachment
        Bill.objects.filter(pk=bill.pk).update(status=Bill.Status.RETURNED)

        resp = _return(api_client, auth_headers, bill, "returned")

        assert resp.status_code == 200
        assert _actions(bill) == [("submitted", str(test_user.id))]

    @patch("bills.services.attachment_service._get_s3_client")
    def test_void_after_return_writes_a_voided_row(
        self, mock_s3, api_client, auth_headers, draft_bill_with_attachment, test_user, test_user_entity
    ):
        mock_s3.return_value = MagicMock(**{"generate_presigned_url.return_value": "https://s3.test/x"})
        bill = draft_bill_with_attachment
        Bill.objects.filter(pk=bill.pk).update(status=Bill.Status.RETURNED)

        resp = _return(api_client, auth_headers, bill, "void")

        assert resp.status_code == 200
        assert _actions(bill) == [("voided", str(test_user.id))]

    def test_a_refused_move_writes_nothing(self, api_client, auth_headers, draft_bill, test_user_entity):
        resp = _return(api_client, auth_headers, draft_bill, "payment_requested")

        assert resp.status_code == 422
        assert _actions(draft_bill) == []
