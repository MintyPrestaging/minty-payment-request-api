import logging

from django.core.exceptions import ValidationError
from django.http import Http404
from minty_db.models import Entity, User
from minty_shared.staff import shown_person
from ninja import Router

from bills.models import Audit, Bill
from bills.schemas import AuditOut, ErrorOut

logger = logging.getLogger("minty-api")

audit_router = Router()


def _get_bill_or_404(bill_id: str, entity_id: str) -> Bill:
    try:
        return Bill.objects.get(id=bill_id, entity_id=entity_id)
    except (Bill.DoesNotExist, ValidationError, ValueError):  # a malformed id is not found either
        raise Http404("Bill not found")


@audit_router.get(
    "/{bill_id}/audit",
    response={200: list[AuditOut], 404: ErrorOut},
    summary="Get audit history for a bill",
)
def get_audit_history(request, bill_id: str):
    bill = _get_bill_or_404(bill_id, request.entity_id)
    audits = list(Audit.objects.filter(bill=bill).order_by("-created_at"))

    user_ids = {a.user_id for a in audits if a.user_id}
    # Audit.user_id is a UUIDField: key by str on both sides, or no name is ever found ("System").
    users = {str(u.id): u for u in User.objects.filter(id__in=user_ids)}
    # The entity's subscriber is shown even when on the team (the owner, 2026-12-22).
    subscriber = (
        Entity.objects.filter(id=bill.entity_id)
        .values_list("subscriber_user_id", flat=True)
        .first()
    )

    result = []
    for a in audits:
        user = users.get(str(a.user_id)) if a.user_id else None
        if user:
            first = user.first_name or ""
            last = user.last_name or ""
            # Minty's own team show as "Minty Support" to a customer (the owner, 2026-12-21).
            user_name, user_email = shown_person(
                request.auth_user,
                user,
                f"{first} {last}".strip(),
                user.email or "",
                subscriber=subscriber,
            )
        else:
            user_name = ""
            user_email = ""

        result.append(
            {
                "id": str(a.id),
                "bill_id": str(a.bill_id),
                "action": a.action,
                "detail": a.detail,
                "date": a.created_at,
                "user_id": str(a.user_id) if a.user_id else "",
                "user_name": user_name,
                "user_email": user_email,
            }
        )
    return result
