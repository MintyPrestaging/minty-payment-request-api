"""Put the files Xero never got on published bills' invoices: the one-off repair for bulk publishes
Xero's rate limit cut short (2026-12-24; 73 bills / 91 files on production by 23 Dec).

    python manage.py upload_missing_xero_files                    # list only: no Xero call, no write
    python manage.py upload_missing_xero_files --entity <id> ...  # one company (repeatable)
    python manage.py upload_missing_xero_files --apply            # send them

The bills are found when it runs (a published bill with a file Minty has no Xero id for), so the list
is whatever is missing that day. ``--apply`` runs "Upload again" on each
(``upload_missing_attachments``): a file Xero already has under the bill's file name is recorded, a
missing one is uploaded and put on the invoice; the invoice is never sent again and nothing is
deleted. It waits out Xero's limit (``ratelimit.patient``) and takes its turn in the organisation's
budget like every other Xero call. A company not connected to Xero is skipped; one whose connection
Xero refuses is skipped after its first bill. Ends in an error when a file it tried is still missing.
Production only on the owner's yes.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from minty_db.models import Entity
from minty_shared import ratelimit
from minty_shared.django import xero_gate

from bills.models import Bill
from bills.services.contact_service import XeroUnreachable
from bills.services.xero_http import XeroBusy
from bills.services.xero_publish_service import (
    _get_latest_successful_sync,
    files_missing_in_xero,
    upload_missing_attachments,
)
from core.exceptions import BillValidationError

logger = logging.getLogger(__name__)


def _files(n: int) -> str:
    return "1 file" if n == 1 else f"{n} files"


def _bills(n: int) -> str:
    return "1 bill" if n == 1 else f"{n} bills"


@dataclass
class _Company:
    entity: Entity
    bills: list[tuple[Bill, int, str]] = field(default_factory=list)  # bill, missing, invoice no.
    skipped: str = ""


class Command(BaseCommand):
    help = "List, or with --apply send, the files Xero never got for published bills."

    def add_arguments(self, parser):
        parser.add_argument(
            "--entity", action="append", default=[], help="a company's id (repeatable)"
        )
        parser.add_argument("--apply", action="store_true", help="send them; without it, list only")

    def handle(self, *args, **options):
        try:
            entity_ids = [str(uuid.UUID(e)) for e in options["entity"]]
        except ValueError:
            raise CommandError("--entity takes a company id (a UUID).") from None
        companies = self._companies(entity_ids)
        todo = [c for c in companies if not c.skipped]
        bills = sum(len(c.bills) for c in todo)
        files = sum(m for c in todo for _, m, _ in c.bills)
        self._list(companies)
        self.stdout.write(f"\n{_bills(bills)}, {_files(files)} to send.")
        if not options["apply"]:
            self.stdout.write("Nothing was sent (list only). Add --apply to send them.")
            return
        try:
            self._apply(todo)
        finally:
            xero_gate.close()

    def _companies(self, entity_ids: list[str]) -> list[_Company]:
        not_in_xero = Q(bill_attachments__xero_attachment_id="") | Q(
            bill_attachments__xero_attachment_id__isnull=True
        )
        candidates = (
            Bill.objects.filter(published=Bill.PublishStatus.PUBLISHED)
            .filter(not_in_xero, bill_attachments__attachment__is_deleted=False)
            .distinct()
            .order_by("entity_id", "created_at")
        )
        if entity_ids:
            candidates = candidates.filter(entity_id__in=entity_ids)
        grouped: dict[str, list[Bill]] = defaultdict(list)
        for bill in candidates:
            grouped[str(bill.entity_id)].append(bill)
        entities = {str(e.id): e for e in Entity.objects.filter(id__in=list(grouped))}
        companies = []
        for entity_id, bills in grouped.items():
            company = _Company(entities[entity_id])
            connected = company.entity.status == "connected" and company.entity.xero_org_id
            for bill in bills:
                missing = files_missing_in_xero(bill)
                if not missing:
                    continue
                sync = (
                    _get_latest_successful_sync(str(bill.id), company.entity.xero_org_id)
                    if connected
                    else None
                )
                number = (sync.response_invoice_number or "") if sync else ""
                company.bills.append((bill, missing, number if sync else ""))
            if not company.bills:
                continue
            if not connected:
                company.skipped = "not connected to Xero"
            companies.append(company)
        return companies

    def _list(self, companies: list[_Company]) -> None:
        for company in companies:
            entity = company.entity
            head = f"{entity.name} ({entity.id})"
            if company.skipped:
                count = sum(m for _, m, _ in company.bills)
                self.stdout.write(f"{head}: skipped, {company.skipped} ({_files(count)})")
                continue
            self.stdout.write(head)
            for bill, missing, number in company.bills:
                where = f"invoice {number}" if number else "not in this Xero organisation"
                self.stdout.write(f"  {bill.reference or bill.id}  {where}  {_files(missing)}")

    def _apply(self, todo: list[_Company]) -> None:
        sent = left = 0
        problems: list[str] = []
        with ratelimit.patient():
            for company in todo:
                entity = company.entity
                for bill, missing, number in company.bills:
                    if not number:
                        problems.append(
                            f"{bill.reference or bill.id}: not in this Xero organisation"
                        )
                        left += missing
                        continue
                    try:
                        after = files_missing_in_xero(
                            upload_missing_attachments(str(bill.id), str(entity.id), None)
                        )
                    except (XeroBusy, XeroUnreachable) as exc:
                        reason = "Xero busy" if isinstance(exc, XeroBusy) else "Xero didn't answer"
                        problems.append(f"{bill.reference or bill.id}: {reason}")
                        left += missing
                        continue
                    except BillValidationError as refused:
                        rest = company.bills[company.bills.index((bill, missing, number)) :]
                        count = sum(m for _, m, _ in rest)
                        logger.error(
                            "upload_missing_xero_files: entity=%s skipped: %s", entity.id, refused
                        )
                        self.stdout.write(
                            f"{entity.name}: skipped, {refused} ({_files(count)} left)"
                        )
                        problems.append(f"{entity.name}: {refused}")
                        left += count
                        break
                    sent += missing - after
                    left += after
                    if after:
                        problems.append(
                            f"{bill.reference or bill.id}: {_files(after)} still refused"
                        )
                    logger.info(
                        "upload_missing_xero_files: bill=%s sent=%d left=%d",
                        bill.id,
                        missing - after,
                        after,
                    )
        self.stdout.write(f"{_files(sent)} now in Xero.")
        if left:
            for problem in problems:
                self.stdout.write(f"  {problem}")
            raise CommandError(f"{_files(left)} still not in Xero.")
