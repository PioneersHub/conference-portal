"""Tests for ``event_talks.sentry_options``, the privacy side of the Sentry setup."""

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
import sentry_sdk
from asgiref.sync import async_to_sync
from django.core.handlers.asgi import ASGIHandler
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.transport import Transport

from event_talks.sentry_options import data_collection, integrations, scrubber
from users.models import CustomUser


if TYPE_CHECKING:
    from sentry_sdk._types import Event
    from sentry_sdk.envelope import Envelope


@pytest.mark.parametrize("send_pii", [False, True])
def test_sentry_accepts_the_options(send_pii: bool) -> None:  # noqa: FBT001
    """The SDK rejects unknown options with a TypeError, which would stop Django from starting."""
    client = sentry_sdk.Client(dsn=None, data_collection=data_collection(send_pii=send_pii))
    resolved = client.options["data_collection"]
    assert resolved["user_info"] is send_pii
    assert (resolved["http_bodies"] == []) is not send_pii


def test_pii_off_sends_no_cookies() -> None:
    """Session cookies identify a user as well as an email does."""
    client = sentry_sdk.Client(dsn=None, data_collection=data_collection(send_pii=False))
    assert client.options["data_collection"]["cookies"] == {"mode": "off"}


def test_feed_tokens_are_masked_everywhere_in_an_event() -> None:
    """A feed token sits in the URL path, where the SDK's own filters never look."""
    url = "https://talks.example.com/staffing/calendar/s3cr3t.ics"
    event: Event = {
        "transaction": "/talks/saved/feed/s3cr3t.ics",
        "request": {"url": url, "method": "GET"},
        "breadcrumbs": {"values": [{"message": "GET /talks/saved/feed/s3cr3t.ics", "count": 1}]},
    }
    assert scrubber(send_pii=True)(event, {}) == {
        "transaction": "/talks/saved/feed/<token>.ics",
        "request": {"url": url.replace("s3cr3t", "<token>"), "method": "GET"},
        "breadcrumbs": {"values": [{"message": "GET /talks/saved/feed/<token>.ics", "count": 1}]},
    }


@pytest.mark.parametrize(("send_pii", "expected"), [(False, "<email>"), (True, "ada@example.com")])
def test_emails_are_masked_only_with_pii_off(send_pii: bool, expected: str) -> None:  # noqa: FBT001
    """PostgreSQL quotes the address in the error for a taken email."""
    text = "Key (email)=({}) already exists. sentry-sdk@3.0.1"
    scrub = scrubber(send_pii=send_pii)
    assert scrub({"value": text.format("ada@example.com")}, {}) == {"value": text.format(expected)}


@pytest.mark.parametrize(
    "text",
    [
        "ada@example.com1bob@example.org",
        "ada@example.com.bob@example.org",
        "ada@example.com,bob@example.org",
    ],
)
def test_two_addresses_without_a_space_are_both_masked(text: str) -> None:
    """The second address starts where the first one ends, and must not slip through."""
    masked = scrubber(send_pii=False)(text, {})

    assert "ada" not in masked
    assert "bob" not in masked


def test_masking_a_long_text_without_an_address_is_quick() -> None:
    """The hook runs in the request; the time used to grow with the square of the length."""
    text = "a" * 100_000

    started = time.perf_counter()
    assert scrubber(send_pii=False)(text, {}) == text

    # The old pattern needed about ten seconds here, the current one about a millisecond.
    assert time.perf_counter() - started < 1


class _KeepingTransport(Transport):
    """Keeps what the SDK would have sent, as text."""

    def __init__(self) -> None:
        """Start with nothing sent."""
        super().__init__()
        self.sent: list[str] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        """Store the serialized envelope."""
        self.sent.append(envelope.serialize().decode())


def _fail_for(address: str) -> None:
    """Fail as PostgreSQL does, with the address in the message and in a local variable."""
    msg = f"Key (email)=({address}) already exists."
    raise ValueError(msg)


@pytest.mark.django_db
def test_nothing_personal_leaves_the_server_with_pii_off() -> None:
    """
    Run a real client over an error like the one the login form can hit.

    The address is in a local variable, in the SQL parameters and in the message, and the token in
    the span. By default the SDK sends all of them.
    """
    transport = _KeepingTransport()
    scrub = scrubber(send_pii=False)
    client = sentry_sdk.Client(
        dsn="https://key@sentry.example.com/1",
        transport=transport,
        traces_sample_rate=1.0,
        integrations=[DjangoIntegration()],
        data_collection=data_collection(send_pii=False),
        before_send=scrub,
        before_send_log=scrub,
        before_send_span=scrub,
    )
    with sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        address = "ada@example.com"
        with sentry_sdk.traces.start_span("GET", {"url.path": "/talks/saved/feed/s3cr3t.ics"}):
            CustomUser.objects.filter(email=address).exists()
            try:
                _fail_for(address)
            except ValueError as exc:
                sentry_sdk.capture_exception(exc)
        client.flush()

    sent = "\n".join(transport.sent)
    # The masked text arrived, so the event and the span were really sent.
    assert "Key (email)=(<email>) already exists" in sent
    assert "/talks/saved/feed/<token>.ics" in sent
    assert address not in sent
    assert "s3cr3t" not in sent


async def _failing_request() -> None:
    """Send a feed request with a secret in every place through the real ASGI handler."""
    messages: asyncio.Queue[Any] = asyncio.Queue()
    messages.put_nowait({"type": "http.request"})
    names = [b"x-real-ip", b"x-forwarded-for", b"referer"]
    scope: Any = {
        "type": "http",
        "method": "GET",
        "path": "/talks/saved/feed/s3cr3t.ics",
        "query_string": b"code=C0DE&q=ada%40example.com",
        "headers": [(b"host", b"testserver"), *((name, b"203.0.113.77 ada%40") for name in names)],
    }
    with mock.patch.object(ASGIHandler, "resolve_request", side_effect=ValueError("boom")):
        await ASGIHandler()(scope, messages.get, mock.AsyncMock())


@pytest.mark.django_db
def test_a_failed_login_and_a_failed_request_send_nothing_personal() -> None:
    """The IP, the OAuth code, an encoded address and the feed token all stay here."""
    transport = _KeepingTransport()
    scrub = scrubber(send_pii=False)
    client = sentry_sdk.Client(
        dsn="https://key@sentry.example.com/1",
        transport=transport,
        integrations=integrations(),
        data_collection=data_collection(send_pii=False),
        before_send=scrub,
        before_send_log=scrub,
        before_send_span=scrub,
    )
    with sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        logging.getLogger("auth").warning("login_failed ip=203.0.113.77")
        async_to_sync(_failing_request)()
        client.flush()

    sent = "\n".join(transport.sent)
    assert "boom" in sent
    assert [text for text in ("203.0.113.77", "C0DE", "ada%40", "s3cr3t") if text in sent] == []
