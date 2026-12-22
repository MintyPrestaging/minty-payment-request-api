"""api_error rows in ui_event (minty_shared.django.ui_events, the user, 2026-12-22): every 5xx and
every 4xx but 401 and 404, with the endpoint's template, the request id and the tab, never the
request's own values; and the preflight lets the front end send its call id and tab."""

from __future__ import annotations

import uuid

import pytest
from django.db import connection
from django.test import Client

from bills.tests.ui_event_rows import ui_event_rows

#: The rows are written with Postgres SQL into the schema: the SQLite run checks none of them.
pg_only = pytest.mark.skipif(connection.vendor != "postgresql", reason="ui_event rows are Postgres SQL")


@pytest.fixture(autouse=True)
def _no_storm():
    from minty_shared.django import ui_events

    ui_events.storm.reset()


def _rows():
    return ui_event_rows(event_type="api_error")


@pg_only
@pytest.mark.django_db
def test_a_crash_is_a_row_with_its_class_template_request_id_and_tab(
    auth_headers, test_user, test_entity, test_user_entity, monkeypatch
):
    def crash(*a, **k):
        raise KeyError("boom")

    monkeypatch.setattr("bills.services.xero_sync.request_sync", crash)
    call, tab = uuid.uuid4(), uuid.uuid4()
    resp = Client(raise_request_exception=False).get(
        "/api/v1/bills/", **auth_headers, HTTP_X_REQUEST_ID=str(call), HTTP_X_MINTY_SESSION=str(tab)
    )
    assert resp.status_code == 500 and resp["X-Request-ID"] == call.hex
    (row,) = _rows()
    assert (row.app, row.service, row.module_code) == ("api", "payment-request-api", "PAYMENT_REQUEST")
    assert (row.http_method, row.http_status, row.error_class) == ("GET", 500, "KeyError")
    assert row.endpoint.endswith("/bills/") and (row.request_id, row.session_id) == (call, tab)
    assert row.stack_hash and row.duration_ms is not None


@pg_only
@pytest.mark.django_db
def test_a_refused_input_is_a_row_without_a_message(api_client, auth_headers, test_user, test_entity,
                                                     test_user_entity):
    resp = api_client.get("/api/v1/bills/?page=not-a-number", **auth_headers)
    assert resp.status_code == 422
    (row,) = _rows()
    assert row.http_status == 422 and row.error_message is None


@pg_only
@pytest.mark.django_db
def test_signed_out_and_not_found_write_nothing(api_client, auth_headers, test_user, test_entity):
    assert api_client.get("/api/v1/bills/", **auth_headers).status_code == 401  # no role here
    assert api_client.get("/api/v1/no-such-thing/").status_code == 404
    assert _rows() == []


def test_the_preflight_lets_the_front_end_send_its_call_id_and_tab(api_client, settings):
    resp = api_client.options(
        "/api/v1/bills/",
        HTTP_ORIGIN=settings.PAYMENT_REQUEST_WEB_URL,
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization, x-request-id, x-minty-session",
    )
    allowed = resp["Access-Control-Allow-Headers"].lower()
    assert "x-request-id" in allowed and "x-minty-session" in allowed
