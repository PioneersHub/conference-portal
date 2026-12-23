"""
Version tokens that keep the cached branding context in step with events.

``event_talks.context_processors.branding`` puts one of these tokens in every cache key it writes,
so replacing a token drops all the entries that carry it, without having to find them.

This module imports no models, on purpose. ``events.models`` has to drop the cache after it writes
the icon files, and the context processor imports ``events.models``, so keeping this next to the
context processor made the two import each other.
"""

from typing import TYPE_CHECKING, Final
from uuid import uuid4

import structlog
from django.core.cache import cache


if TYPE_CHECKING:
    from collections.abc import Iterable


logger = structlog.get_logger(__name__)

# Bump the version suffix if the cached values ever change shape, so old entries cannot be misread.
KEY_PREFIX: Final = "branding:v4"
VERSION_KEY: Final = f"{KEY_PREFIX}:version"
# A per-user version key only has to outlive the entries it names (``BRANDING_CACHE_TTL`` in the
# context processor). Letting it expire costs one cache miss, and keeps one key per user who ever
# signed in from piling up.
USER_VERSION_TTL: Final = 24 * 60 * 60


def user_version_key(user_id: int) -> str:
    """Return the per-user branding cache version key."""
    return f"{KEY_PREFIX}:user_version:{user_id}"


def get_version(version_key: str, timeout: int | None = None) -> str | None:
    """
    Return the version token for *version_key*, or ``None`` if the cache is unreachable.

    A new token is stored with *timeout*; ``None`` keeps it until it is replaced or evicted.
    """
    try:
        # A random version, not a counter, so a version key lost to eviction can never come back
        # with a value that old entries still carry.
        return str(cache.get_or_set(version_key, lambda: uuid4().hex, timeout=timeout))
    except Exception:  # backend errors are driver-specific, see utils.ratelimit
        logger.warning("branding_cache_unreachable", exc_info=True)
        return None


def invalidate_branding_cache() -> None:
    """
    Make every cached branding entry stale at once, by replacing the version in their keys.

    A cache that cannot be reached is logged and ignored: saving an event must not fail because of
    the cache, and the TTL expires the old entries anyway.
    """
    try:
        cache.set(VERSION_KEY, uuid4().hex, timeout=None)
    except Exception:  # backend errors are driver-specific, see utils.ratelimit
        logger.warning("branding_cache_invalidation_failed", exc_info=True)


def invalidate_user_branding_cache(user_ids: Iterable[int]) -> None:
    """
    Invalidate cached branding only for *user_ids*, leaving other users' caches intact.

    Used when a user's event memberships change (for example, on login) so one attendee signing in
    does not flush the branding cache for everyone else.
    """
    try:
        for user_id in set(user_ids):
            cache.set(user_version_key(user_id), uuid4().hex, timeout=USER_VERSION_TTL)
    except Exception:  # backend errors are driver-specific, see utils.ratelimit
        logger.warning("branding_cache_invalidation_failed", exc_info=True)
