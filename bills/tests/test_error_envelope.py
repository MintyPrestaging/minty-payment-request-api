# ruff: noqa: F811 - the fixtures are imported, and pytest passes them by name
"""Every refusal answers the shared error format (``minty_shared.django.errors``; 2026-12-25).

``{"error": <sentence>, "fields"?: {...}, ...extra}`` - routing keys (``code``, ``reason``,
``contact``, ``duplicates``) ride along. For ONE release ``detail`` carries the same sentence too
(the user, 2026-12-25): the release deploys this API minutes before the webs, and live's old
Payment Request web reads only ``detail``. A later release drops it (``core.exceptions.error_body``).
"""

from __future__ import annotations

import pytest

from bills.models import Bill
from bills.services.xero_publish_service import DRAFT_NOT_SUBMITTED
from bills.tests.test_bill_permissions import _auth, _make_bill, _set_role, api, entity, user  # noqa: F401
from core.exceptions import HOUSE_FALLBACK, error_body


def _envelope(resp, status):
    assert resp.status_code == status, (resp.status_code, resp.content[:300])
    body = resp.json()
    assert isinstance(body.get("error"), str) and body["error"], body
    assert body.get("detail") == body["error"], "detail carries the same sentence for one release"
    return body


def test_the_body_is_the_shared_envelope_plus_detail():
    assert error_body("No.") == {"error": "No.", "detail": "No."}
    assert error_body("Check it.", fields={"amount": "The amount is empty."}, code="x") == {
        "error": "Check it.",
        "fields": {"amount": "The amount is empty."},
        "code": "x",
        "detail": "Check it.",
    }


@pytest.mark.django_db
def test_a_bill_not_found(api, user, entity):
    _set_role(user, entity, "accountant")
    resp = api.get("/api/v1/bills/00000000-0000-4000-8000-000000000009", **_auth(user, entity))
    assert _envelope(resp, 404)["error"] == "Bill not found"


@pytest.mark.django_db
def test_a_schema_refusal_names_each_field(api, user, entity):
    _set_role(user, entity, "accountant")
    resp = api.post("/api/v1/bills/publish/", data={"bill_ids": "not a list"},
                    content_type="application/json", **_auth(user, entity))
    body = _envelope(resp, 422)
    assert body["error"] == "Mind checking bill ids? That didn't look quite right."
    assert body["fields"] == {"bill_ids": "The bill ids doesn't look right. Check it and try again."}


@pytest.mark.django_db
def test_a_route_refusal(api, user, entity):
    _set_role(user, entity, "accountant")
    bill = _make_bill(entity, user, status="draft")
    resp = api.post(f"/api/v1/bills/{bill.id}/publish/", **_auth(user, entity))
    assert _envelope(resp, 409)["error"] == DRAFT_NOT_SUBMITTED


@pytest.mark.django_db
def test_an_unauthenticated_call(api):
    resp = api.get("/api/v1/bills/")
    assert _envelope(resp, 401)["error"] == "Unauthorized"


@pytest.mark.django_db
def test_an_unhandled_error_says_the_house_sentence(api, user, entity, monkeypatch):
    _set_role(user, entity, "accountant")

    def boom(*args, **kwargs):
        raise RuntimeError("database fell over")

    monkeypatch.setattr(Bill.objects, "get", boom)
    resp = api.get("/api/v1/bills/00000000-0000-4000-8000-000000000009", **_auth(user, entity))
    body = _envelope(resp, 500)
    assert body["error"] == HOUSE_FALLBACK
    assert "database" not in resp.content.decode()
