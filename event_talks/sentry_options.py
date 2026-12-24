"""
Sentry options that depend on the project's privacy settings.

Kept out of ``settings.py`` so the mapping can be tested without a DSN.
"""

import logging
from typing import TYPE_CHECKING, Any

from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration, ignore_logger_for_events

from utils.log_processors import mask_feed_tokens, mask_private_text


if TYPE_CHECKING:
    from collections.abc import Callable

    from sentry_sdk._types import DataCollectionUserOptions, Hint
    from sentry_sdk.integrations import Integration


def _masked(value: Any, mask: Callable[[str], str]) -> Any:
    """Return *value* with *mask* applied to every string in it, walking dicts and lists."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {key: _masked(item, mask) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_masked(item, mask) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    # The SDK turns any other object, such as a request, into its repr after this hook has run.
    return mask(repr(value))


def integrations() -> list[Integration]:
    """
    Return the integrations: errors become events, and warnings become breadcrumbs.

    ``level=None`` switches Sentry Logs off, which would send every warning on its own. The records
    of the auth logger hold the client IP, which stays in auth.log.
    """
    ignore_logger_for_events("auth")
    return [
        DjangoIntegration(),
        LoggingIntegration(level=None, breadcrumb_level=logging.WARNING, event_level=logging.ERROR),
    ]


def scrubber(*, send_pii: bool) -> Callable[[Any, Hint], Any]:
    """
    Return the hook that cleans an event, a log line, or a span before it leaves the server.

    An iCalendar feed token is the last path segment of a feed URL, so the SDK's header and query
    string filters never see it: it would reach Sentry in the request URL, breadcrumbs, spans, and
    exception messages. It is a password, so it goes whatever the privacy setting says.

    Email addresses go too unless *send_pii*. ``data_collection`` stops the SDK from collecting
    them, but an address can still sit in the text of an exception: PostgreSQL quotes the value
    that broke a unique constraint.
    """
    mask = mask_feed_tokens if send_pii else mask_private_text

    def scrub(item: Any, _hint: Hint) -> Any:
        return _masked(item, mask)

    return scrub


def data_collection(*, send_pii: bool) -> DataCollectionUserOptions:
    """
    Return the ``data_collection`` option for ``sentry_sdk.init``.

    sentry-sdk 3 replaced ``send_default_pii`` with ``data_collection``, which collects user
    identity, cookies, and request bodies unless told not to. Off by default keeps the old meaning:
    no user identity, no cookies, and no bodies, since a login form's body holds an email address.
    Local variables and SQL parameters go for the same reason: in the login code both hold the
    address, and in the calendar feeds the token. Query strings go because the Discord login gets
    its code in one, and a search or a form can put an address there. Of the headers, the ones with
    the client IP and the referring page go, and the SDK's filter removes auth and session values.
    """
    if send_pii:
        return {}
    return {
        "user_info": False,
        "cookies": {"mode": "off"},
        "http_bodies": [],
        "stack_frame_variables": False,
        "database_query_data": False,
        "url_query_params": {"mode": "off"},
        "http_headers": {
            "request": {"mode": "denylist", "terms": ["forwarded", "real-ip", "referer"]}
        },
    }
