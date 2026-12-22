"""``GET /api/v1/bills/{bill_id}/audit`` - the History panel names the person behind each entry.

``Audit.user_id`` is a UUIDField (a ``uuid.UUID`` once loaded); the name lookup must still find
the user, or the web shows every entry as "System". A row with no user stays unnamed (System)."""

import pytest

from bills.models import Audit
from bills.services.audit_service import log_audit


def _history(api_client, auth_headers, bill):
    resp = api_client.get(f"/api/v1/bills/{bill.id}/audit", **auth_headers)
    assert resp.status_code == 200, resp.content
    return resp.json()


@pytest.mark.django_db
class TestAuditHistoryNames:
    def test_each_entry_carries_the_actors_name_and_email(
        self, api_client, auth_headers, test_user_entity, test_user, draft_bill
    ):
        log_audit(
            draft_bill, Audit.Action.ATTACHMENT_UPLOADED, str(test_user.id), "File 'a.pdf' uploaded"
        )

        [entry] = _history(api_client, auth_headers, draft_bill)

        assert entry["user_id"] == str(test_user.id)
        assert entry["user_name"] == "Test User"
        assert entry["user_email"] == "test@minty.com"

    def test_an_entry_without_a_user_has_no_name(
        self, api_client, auth_headers, test_user_entity, draft_bill
    ):
        log_audit(draft_bill, Audit.Action.ATTACHMENT_UPLOADED, None, "File 'a.pdf' uploaded")

        [entry] = _history(api_client, auth_headers, draft_bill)

        assert entry["user_id"] == ""
        assert entry["user_name"] == ""


@pytest.mark.django_db
def test_the_payment_list_names_who_recorded_each_payment(
    api_client, auth_headers, test_user_entity, test_user, draft_bill
):
    """``GET /api/v1/bills/{bill_id}/payments`` - ``Payment.created_by`` is a UUIDField too."""
    from datetime import date
    from decimal import Decimal

    from bills.models import Payment

    Payment.objects.create(
        bill=draft_bill,
        payment_date=date(2026, 12, 9),
        amount=Decimal("10.00"),
        payment_status="completed",
        created_by=test_user.id,
    )

    resp = api_client.get(f"/api/v1/bills/{draft_bill.id}/payments", **auth_headers)
    assert resp.status_code == 200, resp.content
    [payment] = resp.json()["payments"]
    assert payment["created_by"] == str(test_user.id)
    assert payment["created_by_name"] == "Test User"


# ── Minty's own team (the owner, 2026-12-21) ────────────────────────────────────────────────
# A person on @oliveandvinehk.com / @dailyminty.com (email, username or xero_email) is shown to
# a customer as "Minty Support" with no email; a team viewer sees the real name. Ids stay.

TEAM_ID = "5f0c1d2e-3a4b-5c6d-7e8f-90a1b2c3d4e5"


def _team_member(**addresses):
    from minty_db.models import User

    fields = {"email": "helper@example.com", "username": "helper"}
    fields.update(addresses)
    return User.objects.create(
        id=TEAM_ID,
        password="hashed_pw",
        first_name="Sam",
        last_name="Helper",
        system_role="normal",
        **fields,
    )


def _team_viewer_headers(test_entity):
    """Bearer headers for a second admin of the test entity whose email is on dailyminty.com."""
    import jwt as pyjwt
    from django.conf import settings
    from minty_db.models import User, UserEntity

    viewer = User.objects.create(
        id="6a1b2c3d-4e5f-5a6b-8c7d-9e0f1a2b3c4d",
        email="ops@DailyMinty.com",
        password="hashed_pw",
        first_name="Ops",
        last_name="Team",
        username="ops",
        system_role="normal",
    )
    UserEntity.objects.create(user=viewer, entity=test_entity, role="admin", approved=True)
    token = pyjwt.encode(
        {"user_id": str(viewer.id), "entity_id": str(test_entity.id)},
        settings.SECRET_KEY,
        algorithm="HS256",
    )
    return {"HTTP_AUTHORIZATION": f"Bearer {token}", "HTTP_X_ENTITY_ID": str(test_entity.id)}


def _payments(api_client, headers, bill):
    resp = api_client.get(f"/api/v1/bills/{bill.id}/payments", **headers)
    assert resp.status_code == 200, resp.content
    return resp.json()["payments"]


def _record_payment(bill, user):
    from datetime import date
    from decimal import Decimal

    from bills.models import Payment

    Payment.objects.create(
        bill=bill,
        payment_date=date(2026, 12, 9),
        amount=Decimal("10.00"),
        payment_status="completed",
        created_by=user.id,
    )


@pytest.mark.django_db
class TestTeamMembersHiddenFromCustomers:
    @pytest.mark.parametrize(
        "addresses",
        [
            {"email": "sam@oliveandvinehk.com"},
            {"username": "sam@DAILYMINTY.COM"},
            {"xero_email": "sam@dailyminty.com"},
        ],
    )
    def test_a_customer_sees_minty_support_in_the_history(
        self, api_client, auth_headers, test_user_entity, draft_bill, addresses
    ):
        team = _team_member(**addresses)
        log_audit(draft_bill, Audit.Action.EDITED, str(team.id), "Bill edited")

        [entry] = _history(api_client, auth_headers, draft_bill)

        assert entry["user_id"] == str(team.id)
        assert entry["user_name"] == "Minty Support"
        assert entry["user_email"] == ""

    def test_a_lookalike_domain_is_not_the_team(
        self, api_client, auth_headers, test_user_entity, draft_bill
    ):
        team = _team_member(email="sam@notdailyminty.com", xero_email="sam@dailyminty.com.hk")
        log_audit(draft_bill, Audit.Action.EDITED, str(team.id), "Bill edited")

        [entry] = _history(api_client, auth_headers, draft_bill)

        assert entry["user_name"] == "Sam Helper"
        assert entry["user_email"] == "sam@notdailyminty.com"

    def test_a_team_viewer_sees_the_real_person_in_the_history(
        self, api_client, test_entity, draft_bill
    ):
        team = _team_member(email="sam@oliveandvinehk.com")
        log_audit(draft_bill, Audit.Action.EDITED, str(team.id), "Bill edited")

        [entry] = _history(api_client, _team_viewer_headers(test_entity), draft_bill)

        assert entry["user_name"] == "Sam Helper"
        assert entry["user_email"] == "sam@oliveandvinehk.com"

    def test_a_customer_sees_minty_support_on_a_payment(
        self, api_client, auth_headers, test_user_entity, draft_bill
    ):
        team = _team_member(email="sam@dailyminty.com")
        _record_payment(draft_bill, team)

        [payment] = _payments(api_client, auth_headers, draft_bill)

        assert payment["created_by"] == str(team.id)
        assert payment["created_by_name"] == "Minty Support"

    def test_a_team_viewer_sees_who_recorded_the_payment(self, api_client, test_entity, draft_bill):
        team = _team_member(email="sam@dailyminty.com")
        _record_payment(draft_bill, team)

        [payment] = _payments(api_client, _team_viewer_headers(test_entity), draft_bill)

        assert payment["created_by_name"] == "Sam Helper"


# ── The entity's subscriber is never hidden from that entity (the owner, 2026-12-22) ────────


def _make_subscriber(entity, user):
    from minty_db.models import Entity

    Entity.objects.filter(id=entity.id).update(subscriber_user_id=user.id if user else None)


@pytest.mark.django_db
class TestTeamSubscriberShown:
    def test_a_customer_sees_the_team_subscriber_in_the_history(
        self, api_client, auth_headers, test_entity, test_user_entity, draft_bill
    ):
        team = _team_member(email="sam@dailyminty.com")
        _make_subscriber(test_entity, team)
        log_audit(draft_bill, Audit.Action.EDITED, str(team.id), "Bill edited")

        [entry] = _history(api_client, auth_headers, draft_bill)

        assert entry["user_name"] == "Sam Helper"
        assert entry["user_email"] == "sam@dailyminty.com"

    def test_a_customer_sees_the_team_subscriber_on_a_payment(
        self, api_client, auth_headers, test_entity, test_user_entity, draft_bill
    ):
        team = _team_member(email="sam@dailyminty.com")
        _make_subscriber(test_entity, team)
        _record_payment(draft_bill, team)

        [payment] = _payments(api_client, auth_headers, draft_bill)

        assert payment["created_by_name"] == "Sam Helper"

    def test_another_team_member_stays_minty_support(
        self, api_client, auth_headers, test_entity, test_user_entity, test_user, draft_bill
    ):
        team = _team_member(email="sam@dailyminty.com")
        _make_subscriber(test_entity, test_user)
        log_audit(draft_bill, Audit.Action.EDITED, str(team.id), "Bill edited")
        _record_payment(draft_bill, team)

        [entry] = _history(api_client, auth_headers, draft_bill)
        [payment] = _payments(api_client, auth_headers, draft_bill)

        assert entry["user_name"] == "Minty Support"
        assert entry["user_email"] == ""
        assert payment["created_by_name"] == "Minty Support"
