"""The module gate (``core/auth.py``, ``core/entitlements.module_state``): every company call is
refused while Payment Request is off - known gap 2026-12-02, Payment Request's half (Petty Cash's
shipped 2026-12-04). A free trial is over at ``trial_end`` when the hourly pass will expire it
(``minty_shared.trials``), so the cut lands then, not mid-session up to an hour later. The 403 is
``{"error": <sentence>, "code": "module_off", "reason": "trial_ended" | "module_off"}`` (the shared
error format; ``detail`` repeats the sentence for one release); the web
shows its one dialog on the code. Person-level calls (``/auth/entitlements``) still answer."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import jwt as pyjwt
import pytest
from django.conf import settings
from django.test import Client
from minty_db.models import Entity, EntityModuleSubscription, User, UserEntity

from bills.models import EntityFunction, EntityFunctionMap
from core.exceptions import error_body

pytestmark = [pytest.mark.django_db, pytest.mark.module_gate]

TRIAL_ENDED = error_body(
    "Your Payment Request free trial has ended. An admin can subscribe in Module & Subscription.",
    code="module_off",
    reason="trial_ended",
)
SWITCHED_OFF = error_body(
    "Payment Request isn't switched on for this entity. An admin can turn it on in Module & Subscription.",
    code="module_off",
    reason="module_off",
)
# Company calls of every kind: requests, the Xero side, the Payment Settings data.
COMPANY_CALLS = ["/api/v1/bills/", "/api/v1/auth/xero-status", "/api/v1/entity-bill-accounts/"]


@pytest.fixture
def shop(db):
    user = User.objects.create(
        id=str(uuid.uuid4()),
        email="gate@minty.test",
        password="x",
        first_name="Gate",
        last_name="Keeper",
        username="gate",
        system_role="normal",
    )
    entity = Entity.objects.create(business_type="other",
        id=str(uuid.uuid4()),
        name="Gate Shop",
        country_code="HK",
        currency_id="11111111-1111-1111-1111-111111111111",
        status="disconnected",
    )
    UserEntity.objects.create(user=user, entity=entity, role="admin", approved=True)
    fn = EntityFunction.objects.create(
        function_code="PAYMENT_REQUEST", function_name="Payment Request"
    )
    flag = EntityFunctionMap.objects.create(
        entity_id=entity.id, entity_function=fn, is_enabled=True
    )
    return {"user": user, "entity": entity, "flag": flag}


def headers(shop):
    token = pyjwt.encode(
        {"user_id": str(shop["user"].id), "entity_id": str(shop["entity"].id)},
        settings.SECRET_KEY,
        algorithm="HS256",
    )
    return {"HTTP_AUTHORIZATION": f"Bearer {token}", "HTTP_X_ENTITY_ID": str(shop["entity"].id)}


def trial(shop, *, phase="trial", ends_in=timedelta(minutes=-47), payer=None):
    EntityModuleSubscription.objects.create(
        entity_id=shop["entity"].id,
        function_code="PAYMENT_REQUEST",
        phase=phase,
        payer_user_id=payer,
        trial_end=datetime.now(UTC) + ends_in,
    )


def switch_off(shop):
    shop["flag"].is_enabled = False
    shop["flag"].save(update_fields=["is_enabled"])


def get(shop, path="/api/v1/bills/"):
    return Client().get(path, **headers(shop))


def test_payment_request_on_lets_the_company_in(shop):
    assert get(shop).status_code == 200


@pytest.mark.parametrize("path", COMPANY_CALLS)
def test_a_payerless_trial_past_its_end_is_refused_before_the_hourly_pass(shop, path):
    trial(shop)  # the switch still on: the pass has not run

    resp = get(shop, path)

    assert resp.status_code == 403, resp.content
    assert resp.json() == TRIAL_ENDED


def test_a_trial_still_running_is_let_in(shop):
    trial(shop, ends_in=timedelta(days=3))
    assert get(shop).status_code == 200


def test_a_trial_with_a_payer_waits_for_the_pass_that_may_convert_it(shop):
    trial(shop, payer=shop["user"].id)
    assert get(shop).status_code == 200


def test_a_trial_the_pass_expired_says_the_trial_ended(shop):
    trial(shop, phase="expired")
    switch_off(shop)
    assert get(shop).json() == TRIAL_ENDED


@pytest.mark.parametrize("path", COMPANY_CALLS)
def test_a_module_switched_off_is_refused_on_every_company_call(shop, path):
    switch_off(shop)

    resp = get(shop, path)

    assert resp.status_code == 403
    assert resp.json() == SWITCHED_OFF


def test_a_company_with_no_module_row_is_refused(shop):
    shop["flag"].delete()
    assert get(shop).json() == SWITCHED_OFF


def test_a_superuser_is_refused_too(shop):
    boss = User.objects.create(
        id=str(uuid.uuid4()),
        email="boss@minty.test",
        password="x",
        first_name="B",
        last_name="S",
        username="boss",
        system_role="superadmin",
    )
    switch_off(shop)

    resp = get({**shop, "user": boss})

    assert resp.status_code == 403
    assert resp.json() == SWITCHED_OFF


def test_the_entitlements_answer_and_say_the_lapsed_trial_is_off(shop):
    trial(shop)

    resp = get(shop, "/api/v1/auth/entitlements")

    assert resp.status_code == 200
    assert resp.json()["billing_enabled"] is False
    assert resp.json()["billing_off_reason"] == "trial_ended"


def test_the_entitlements_name_no_reason_while_payment_request_is_on(shop):
    resp = get(shop, "/api/v1/auth/entitlements")
    assert (resp.json()["billing_enabled"], resp.json()["billing_off_reason"]) == (True, None)
