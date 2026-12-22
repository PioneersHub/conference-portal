"""
Sentry options that depend on the project's privacy settings.

Kept out of ``settings.py`` so the mapping can be tested without a DSN.
"""

import re
from typing import TYPE_CHECKING, Any

from utils.log_processors import mask_feed_tokens


if TYPE_CHECKING:
    from collections.abc import Callable

    from sentry_sdk._types import DataCollectionUserOptions, Hint


#: An email address inside other text. The last part needs letters, so ``package@1.2.3`` is safe.
#: A match may only start where a run of address characters starts. Without that, a long run with no
#: "@" in it is searched again from each of its characters, which took 0.4 s for 20,000 of them. The
#: last part covers two addresses with nothing between them: the second starts inside such a run.
_EMAIL = re.compile(
    # The analyzer still reports backtracking here; measured, the time grows with the length only.
    r"(?<![\w.+%-])[\w.+%-]++@[\w-]++(?:\.[\w-]++)*\.[A-Za-z]{2,}(?:[\w.+%-]++(?=@))?"  # NOSONAR
)


def _mask_everything(text: str) -> str:
    """Return *text* without feed tokens and without email addresses."""
    return _EMAIL.sub("<email>", mask_feed_tokens(text))


def _masked(value: Any, mask: Callable[[str], str]) -> Any:
    """Return *value* with *mask* applied to every string in it, walking dicts and lists."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {key: _masked(item, mask) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_masked(item, mask) for item in value]
    return value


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
    mask = mask_feed_tokens if send_pii else _mask_everything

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
    address, and in the calendar feeds the token. Headers and query strings keep the SDK's filter,
    which removes auth, token, and session values.
    """
    if send_pii:
        return {}
    return {
        "user_info": False,
        "cookies": {"mode": "off"},
        "http_bodies": [],
        "stack_frame_variables": False,
        "database_query_data": False,
    }
