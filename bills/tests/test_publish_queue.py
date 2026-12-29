"""Bulk publish in the background (2026-12-24).

``POST /bills/publish/`` answers 202 at once: each bill is checked at the door (not found, a draft,
already publishing) and the rest are queued - a ``publish_queued`` row in the bill's audit - for a job
on the server that publishes them (``xero_bulk_publish.publish_bills``), sends the bills Xero was busy
for again, and writes each refusal on the bill (``publish_refused``). The person can leave the page:
the list says which bills are publishing and why one was refused. A queued bill left by a restarted
server reads as interrupted after ``STALE``.
"""

from __future__ import annotations

import datetime
import json
import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from bills.models import Audit, Bill
from bills.services import publish_queue as queue
from bills.services import xero_bulk_publish as bulk
from bills.services.xero_http import XERO_BUSY
from bills.tests.conftest import attach_invoice

USER = "96dc83ad-f6b8-5b7d-aa0a-26f5f76f8197"


def _bill(entity_id, n=1, **extra) -> Bill:
    fields = dict(
        entity_id=entity_id, contact=f"Supplier {n}", status=Bill.Status.SUBMITTED, amount=Decimal("100.00"),
        description=f"Bill {n}", reference=f"MB-{n:03d}", invoice_date=datetime.date(2026, 12, 1),
        due_date=datetime.date(2026, 12, 31), currency_code="HKD", uploaded_by=USER,
    )
    fields.update(extra)
    bill = Bill.objects.create(**fields)
    attach_invoice(bill)
    return bill


def _ledger(bill) -> list[tuple[str, str]]:
    return [(a.action, a.detail) for a in Audit.objects.filter(bill=bill, action__in=queue.LEDGER)
            .order_by("created_at")]


def _post(api_client, auth_headers, ids):
    return api_client.post("/api/v1/bills/publish/", data=json.dumps({"bill_ids": [str(i) for i in ids]}),
                           content_type="application/json", **auth_headers)


@pytest.fixture
def started(monkeypatch):
    """The job's thread, held: the test runs it when it wants."""
    jobs: list[tuple] = []
    monkeypatch.setattr(queue, "_start", lambda *args: jobs.append(args))
    return jobs


# ---- the door ------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_endpoint_queues_the_bills_and_answers_at_once(api_client, auth_headers, test_user_entity, started):
    a, b = _bill(test_user_entity.entity_id, 1), _bill(test_user_entity.entity_id, 2)
    with patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"):
        resp = _post(api_client, auth_headers, [a.id, b.id])

    assert resp.status_code == 202, resp.content
    assert resp.json() == {"queued": [str(a.id), str(b.id)], "failed": []}
    assert [action for action, _ in _ledger(a)] == [queue.QUEUED]
    assert started == [([str(a.id), str(b.id)], str(test_user_entity.entity_id), USER)]


@pytest.mark.django_db
def test_the_door_refuses_an_unknown_bill_a_draft_and_one_already_publishing(
    api_client, auth_headers, test_user_entity, started
):
    good = _bill(test_user_entity.entity_id, 1)
    draft = _bill(test_user_entity.entity_id, 2, status=Bill.Status.DRAFT)
    busy = _bill(test_user_entity.entity_id, 3)
    queue.queue(busy, USER)
    unknown = uuid.uuid4()
    with patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"):
        resp = _post(api_client, auth_headers, [good.id, draft.id, busy.id, unknown])

    assert resp.status_code == 202
    body = resp.json()
    assert body["queued"] == [str(good.id)]
    assert {f["id"]: f["status"] for f in body["failed"]} == {str(draft.id): 409, str(busy.id): 409,
                                                               str(unknown): 404}
    assert next(f for f in body["failed"] if f["id"] == str(busy.id))["detail"] == queue.QUEUED_ALREADY
    assert started == [([str(good.id)], str(test_user_entity.entity_id), USER)]


@pytest.mark.django_db
def test_nothing_queued_starts_no_job(api_client, auth_headers, test_user_entity, started):
    with patch("bills.api.resolve_xero_access_token_for_entity", return_value="tok"):
        resp = _post(api_client, auth_headers, [uuid.uuid4()])
    assert resp.status_code == 202 and resp.json()["queued"] == [] and started == []


@pytest.mark.django_db
def test_a_bill_queued_for_bulk_refuses_a_single_publish(api_client, auth_headers, test_user_entity):
    bill = _bill(test_user_entity.entity_id, 1)
    queue.queue(bill, USER)
    resp = api_client.post(f"/api/v1/bills/{bill.id}/publish/", **auth_headers)
    assert resp.status_code == 409 and resp.json()["detail"] == queue.QUEUED_ALREADY


# ---- the job -------------------------------------------------------------------------------------


def _answer(published=(), failed=()):
    return {"published": list(published), "restored_contacts": [], "failed": list(failed), "files_uploading": 0}


@pytest.mark.django_db
def test_the_job_publishes_and_writes_each_refusal_on_its_bill(test_user_entity, monkeypatch):
    a, b = _bill(test_user_entity.entity_id, 1), _bill(test_user_entity.entity_id, 2)
    for bill in (a, b):
        queue.queue(bill, USER)
    refusal = "Account 498 can't take an expense in Xero."
    monkeypatch.setattr(queue, "resolve_xero_access_token_for_entity", lambda *a: "tok")
    with patch.object(bulk, "publish_bills", return_value=_answer(
            published=[str(a.id)], failed=[{"id": str(b.id), "detail": refusal, "status": 422}])) as sent:
        queue.run_job([str(a.id), str(b.id)], str(test_user_entity.entity_id), USER)

    assert sent.call_args.args[:3] == ([str(a.id), str(b.id)], str(test_user_entity.entity_id), USER)
    assert _ledger(b)[-1] == (queue.REFUSED, refusal)
    assert queue.for_bill(b) == (False, refusal)


@pytest.mark.django_db
def test_the_job_sends_the_busy_bills_again_then_gives_up(test_user_entity, monkeypatch):
    bill = _bill(test_user_entity.entity_id, 1)
    queue.queue(bill, USER)
    pauses: list[float] = []
    monkeypatch.setattr(queue, "_pause", pauses.append)
    monkeypatch.setattr(queue, "resolve_xero_access_token_for_entity", lambda *a: "tok")
    busy = {"id": str(bill.id), "detail": XERO_BUSY, "status": 503, "busy": True}
    with patch.object(bulk, "publish_bills", return_value=_answer(failed=[busy])) as sent:
        queue.run_job([str(bill.id)], str(test_user_entity.entity_id), USER)

    assert sent.call_count == queue.ROUNDS and len(pauses) == queue.ROUNDS - 1
    assert _ledger(bill)[-1] == (queue.REFUSED, XERO_BUSY)


@pytest.mark.django_db
def test_a_bill_busy_once_is_published_on_the_next_round(test_user_entity, monkeypatch):
    bill = _bill(test_user_entity.entity_id, 1)
    queue.queue(bill, USER)
    monkeypatch.setattr(queue, "_pause", lambda s: None)
    monkeypatch.setattr(queue, "resolve_xero_access_token_for_entity", lambda *a: "tok")
    busy = {"id": str(bill.id), "detail": XERO_BUSY, "status": 503, "busy": True}
    with patch.object(bulk, "publish_bills", side_effect=[_answer(failed=[busy]),
                                                          _answer(published=[str(bill.id)])]) as sent:
        queue.run_job([str(bill.id)], str(test_user_entity.entity_id), USER)
    assert sent.call_args_list[1].args[0] == [str(bill.id)]
    assert [action for action, _ in _ledger(bill)] == [queue.QUEUED]  # publish_bills writes the outcome


@pytest.mark.django_db
def test_a_job_that_breaks_refuses_what_it_did_not_finish(test_user_entity, monkeypatch):
    a, b = _bill(test_user_entity.entity_id, 1), _bill(test_user_entity.entity_id, 2)
    for bill in (a, b):
        queue.queue(bill, USER)
    monkeypatch.setattr(queue, "resolve_xero_access_token_for_entity", lambda *a: "tok")
    with (patch.object(bulk, "publish_bills", side_effect=RuntimeError("boom")),
          patch.object(queue, "record_job_error") as job_error):
        queue.run_job([str(a.id), str(b.id)], str(test_user_entity.entity_id), USER)
    assert job_error.call_count == 1
    assert _ledger(a)[-1] == (queue.REFUSED, queue.NOT_FINISHED)
    assert _ledger(b)[-1] == (queue.REFUSED, queue.NOT_FINISHED)


@pytest.mark.django_db
def test_no_xero_sign_in_refuses_every_bill_with_the_reason(test_user_entity, monkeypatch):
    from core.exceptions import BillValidationError

    bill = _bill(test_user_entity.entity_id, 1)
    queue.queue(bill, USER)

    def refused(*args):
        raise BillValidationError("The Xero connection needs reconnecting before I can publish.")

    monkeypatch.setattr(queue, "resolve_xero_access_token_for_entity", refused)
    queue.run_job([str(bill.id)], str(test_user_entity.entity_id), USER)
    assert _ledger(bill)[-1] == (queue.REFUSED, "The Xero connection needs reconnecting before I can publish.")


# ---- what the list and the bill read --------------------------------------------------------------


@pytest.mark.django_db
def test_a_queued_bill_reads_publishing_until_stale_then_interrupted(test_user_entity):
    bill = _bill(test_user_entity.entity_id, 1)
    queue.queue(bill, USER)
    assert queue.for_bill(bill) == (True, None)
    Audit.objects.filter(bill=bill, action=queue.QUEUED).update(
        created_at=timezone.now() - queue.STALE - datetime.timedelta(seconds=1))
    assert queue.for_bill(bill) == (False, queue.INTERRUPTED)
    assert queue.is_queued(bill.id) is False


@pytest.mark.django_db
def test_a_published_bill_reads_neither_publishing_nor_refused(test_user_entity):
    bill = _bill(test_user_entity.entity_id, 1)
    queue.queue(bill, USER)
    queue.refuse(bill.id, USER, "No account code.")
    Bill.objects.filter(id=bill.id).update(published=Bill.PublishStatus.PUBLISHED)
    Audit.objects.create(bill=bill, action=Audit.Action.PUBLISHED_TO_XERO, user_id=USER,
                         detail="Published to Xero. Invoice #MB-001")
    bill.refresh_from_db()
    assert queue.for_bill(bill) == (False, None)


@pytest.mark.django_db
def test_the_list_says_which_bills_are_publishing_and_why_one_was_refused(
    api_client, auth_headers, test_user_entity
):
    waiting = _bill(test_user_entity.entity_id, 1)
    refused = _bill(test_user_entity.entity_id, 2)
    plain = _bill(test_user_entity.entity_id, 3)
    queue.queue(waiting, USER)
    queue.queue(refused, USER)
    queue.refuse(refused.id, USER, "No account code.")

    resp = api_client.get("/api/v1/bills/", **auth_headers)
    assert resp.status_code == 200
    rows = {r["id"]: r for r in resp.json()}
    assert (rows[str(waiting.id)]["publishing"], rows[str(waiting.id)]["publish_refused_reason"]) == (True, None)
    assert (rows[str(refused.id)]["publishing"], rows[str(refused.id)]["publish_refused_reason"]) == (
        False, "No account code.")
    assert (rows[str(plain.id)]["publishing"], rows[str(plain.id)]["publish_refused_reason"]) == (False, None)

    detail = api_client.get(f"/api/v1/bills/{refused.id}", **auth_headers)
    assert detail.json()["publish_refused_reason"] == "No account code."
    assert detail.json()["publishing"] is False


@pytest.mark.django_db
def test_a_queued_bill_reads_draft_and_publishing(api_client, auth_headers, test_user_entity):
    """TESTING 2026-12-29 saw ``published: "draft"`` while a bulk-published bill waited: by design.
    ``published`` is what Xero holds; ``publishing`` says the queue has it (the list's "Publishing to
    Xero…" and the bill page's notice read it)."""
    waiting = _bill(test_user_entity.entity_id, 1)
    queue.queue(waiting, USER)

    detail = api_client.get(f"/api/v1/bills/{waiting.id}", **auth_headers).json()

    assert (detail["published"], detail["publishing"]) == ("draft", True)


@pytest.mark.django_db
def test_the_list_reads_the_state_without_a_query_per_bill(test_user_entity, django_assert_num_queries):
    bills = [_bill(test_user_entity.entity_id, n) for n in range(1, 6)]
    for bill in bills[:3]:
        queue.queue(bill, USER)
    queue.refuse(bills[0].id, USER, "No account code.")
    with django_assert_num_queries(1):
        rows = list(queue.with_publish_state(Bill.objects.filter(entity_id=test_user_entity.entity_id)))
    with django_assert_num_queries(0):
        states = [queue.state_of(b) for b in rows]
    assert sorted(states, key=repr) == sorted(
        [(False, None), (False, None), (False, "No account code."), (True, None), (True, None)], key=repr)
