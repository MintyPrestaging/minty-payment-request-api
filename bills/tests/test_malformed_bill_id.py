# ruff: noqa: F811 - the fixtures are imported, and pytest passes them by name
"""A malformed bill id is a bill not found, never a 500 (known-gaps, 2026-12-24).

Seen on dev-payment-request-api: ``POST /api/v1/bills/<several ids run together>/publish/`` answered
500 - the publish asked whether a bulk publish had the bill queued before it looked the bill up, and
the raw path id reached a UUID filter. Every route with ``{bill_id}`` in its path is called here with
a malformed id, by an accountant of the entity (so no role check stops it first).
"""

from __future__ import annotations

import re

import pytest

from bills.tests.test_bill_permissions import _auth, _set_role, api, entity, user  # noqa: F401
from config.urls import api as ninja_api

MALFORMED = "536150c8-0000-4000-8000-000000000001536150c8-0000-4000-8000-000000000002"
OTHER_IDS = "00000000-0000-4000-8000-000000000009"


def _routes() -> list[tuple[str, str]]:
    schema = ninja_api.get_openapi_schema()
    found = []
    for path, operations in schema["paths"].items():
        if "{bill_id}" not in path:
            continue
        for method in operations:
            url = path.replace("{bill_id}", MALFORMED)
            url = re.sub(r"\{[a-z_]+\}", OTHER_IDS, url)
            found.append((method, url))
    return sorted(found)


def test_the_routes_are_found():
    methods = {m for m, _ in _routes()}
    assert len(_routes()) > 20 and {"get", "post", "delete"} <= methods


@pytest.mark.django_db
@pytest.mark.parametrize(("method", "url"), _routes())
def test_a_malformed_bill_id_is_not_found(method, url, api, user, entity):
    _set_role(user, entity, "accountant")
    body = {} if method == "get" else {"data": "{}", "content_type": "application/json"}
    resp = getattr(api, method)(url, **body, **_auth(user, entity))
    assert resp.status_code in (404, 422), (resp.status_code, resp.content[:300])


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url", ["/api/v1/bills/not-a-uuid/", "/api/v1/no-such-route", "/nothing-here"]
)
def test_a_path_no_route_answers_is_a_json_404(url, api, user, entity):
    """A path no route matches (a bill id with a trailing slash, an unknown route) answered Django's
    HTML 404 page (TESTING, 2026-12-25); it is the error format, as Petty Cash answers it."""
    _set_role(user, entity, "accountant")
    resp = api.get(url, **_auth(user, entity))
    assert resp.status_code == 404
    assert resp["Content-Type"].startswith("application/json"), resp.content[:200]
    assert resp.json()["error"]
