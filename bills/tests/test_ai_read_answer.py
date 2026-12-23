# ruff: noqa: F811 - pytest fixtures imported from the sibling suites are used as parameters
"""What the invoice reader answered, kept beside the bill the person submitted (the user,
2026-12-23): ``ai_read_answer`` - one row per read that returned suggestions; a save carrying its
``read_id`` links the bill, and the save that submits the bill keeps what was submitted."""

from __future__ import annotations

import json
import logging
import uuid
from unittest.mock import MagicMock, patch

import jwt as pyjwt
import pytest
from django.conf import settings
from minty_db.models import AiRead, AiReadAnswer, User, UserEntity

from bills.models import Bill
from bills.tests.conftest import attach_invoice
from bills.tests.test_invoice_reader import FakeResponse, _extract, _reply, lists, model  # noqa: F401 - fixtures

pytestmark = pytest.mark.django_db

DRAFT = {
    "contact": "ABC Printing",
    "xero_contact_id": "con-abc",
    "description": "Flyers for the fair",
    "amount": "1100.00",
    "invoice_date": "2026-10-20",
    "due_date": "2026-11-30",
    "xero_account_code": "400",
    "line_items": [{"description": "Flyers for the fair", "quantity": "1", "unit_amount": "1100.00",
                    "line_amount": "1100.00", "account_code": "400", "account_name": "Advertising"}],
}


def _read(api_client, auth_headers) -> dict:
    resp = _extract(api_client, auth_headers)
    assert resp.status_code == 200, resp.content
    return resp.json()


def _draft(api_client, headers, **over):
    return api_client.post("/api/v1/bills/draft/", data=json.dumps({**DRAFT, **over}),
                           content_type="application/json", **headers)


def _put(api_client, headers, bill_id, path="", **body):
    return api_client.put(f"/api/v1/bills/{bill_id}{path}", data=json.dumps(body),
                          content_type="application/json", **headers)


def _submit(api_client, headers, bill_id, **over):
    bill = Bill.objects.get(id=bill_id)
    attach_invoice(bill)
    with patch("bills.services.attachment_service._get_s3_client") as s3:
        s3.return_value = MagicMock(**{"generate_presigned_url.return_value": "https://s3.test/signed"})
        return _put(api_client, headers, bill_id, status="submitted", **over)


def _colleague(test_entity):
    """Another admin of the company, and the headers they would send."""
    other = User.objects.create(id=str(uuid.uuid4()), email="colleague@minty.com", password="x",
                                username="colleague", system_role="normal")
    UserEntity.objects.create(user=other, entity_id=test_entity.id, role="admin", approved=True)
    token = pyjwt.encode({"user_id": str(other.id), "entity_id": test_entity.id}, settings.SECRET_KEY,
                         algorithm="HS256")
    return {"HTTP_AUTHORIZATION": f"Bearer {token}", "HTTP_X_ENTITY_ID": test_entity.id}


def test_a_read_keeps_what_the_ai_answered_and_hands_back_its_id(api_client, auth_headers, test_user_entity,
                                                                  test_entity, lists, model):
    body = _read(api_client, auth_headers)

    read = AiRead.objects.get(entity_id=test_entity.id, status="ok")
    assert body["read_id"] == str(read.id)
    kept = AiReadAnswer.objects.get(ai_read_id=read.id)
    assert (str(kept.entity_id), kept.module) == (test_entity.id, "payment_request")
    assert kept.answer == body["suggestions"]
    assert kept.bill_id is None and kept.submitted is None


def test_a_refused_read_keeps_no_answer(api_client, auth_headers, test_user_entity, lists, model):
    model.answer = FakeResponse(_reply(document_count=3))
    body = _read(api_client, auth_headers)

    assert body["suggestions"] is None and "read_id" not in body
    assert not AiReadAnswer.objects.exists()


def test_a_draft_links_the_read_and_the_submission_keeps_what_was_submitted(api_client, auth_headers,
                                                                            test_user_entity, lists, model):
    body = _read(api_client, auth_headers)

    draft = _draft(api_client, auth_headers, ai_read_id=body["read_id"])
    assert draft.status_code == 201, draft.content
    bill_id = draft.json()["id"]
    kept = AiReadAnswer.objects.get(ai_read_id=body["read_id"])
    assert str(kept.bill_id) == bill_id and kept.submitted is None  # a draft is not the final answer

    # the submit carries no read id: the bill's read is the one kept
    resp = _submit(api_client, auth_headers, bill_id, amount="1150.00")
    assert resp.status_code == 200, resp.content
    kept.refresh_from_db()
    assert kept.submitted_at is not None
    assert kept.answer["amount"]["value"] == "1200.50"
    assert kept.submitted == {
        "supplier": {"value": "ABC Printing", "contact_id": "con-abc"},
        "account": {"value": "400 - Advertising", "code": "400", "name": "Advertising"},
        "amount": {"value": "1150.00"},
        "description": {"value": "Flyers for the fair"},
        "invoice_date": {"value": "2026-10-20"},
        "due_date": {"value": "2026-11-30"},
        "currency": "HKD",
        "exchange": None,
    }
    for key in ("supplier", "account", "amount", "description", "invoice_date", "due_date"):
        assert set(kept.submitted[key]) <= set(kept.answer[key]), key

    # a later edit leaves the first submission as it was
    assert _put(api_client, auth_headers, bill_id, amount="999.00").status_code == 200
    kept.refresh_from_db()
    assert kept.submitted["amount"] == {"value": "1150.00"}


def test_a_draft_read_again_moves_the_link_to_the_new_read(api_client, auth_headers, test_user_entity,
                                                           lists, model):
    first = _read(api_client, auth_headers)
    bill_id = _draft(api_client, auth_headers, ai_read_id=first["read_id"]).json()["id"]
    again = _read(api_client, auth_headers)

    assert _put(api_client, auth_headers, bill_id, "/draft", ai_read_id=again["read_id"]).status_code == 200

    assert AiReadAnswer.objects.get(ai_read_id=first["read_id"]).bill_id is None
    assert str(AiReadAnswer.objects.get(ai_read_id=again["read_id"]).bill_id) == bill_id


def test_a_colleague_s_submission_of_the_draft_is_kept(api_client, auth_headers, test_user_entity,
                                                       test_entity, lists, model):
    body = _read(api_client, auth_headers)
    bill_id = _draft(api_client, auth_headers, ai_read_id=body["read_id"]).json()["id"]

    assert _submit(api_client, _colleague(test_entity), bill_id).status_code == 200

    assert AiReadAnswer.objects.get(ai_read_id=body["read_id"]).submitted["amount"] == {"value": "1100.00"}


def test_someone_else_s_read_is_not_linked_but_the_bill_saves(api_client, auth_headers, test_user_entity,
                                                              test_entity, lists, model, caplog):
    body = _read(api_client, auth_headers)

    with caplog.at_level(logging.WARNING, logger="minty-shared.ai"):
        resp = _draft(api_client, _colleague(test_entity), ai_read_id=body["read_id"])

    assert resp.status_code == 201
    assert AiReadAnswer.objects.get(ai_read_id=body["read_id"]).bill_id is None
    said = [r.getMessage() for r in caplog.records]
    assert any("another person's read" in m for m in said)
    assert not any("ABC Printing" in m for m in said)


def test_a_read_id_that_is_not_one_is_refused(api_client, auth_headers, test_user_entity, lists, model):
    resp = _draft(api_client, auth_headers, ai_read_id="not-a-read")

    assert resp.status_code == 422
    assert not Bill.objects.exists()


def test_a_bill_saved_without_a_read_keeps_nothing(api_client, auth_headers, test_user_entity, lists, model):
    body = _read(api_client, auth_headers)
    bill_id = _draft(api_client, auth_headers).json()["id"]

    assert _submit(api_client, auth_headers, bill_id).status_code == 200

    kept = AiReadAnswer.objects.get(ai_read_id=body["read_id"])
    assert kept.bill_id is None and kept.submitted is None
