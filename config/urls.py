from django.http import JsonResponse
from django.urls import path
from minty_shared.django.errors import NOT_FOUND
from minty_shared.django.ui_events import note_errors_of
from ninja import NinjaAPI

from core.api_session import session_router
from core.auth import BearerAuth
from core.exceptions import error_body, register_exception_handlers

api = NinjaAPI(
    title="Minty Billing API",
    version="1.0.0",
    description="Module 2 — Bill, Payment & Configuration Management",
    auth=BearerAuth(),
)

register_exception_handlers(api)
note_errors_of(api)  # api_error rows name the exception (minty_shared.django.ui_events)

from bills.api import attachments_router, bills_router  # noqa: E402
from bills.api_audit import audit_router  # noqa: E402
from bills.api_config import (  # noqa: E402
    currencies_router,
    entities_router,
    entity_bill_accounts_router,
    entity_bill_contacts_router,
    entity_bill_currencies_router,
    entity_function_maps_router,
    entity_functions_router,
)
from bills.api_payments import payment_attachments_router, payments_router  # noqa: E402
from bills.api_profile import profile_router  # noqa: E402
from bills.api_xero import xero_syncs_router  # noqa: E402
from bills.api_xero_actions import xero_actions_router  # noqa: E402

api.add_router("/auth", session_router, tags=["Session"])
api.add_router("/profile", profile_router, tags=["Profile"])
api.add_router("/bills", bills_router, tags=["Bills"])
api.add_router("/bills", audit_router, tags=["Audit"])
api.add_router("/bills", attachments_router, tags=["Bill Attachments"])
api.add_router("/bills", payments_router, tags=["Payments"])
api.add_router("/bills", payment_attachments_router, tags=["Payment Attachments"])
api.add_router("/bills", xero_syncs_router, tags=["Xero Bill Syncs"])
api.add_router("/xero", xero_actions_router, tags=["Xero Actions"])
api.add_router("/entities", entities_router, tags=["Entities"])
api.add_router("/entity-functions", entity_functions_router, tags=["Entity Functions"])
api.add_router(
    "/entity-function-maps", entity_function_maps_router, tags=["Entity Function Maps"]
)
api.add_router(
    "/entity-bill-accounts", entity_bill_accounts_router, tags=["Entity Bill Accounts"]
)
api.add_router(
    "/entity-bill-contacts", entity_bill_contacts_router, tags=["Entity Bill Contacts"]
)
api.add_router("/currencies", currencies_router, tags=["Currencies"])
api.add_router(
    "/entity-bill-currencies",
    entity_bill_currencies_router,
    tags=["Entity Bill Currencies"],
)

def healthz(request):
    """Liveness only - does not touch the database, and needs no token.

    Deliberately not a readiness check: the container entrypoint already waits for the
    database before starting, so a health endpoint that also queried would report
    unhealthy for a transient database blip and get the container killed mid-request.
    """
    return JsonResponse({"status": "ok", "service": "minty-payment-request-api"})


urlpatterns = [
    path("healthz", healthz, name="healthz"),
    path("api/v1/", api.urls),
]


def _not_found(request, exception=None):
    """A path no route matches is the error format, never Django's HTML page (TESTING, 2026-12-25:
    ``GET /bills/<id>/`` with a trailing slash); Petty Cash answers the same."""
    return JsonResponse(error_body(NOT_FOUND), status=404)


handler404 = _not_found
