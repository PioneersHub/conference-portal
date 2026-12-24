"""Structlog processors that keep secrets out of the log files."""

import re
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from structlog.typing import EventDict, Processor, WrappedLogger


#: The iCalendar feed URLs, whose last path segment is a bearer token: calendar clients cannot log
#: in, so the token in the path is all that stands between a feed and anyone who reads it.
_FEED_TOKEN = re.compile(r"(/(?:talks/saved/feed|staffing/calendar)/)[^/?#\s\"']+\.ics")
#: An email address inside other text. The last part needs letters, so ``package@1.2.3`` is safe.
#: A match may only start where a run of address characters starts. Without that, a long run with no
#: "@" in it is searched again from each of its characters, which took 0.4 s for 20,000 of them. The
#: last part covers addresses with nothing between them: the next one starts inside such a run.
_EMAIL = re.compile(
    # The analyzer still reports backtracking here; measured, the time grows with the length only.
    r"(?<![\w.+%-])[\w.+%-]++@[\w-]++(?:\.[\w-]++)*\.[A-Za-z]{2,}"  # NOSONAR
    r"(?:[\w.+%-]*+@[\w.-]++)*+"
)
#: Event fields that can carry a request path.
_PATH_FIELDS = ("event", "request", "path")


def mask_feed_tokens(text: str) -> str:
    """Return *text* with the token of every iCalendar feed URL in it replaced by ``<token>``."""
    return _FEED_TOKEN.sub(r"\1<token>.ics", text)


def mask_private_text(text: str) -> str:
    """Return *text* without feed tokens and without email addresses."""
    return _EMAIL.sub("<email>", mask_feed_tokens(text))


def drop_request_query_string(_logger: WrappedLogger, _method: str, event: EventDict) -> EventDict:
    """
    Cut the query string off the ``request`` field that django-structlog logs.

    The middleware logs ``"GET /path?query"`` for a failed request, and a query string can carry a
    secret: the ``code`` and ``state`` of an OAuth callback, for one. The path is enough to find the
    request; the request_id ties it to the rest of its lines.
    """
    request = event.get("request")
    if isinstance(request, str) and "?" in request:
        event["request"] = request.split("?", 1)[0]
    return event


def drop_feed_tokens(_logger: WrappedLogger, _method: str, event: EventDict) -> EventDict:
    """
    Mask the bearer token of an iCalendar feed URL wherever a log line holds a request path.

    django-structlog logs the path of a failed request, and Django's own ``django.request`` logger
    writes it into the message of a 500 (``Internal Server Error: /talks/saved/feed/...``). Either
    would put a working feed link in the log files.
    """
    for field in _PATH_FIELDS:
        value = event.get(field)
        if isinstance(value, str):
            event[field] = mask_feed_tokens(value)
    return event


def text_masker(*, mask_emails: bool) -> Processor:
    """
    Return the processor that cleans the message and the traceback of a log line.

    Has to run after ``format_exc_info``, which turns the traceback into text. Error texts quote
    what was wrong: PostgreSQL the value that broke a unique constraint, a mail server the address
    it refused. ``email_for_log`` cannot help there, because no code of ours writes that text.
    """
    mask = mask_private_text if mask_emails else mask_feed_tokens

    def clean(_logger: WrappedLogger, _method: str, event: EventDict) -> EventDict:
        for field in ("event", "exception"):
            value = event.get(field)
            if isinstance(value, str):
                event[field] = mask(value)
        return event

    return clean
