import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv
from minty_shared.config import app_env
from minty_shared.logctx import logging_config

from config.dburl import database_url, parse_database_url
from config.preview_origin import preview_origin_regexes
from config.s3url import parse_s3_url

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

# APP_ENV: development (local only), staging (every hosted service that is not production) or
# production (the default); anything else refuses to boot (the user, 2026-12-22). Debug is local only.
APP_ENV = app_env()
DEBUG = APP_ENV == "development"

_DEFAULT_SECRET_KEY = "change-me-in-production"
SECRET_KEY = os.environ.get("SECRET_KEY", _DEFAULT_SECRET_KEY)

# REFUSE TO BOOT WITH THE PLACEHOLDER KEY OUTSIDE DEVELOPMENT. Without the shared key every
# authenticated call answers 401 while public endpoints keep working, and the placeholder is
# in the repo, so tokens signed with it are forgeable. A crash at startup is the loud failure.
if not DEBUG and SECRET_KEY == _DEFAULT_SECRET_KEY:
    raise ImproperlyConfigured(
        "SECRET_KEY is not set. It must be the same value the Flask app mints tokens "
        "with; without it every request is refused with 401. Refusing to start."
    )
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "*").split(",")

# Deliberately no django.contrib.contenttypes / django.contrib.auth.
#
# Nothing here uses them: authentication is our own bearer scheme (core.auth)
# and authorisation our own role checks (core.permissions). There is no admin,
# no sessions, no ContentType lookups. Installing them only made `migrate`
# want to CREATE TABLE django_content_type / auth_* inside pettycashv3 — a
# schema Flask owns — which fails on any database where those tables already
# exist. Keep them out; they buy nothing and only fight Alembic for the schema.
INSTALLED_APPS = [
    "corsheaders",
    "core",
    "minty_db",
    "bills",
]
# minty_db's models are the schema (minty-db, generated from 01_schema_rebased.sql). Its
# migrations are run by hand (python -m minty_db migrate), never by a service: None here keeps
# `migrate` from ever touching them, and lets a SQLite test run build the tables from the models.
# bills/models.py stays this service's own (unmanaged) models over the bill tables.
MIGRATION_MODULES = {"minty_db": None}

#: The ``service`` on this API's api_error / job_error rows in ui_event (minty_shared.django.ui_events).
MINTY_UI_EVENT_SERVICE = "payment-request-api"
# Every Xero call takes its turn in the organisation's budget shared by all services (minty-shared
# v0.43 xero_gate; the table xero_rate_budget, minty-db v0.41). Off only in tests.
MINTY_XERO_GATE = True
#: ui_event api_error rows (minty_shared.django.ui_events) belong to this module.
MINTY_UI_EVENT_MODULE = "PAYMENT_REQUEST"

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "core.middleware.RequestLoggingMiddleware",
    "minty_shared.django.ui_events.ApiErrorEventMiddleware",  # api_error rows in ui_event
    "django.middleware.common.CommonMiddleware",
]

# ---------------------------------------------------------------------------
# Cross-module URLs (trailing slashes stripped)
# ---------------------------------------------------------------------------
# Required outside development (no silent default): locally it is accounts-api on 8000.
ACCOUNTS_API_URL = (os.environ.get("ACCOUNTS_API_URL") or ("http://localhost:8000" if DEBUG else "")).strip().rstrip("/")
if not ACCOUNTS_API_URL:
    raise ImproperlyConfigured("ACCOUNTS_API_URL is required and is not set")
PAYMENT_REQUEST_WEB_URL = os.environ.get("PAYMENT_REQUEST_WEB_URL", "http://localhost:3020").rstrip("/")
ONBOARDING_WEB_URL = os.environ.get("ONBOARDING_WEB_URL", "http://localhost:3030").rstrip("/")
MINTY_WEB_URL = os.environ.get("MINTY_WEB_URL", "http://localhost:3000").rstrip("/")

# ---------------------------------------------------------------------------
# CORS — allow the payment-request, onboarding and hub web apps to call the API from the browser
# (the hub, minty-web, holds Payment Settings since 2026-11-10, owner).
# CORS_ALLOWED_ORIGINS (comma-separated) overrides the derived default.
# ---------------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.environ.get(
        "CORS_ALLOWED_ORIGINS", f"{PAYMENT_REQUEST_WEB_URL},{ONBOARDING_WEB_URL},{MINTY_WEB_URL}"
    ).split(",")
    if origin.strip()
]
# A branch's preview set (config/preview_origin.py); unset = off.
CORS_ALLOWED_ORIGIN_REGEXES = preview_origin_regexes(os.environ.get("PREVIEW_ORIGIN_REGEX"))
CORS_ALLOW_HEADERS = [
    "authorization",
    "content-type",
    "x-entity-id",
    "accept",
    "origin",
    "x-minty-session",  # the tab id on api_error rows (ui_event)
    "x-request-id",  # the front end's id for this call, on its error rows (ui_event)
]
# A busy Xero's 503 says when to publish again (2026-12-24); the browser reads it only when exposed.
CORS_EXPOSE_HEADERS = ["Retry-After"]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# Database — shared with Module 1 Flask app (pettycashv3 schema)
# ---------------------------------------------------------------------------
# DATABASE_URL = postgresql://user:pass@host:5432/dbname?schema=pettycashv3[&sslmode=...]
# (config/dburl.py). DB_SCHEMA is the schema every model lives in, shared with Minty, which
# reads ?schema= from its own DATABASE_URL the same way. pettycashv3 is the permanent
# production name; it is a setting, not a literal - every db_table is unqualified and
# resolves through search_path, and the raw queries read this. The test settings and the
# root conftest read it too, so `?schema=pettycash_alt` on the test URL proves it.
_DEFAULT_DB, DB_SCHEMA = parse_database_url(database_url())
DATABASES = {"default": _DEFAULT_DB}

# LocMem debounce for Flask chart sync (single-process; replace for multi-worker).
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "minty-billing",
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = False
USE_TZ = True

# ---------------------------------------------------------------------------
# S3 / Backblaze — for attachment uploads
# ---------------------------------------------------------------------------
# S3_URL = https://KEY:SECRET@s3.<region>.backblazeb2.com/<bucket> (config/s3url.py)
_S3 = parse_s3_url(os.environ.get("S3_URL", "").strip())
S3_BUCKET = _S3["bucket"]
S3_KEY = _S3["key"]
S3_SECRET = _S3["secret"]
S3_REGION = _S3["region"]
S3_ENDPOINT_URL = _S3["endpoint_url"]

# REFUSE TO BOOT WITHOUT A BUCKET, in every environment. An unset S3_URL used to leave the
# bucket empty: the API started, and every invoice and bank-slip upload then answered 500
# ("Invalid bucket name") - a .env still carrying the pre-2026-10-02 S3_* names did exactly that.
if not S3_BUCKET:
    raise ImproperlyConfigured(
        "S3_URL is not set (https://KEY:SECRET@s3.<region>.backblazeb2.com/<bucket>) - every "
        "attachment upload and download would fail. Refusing to start."
    )

# ---------------------------------------------------------------------------
# Xero
#
# No Xero OAuth client credentials here, deliberately. Xero rotates refresh tokens on
# every use and invalidates the previous one, so only ONE service may ever call
# /connect/token: the Flask app. To obtain a fresh token, this service asks the Flask
# app's internal token endpoint, authenticated with the shared SECRET_KEY.
# ---------------------------------------------------------------------------
XERO_TOKEN_SERVICE_URL = f"{ACCOUNTS_API_URL}/api/internal/xero/token"
XERO_TOKEN_SERVICE_TIMEOUT = 15  # seconds
# accounts-api's one Xero account/contact sync (Phase 4 of the Flask retirement, 2026-11-06), on the
# same host as the token service (bills/services/xero_sync.py).
XERO_SYNC_URL = f"{ACCOUNTS_API_URL}/api/internal/xero/sync"

# ---------------------------------------------------------------------------
# Logging - one line format for every Minty backend (minty_shared.logctx):
#   <UTC>Z LEVEL [trace=…] [user=…|entity=…|step=…] message
# ---------------------------------------------------------------------------
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_DIR = BASE_DIR / "logs"

LOGGING = logging_config(
    # minty-shared: the invoice reader's one log line and storage's retries (minty_shared.ai,
    # .storage) - unconfigured, their INFO lines were never written anywhere.
    {"minty-api": "core.log", "minty-api.http": "api.log", "minty-shared": "core.log",
     # minty_shared.* (the Xero gate, ratelimit, tokens, client, ui_events): bare until 2026-12-25
     "minty_shared": "core.log"},
    log_dir=LOG_DIR,
    no_propagate=["minty-api.http"],
    level=LOG_LEVEL,
)
