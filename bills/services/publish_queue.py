"""Bulk publish in the background (2026-12-24): the person can leave the page.

``POST /bills/publish/`` checks each bill at the door (``accept``) and queues the rest; a job on the
server (``run_job``, on its own thread) publishes them with ``xero_bulk_publish.publish_bills``,
sends the bills Xero was busy for again (``ROUNDS``) and writes each refusal on its bill. The state
lives in the bill's audit, no schema change (free text in ``bill_audit.action``, as
``expected_files``):

- ``publish_queued`` - accepted for the job;
- ``publish_refused`` - the job didn't publish it, with Minty's sentence;
- ``published_to_xero`` - what ``publish_bills`` already writes for each outcome.

A bill is publishing while the newest of these is ``publish_queued`` and younger than ``STALE``;
older, the server was restarted under it (a deploy): it reads as interrupted, never "Publishing..."
for ever.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

from django.db import connection
from django.db.models import OuterRef, Subquery
from django.utils import timezone
from minty_shared import logctx, ratelimit
from minty_shared.django import xero_gate
from minty_shared.django.ui_events import record_job_error

from bills.models import Audit, Bill
from bills.services import xero_publish_service as svc
from bills.services.audit_service import log_audit
from bills.services.xero_http import RETRY_AFTER_SECONDS, XERO_BUSY
from bills.services.xero_token_service import resolve_xero_access_token_for_entity
from core.exceptions import BillValidationError

logger = logging.getLogger("minty-api")

QUEUED = Audit.Action.PUBLISH_QUEUED
REFUSED = Audit.Action.PUBLISH_REFUSED
LEDGER = (QUEUED, REFUSED, Audit.Action.PUBLISHED_TO_XERO)
#: A queued bill older than this was left by a restarted server.
STALE = timedelta(minutes=10)
#: Tries of the bills Xero stays busy for, ``RETRY_AFTER_SECONDS`` apart.
ROUNDS = 3
JOB = "bulk_publish"

QUEUED_ALREADY = "This payment request is being published already."
INTERRUPTED = "The publish was interrupted. Publish it again."
NOT_FINISHED = "Something went wrong while publishing this one. Publish it again."
NOT_FOUND = "This payment request wasn't found."


def _newest(field: str):
    return Subquery(
        Audit.objects.filter(bill=OuterRef("pk"), action__in=LEDGER).order_by("-created_at").values(field)[:1]
    )


def with_publish_state(bills):
    """The list's bills with their newest ledger row (``publish_last_*``): one query for them all."""
    return bills.annotate(publish_last_action=_newest("action"), publish_last_at=_newest("created_at"),
                          publish_last_detail=_newest("detail"))


def _state(published, action, at, detail, now) -> tuple[bool, str | None]:
    if action == QUEUED:
        if now - at < STALE:
            return True, None
        return False, (INTERRUPTED if published != Bill.PublishStatus.PUBLISHED else None)
    if action == REFUSED and published != Bill.PublishStatus.PUBLISHED:
        return False, detail or None
    return False, None


def state_of(bill) -> tuple[bool, str | None]:
    """``(publishing, refused reason)`` of a bill annotated by ``with_publish_state``."""
    return _state(bill.published, bill.publish_last_action, bill.publish_last_at, bill.publish_last_detail,
                  timezone.now())


def for_bill(bill: Bill) -> tuple[bool, str | None]:
    """``(publishing, refused reason)`` of one bill (its detail)."""
    last = Audit.objects.filter(bill=bill, action__in=LEDGER).order_by("-created_at").first()
    if last is None:
        return False, None
    return _state(bill.published, last.action, last.created_at, last.detail, timezone.now())


def is_queued(bill_id) -> bool:
    last = Audit.objects.filter(bill_id=bill_id, action__in=LEDGER).order_by("-created_at").first()
    return last is not None and last.action == QUEUED and timezone.now() - last.created_at < STALE


def queue(bill: Bill, user_id: str) -> None:
    log_audit(bill, QUEUED, user_id, "Queued for Xero by bulk publish")


def refuse(bill_id, user_id: str, text: str) -> None:
    bill = Bill.objects.filter(id=bill_id).first()
    if bill is not None:
        log_audit(bill, REFUSED, user_id, text)


def _failure(bill_id, detail: str, status: int) -> dict:
    return {"id": str(bill_id), "detail": detail, "status": status}


def accept(bill_ids, entity_id: str, user_id: str) -> tuple[list[str], list[dict]]:
    """The door: ``(queued ids, refusals)``. Not found 404, a draft 409, one being published (by a
    queue or a single publish) 409; the rest queued, each under its own publish lock."""
    queued: list[str] = []
    failed: list[dict] = []
    for bill_id in dict.fromkeys(str(b) for b in bill_ids):
        bill = Bill.objects.filter(id=bill_id, entity_id=entity_id).first()
        if bill is None:
            failed.append(_failure(bill_id, NOT_FOUND, 404))
            continue
        if bill.status == Bill.Status.DRAFT:  # never submitted: never an invoice (the user, 2026-12-24)
            failed.append(_failure(bill_id, svc.DRAFT_NOT_SUBMITTED, 409))
            continue
        try:
            with svc.publishing(bill_id):
                if is_queued(bill_id):
                    failed.append(_failure(bill_id, QUEUED_ALREADY, 409))
                    continue
                queue(bill, user_id)
        except svc.PublishInProgress:
            failed.append(_failure(bill_id, QUEUED_ALREADY, 409))
            continue
        queued.append(bill_id)
    return queued, failed


def start(bill_ids: list[str], entity_id: str, user_id: str) -> None:
    _start(bill_ids, entity_id, user_id)


def _start(bill_ids: list[str], entity_id: str, user_id: str) -> None:
    def _run():
        try:
            connection.close()
            run_job(bill_ids, entity_id, user_id)
        finally:
            xero_gate.close()
            connection.close()

    threading.Thread(target=logctx.carry_context(_run), daemon=True).start()
    logger.info("bulk publish: %d bill(s) queued for entity %s", len(bill_ids), entity_id)


def _pause(seconds: float) -> None:
    time.sleep(seconds)


@logctx.log_step("xero.bulk_publish_job")
def run_job(bill_ids: list[str], entity_id: str, user_id: str) -> None:
    """Publish the queued bills, waiting as long as Xero says (``ratelimit.patient``); the bills Xero
    stayed busy for go again ``RETRY_AFTER_SECONDS`` later, ``ROUNDS`` tries in all. Every bill ends
    published or with its refusal written; a crash refuses what it didn't finish."""
    from bills.services import xero_bulk_publish as bulk

    pending = list(bill_ids)
    try:
        with ratelimit.patient():
            for round_ in range(1, ROUNDS + 1):
                try:
                    access_token = resolve_xero_access_token_for_entity(entity_id, user_id)
                except BillValidationError as refused:
                    for bill_id in pending:
                        refuse(bill_id, user_id, str(refused))
                    return
                result = bulk.publish_bills(pending, entity_id, user_id, access_token)
                busy = [f for f in result["failed"] if f.get("busy")]
                for failure in result["failed"]:
                    if not failure.get("busy"):
                        refuse(failure["id"], user_id, failure["detail"])
                pending = [f["id"] for f in busy]
                if not pending:
                    break
                if round_ < ROUNDS:
                    logger.info("bulk publish: Xero busy for %d bill(s); round %d of %d next", len(pending),
                                round_ + 1, ROUNDS)
                    _pause(RETRY_AFTER_SECONDS)
            for failure in busy:
                refuse(failure["id"], user_id, failure.get("detail") or XERO_BUSY)
            pending = []
    except Exception as exc:  # noqa: BLE001 - every bill ends with an outcome
        logger.exception("bulk publish: the job for %d bill(s) broke", len(pending))
        record_job_error(JOB, exc, entity_id=entity_id, user_id=user_id)
        for bill_id in pending:
            if is_queued(bill_id):
                refuse(bill_id, user_id, NOT_FINISHED)
