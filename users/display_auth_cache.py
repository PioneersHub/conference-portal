"""
The connections page's short-lived memory of a ticket-API yes, and its limit on asking.

The page reads it to decide whether to offer a disconnect, and the disconnect form clears it when
its own live check says no. Both need the same key, so it lives here rather than in either one.
"""

from typing import Final

from django.core.cache import cache

from utils.email_utils import hash_email
from utils.ratelimit import RateLimit, claim


#: How long a yes is reused. Only the page relies on it; the disconnect form always asks again.
DISPLAY_AUTH_CACHE_SECONDS = 300

#: How often one account may make the portal ask the ticket APIs. A no is never kept, so without a
#: limit every load of the page asks again, up to three times per API.
_TICKET_CHECK_LIMIT: Final = RateLimit(limit=10, window_seconds=60)


def may_ask_ticket_apis(user_id: int) -> bool:
    """Count one round of ticket API calls for this account and return whether it is allowed."""
    return claim("ticket_check", str(user_id), _TICKET_CHECK_LIMIT)


def display_auth_key(email: str, *, allow_public: bool) -> str:
    """
    Return the cache key for *email*'s answer.

    The key holds a hash, not the address, and includes the public-access flag, whose answer
    differs.
    """
    return f"users.connections.email_authorized:v1:{hash_email(email)}:{int(allow_public)}"


def remember_authorized(email: str, *, allow_public: bool) -> None:
    """Keep a yes for *email* for the cache period."""
    key = display_auth_key(email, allow_public=allow_public)
    cache.set(key, value=True, timeout=DISPLAY_AUTH_CACHE_SECONDS)


def was_authorized(email: str, *, allow_public: bool) -> bool:
    """Return whether a recent yes for *email* is still kept."""
    return bool(cache.get(display_auth_key(email, allow_public=allow_public)))


def forget_authorized(email: str) -> None:
    """Drop every kept yes for *email*, under both public-access flags."""
    cache.delete_many([display_auth_key(email, allow_public=flag) for flag in (False, True)])
