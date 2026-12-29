import logging

from django.http import Http404
from minty_shared import tokens
from minty_shared.django.errors import NOT_FOUND, envelope, field_messages, validation_message
from ninja.errors import AuthenticationError, HttpError
from ninja.errors import ValidationError as SchemaValidationError

logger = logging.getLogger("minty-api")

# Shown when we have nothing specific and useful to say. Keep it cause-neutral:
# it fires for unknown reasons, so it must not assert one.
HOUSE_FALLBACK = "Something went wrong on my end. Mind trying again?"


def log_line(message: str) -> str:
    """A refusal's sentence for the one log line: its lines joined by " / " (TESTING 2026-12-29: the
    archived account's two lines split "Validation error: ..." in two). The answer keeps its lines."""
    return " / ".join(part.strip() for part in str(message).splitlines() if part.strip())


class BillValidationError(Exception):
    pass


class PermissionDeniedError(Exception):
    pass


#: The module gate's refusal ``code`` - minty-payment-request-web shows its one dialog on it.
MODULE_OFF_CODE = "module_off"
TRIAL_ENDED = "Your Payment Request free trial has ended. An admin can subscribe in Module & Subscription."
NO_MODULE = (
    "Payment Request isn't switched on for this entity. An admin can turn it on in Module & Subscription."
)


class ModuleOffError(Exception):
    """Payment Request is off for the company (``core/auth.py``): ``reason`` is
    ``core.entitlements.module_state``'s answer - ``trial_ended`` or ``module_off``."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(TRIAL_ENDED if reason == "trial_ended" else NO_MODULE)


#: Sent beside ``error`` for ONE release (the user, 2026-12-25): the release deploys this API
#: minutes before the webs, and live's old Payment Request web reads only ``detail``. Set to False
#: (and drop ``detail`` from the ``ErrorOut`` schemas) in the release after.
SEND_DETAIL_TOO = True


def error_body(message, fields=None, **extra):
    """The shared error format (``minty_shared.django.errors.envelope``, 2026-12-25):
    ``{"error": message, "fields"?: {...}, ...extra}``, plus ``detail`` while ``SEND_DETAIL_TOO``."""
    body = envelope(message, fields, **extra)
    if SEND_DETAIL_TOO:
        body["detail"] = message
    return body


def register_exception_handlers(api):
    @api.exception_handler(AuthenticationError)
    def on_unauthorized(request, exc):
        """``{"error": "Unauthorized"}``, plus ``"reason": "session_expired"`` when the sign-in
        behind the token has ended (core/auth.py, owner 2026-11-19): the web then says the session
        has expired instead of handing over quietly."""
        return api.create_response(
            request, error_body("Unauthorized", **tokens.unauthorized_reason(request)), status=401
        )

    @api.exception_handler(tokens.SessionCheckUnavailableError)
    def on_session_check_unavailable(request, exc):
        # minty-shared v0.9 (owner, 2026-11-19): accounts-api cannot say whether the sign-in lives
        # and it was not confirmed in the last 5 minutes - the request is refused, nobody is signed out
        return api.create_response(request, error_body(str(exc)), status=503)

    @api.exception_handler(tokens.TermsOwedError)
    def on_terms_owed(request, exc):
        # minty-shared v0.30 (the T&C rework, 2026-12-02, fail closed): the person still owes
        # Minty's Terms, or accounts-api did not say they don't - the app shows the acceptance panel
        return api.create_response(
            request, error_body(tokens.TERMS_OWED, code=tokens.TERMS_ACCEPTANCE_REQUIRED), status=403
        )

    @api.exception_handler(ModuleOffError)
    def on_module_off(request, exc):
        # Payment Request is off - its free trial ended, say (known gap 2026-12-02): every company
        # call is refused; the app shows one dialog on the code, with the way to Module & Subscription
        return api.create_response(
            request, error_body(str(exc), code=MODULE_OFF_CODE, reason=exc.reason), status=403
        )

    @api.exception_handler(SchemaValidationError)
    def on_schema_validation(request, exc):
        # The structured errors stay in the log; the body carries the sentence and one per field.
        logger.warning("Schema validation error: %s", exc.errors)
        return api.create_response(
            request, error_body(validation_message(exc.errors), field_messages(exc.errors)), status=422
        )

    from bills.services.bill_service import DuplicateBill

    @api.exception_handler(DuplicateBill)
    def on_duplicate(request, exc):
        # DUP1 (owner's decisions doc, 2026-11-19): asked, not refused - the app offers "save anyway"
        return api.create_response(request, error_body(str(exc), duplicates=exc.found), status=409)

    from bills.services.contact_service import CONTACT_ARCHIVED_CODE, ContactArchivedInXero

    @api.exception_handler(ContactArchivedInXero)
    def on_contact_archived(request, exc):
        # the user, 2026-12-11: the bill's supplier is archived in Xero - nothing was sent; the app
        # shows its one-button dialog on the code
        return api.create_response(
            request, error_body(str(exc), code=CONTACT_ARCHIVED_CODE, contact=exc.contact), status=409
        )

    from bills.services.xero_publish_service import XeroBillRefused

    @api.exception_handler(XeroBillRefused)
    def on_xero_bill_refused(request, exc):
        # 2026-12-24: a republish of a bill paid (``xero_paid``) or deleted (``xero_deleted``) in Xero -
        # the bill page's dialog reads the code (Republish makes a deleted one again)
        return api.create_response(request, error_body(str(exc), code=exc.code), status=409)

    @api.exception_handler(BillValidationError)
    def on_validation(request, exc):
        logger.warning("Validation error: %s", log_line(str(exc)))
        return api.create_response(request, error_body(str(exc)), status=422)

    @api.exception_handler(PermissionDeniedError)
    def on_permission_denied(request, exc):
        logger.warning("Permission denied: %s", log_line(str(exc)))
        return api.create_response(request, error_body(str(exc)), status=403)

    @api.exception_handler(Http404)
    def on_not_found(request, exc):
        # ninja's own default answers {"detail": "Not Found"}; a raised Http404's message is the
        # sentence ("Bill not found"), else a generic one.
        return api.create_response(request, error_body(str(exc) or NOT_FOUND), status=404)

    @api.exception_handler(HttpError)
    def on_http_error(request, exc):
        # Also ninja's AuthorizationError (403) and Throttled (429), both HttpErrors.
        return api.create_response(request, error_body(str(exc)), status=exc.status_code)

    @api.exception_handler(Exception)
    def on_unhandled(request, exc):
        logger.exception("Unhandled error: %s", str(exc))
        return api.create_response(request, error_body(HOUSE_FALLBACK), status=500)
