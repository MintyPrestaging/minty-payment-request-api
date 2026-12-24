import logging

from minty_shared import tokens
from ninja.errors import AuthenticationError
from ninja.errors import ValidationError as SchemaValidationError

logger = logging.getLogger("minty-api")

# Shown when we have nothing specific and useful to say. Keep it cause-neutral:
# it fires for unknown reasons, so it must not assert one.
HOUSE_FALLBACK = "Something went wrong on my end. Mind trying again?"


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


# django-ninja puts the param source in the first segment of ``loc`` and, for a
# body model, the schema argument name in the second. Neither means anything to
# the person reading the message.
_LOC_NOISE = frozenset({
    "body", "query", "path", "form", "header", "cookie", "file",
    "payload", "data", "request",
})


def _field_names(errors):
    """Readable field names from ninja's ``loc`` tuples, in order, deduplicated."""
    names = []
    for err in errors or []:
        if not isinstance(err, dict):
            continue
        parts = [str(p) for p in (err.get("loc") or ()) if not isinstance(p, bool)]
        parts = [p for p in parts if not p.isdigit()]
        # Strip the source/wrapper segments. If that leaves nothing, the loc
        # named no real field, so say nothing rather than naming 'body'.
        meaningful = [p for p in parts if p not in _LOC_NOISE]
        if not meaningful:
            continue
        name = meaningful[-1].replace("_", " ").strip()
        if name and name not in names:
            names.append(name)
    return names


def _join(names):
    if len(names) == 1:
        return names[0]
    return "{} and {}".format(", ".join(names[:-1]), names[-1])


def validation_message(errors):
    """Turn ninja's ``[{type, loc, msg}, ...]`` into a single sentence.

    ninja's own handler puts that list straight into ``detail``. The browser
    clients then render it as serialised JSON -- a payer submitting a bill with
    a missing field saw ``{"type":"missing","loc":["body","email"],...}`` in a
    toast. Whatever reaches a user has to be a sentence, so build one here
    rather than unpicking the structure again in every frontend.
    """
    names = _field_names(errors)
    if not names:
        return "Some of those details didn't look right. Mind checking them?"
    joined = _join(names)
    if all(str(e.get("type", "")).startswith("missing")
           for e in errors if isinstance(e, dict)):
        return f"I still need {joined} to continue."
    return f"Mind checking {joined}? That didn't look quite right."


def register_exception_handlers(api):
    @api.exception_handler(AuthenticationError)
    def on_unauthorized(request, exc):
        """ninja's own 401 body (``{"detail": "Unauthorized"}``), plus ``"reason":
        "session_expired"`` when the sign-in behind the token has ended (core/auth.py, owner
        2026-11-19): the web then says the session has expired instead of handing over quietly."""
        return api.create_response(
            request, {"detail": "Unauthorized", **tokens.unauthorized_reason(request)}, status=401
        )

    @api.exception_handler(tokens.SessionCheckUnavailableError)
    def on_session_check_unavailable(request, exc):
        # minty-shared v0.9 (owner, 2026-11-19): accounts-api cannot say whether the sign-in lives
        # and it was not confirmed in the last 5 minutes - the request is refused, nobody is signed out
        return api.create_response(request, {"detail": str(exc)}, status=503)

    @api.exception_handler(tokens.TermsOwedError)
    def on_terms_owed(request, exc):
        # minty-shared v0.30 (the T&C rework, 2026-12-02, fail closed): the person still owes
        # Minty's Terms, or accounts-api did not say they don't - the app shows the acceptance panel
        return api.create_response(request, {"detail": tokens.TERMS_OWED, "code": tokens.TERMS_ACCEPTANCE_REQUIRED}, status=403)

    @api.exception_handler(ModuleOffError)
    def on_module_off(request, exc):
        # Payment Request is off - its free trial ended, say (known gap 2026-12-02): every company
        # call is refused; the app shows one dialog on the code, with the way to Module & Subscription
        return api.create_response(
            request, {"detail": str(exc), "code": MODULE_OFF_CODE, "reason": exc.reason}, status=403
        )

    @api.exception_handler(SchemaValidationError)
    def on_schema_validation(request, exc):
        # The structured errors stay in the log; the body carries the sentence.
        logger.warning("Schema validation error: %s", exc.errors)
        return api.create_response(
            request, {"detail": validation_message(exc.errors)}, status=422
        )

    from bills.services.bill_service import DuplicateBill

    @api.exception_handler(DuplicateBill)
    def on_duplicate(request, exc):
        # DUP1 (owner's decisions doc, 2026-11-19): asked, not refused - the app offers "save anyway"
        return api.create_response(request, {"detail": str(exc), "duplicates": exc.found}, status=409)

    from bills.services.contact_service import CONTACT_ARCHIVED_CODE, ContactArchivedInXero

    @api.exception_handler(ContactArchivedInXero)
    def on_contact_archived(request, exc):
        # the user, 2026-12-11: the bill's supplier is archived in Xero - nothing was sent; the app
        # shows its one-button dialog on the code
        return api.create_response(
            request, {"detail": str(exc), "code": CONTACT_ARCHIVED_CODE, "contact": exc.contact}, status=409
        )

    from bills.services.xero_publish_service import XeroBillRefused

    @api.exception_handler(XeroBillRefused)
    def on_xero_bill_refused(request, exc):
        # 2026-12-24: a republish of a bill paid (``xero_paid``) or deleted (``xero_deleted``) in Xero -
        # the bill page's dialog reads the code (Republish makes a deleted one again)
        return api.create_response(request, {"detail": str(exc), "code": exc.code}, status=409)

    @api.exception_handler(BillValidationError)
    def on_validation(request, exc):
        logger.warning("Validation error: %s", str(exc))
        return api.create_response(request, {"detail": str(exc)}, status=422)

    @api.exception_handler(PermissionDeniedError)
    def on_permission_denied(request, exc):
        logger.warning("Permission denied: %s", str(exc))
        return api.create_response(request, {"detail": str(exc)}, status=403)

    @api.exception_handler(Exception)
    def on_unhandled(request, exc):
        logger.exception("Unhandled error: %s", str(exc))
        return api.create_response(request, {"detail": HOUSE_FALLBACK}, status=500)
