"""Regression tests for security-sensitive Django settings."""

import io
import json
import logging
import os
import subprocess
import sys
import warnings
from email.utils import formataddr, parseaddr
from typing import TYPE_CHECKING, Any

import pytest
from allauth.core.internal.ratelimit import parse_rates
from django.conf import settings
from django.core import mail
from django.test import override_settings


if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.mark.parametrize("action", ["login_failed", "request_login_code", "confirm_email"])
def test_auth_limits_are_keyed_per_account(action: str) -> None:
    """
    Every auth rate limit must carry a per-account/email bucket.

    ~2000 conference attendees share one venue NAT IP, so an auth limit that is *only* per-IP is
    collective punishment: one actor (or the opening-session login rush) would lock out everyone
    behind that IP. The per-account ("key") bucket is immune to a shared IP and is the protection
    actually wanted, so it must never be dropped.
    """
    scopes = {rate.per for rate in parse_rates(settings.ACCOUNT_RATE_LIMITS[action])}
    assert "key" in scopes, f"{action} lost its per-account rate limit"


@pytest.mark.parametrize("action", ["login_failed", "confirm_email"])
def test_account_scoped_actions_stay_off_the_shared_ip(action: str) -> None:
    """
    Actions that target a known account get no per-IP bucket at all.

    Their per-account key already bounds the abuse, so adding an IP bucket would only create the
    shared-venue lockout without buying anything.
    """
    scopes = {rate.per for rate in parse_rates(settings.ACCOUNT_RATE_LIMITS[action])}
    assert "ip" not in scopes, f"{action} must not be per-IP (a shared venue IP locks everyone out)"


def test_login_code_requests_carry_a_loose_ip_ceiling() -> None:
    """
    ``request_login_code`` is the one auth action that also needs a per-IP bound.

    Public events accept any address without a ticket check, and each new address creates a user row
    and sends mail, so a script walking a list of addresses never repeats the per-email key. The IP
    ceiling closes that, and is deliberately loose: it has to sit well above what the venue's shared
    NAT produces during the opening-session rush, so it makes bulk signup pointless without
    throttling real attendees.
    """
    limits = settings.ACCOUNT_RATE_LIMITS["request_login_code"]
    rates = {rate.per: rate for rate in parse_rates(limits)}
    assert "ip" in rates, "public-event registration needs a per-IP ceiling on login codes"
    per_ip = rates["ip"]
    assert per_ip.amount >= 50, "the per-IP ceiling must stay above venue-scale legitimate use"  # noqa: PLR2004


@pytest.mark.parametrize("action", ["login", "signup"])
def test_anonymous_ip_only_limits_are_disabled(action: str) -> None:
    """
    The ``login`` and ``signup`` actions have no per-account key, so their per-IP default is off.

    Leaving them per-IP would let one attendee lock the whole venue out of logging in or signing up.
    Brute force stays bounded by the per-account limits, the passwordless email-code flow, and the
    email-validation gate.
    """
    assert not parse_rates(settings.ACCOUNT_RATE_LIMITS[action])


def test_trusted_proxy_count_is_configured() -> None:
    """ALLAUTH_TRUSTED_PROXY_COUNT must exist so allauth can derive the real client IP."""
    assert isinstance(settings.ALLAUTH_TRUSTED_PROXY_COUNT, int)
    assert settings.ALLAUTH_TRUSTED_PROXY_COUNT >= 0


def test_admins_pairs_every_configured_email() -> None:
    """
    Every address in ADMIN_EMAILS must reach ADMINS, named or not.

    ADMIN_NAMES and ADMIN_EMAILS are paired positionally from two independent comma-separated env
    vars, so the lists drift apart the moment someone adds an address without adding a name. The
    email is what makes an admin reachable and ADMINS is also the fallback for
    PRETALX_DIGEST_RECIPIENTS, so a surplus address has to keep its slot with an empty name rather
    than be dropped.
    """
    assert [parseaddr(admin)[1] for admin in settings.ADMINS] == settings.ADMIN_EMAILS


def test_admins_are_address_strings_django_accepts() -> None:
    """Django 6.0 deprecated (name, address) pairs, and warns only when it actually mails admins."""
    assert settings.ADMINS
    with warnings.catch_warnings():
        # Django's RemovedInDjango2028Warning is one of these; the type stubs do not name it yet.
        warnings.simplefilter("error", DeprecationWarning)
        warnings.simplefilter("error", PendingDeprecationWarning)
        mail.mail_admins("Subject", "Body")
    assert mail.outbox[-1].to == settings.ADMINS


def test_admins_quote_a_name_with_a_comma() -> None:
    """A comma in a display name would otherwise split one admin into two broken addresses."""
    names, emails = ["Silva, Julio"], ["julio@example.com"]
    admins = [formataddr(pair) for pair in zip(names, emails, strict=True)]
    assert admins == ['"Silva, Julio" <julio@example.com>']


@pytest.mark.parametrize("app", settings.LOCAL_APPS)
def test_the_image_ships_every_local_app(app: str) -> None:
    """
    The runtime stage of the Dockerfile copies each local app on its own line.

    An app left out there still passes every test, which run from the source tree, and then stops
    the production container at startup with "No module named". This test is the only place that
    notices.
    """
    dockerfile = (settings.BASE_DIR / "docker" / "Dockerfile").read_text()

    assert f"/app/{app} /app/{app}/" in dockerfile, f"docker/Dockerfile does not copy {app}"


@pytest.mark.parametrize("app", settings.LOCAL_APPS)
def test_every_local_app_logs_to_the_error_file(app: str) -> None:
    """A local app without its own logger falls through to the root one and skips error.log."""
    assert "error_file" in settings.LOGGING["loggers"].get(app, {}).get("handlers", []), app


def _json_log_line(logger_name: str, emit: Callable[[logging.Logger], None]) -> dict[str, Any]:
    """Send one record through the configured JSON file formatter and return the parsed line."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    formatter_config = dict(settings.LOGGING["formatters"]["json_formatter"])
    formatter_class = formatter_config.pop("()")
    handler.setFormatter(formatter_class(**formatter_config))
    logger = logging.getLogger(logger_name)
    logger.addHandler(handler)
    try:
        emit(logger)
    finally:
        logger.removeHandler(handler)
    line: dict[str, Any] = json.loads(stream.getvalue())
    return line


def test_stdlib_errors_reach_the_json_log_with_their_traceback() -> None:
    """
    A Django error record keeps its time, level, logger and stack trace in the JSON log.

    Standard-library records skip the structlog processors, so without the formatter's own chain a
    500 reached error.log as a bare message with an unrendered traceback object.
    """

    def emit(logger: logging.Logger) -> None:
        try:
            raise ZeroDivisionError  # noqa: TRY301
        except ZeroDivisionError:
            logger.exception("Internal Server Error: /x")

    line = _json_log_line("test.stdlib.json", emit)

    assert line["level"] == "error"
    assert line["logger"] == "test.stdlib.json"
    assert "timestamp" in line
    assert "ZeroDivisionError" in line["exception"]
    assert "Traceback" in line["exception"]
    assert "exc_info" not in line


def _settings_in_fresh_process(env: dict[str, str], expression: str) -> object:
    """
    Import the settings module in a new interpreter with exactly ``env`` and evaluate an expression.

    Settings are read once at import, so changing the environment inside the test process does
    nothing. A child process also keeps django-vars.env out of the way: it is only read when
    DJANGO_READ_VARS_FILE says so.
    """
    code = f"import json, event_talks.settings as s; print(json.dumps({expression}))"
    base = {"PATH": os.environ.get("PATH", ""), "DJANGO_READ_VARS_FILE": "false"}
    result = subprocess.run(  # noqa: S603  # fixed argv, no shell, no outside input
        [sys.executable, "-c", code],
        cwd=settings.BASE_DIR,
        env=base | env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout.splitlines()[-1])


def test_conn_max_age_defaults_to_closing_connections_after_each_request() -> None:
    """
    Without DJANGO_CONN_MAX_AGE, each request opens and closes its own database connection.

    Under ASGI each request's sync code runs in whichever executor thread is free, and Django keeps
    persistent connections per thread, so a kept connection is rarely reused. They pile up until
    Postgres refuses new ones. A default of 0 avoids that unless someone opts in.
    """
    expression = 's.DATABASES["default"]["CONN_MAX_AGE"]'
    assert _settings_in_fresh_process({}, expression) == 0


def test_conn_max_age_stays_configurable() -> None:
    """A WSGI deployment can still keep connections open by setting DJANGO_CONN_MAX_AGE."""
    expression = 's.DATABASES["default"]["CONN_MAX_AGE"]'
    assert _settings_in_fresh_process({"DJANGO_CONN_MAX_AGE": "30"}, expression) == 30  # noqa: PLR2004


def test_extra_image_hosts_are_trimmed() -> None:
    """Spaces after the commas, and blank entries, do not end up in the policy."""
    expression = 's.SECURE_CSP["img-src"][-2:]'
    env = {"CSP_EXTRA_IMG_SRC": "a.example, b.example, ,"}
    assert _settings_in_fresh_process(env, expression) == ["a.example", "b.example"]


@pytest.mark.parametrize(
    ("reply_to", "expected"),
    [("noreply@example.com", ["noreply@example.com"]), ("", [])],
)
def test_every_email_gets_the_configured_reply_address(reply_to: str, expected: list[str]) -> None:
    """An email that sets no reply address of its own gets the one from the environment, if any."""
    env = {
        "DJANGO_EMAIL_BACKEND": "anymail.backends.mailgun.EmailBackend",
        "MAILGUN_API_KEY": "unused",
        "MAILGUN_SENDER_DOMAIN": "mg.example.com",
        "DEFAULT_REPLY_TO_EMAIL": reply_to,
    }
    defaults = _settings_in_fresh_process(env, "getattr(s, 'ANYMAIL_SEND_DEFAULTS', {})")
    message = mail.EmailMessage("Subject", "Body", "video@example.com", ["someone@example.com"])

    # Anymail's own test backend builds the email as the Mailgun one does, but sends nothing.
    with override_settings(
        MAILERS={"default": {"BACKEND": "anymail.backends.test.EmailBackend"}},
        ANYMAIL_SEND_DEFAULTS=defaults,
    ):
        message.send()

    sent = message.anymail_test_params  # type: ignore[attr-defined]
    assert [address.addr_spec for address in sent.get("reply_to", [])] == expected
    assert sent["from"].addr_spec == "video@example.com"


def test_secret_key_fallbacks_default_to_none() -> None:
    """Without DJANGO_SECRET_KEY_FALLBACKS, only the current key verifies signatures."""
    assert _settings_in_fresh_process({}, "s.SECRET_KEY_FALLBACKS") == []


def test_secret_key_fallbacks_hold_every_old_key() -> None:
    """
    Each comma-separated old key reaches SECRET_KEY_FALLBACKS.

    This is what lets a production key be replaced without logging every user out: sessions signed
    with the old key keep working while new ones use the new key.
    """
    env = {"DJANGO_SECRET_KEY_FALLBACKS": "old-key-one,old-key-two"}
    expression = "s.SECRET_KEY_FALLBACKS"
    assert _settings_in_fresh_process(env, expression) == ["old-key-one", "old-key-two"]


def test_a_requested_pool_without_its_package_stops_with_a_clear_message() -> None:
    """DJANGO_DB_POOL=True on an install without psycopg_pool must say what is missing."""
    env = {
        **os.environ,
        "DJANGO_DB_POOL": "True",
        "DATABASE_URL": "postgres://app:app@localhost:5432/app",
        "DJANGO_SECRET_KEY": "x" * 64,
    }
    code = (
        "import importlib.util, sys; importlib.util.find_spec = lambda name, *a: None; "
        "import event_talks.settings"
    )

    result = subprocess.run(  # noqa: S603  # fixed interpreter and arguments
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        cwd=settings.BASE_DIR,
    )

    assert result.returncode != 0
    assert "DJANGO_DB_POOL=True needs the psycopg pool package" in result.stderr


def test_discord_roles_are_trimmed() -> None:
    """A role name with a space in front matches no role, and nobody gets the access."""
    env = {"DISCORD_ALLOWED_ROLES": "Team, Speaker, ,"}
    assert _settings_in_fresh_process(env, "s.DISCORD_ALLOWED_ROLES") == ["Team", "Speaker"]


@pytest.mark.parametrize(
    "env",
    [
        {"ADD_EMAIL_RATE_WINDOW": "0"},
        {"QA_QUESTION_RATE_WINDOW_PER_TALK": "0"},
        {"QA_QUESTION_RATE_WINDOW_OVERALL": "-1"},
        {"QA_EDIT_RATE_WINDOW": "0"},
        {"LOGIN_CODE_IP_RATE_LIMIT": "60/5x/ip"},
    ],
    ids=lambda env: next(iter(env)),
)
def test_a_rate_limit_that_would_break_every_request_stops_the_start(env: dict[str, str]) -> None:
    """These used to start fine and then fail each question or login with a 500."""
    with pytest.raises(subprocess.CalledProcessError) as error:
        _settings_in_fresh_process(env, "s.DEBUG")
    assert next(iter(env)) in str(error.value.stderr)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DEBUG", False),
        ("ACCOUNT_EMAIL_VERIFICATION", "mandatory"),
        ("ACCOUNT_LOGIN_BY_CODE_TIMEOUT", 300),
        ("ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS", 3),
        ("ACCOUNT_RATE_LIMITS['request_login_code']", "5/5m/key,1000/5m/ip"),
        ("SOCIALACCOUNT_STORE_TOKENS", False),
        ("SOCIALACCOUNT_PROVIDERS['discord']['OAUTH_PKCE_ENABLED']", True),
        ("SECURE_HSTS_SECONDS", 31_536_000),
        ("CSRF_COOKIE_HTTPONLY", True),  # check --deploy does not look at this one
        ("len(s.AUTH_PASSWORD_VALIDATORS)", 4),
    ],
)
def test_security_defaults(name: str, value: object) -> None:
    """A weaker default must be a decision, never an accident."""
    expression = name if "s." in name else f"s.{name}"
    assert _settings_in_fresh_process({}, expression) == value


@pytest.mark.parametrize("hook", ["before_send", "before_send_log", "before_send_span"])
def test_sentry_gets_the_privacy_filter(hook: str) -> None:
    """The Sentry client that settings.py creates masks addresses and feed tokens."""
    dsn = {"SENTRY_DSN": "https://key@sentry.example.com/1"}
    text = "Key (email)=(ada@example.com) /talks/saved/feed/s3cr3t.ics"
    expression = f"s.sentry_sdk.get_client().options[{hook!r}]({{'message': {text!r}}}, {{}})"
    masked = {"message": "Key (email)=(<email>) /talks/saved/feed/<token>.ics"}
    assert _settings_in_fresh_process(dsn, expression) == masked


def test_sentry_collects_nothing_personal() -> None:
    """The options that keep identity, cookies, bodies and query strings here are connected."""
    dsn = {"SENTRY_DSN": "https://key@sentry.example.com/1"}
    collected = _settings_in_fresh_process(
        dsn,
        "{key: s.sentry_sdk.get_client().options['data_collection'][key] for key in "
        "('user_info', 'stack_frame_variables', 'http_bodies', 'url_query_params')}",
    )
    assert isinstance(collected, dict)
    assert collected["user_info"] is collected["stack_frame_variables"] is False
    assert collected["http_bodies"] == []
    assert collected["url_query_params"]["mode"] == "off"
