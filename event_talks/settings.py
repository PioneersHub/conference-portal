"""Django settings for event_talks project."""

import importlib.util
import logging
import re
import tempfile
import warnings
from email.utils import formataddr
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any

import django_stubs_ext
import environ
import sentry_sdk
import structlog
from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP
from django.utils.translation import gettext_lazy as _

from event_talks.sentry_options import (
    data_collection as sentry_data_collection,
    integrations as sentry_integrations,
    scrubber as sentry_scrubber,
)
from utils.log_files import fall_back_to_console
from utils.log_processors import drop_feed_tokens, drop_request_query_string, text_masker


# Monkeypatch Django classes to support generic type parameters at runtime
# (e.g., ModelForm[CustomUser], QuerySet[CustomUser]). Required for django-stubs.
django_stubs_ext.monkeypatch()


if TYPE_CHECKING:
    from structlog.typing import Processor


# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Django-environ
# 12factor approach: OS environment variables take precedence over .env file
# https://django-environ.readthedocs.io/
# https://12factor.net/config
env = environ.Env()


def _positive(name: str, seconds: int) -> int:
    """
    Return *seconds*, a duration the code divides by, and refuse 0 or less.

    Someone who writes 0 means "no limit", but the rate limiter divides by the window, so every
    question and every code request would be a 500. Fail the deploy instead.
    """
    if seconds <= 0:
        msg = f"{name} must be at least 1 second. To allow more, raise the matching limit."
        raise ImproperlyConfigured(msg)
    return seconds


def _trimmed(entries: list[str]) -> list[str]:
    """Drop the spaces around list entries, which ``env.list`` keeps, and the empty entries."""
    return [entry.strip() for entry in entries if entry.strip()]


READ_VARS_FILE = env.bool("DJANGO_READ_VARS_FILE", default=False)
if READ_VARS_FILE:
    environ.Env.read_env(BASE_DIR / "django-vars.env")

# --------------------------------------------------------------------------------------------------
# GENERAL
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#debug
DEBUG = env.bool("DJANGO_DEBUG", False)
# Set by the Dockerfile. event_talks.checks refuses DEBUG and development keys there.
RUNS_IN_CONTAINER = env.bool("DJANGO_CONTAINER", False)
# Left out of "check --deploy", which CI runs so that nobody weakens a security setting unnoticed.
SILENCED_SYSTEM_CHECKS = [
    "security.W008",  # nginx redirects HTTP to HTTPS.
    "security.W021",  # HSTS preload is a decision for each domain, see SECURE_HSTS_PRELOAD.
]
SITE_ID = env.int("SITE_ID", default=1)


# --------------------------------------------------------------------------------------------------
# INTERNATIONALIZATION
# https://docs.djangoproject.com/en/dev/topics/i18n/
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#language-code
LANGUAGE_CODE = env("LANGUAGE_CODE", default="en")
# http://en.wikipedia.org/wiki/List_of_tz_zones_by_name
TIME_ZONE = env("TIME_ZONE", default="Europe/Berlin")
# https://docs.djangoproject.com/en/dev/ref/settings/#use-i18n
USE_I18N = env.bool("USE_I18N", default=True)
# https://docs.djangoproject.com/en/dev/ref/settings/#use-tz
USE_TZ = env.bool("USE_TZ", default=True)

# Languages offered in the UI language switcher. The first entry is the source language; the rest
# need a compiled catalog under ``locale/<locale>/LC_MESSAGES/``. Codes are lowercase, hyphenated
# (e.g. ``pt-br``), while the on-disk locale dir uses Django's locale name (``pt_BR``).
# https://docs.djangoproject.com/en/dev/ref/settings/#languages
LANGUAGES = [
    ("en", _("English")),
    ("pt-br", _("Portuguese (Brazil)")),
    ("de", _("German")),
    ("es", _("Spanish")),
]

# Where Django looks for (and writes) translation catalogs.
# https://docs.djangoproject.com/en/dev/ref/settings/#locale-paths
LOCALE_PATHS = [BASE_DIR / "locale"]

# Language cookie hardening, kept in line with the session/CSRF cookie policy above. The cookie is
# the fallback the LocaleMiddleware reads for anonymous visitors (after the session, before
# Accept-Language); ``set_language`` writes it. Secure defaults to on and can be relaxed in dev.
# https://docs.djangoproject.com/en/dev/ref/settings/#language-cookie-samesite
LANGUAGE_COOKIE_SAMESITE = "Lax"
# https://docs.djangoproject.com/en/dev/ref/settings/#language-cookie-secure
LANGUAGE_COOKIE_SECURE = env.bool("LANGUAGE_COOKIE_SECURE", default=True)
# https://docs.djangoproject.com/en/dev/ref/settings/#language-cookie-httponly
# Left readable by JS (default False): no sensitive data, just the active locale.


# --------------------------------------------------------------------------------------------------
# DATABASES
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#databases
DATABASES = {"default": env.db("DATABASE_URL", default="sqlite:///db.sqlite3")}
DATABASES["default"]["ATOMIC_REQUESTS"] = True
# Detect connections dropped by the DB or a proxy (idle timeout, restart) and reopen them
# transparently. Requires Django 4.1+.
# https://docs.djangoproject.com/en/dev/ref/settings/#conn-health-checks
DATABASES["default"]["CONN_HEALTH_CHECKS"] = env.bool("DJANGO_CONN_HEALTH_CHECKS", default=True)

# Connection management. Two mutually exclusive strategies:
#   1. ``DJANGO_DB_POOL=True`` (Postgres + psycopg3 only) uses Django's native connection pool, so a
#      per-worker pool of warm connections is reused across requests. Requires ``psycopg[pool]``.
#      Not recommended under ASGI (uvicorn): the in-process pool can exhaust its fixed connection
#      slots and never free them, causing PoolTimeout 500s.
#   2. ``DJANGO_DB_POOL=False`` (default) uses ``CONN_MAX_AGE``. Works on any backend.
# https://docs.djangoproject.com/en/dev/ref/settings/#std-setting-DATABASE-OPTIONS-postgresql
_USE_DB_POOL = (
    env.bool("DJANGO_DB_POOL", default=False)
    and DATABASES["default"]["ENGINE"] == "django.db.backends.postgresql"
)
if _USE_DB_POOL:
    # Without this check the missing package surfaced as an obscure error on the first connection.
    if importlib.util.find_spec("psycopg_pool") is None:
        _msg = (
            "DJANGO_DB_POOL=True needs the psycopg pool package, which this install lacks. Add the "
            "'pool' extra to psycopg in pyproject.toml, or set DJANGO_DB_POOL=False (recommended "
            "under ASGI)."
        )
        raise ImproperlyConfigured(_msg)
    DATABASES["default"].setdefault("OPTIONS", {})
    DATABASES["default"]["OPTIONS"]["pool"] = True
else:
    # Default 0: open a connection per request and close it at the end. Django keeps a persistent
    # connection per thread, and under ASGI (uvicorn) the sync code of each request runs in
    # whichever thread of the executor is free, so a connection kept open in one thread is rarely
    # reused by the next request and just sits idle until it expires. Under load these pile up
    # until Postgres hits max_connections and refuses new ones. Raise it only under WSGI; use
    # PgBouncer otherwise.
    # https://docs.djangoproject.com/en/dev/ref/settings/#conn-max-age
    DATABASES["default"]["CONN_MAX_AGE"] = env.int("DJANGO_CONN_MAX_AGE", default=0)

# Default primary key field type
# https://docs.djangoproject.com/en/dev/ref/settings/#default-auto-field
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# --------------------------------------------------------------------------------------------------
# CACHES
# https://docs.djangoproject.com/en/dev/ref/settings/#caches
# --------------------------------------------------------------------------------------------------
# Set explicitly rather than relying on Django's implicit local-memory default, because two
# features depend on the backend being shared between workers: the allauth OAuth bearer token
# (see ``users.adapters``) and the Q&A rate limiter. ``locmemcache://`` is per process, so with
# more than one worker a "5 per 10 minutes" limit really allows 5 per worker. That is fine for dev
# and tests, but the server runs several worker processes, so a deployment must point
# ``DJANGO_CACHE_URL`` at Redis (docker/.env does). Django ships a Redis backend, so only the
# ``redis`` client is needed.
CACHES = {"default": env.cache("DJANGO_CACHE_URL", default="locmemcache://")}

# LocMemCache holds 300 entries by default and, once full, culls a third of them at random on
# every write. The rate limiter keeps one key per (account, talk, window), so a busy talk would
# quietly lose counters mid-conference and hand out fresh allowances. Raise the ceiling so the
# per-process default behaves the way the limits claim to. Redis has no such cap, so this only
# applies to the local backend.
if CACHES["default"]["BACKEND"].endswith("LocMemCache"):
    CACHES["default"].setdefault("OPTIONS", {})
    CACHES["default"]["OPTIONS"].setdefault("MAX_ENTRIES", 10_000)
    # Cull one in fifty rather than one in three, so the eviction that does happen is far less
    # likely to take a live counter with it.
    CACHES["default"]["OPTIONS"].setdefault("CULL_FREQUENCY", 50)


# --------------------------------------------------------------------------------------------------
# URLS
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#root-urlconf
ROOT_URLCONF = "event_talks.urls"

# https://docs.djangoproject.com/en/dev/ref/settings/#wsgi-application
WSGI_APPLICATION = "event_talks.wsgi.application"
# https://docs.djangoproject.com/en/dev/howto/deployment/asgi/
ASGI_APPLICATION = "event_talks.asgi.application"


# --------------------------------------------------------------------------------------------------
# APPS
# --------------------------------------------------------------------------------------------------
DJANGO_APPS = [
    # Django's admin, opened to talk editors too.
    "event_talks.admin_site.PortalAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "django.forms",
]
THIRD_PARTY_APPS = [
    "django_structlog",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.discord",
    "django_htmx",
    "health_check",
    "anymail",
]
LOCAL_APPS = [
    "events",
    "users",
    "talks",
    "staffing",
]
# https://docs.djangoproject.com/en/dev/ref/settings/#installed-apps
INSTALLED_APPS = LOCAL_APPS + THIRD_PARTY_APPS + DJANGO_APPS


# --------------------------------------------------------------------------------------------------
# SECURITY
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#secret-key
# The default below is an obvious dev-only placeholder; the real key is loaded from env in prod.
SECRET_KEY = env("DJANGO_SECRET_KEY", default="unsafe-secret-key")
# https://docs.djangoproject.com/en/dev/ref/settings/#secret-key-fallbacks
# Old keys that still verify signatures (sessions, login codes, password reset links) but never sign
# anything new. Put the previous key here when rotating DJANGO_SECRET_KEY, so nobody is logged out,
# and remove it once the old sessions have expired. Comma-separated, so a key must not hold a comma.
SECRET_KEY_FALLBACKS = env.list("DJANGO_SECRET_KEY_FALLBACKS", default=[])
# https://docs.djangoproject.com/en/dev/ref/settings/#allowed-hosts
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=[])
# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-httponly
SESSION_COOKIE_HTTPONLY = True
# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-secure
SESSION_COOKIE_SECURE = env.bool("SESSION_COOKIE_SECURE", True)
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-httponly
CSRF_COOKIE_HTTPONLY = True
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-secure
CSRF_COOKIE_SECURE = env.bool("CSRF_COOKIE_SECURE", True)
# https://docs.djangoproject.com/en/dev/ref/settings/#x-frame-options
X_FRAME_OPTIONS = "DENY"
# https://docs.djangoproject.com/en/dev/ref/settings/#std-setting-CSRF_TRUSTED_ORIGINS
CSRF_TRUSTED_ORIGINS = env.list(
    "DJANGO_CSRF_TRUSTED_ORIGINS",
    default=["http://localhost", "http://127.0.0.1"],
)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-content-type-nosniff
SECURE_CONTENT_TYPE_NOSNIFF = True
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-referrer-policy
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-cross-origin-opener-policy
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-hsts-seconds
# Enable HSTS in production to force HTTPS. Set to 0 in dev to disable.
SECURE_HSTS_SECONDS = env.int("SECURE_HSTS_SECONDS", default=31_536_000)  # 1 year
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-hsts-include-subdomains
SECURE_HSTS_INCLUDE_SUBDOMAINS = env.bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", default=True)
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-hsts-preload
# Default off: preload-list submission is a near-irreversible commitment, so opt in
# explicitly per environment (see docker/.env) rather than defaulting it on.
SECURE_HSTS_PRELOAD = env.bool("SECURE_HSTS_PRELOAD", default=False)
# https://docs.djangoproject.com/en/dev/ref/settings/#secure-csp
# Set here rather than in nginx, because only Django can give each response its own nonce. Scripts
# come from this site, the video players and Cloudflare Turnstile; an inline script runs only with
# the nonce, and no inline handler or eval() runs at all. That is what makes an injected <script>
# or onerror= attribute inert. Styles keep 'unsafe-inline': the templates use style attributes,
# and an injected style cannot run code.
# The players' own sites, needed in several directives; each written once.
_CSP_PLAYER_SITES = ["vimeo.com", "*.vimeo.com", "youtube.com", "*.youtube.com"]
_CSP_VIDEO_HOSTS = [*_CSP_PLAYER_SITES, "*.vimeocdn.com", "*.ytimg.com"]
# Narrow script-src to the exact player API hosts rather than apex sites or video-media CDNs.
_CSP_PLAYER_SCRIPT_HOSTS = [
    "player.vimeo.com",
    "f.vimeocdn.com",
    "www.youtube.com",
    "s.ytimg.com",
]
# Talk images the Pretalx importer links to stay on Pretalx (``Talk.external_image_url``), so the
# browser loads them from there. A self-hosted Pretalx, or any other host an organizer links images
# from, goes in CSP_EXTRA_IMG_SRC, because settings cannot read the events' Pretalx URLs.
# env.list() splits on commas only, so "a.example, b.example" would keep the space, and a trailing
# comma would add a blank entry.
_CSP_IMAGE_HOSTS = [
    "pretalx.com",
    "*.pretalx.com",
    "*.gravatar.com",
    *(host.strip() for host in env.list("CSP_EXTRA_IMG_SRC", default=[]) if host.strip()),
]
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [
        CSP.SELF,
        CSP.NONCE,
        *_CSP_PLAYER_SCRIPT_HOSTS,
        "challenges.cloudflare.com",
    ],
    "style-src": [CSP.SELF, CSP.UNSAFE_INLINE, "*.vimeocdn.com", "*.ytimg.com"],
    "img-src": [CSP.SELF, "data:", *_CSP_VIDEO_HOSTS, "*.ggpht.com", *_CSP_IMAGE_HOSTS],
    "font-src": [CSP.SELF, "data:"],
    "connect-src": [CSP.SELF, *_CSP_PLAYER_SITES],
    "frame-src": [
        CSP.SELF,
        *_CSP_PLAYER_SITES,
        "youtube-nocookie.com",
        "*.youtube-nocookie.com",
        # Talk transcriptions.
        "speech.phont.ai",
        "challenges.cloudflare.com",
    ],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.SELF],
    # Browsers apply it to the redirect after a submit too, and the Discord login posts here and is
    # then redirected to discord.com.
    "form-action": [CSP.SELF, "https://discord.com"],
    "frame-ancestors": [CSP.NONE],
}

# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-samesite
SESSION_COOKIE_SAMESITE = "Lax"
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-samesite
CSRF_COOKIE_SAMESITE = "Lax"

# https://docs.djangoproject.com/en/dev/ref/settings/#data-upload-max-number-fields
# Increase the limit to allow managing all users at once
DATA_UPLOAD_MAX_NUMBER_FIELDS = env.int("DATA_UPLOAD_MAX_NUMBER_FIELDS", default=3_000)


# --------------------------------------------------------------------------------------------------
# ADMIN
# --------------------------------------------------------------------------------------------------
# Django Admin URL
ADMIN_URL = env("DJANGO_ADMIN_URL", default="admin/")
# Emergency switch for when no email gets out. See PortalAdminSite.login.
ADMIN_PASSWORD_LOGIN = env.bool("ADMIN_PASSWORD_LOGIN", default=False)

# https://docs.djangoproject.com/en/dev/ref/settings/#admins
ADMIN_NAMES = env.list("ADMIN_NAMES", default=["Admin"])
ADMIN_EMAILS = env.list("ADMIN_EMAILS", default=["admin@example.com"])
# The email is what makes an admin reachable; the name is only the display part of the To: header.
# So pair every email with a name, padding with "" when ADMIN_NAMES is the shorter list, rather
# than zipping the two and stopping at the shorter one. Zipping dropped the surplus addresses
# silently, and ADMINS is also the fallback for PRETALX_DIGEST_RECIPIENTS, so adding an address
# without adding a matching name left that person out of both the error mail and the digest with
# nothing to show for it. A surplus name has no address to go with it and is ignored; the warning
# covers both directions so the mismatch is visible in the deploy log.
if len(ADMIN_NAMES) != len(ADMIN_EMAILS):
    warnings.warn(
        f"ADMIN_NAMES lists {len(ADMIN_NAMES)} name(s) but ADMIN_EMAILS lists "
        f"{len(ADMIN_EMAILS)} address(es). They are paired positionally, so the two "
        "lists should be the same length.",
        stacklevel=1,
    )
# Django 6.0 deprecated (name, address) pairs here. One "Name <address>" string per admin keeps the
# display name, and formataddr() quotes a name that holds a comma or other special characters.
ADMINS = [
    formataddr((name, email))
    for name, email in zip_longest(ADMIN_NAMES, ADMIN_EMAILS, fillvalue="")
    if email
]

# https://docs.djangoproject.com/en/dev/ref/settings/#managers
MANAGERS = ADMINS


# --------------------------------------------------------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#authentication-backends
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# https://docs.djangoproject.com/en/dev/ref/settings/#auth-user-model
AUTH_USER_MODEL = "users.CustomUser"

# Redirect after login
# https://docs.djangoproject.com/en/dev/ref/settings/#login-redirect-url
LOGIN_REDIRECT_URL = env("LOGIN_REDIRECT_URL", default="home")

# https://docs.djangoproject.com/en/dev/ref/settings/#login-url
LOGIN_URL = "/accounts/login/"

# ---------------------
# E-mail validation API
# ---------------------
EMAIL_VALIDATION_API_URL_FALLBACK = env("EMAIL_VALIDATION_API_URL_FALLBACK", default="")
EMAIL_VALIDATION_API_TIMEOUT = env.int("EMAIL_VALIDATION_API_TIMEOUT", default=10)

# OAuth2 client credentials for the validation API (all three required to enable)
EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID = env("EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID", default="")
EMAIL_VALIDATION_API_OAUTH2_CLIENT_SECRET = env(
    "EMAIL_VALIDATION_API_OAUTH2_CLIENT_SECRET",
    default="",
)
EMAIL_VALIDATION_API_OAUTH2_TOKEN_URL = env("EMAIL_VALIDATION_API_OAUTH2_TOKEN_URL", default="")
# Hosts that may receive the bearer token. Event validation URLs are edited in the admin, so the
# token only goes to these. Empty trusts the host of EMAIL_VALIDATION_API_URL_FALLBACK alone.
EMAIL_VALIDATION_API_OAUTH2_HOSTS = env.list("EMAIL_VALIDATION_API_OAUTH2_HOSTS", default=[])

# E-mails that will bypass API validation
AUTHORIZED_EMAILS_WHITELIST = env.list(
    "AUTHORIZED_EMAILS_WHITELIST",
    default=ADMIN_EMAILS,
)

# --------------
# django-allauth
# https://docs.allauth.org/en/latest/
# --------------

# Regular accounts: passwordless authentication
# https://docs.allauth.org/en/latest/account/index.html
ACCOUNT_ADAPTER = "users.adapters.AccountAdapter"
ACCOUNT_USER_MODEL_USERNAME_FIELD: None = None
ACCOUNT_FORMS = {"request_login_code": "users.forms.SignInForm"}
ACCOUNT_SIGNUP_FIELDS = ["email*"]
ACCOUNT_EMAIL_UNKNOWN_ACCOUNTS = False
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_LOGIN_BY_CODE_ENABLED = True
ACCOUNT_LOGIN_BY_CODE_TIMEOUT = env.int("ACCOUNT_LOGIN_BY_CODE_TIMEOUT", default=300)
ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS = 3
ACCOUNT_PREVENT_ENUMERATION = True
# Number of trusted reverse-proxy hops so allauth derives the real client IP from X-Forwarded-For.
# The per-IP ceiling on request_login_code below depends on it (see ACCOUNT_RATE_LIMITS), and so
# does the client IP in the auth log. The other auth rate limits are keyed per account. Default 0
# for local/dev (no proxy); the Docker/nginx deployment sets it to 1 (see docker/.env).
ALLAUTH_TRUSTED_PROXY_COUNT = env.int("ALLAUTH_TRUSTED_PROXY_COUNT", default=0)
# Authentication rate limits, keyed PER ACCOUNT / PER EMAIL ("key"), with one loose per-IP
# exception for request_login_code, explained below.
#
# At the conference venue ~2000 attendees reach the site through a single NAT public IP, so a
# per-IP limit there is collective punishment: one attacker, or merely the opening-session login
# rush, trips it and locks out everyone behind that IP. Per-account limits are immune to a shared
# IP because they only throttle the specific account/email being targeted, which is the
# protection we actually want. The same config behaves correctly post-conference from home.
#
# allauth's defaults are per IP (login 30/m/ip, signup 20/m/ip, request_login_code 20/m/ip,...),
# so we override them. login/signup are disabled (None): they are anonymous actions with no
# per-account key, and brute force is already bounded without an IP limit. Login is passwordless
# email-code, so an attacker never sees the emailed code; ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS caps
# code guesses; and nginx applies a coarse per-connection request limit on top. The admin site has
# no password form either, unless ADMIN_PASSWORD_LOGIN is on: no limit below covers that form.
#
# The per-email limit alone stopped being enough once public events opened registration. It
# bounds requests for any ONE address, but a script walking a list of addresses never repeats a
# key, and each new address creates a user row and sends mail. So request_login_code carries a
# second, deliberately loose per-IP bound as well: high enough that the venue's shared NAT will
# not trip it during the opening-session rush, when most of about 2000 people sign in. That is too
# loose to stop a determined bot, which is what the Turnstile keys are for. Both limits apply;
# whichever is hit first wins.
# https://docs.allauth.org/en/latest/account/rate_limits.html
#
# Joined rather than interpolated: allauth reads several limits from one comma-separated string
# and raises ValueError on an empty segment, which it does per request, so a trailing comma from
# an unset LOGIN_CODE_IP_RATE_LIMIT would turn every login-code request into a 500. Blank is the
# obvious way for an operator to say "no IP ceiling", so it has to mean that.
# What allauth accepts: "<amount>/<period><unit>/<scope>", e.g. "1000/5m/ip". The unit is one of
# s, m, h or d.
_LOGIN_CODE_IP_RATE_LIMIT_RE = re.compile(r"^\d+/\d+[smhd]/(?:ip|key|user)$")
_LOGIN_CODE_IP_RATE_LIMIT = env("LOGIN_CODE_IP_RATE_LIMIT", default="1000/5m/ip").strip()
if _LOGIN_CODE_IP_RATE_LIMIT and not _LOGIN_CODE_IP_RATE_LIMIT_RE.fullmatch(
    _LOGIN_CODE_IP_RATE_LIMIT,
):
    # Fail the deploy, not every sign-in. allauth re-parses this string per request and raises
    # ValueError on anything it does not understand, so a typo here would otherwise turn the
    # whole login flow into a 500 that only shows up when someone tries to sign in.
    msg = (
        f"LOGIN_CODE_IP_RATE_LIMIT is not a valid allauth rate: {_LOGIN_CODE_IP_RATE_LIMIT!r}. "
        'Expected something like "1000/5m/ip", or empty for no per-IP ceiling.'
    )
    raise ImproperlyConfigured(msg)
ACCOUNT_RATE_LIMITS = {
    # 5 wrong passwords per account / 5 min in allauth's own password form, which has no address
    # here. Wrong codes are counted by ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS instead.
    "login_failed": "5/5m/key",
    # 5 login-code requests per email / 5 min, plus a coarse per-IP ceiling (see above).
    "request_login_code": ",".join(filter(None, ["5/5m/key", _LOGIN_CODE_IP_RATE_LIMIT])),
    # 3 email-confirmation requests per account / 3 min.
    "confirm_email": "3/3m/key",
    # Anonymous, no per-account key -> a per-IP limit would lock out the shared venue, so disable.
    "login": None,
    "signup": None,
}
# Mail the owner when a sign-in method is added or removed. An open session is enough to do either.
ACCOUNT_EMAIL_NOTIFICATIONS = True
ACCOUNT_EMAIL_SUBJECT_PREFIX = env(
    "ACCOUNT_EMAIL_SUBJECT_PREFIX",
    default="",
)

# How many verification codes one account may request from the "add a ticket email" flow
# (``users.views_connections.add_email_view``). That flow is ours, not allauth's, so
# ACCOUNT_RATE_LIMITS above does not reach it, and without a limit a signed-in visitor could
# make the site mail a code to any address they liked. Keyed per account, never per IP, for the
# reason recorded above. Generous: the flow exists to attach one address, and a retry or two
# after a typo is normal.
ADD_EMAIL_RATE_LIMIT = env.int("ADD_EMAIL_RATE_LIMIT", default=5)
ADD_EMAIL_RATE_WINDOW = _positive(
    "ADD_EMAIL_RATE_WINDOW", env.int("ADD_EMAIL_RATE_WINDOW", default=3600)
)

# --------------------------
# Social accounts (Discord)
# https://docs.allauth.org/en/latest/socialaccount/configuration.html
# --------------------------
SOCIALACCOUNT_ADAPTER = "users.adapters_social.SocialAccountAdapter"
# The Discord role check reads the token of the login in progress, which allauth hands over whether
# or not it is stored. Nothing reads a stored one, so keeping it would only leave a credential in
# the database.
SOCIALACCOUNT_STORE_TOKENS = False
SOCIALACCOUNT_FORMS = {"disconnect": "users.forms.PasswordlessDisconnectForm"}

SOCIALACCOUNT_PROVIDERS = {
    "discord": {
        # Ties the code Discord returns to the browser that started the sign-in. Discord documents
        # it for clients with a secret too. The switch is for the day it refuses the sign-in.
        "OAUTH_PKCE_ENABLED": env.bool("DISCORD_OAUTH_PKCE", default=True),
        "SCOPE": ["identify", "email", "guilds.members.read"],
        "APPS": [
            {
                "client_id": env("DISCORD_CLIENT_ID", default=""),
                "secret": env("DISCORD_CLIENT_SECRET", default=""),
            },
        ],
    },
}

# Discord guild and role configuration
DISCORD_API_TIMEOUT = env.int("DISCORD_API_TIMEOUT", default=5)
DISCORD_GUILD_ID = env("DISCORD_GUILD_ID", default="")
DISCORD_ROLES = env.json("DISCORD_ROLES", default={})  # type: ignore[no-untyped-call]
DISCORD_ALLOWED_ROLES = _trimmed(env.list("DISCORD_ALLOWED_ROLES", default=[]))
DISCORD_ADMIN_ROLES = _trimmed(env.list("DISCORD_ADMIN_ROLES", default=[]))


# --------------------------------------------------------------------------------------------------
# PASSWORDS
# User authentication is passwordless, but the admins do have passwords
# --------------------------------------------------------------------------------------------------
# Password hashers
# Use Argon2 for password hashing
# https://docs.djangoproject.com/en/dev/ref/settings/#password-hashers
# https://docs.djangoproject.com/en/dev/topics/auth/passwords/#using-argon2-with-django
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
]

# Password validation
# https://docs.djangoproject.com/en/dev/ref/settings/#auth-password-validators
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# --------------------------------------------------------------------------------------------------
# MIDDLEWARE
# --------------------------------------------------------------------------------------------------
# Order matters!
# https://docs.djangoproject.com/en/dev/ref/settings/#middleware
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Near the top, so that it also marks the responses that later middleware returns early.
    "event_talks.middleware.VaryOnHtmxMiddleware",
    "event_talks.middleware.HtmxLoginMiddleware",
    # Sends SECURE_CSP with a fresh nonce per response (see SECURITY above).
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # Per the Django docs, sits after SessionMiddleware and before CommonMiddleware. Picks the
    # active language from the language cookie, then the Accept-Language header.
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    # After the CSRF check, which is the first to read a form body and handles a client that
    # hangs up in the middle of one.
    "event_talks.middleware.RejectNulMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # Binds a request_id and the user's id to every log line written while the request runs, so
    # the lines of one request can be found together. After AuthenticationMiddleware, which it
    # needs for the user id.
    "django_structlog.middlewares.RequestMiddleware",
    # After AuthenticationMiddleware: overrides the LocaleMiddleware's language choice with the
    # logged-in user's saved preference (request.user must be available).
    "users.middleware.UserLanguageMiddleware",
    "django.contrib.auth.middleware.LoginRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
]


# --------------------------------------------------------------------------------------------------
# STATIC
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/howto/static-files/
# https://docs.djangoproject.com/en/dev/howto/static-files/deployment/
# https://docs.djangoproject.com/en/dev/ref/settings/#static-root
STATIC_ROOT = env("DJANGO_STATIC_ROOT", default=BASE_DIR / "staticfiles")

# https://docs.djangoproject.com/en/dev/ref/settings/#static-url
STATIC_URL = env("DJANGO_STATIC_URL", default="static/")

# https://docs.djangoproject.com/en/dev/ref/settings/#std-setting-STATICFILES_DIRS
STATICFILES_DIRS = env.list("DJANGO_STATICFILES_DIRS", default=[BASE_DIR / "static"])

# https://docs.djangoproject.com/en/dev/ref/settings/#staticfiles-finders
STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]

# Allow Django to serve static/media directly when testing without nginx.
SERVE_STATIC_LOCALLY = env.bool("DJANGO_SERVE_STATIC_LOCALLY", default=False)

# --------------------------------------------------------------------------------------------------
# STORAGES (Django 4.2+ unified config; replaces DEFAULT_FILE_STORAGE / STATICFILES_STORAGE)
# https://docs.djangoproject.com/en/dev/ref/settings/#storages
# --------------------------------------------------------------------------------------------------
# Both backends are env-overridable so prod can opt into
# ``ManifestStaticFilesStorage`` for content-hashed asset URLs (safe far-future caching
# at the nginx layer) without changing code. Tests and dev keep the simple
# ``StaticFilesStorage`` so ``{% static %}`` works without ``collectstatic``.
STORAGES = {
    "default": {
        "BACKEND": env(
            "DJANGO_DEFAULT_FILE_STORAGE",
            default="django.core.files.storage.FileSystemStorage",
        ),
    },
    "staticfiles": {
        "BACKEND": env(
            "DJANGO_STATICFILES_STORAGE",
            default="django.contrib.staticfiles.storage.StaticFilesStorage",
        ),
    },
}


# --------------------------------------------------------------------------------------------------
# MEDIA
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#media-root
MEDIA_ROOT = BASE_DIR / env("DJANGO_MEDIA_ROOT", default="media")
MEDIA_URL = env("DJANGO_MEDIA_URL", default="/media/")


# --------------------------------------------------------------------------------------------------
# TEMPLATES
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#templates
TEMPLATES = [
    {
        # https://docs.djangoproject.com/en/dev/ref/settings/#std-setting-TEMPLATES-BACKEND
        # https://docs.djangoproject.com/en/dev/topics/templates/#django.template.backends.django.DjangoTemplates
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            BASE_DIR / "templates",
        ],
        # https://docs.djangoproject.com/en/dev/ref/settings/#app-dirs
        "OPTIONS": {
            # https://docs.djangoproject.com/en/dev/ref/templates/api/#loader-types
            "loaders": [
                (
                    "django.template.loaders.cached.Loader",
                    [
                        "django.template.loaders.filesystem.Loader",
                        "django.template.loaders.app_directories.Loader",
                    ],
                ),
            ],
            # https://docs.djangoproject.com/en/dev/ref/templates/api/#built-in-template-context-processors
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.template.context_processors.i18n",
                "django.template.context_processors.media",
                "django.template.context_processors.static",
                "django.template.context_processors.tz",
                "django.contrib.messages.context_processors.messages",
                # ``csp_nonce`` for the few inline scripts that must stay inline.
                "django.template.context_processors.csp",
                "event_talks.context_processors.branding",
            ],
        },
    },
]

# https://docs.djangoproject.com/en/dev/ref/settings/#form-renderer
FORM_RENDERER = "django.forms.renderers.TemplatesSetting"


# --------------------------------------------------------------------------------------------------
# EMAIL
# --------------------------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#mailers
# Django 6.1 replaces EMAIL_BACKEND, EMAIL_HOST, EMAIL_PORT and EMAIL_TIMEOUT with MAILERS, and
# drops the old names in Django 2028. The env var names stay the same so no deployment changes.
# Only the SMTP backend takes host, port and timeout: any other backend (Anymail, console, locmem)
# rejects OPTIONS it does not know, so they are passed to SMTP alone.
email_smtp_backend = "django.core.mail.backends.smtp.EmailBackend"
email_backend = env("DJANGO_EMAIL_BACKEND", default=email_smtp_backend)
email_options = (
    {
        "host": env("EMAIL_HOST", default="localhost"),
        "port": env.int("EMAIL_PORT", default=1025),
        "timeout": env.int("EMAIL_TIMEOUT", default=10),
    }
    if email_backend == email_smtp_backend
    else {}
)
MAILERS = {"default": {"BACKEND": email_backend, "OPTIONS": email_options}}
# https://docs.djangoproject.com/en/dev/ref/settings/#default-from-email
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="webmaster@localhost")
# https://docs.djangoproject.com/en/dev/ref/settings/#std-setting-SERVER_EMAIL
SERVER_EMAIL = env("SERVER_EMAIL", default="root@localhost")
# The address people open this site at, for links in emails sent by cron jobs: without a request
# there is no other way to know it. When empty, those emails leave the link out.
SITE_URL = env("SITE_URL", default="").rstrip("/")

# https://anymail.dev/en/stable/esps/
# https://anymail.dev/en/stable/esps/mailgun/
if email_backend == "anymail.backends.mailgun.EmailBackend":
    ANYMAIL_MAILGUN_API_KEY = env("MAILGUN_API_KEY")
    ANYMAIL_MAILGUN_API_URL = env(
        "MAILGUN_API_URL",
        default="https://api.eu.mailgun.net/v3",
    )
    ANYMAIL_MAILGUN_SENDER_DOMAIN = env("MAILGUN_SENDER_DOMAIN")
    # Where an answer to one of our emails goes. Django has no default for this, but Anymail can add
    # it to every email. When empty, answers go to DEFAULT_FROM_EMAIL.
    default_reply_to = env("DEFAULT_REPLY_TO_EMAIL", default="")
    if default_reply_to:
        ANYMAIL_SEND_DEFAULTS = {"reply_to": [default_reply_to]}


# --------------------------------------------------------------------------------------------------
# LOGGING
# https://docs.djangoproject.com/en/dev/topics/logging
# --------------------------------------------------------------------------------------------------
LOG_EMAIL_HASH = env.bool("LOG_EMAIL_HASH", default=True)
# Key for the email hashes in logs (an HMAC, see utils.email_utils.hash_email). Empty falls back to
# SECRET_KEY. A key of its own keeps the hashes stable when SECRET_KEY is rotated, so log lines from
# before and after still match up.
LOG_EMAIL_HASH_KEY = env("LOG_EMAIL_HASH_KEY", default="")

# Ensure log directory exists
log_dir = Path(env("DJANGO_LOGS_DIR", default=BASE_DIR / "logs"))

# Every server process writes these files, and Python's own handler assumes it is the only writer at
# midnight (see utils/log_rotation.py).
_TIMED_ROTATING_FILE_HANDLER = "utils.log_rotation.SharedTimedRotatingFileHandler"

# Records from the standard library (Django itself, allauth, ...) skip the structlog processors
# configured further down, so they need their timestamp, level and logger name added here. Without
# this chain a Django 500 reached error.log as a bare message with an unrendered traceback object.
# A 500's message holds the request path, so the feed tokens are masked here as well.
_LOG_FOREIGN_PRE_CHAIN = [
    drop_feed_tokens,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="iso"),
]

# Turn a traceback into text, then mask what is private in it and in the message.
_LOG_TEXT_PROCESSORS = [
    structlog.processors.format_exc_info,
    text_masker(mask_emails=LOG_EMAIL_HASH),
]

# https://docs.djangoproject.com/en/dev/ref/settings/#logging
LOGGING: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "colored_console": {
            "()": structlog.stdlib.ProcessorFormatter,
            "foreign_pre_chain": _LOG_FOREIGN_PRE_CHAIN,
            "processors": [
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                *_LOG_TEXT_PROCESSORS,
                # The traceback is text by now. Printed by the renderer itself it would also show
                # the local variables, addresses and login codes included.
                structlog.dev.ConsoleRenderer(
                    colors=True, exception_formatter=structlog.dev.plain_traceback
                ),
            ],
        },
        "json_formatter": {
            "()": structlog.stdlib.ProcessorFormatter,
            "foreign_pre_chain": _LOG_FOREIGN_PRE_CHAIN,
            "processors": [
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                *_LOG_TEXT_PROCESSORS,
                structlog.processors.JSONRenderer(),
            ],
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "colored_console",
        },
        "json_file": {
            "class": _TIMED_ROTATING_FILE_HANDLER,
            "filename": log_dir / "django.log",
            "formatter": "json_formatter",
            "when": "midnight",
            "backupCount": 30,
        },
        "error_file": {
            "class": _TIMED_ROTATING_FILE_HANDLER,
            "filename": log_dir / "error.log",
            "formatter": "json_formatter",
            "when": "midnight",
            "backupCount": 90,
            "level": "ERROR",
        },
        "auth_file": {
            "class": _TIMED_ROTATING_FILE_HANDLER,
            "filename": log_dir / "auth.log",
            "formatter": "json_formatter",
            "when": "midnight",
            "backupCount": 90,
            "level": "INFO",
        },
    },
    "root": {
        "handlers": ["console", "json_file"],
        "level": "WARNING",
    },
    "loggers": {
        "django": {
            "handlers": ["console", "json_file"],
            "level": "WARNING",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["error_file"],
            "level": "ERROR",
            "propagate": True,
        },
        "django.security": {
            "handlers": ["error_file"],
            "level": "WARNING",
            "propagate": True,
        },
        "django.security.DisallowedHost": {
            "handlers": [],
            "propagate": False,
        },
        "django.db.backends": {
            "level": env("DJANGO_DATABASE_LOG_LEVEL", default="ERROR"),
            "handlers": ["error_file"],
            "propagate": False,
        },
        "event_talks": {
            "level": env("LOG_LEVEL", default="INFO"),
            "handlers": ["console", "json_file", "error_file"],
            "propagate": False,
        },
        "events": {
            "level": env("LOG_LEVEL", default="INFO"),
            "handlers": ["console", "json_file", "error_file"],
            "propagate": False,
        },
        "users": {
            "level": env("LOG_LEVEL", default="INFO"),
            "handlers": ["console", "json_file", "error_file"],
            "propagate": False,
        },
        "talks": {
            "level": env("LOG_LEVEL", default="INFO"),
            "handlers": ["console", "json_file", "error_file"],
            "propagate": False,
        },
        "staffing": {
            "level": env("LOG_LEVEL", default="INFO"),
            "handlers": ["console", "json_file", "error_file"],
            "propagate": False,
        },
        "auth": {
            "level": env("AUTH_LOG_LEVEL", default="INFO"),
            "handlers": ["auth_file"],
            "propagate": False,
        },
    },
}

# A logs directory with the wrong owner must not stop the app from starting; see utils.log_files.
fall_back_to_console(LOGGING)

# Structlog configuration
processors: list[Processor] = []

# Add CallsiteParameterAdder in debug mode
if DEBUG:
    processors.append(
        # Add source code location information (file, function, line) where the log was called
        structlog.processors.CallsiteParameterAdder(
            parameters=(
                structlog.processors.CallsiteParameter.FILENAME,
                structlog.processors.CallsiteParameter.FUNC_NAME,
                structlog.processors.CallsiteParameter.LINENO,
            ),
        ),
    )

# Then add all your other processors
processors.extend(
    [
        # Add context variables from the current context
        structlog.contextvars.merge_contextvars,
        # Keep OAuth codes and other query-string secrets out of the request lines
        drop_request_query_string,
        # Keep the bearer tokens of the iCalendar feed URLs out of the request lines
        drop_feed_tokens,
        # Filter logs according to their level
        structlog.stdlib.filter_by_level,
        # Add a timestamp in ISO 8601 format
        structlog.processors.TimeStamper(fmt="iso"),
        # Add the logger name
        structlog.stdlib.add_logger_name,
        # Add the log level
        structlog.stdlib.add_log_level,
        # Replace positional arguments with properly formatted strings
        structlog.stdlib.PositionalArgumentsFormatter(),
        # Add stack information for warnings and above
        structlog.processors.StackInfoRenderer(),
        # Format exception info if present
        structlog.processors.format_exc_info,
        # If some value is in bytes, decode it to unicode
        structlog.processors.UnicodeDecoder(),
        # Prepare the event dict for the formatter
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ],
)

structlog.configure(
    processors=processors,
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

# django-structlog's request middleware (see MIDDLEWARE). Client IP addresses are personal data and
# stay out of the request logs, like email addresses (see LOG_EMAIL_HASH). The one deliberate
# exception is auth.log (users/signals.py): logins, logouts and wrong passwords (only possible with
# ADMIN_PASSWORD_LOGIN, a wrong login code is not logged there) keep the client IP for 90 days,
# because finding and blocking an attack on the sign-in needs it, a legitimate interest under GDPR
# Art. 6(1)(f). A 4xx is an ordinary answer, a 404 or a failed form, so it logs at INFO, below the
# root logger's WARNING, like a 2xx.
DJANGO_STRUCTLOG_IP_LOGGING_ENABLED = False
DJANGO_STRUCTLOG_STATUS_4XX_LOG_LEVEL = logging.INFO

# --------------------------------------------------------------------------------------------------
# Pretalx
# --------------------------------------------------------------------------------------------------
PRETALX_API_TOKEN = env("PRETALX_API_TOKEN", default="")
# The only hosts that may receive the token. Each event's Pretalx URL is typed into the admin.
PRETALX_API_HOSTS = env.list("PRETALX_API_HOSTS", default=["pretalx.com"])
# Unchanged downloads of speaker photos. Never below MEDIA_ROOT, which the web server hands out. In
# the container /tmp is the only other writable place, and every new container starts with it empty.
AVATAR_CACHE_DIR = Path(tempfile.gettempdir()) / "pretalx-avatars"

# Default event slug shown pre-selected on the login page
DEFAULT_EVENT = env("DEFAULT_EVENT", default="")

# Recipients for the ``--detect-only`` digest. Three cases:
# - unset / empty list -> fall back to ``ADMINS``;
# - explicit list of addresses -> use exactly those;
# - sentinel value ``["-"]`` -> disable the digest entirely (handy in CI).
PRETALX_DIGEST_RECIPIENTS: list[str] | None = (
    env.list(
        "PRETALX_DIGEST_RECIPIENTS",
        default=[],
    )
    or None
)
if PRETALX_DIGEST_RECIPIENTS == ["-"]:
    PRETALX_DIGEST_RECIPIENTS = []

# --------------------------------------------------------------------------------------------------
# Livestreams
# --------------------------------------------------------------------------------------------------
LIVESTREAMS_SHEET_ID = env(
    "LIVESTREAMS_SHEET_ID",
    default="",
)
LIVESTREAMS_WORKSHEET_NAME = env(
    "LIVESTREAMS_WORKSHEET_NAME",
    default="Livestreams",
)
VIMEO_ACCESS_TOKEN = env("VIMEO_ACCESS_TOKEN", default="")
VIMEO_PROJECT_IDS = env("VIMEO_PROJECT_IDS", default="")

# --------------------------------------------------------------------------------------------------
# Talk card
# --------------------------------------------------------------------------------------------------
TALK_CARD_FONT = env(
    "TALK_CARD_FONT",
    default=BASE_DIR / "assets" / "fonts" / "NotoSans.ttf",
)

# --------------------------------------------------------------------------------------------------
# Extra settings
# --------------------------------------------------------------------------------------------------
# Longest talk description or speaker biography that is turned into HTML. The rest is cut off,
# because the parser's time grows with the square of the length.
MARKDOWN_MAX_CHARS = env.int("MARKDOWN_MAX_CHARS", default=10_000)
SHOW_UPCOMING_TALKS_LINKS = env.bool("SHOW_UPCOMING_TALKS_LINKS", default=False)
PICKLE_PRETALX_TALKS = env.bool("PICKLE_PRETALX_TALKS", default=False)
IMPORT_TALKS_WITHOUT_SPEAKERS = env.bool("IMPORT_TALKS_WITHOUT_SPEAKERS", default=True)


# --------------------------------------------------------------------------------------------------
# Sentry
# Only initialized when SENTRY_DSN is set, so dev/test environments stay quiet.
# https://docs.sentry.io/platforms/python/integrations/django/
# --------------------------------------------------------------------------------------------------
SENTRY_DSN = env("SENTRY_DSN", default="")

# --------------------------------------------------------------------------------------------------
# Q&A ANTI-SPAM
# --------------------------------------------------------------------------------------------------
# How many questions one account may ask, per talk and overall. Keyed per account, never per IP
# (see ACCOUNT_RATE_LIMITS for why). Generous on purpose: an engaged attendee asks one to three
# questions during a talk, so these only catch flooding. Env-configurable so an organizer can
# loosen them during the conference without a redeploy.
QA_QUESTION_RATE_LIMIT_PER_TALK = env.int("QA_QUESTION_RATE_LIMIT_PER_TALK", default=5)
QA_QUESTION_RATE_WINDOW_PER_TALK = _positive(
    "QA_QUESTION_RATE_WINDOW_PER_TALK", env.int("QA_QUESTION_RATE_WINDOW_PER_TALK", default=600)
)
# An edit replaces the whole text and is not counted as a new question, so it has its own limit.
QA_EDIT_RATE_LIMIT = env.int("QA_EDIT_RATE_LIMIT", default=20)
QA_EDIT_RATE_WINDOW = _positive("QA_EDIT_RATE_WINDOW", env.int("QA_EDIT_RATE_WINDOW", default=600))
QA_QUESTION_RATE_LIMIT_OVERALL = env.int("QA_QUESTION_RATE_LIMIT_OVERALL", default=20)
QA_QUESTION_RATE_WINDOW_OVERALL = _positive(
    "QA_QUESTION_RATE_WINDOW_OVERALL", env.int("QA_QUESTION_RATE_WINDOW_OVERALL", default=3600)
)

# Extra words that send a question to the moderation queue. Empty by default: keyword lists
# date badly, so this exists for a conference under a specific ongoing spam campaign.
QA_SPAM_KEYWORDS = env.list("QA_SPAM_KEYWORDS", default=[])

# Cloudflare Turnstile on the sign-in form and the question form. Optional: with either key unset
# the captcha is skipped entirely, so dev, CI and any deployment that would rather not involve
# Cloudflare need no configuration. https://developers.cloudflare.com/turnstile/
TURNSTILE_SITE_KEY = env("TURNSTILE_SITE_KEY", default="")
TURNSTILE_SECRET_KEY = env("TURNSTILE_SECRET_KEY", default="")
TURNSTILE_VERIFY_URL = env(
    "TURNSTILE_VERIFY_URL",
    default="https://challenges.cloudflare.com/turnstile/v0/siteverify",
)
TURNSTILE_TIMEOUT = env.int("TURNSTILE_TIMEOUT", default=5)
# Let submissions through when Cloudflare cannot be reached. Losing the captcha for a few
# minutes beats attendees being unable to sign in or ask anything during an outage.
TURNSTILE_FAIL_OPEN = env.bool("TURNSTILE_FAIL_OPEN", default=True)


# --------------------------------------------------------------------------------------------------
# SESSION CHAIRING
# --------------------------------------------------------------------------------------------------
# Minutes a volunteer needs to change rooms. The default for an event that has not set its own
# value in its staffing settings.
CHAIR_ROOM_TRANSITION_MINUTES = env.int("CHAIR_ROOM_TRANSITION_MINUTES", default=5)
# Minutes before a duty starts from which a volunteer may take an open spot in it themselves. At
# short notice nobody can wait for an administrator. The default for an event that has not set its
# own value.
STAFFING_TAKE_WINDOW_MINUTES = env.int("STAFFING_TAKE_WINDOW_MINUTES", default=30)
# Parallel workers of the automatic allocation's solver. The search is repeatable for a given
# number, so changing it can change which of several equally good plans comes out.
STAFFING_SOLVER_WORKERS = env.int("STAFFING_SOLVER_WORKERS", default=8)
# Django 6 Tasks framework: run background tasks (such as CP-SAT allocation runs) on a daemon
# thread after commit in production; tests override this to ImmediateBackend so runs finish inline.
TASKS = {
    "default": {
        "BACKEND": "utils.task_backends.ThreadTaskBackend",
    },
}
SENTRY_ENVIRONMENT = env("SENTRY_ENVIRONMENT", default="production" if not DEBUG else "development")
SENTRY_TRACES_SAMPLE_RATE = env.float("SENTRY_TRACES_SAMPLE_RATE", default=0.0)
SENTRY_SEND_DEFAULT_PII = env.bool("SENTRY_SEND_DEFAULT_PII", default=False)

if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment=SENTRY_ENVIRONMENT,
        # Errors are always captured; raise this to enable performance tracing.
        traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
        integrations=sentry_integrations(),
        # Never include email/user identifiers unless explicitly opted in. Matches the
        # existing LOG_EMAIL_HASH policy elsewhere in the project.
        data_collection=sentry_data_collection(send_pii=SENTRY_SEND_DEFAULT_PII),
        before_send=sentry_scrubber(send_pii=SENTRY_SEND_DEFAULT_PII),
        before_send_log=sentry_scrubber(send_pii=SENTRY_SEND_DEFAULT_PII),
        before_send_span=sentry_scrubber(send_pii=SENTRY_SEND_DEFAULT_PII),
    )
