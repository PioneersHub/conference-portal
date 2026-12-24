"""Tests that log lines written during a request carry the request's context."""

import logging
import sys
from typing import TYPE_CHECKING, Any

import pytest
import structlog
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.http import HttpRequest, HttpResponse, HttpResponseNotFound
from django.urls import path

from utils.log_processors import (
    drop_feed_tokens,
    drop_request_query_string,
    mask_feed_tokens,
    mask_private_text,
    text_masker,
)


if TYPE_CHECKING:
    from django.test import Client

    from users.models import CustomUser


#: What the view below saw as the log context, one entry per request.
_seen: list[dict[str, Any]] = []


@login_not_required
def _record_log_context(_request: HttpRequest) -> HttpResponse:
    _seen.append(structlog.contextvars.get_contextvars())
    return HttpResponse("ok")


@login_not_required
def _not_found(_request: HttpRequest) -> HttpResponse:
    return HttpResponseNotFound("gone")


urlpatterns = [path("log-context/", _record_log_context), path("gone/", _not_found)]


@pytest.fixture(autouse=True)
def _fresh_record() -> None:
    _seen.clear()


@pytest.mark.urls(__name__)
@pytest.mark.django_db
class TestRequestLogContext:
    """The settings' middleware binds the context; these requests run through all of it."""

    def test_each_request_gets_its_own_request_id(self, client: Client) -> None:
        """Every log line of one request shares an id that no other request has."""
        client.get("/log-context/")
        client.get("/log-context/")

        first, second = (seen["request_id"] for seen in _seen)
        assert first
        assert first != second

    def test_the_user_id_is_bound_but_not_the_ip_address(
        self, client: Client, admin_user: CustomUser
    ) -> None:
        """The user's id helps to follow one person's requests; the IP address is personal data."""
        client.force_login(admin_user)

        client.get("/log-context/", REMOTE_ADDR="203.0.113.7")

        assert _seen[0]["user_id"] == admin_user.pk
        assert "ip" not in _seen[0]

    def test_a_request_id_sent_by_the_client_is_ignored(self, client: Client) -> None:
        """A client could otherwise mix its lines into another request's trail, or forge lines."""
        client.get("/log-context/", HTTP_X_REQUEST_ID="forged\nid")

        assert _seen[0]["request_id"] != "forged\nid"

    def test_the_context_is_cleared_after_the_request(self, client: Client) -> None:
        """A later log line outside any request must not carry the last request's id."""
        client.get("/log-context/")

        assert "request_id" not in structlog.contextvars.get_contextvars()

    def test_a_not_found_page_is_not_logged_as_a_warning(
        self, client: Client, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A 404 is an ordinary answer, and a warning for each would drown the real ones."""
        with caplog.at_level(logging.WARNING):
            client.get("/gone/")

        assert not [r for r in caplog.records if r.name.startswith("django_structlog")]


def test_the_query_string_is_cut_from_a_logged_request() -> None:
    """An OAuth callback's code and state must not reach the log files."""
    logged = {"event": "request_failed", "request": "GET /accounts/cb/?code=secret&state=x"}

    event = drop_request_query_string(None, "error", logged)

    assert event["request"] == "GET /accounts/cb/"


def test_a_request_without_a_query_string_is_left_alone() -> None:
    """Only the query string goes; the method and the path stay."""
    event = drop_request_query_string(None, "info", {"request": "GET /talks/"})

    assert event["request"] == "GET /talks/"


def test_the_settings_run_the_query_string_processor() -> None:
    """The processor only helps if the structlog chain in settings actually runs it."""
    assert drop_request_query_string in structlog.get_config()["processors"]


@pytest.mark.parametrize(
    ("path", "masked"),
    [
        ("/talks/saved/feed/AbC:1x-y_Z.ics", "/talks/saved/feed/<token>.ics"),
        ("/staffing/calendar/tok.en:sig.ics", "/staffing/calendar/<token>.ics"),
        ("GET /staffing/calendar/secret.ics", "GET /staffing/calendar/<token>.ics"),
        ("/talks/saved/feed/rotate/", "/talks/saved/feed/rotate/"),
        ("/talks/12/calendar.ics", "/talks/12/calendar.ics"),
    ],
)
def test_feed_tokens_are_masked(path: str, masked: str) -> None:
    """Only the token of a feed URL goes; other calendar URLs carry no secret and stay."""
    assert mask_feed_tokens(path) == masked


def test_a_feed_token_is_masked_in_the_message_and_the_request() -> None:
    """A 500's message (Django) and a failed request line (django-structlog) both hold the path."""
    logged = {
        "event": "Internal Server Error: /talks/saved/feed/secret.ics",
        "request": "GET /talks/saved/feed/secret.ics",
        "user_id": 7,
    }

    event = drop_feed_tokens(None, "error", logged)

    assert "secret" not in str(event)
    assert event["user_id"] == logged["user_id"]


def test_the_settings_mask_feed_tokens_for_structlog_and_stdlib_records() -> None:
    """Records from Django skip the structlog chain, so the formatters' pre-chain masks them too."""
    assert drop_feed_tokens in structlog.get_config()["processors"]
    for formatter in settings.LOGGING["formatters"].values():
        assert drop_feed_tokens in formatter["foreign_pre_chain"]


@pytest.mark.parametrize("formatter", ["json_formatter", "colored_console"])
def test_an_address_in_a_traceback_is_masked(formatter: str) -> None:
    """A mail server quotes the address it refused, and a local variable holds it as well."""
    options = dict(settings.LOGGING["formatters"][formatter])
    built = options.pop("()")(**options)
    address = "ada" + "@example.com"
    try:
        int(address)
    except ValueError:
        record = logging.LogRecord(
            "django.request", logging.ERROR, "x.py", 1, f"Failed: {address}", None, sys.exc_info()
        )

    text = built.format(record)

    assert "ValueError" in text
    assert "<email>" in text
    assert address not in text


def test_addresses_stay_when_the_operator_wants_them() -> None:
    """LOG_EMAIL_HASH=False means clear addresses, but never a working feed link."""
    event: dict[str, Any] = {"event": "ada@example.com /talks/saved/feed/secret.ics", "count": 1}

    text_masker(mask_emails=False)(None, "info", event)

    assert event["event"] == "ada@example.com /talks/saved/feed/<token>.ics"


@pytest.mark.parametrize("between", ["", "1", "_"])
def test_addresses_without_a_space_between_them_are_masked(between: str) -> None:
    """The end of one address then reads as the start of the next."""
    text = f"alice@example.com{between}bob@example.org refused"
    assert mask_private_text(text) == "<email> refused"
