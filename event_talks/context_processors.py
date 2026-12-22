"""
Template context processors for site-wide branding and event configuration.

``branding`` runs on every template render, including the HTMX fragments that poll every few seconds
during a talk, so its lookups are cached. The entries are keyed by a version token that
``invalidate_branding_cache`` replaces whenever an event or a user's event membership changes (see
``events.signals``), which drops every entry at once without having to find them. The short TTL
covers changes that send no signal, such as ``QuerySet.update()`` in an import command.
"""

from functools import cache as memoize
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

import structlog
from django.conf import settings
from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import ManifestFilesMixin, staticfiles_storage
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from events.branding import event_media_icons
from events.models import DEFAULT_THEME_COLOR, PUBLICLY_LISTED_VISIBILITIES, Announcement, Event
from events.session import get_selected_event_slug
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.http import HttpRequest


logger = structlog.get_logger(__name__)

# Bump the version suffix if the cached values ever change shape, so old entries cannot be misread.
_KEY_PREFIX: Final = "branding:v4"
_VERSION_KEY: Final = f"{_KEY_PREFIX}:version"
# Long enough to absorb the HTMX polling, short enough that a change no signal reports (a
# QuerySet.update(), a row edited in psql) shows up within a minute.
BRANDING_CACHE_TTL: Final = 60
# A per-user version key only has to outlive the entries it names (BRANDING_CACHE_TTL). Letting it
# expire costs one cache miss, and keeps one key per user who ever signed in from piling up.
_USER_VERSION_TTL: Final = 24 * 60 * 60
# Returned by cache.get() for a missing key. A cached None (no event) is a real hit.
_MISS: Final = object()

# The Event attributes the templates need. Only these plain strings are cached, never the
# translated context: that depends on the language of the request, and the key does not.
_EVENT_FIELDS: Final = (
    "name",
    "slug",
    "main_website_url",
    "imprint_url",
    "code_of_conduct_url",
    "privacy_policy_url",
    "venue_url",
    "transcriptions_url",
    "logo_svg_name",
    "theme_color",
    "made_by_name",
    "made_by_url",
    "pretalx_schedule_url",
    "pretalx_speakers_url",
)


def _user_version_key(user_id: int) -> str:
    """Return the per-user branding cache version key."""
    return f"{_KEY_PREFIX}:user_version:{user_id}"


def invalidate_branding_cache() -> None:
    """
    Make every cached branding entry stale at once, by replacing the version in their keys.

    A cache that cannot be reached is logged and ignored: saving an event must not fail because of
    the cache, and the TTL expires the old entries anyway.
    """
    try:
        cache.set(_VERSION_KEY, uuid4().hex, timeout=None)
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
            cache.set(_user_version_key(user_id), uuid4().hex, timeout=_USER_VERSION_TTL)
    except Exception:  # backend errors are driver-specific, see utils.ratelimit
        logger.warning("branding_cache_invalidation_failed", exc_info=True)


def _get_version(version_key: str, timeout: int | None = None) -> str | None:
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


def _cached[T](key: str, compute: Callable[[], T], *, version: str | None = None) -> T:
    """
    Return the cached value for *key*, or compute, store and return it.

    Falls back to computing on every call when the cache cannot be reached: a Redis outage should
    cost a few queries, not turn every page into a 500.
    """
    resolved_version = version if version is not None else _get_version(_VERSION_KEY)
    if resolved_version is None:
        return compute()
    try:
        full_key = f"{_KEY_PREFIX}:{resolved_version}:{key}"
        hit = cache.get(full_key, _MISS)
    except Exception:  # backend errors are driver-specific, see utils.ratelimit
        logger.warning("branding_cache_unreachable", exc_info=True)
        return compute()
    if hit is not _MISS:
        return hit  # type: ignore[no-any-return]
    value = compute()
    try:
        cache.set(full_key, value, timeout=BRANDING_CACHE_TTL)
    except Exception:  # backend errors are driver-specific, see utils.ratelimit
        logger.warning("branding_cache_unreachable", exc_info=True)
    return value


def _get_event_for_user(user: CustomUser, session_slug: str, default_slug: str) -> Event | None:
    """
    Resolve the best event for an authenticated user.

    Priority: session-selected event > DEFAULT_EVENT > any active event. The user's events are the
    ones they attend and the ones they have a right at: a volunteer who holds no ticket would
    otherwise get some other event's branding.
    """
    own_events = Event.objects.filter(user.own_events_q(), is_active=True)
    preferred_slugs = [s for s in (session_slug, default_slug) if s]
    for slug in preferred_slugs:
        event = own_events.filter(slug=slug).first()
        if event:
            return event

    return own_events.first()


def _get_current_event(
    user: CustomUser | None, session_slug: str, default_slug: str
) -> tuple[Event | None, bool]:
    """
    Return ``(event, is_member_or_staff)`` for this user, or fall back to the default event.

    Resolution order for authenticated users:
    1. Event slug stored in the session (set during login).
    2. The DEFAULT_EVENT setting.
    3. First active event the user is associated with.

    For anonymous users the DEFAULT_EVENT setting is used, then the first active event.

    Visibility is not checked, on purpose. DEFAULT_EVENT is hidden for most of its life, and the
    login page should still show the conference it logs into. Branding is the event's name, year,
    logo and public links, which its own website already shows; ``visibility`` guards the talks.
    """
    if user is not None:
        event = _get_event_for_user(user, session_slug, default_slug)
        if event:
            return event, True

    if default_slug:
        event = Event.objects.filter(slug=default_slug, is_active=True).first()
        if event:
            return event, False

    return Event.objects.filter(is_active=True).first(), False


def _can_see_event_announcements(
    event: Event,
    member: CustomUser | None,
    *,
    is_member_or_staff: bool,
) -> bool:
    """Return whether *member* (or an anonymous visitor) may read live announcements for *event*."""
    if event.visibility in PUBLICLY_LISTED_VISIBILITIES:
        return True
    if member is None:
        return False
    return member.is_superuser or is_member_or_staff


def _can_join_event_open_spaces(
    event: Event,
    member: CustomUser | None,
    *,
    is_member_or_staff: bool,
) -> bool:
    """Return whether *member* may participate in Open Spaces on *event*."""
    if not event.open_spaces_enabled or member is None:
        return False
    return member.is_superuser or is_member_or_staff or event.visibility == Event.Visibility.PUBLIC


def _current_event_fields(
    request: HttpRequest,
    *,
    version: str | None = None,
) -> dict[str, Any] | None:
    """
    Return the branding fields of the current event, or None when there is no event at all.

    The cache key holds every input of the lookup: the user (for their memberships), the slug the
    session selected, and DEFAULT_EVENT. An anonymous lookup never reads the session slug, so it is
    left out of their key: every visitor shares one entry instead of one per slug.
    """
    session_slug = get_selected_event_slug(request)
    default_slug: str = getattr(settings, "DEFAULT_EVENT", "")
    user = getattr(request, "user", None)
    member = user if isinstance(user, CustomUser) and user.is_authenticated else None

    def compute() -> dict[str, Any] | None:
        event, is_member_or_staff = _get_current_event(member, session_slug, default_slug)
        if event is None:
            return None
        fields: dict[str, Any] = {name: getattr(event, name) or "" for name in _EVENT_FIELDS}
        fields["year"] = str(event.year) if event.year else ""
        fields["logo_url"] = event.logo.url if event.logo else ""
        fields["media_icons"] = event_media_icons(event.slug)
        fields["open_spaces_enabled"] = _can_join_event_open_spaces(
            event,
            member,
            is_member_or_staff=is_member_or_staff,
        )
        now = timezone.now()
        if _can_see_event_announcements(event, member, is_member_or_staff=is_member_or_staff):
            fields["announcements"] = list(
                Announcement.objects.filter(
                    event=event,
                    is_active=True,
                )
                .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
                .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
                .values("id", "message", "level", "link_url", "link_label")
            )
        else:
            fields["announcements"] = []
        return fields

    if member is None:
        return _cached(f"event:anon:{default_slug}", compute, version=version)
    user_version = _get_version(_user_version_key(member.pk), timeout=_USER_VERSION_TTL)
    if user_version is None:
        return compute()
    return _cached(
        f"event:user:{member.pk}:{user_version}:{session_slug}:{default_slug}",
        compute,
        version=version,
    )


def _has_publicly_listed_event(*, version: str | None = None) -> bool:
    """
    Return whether any active event is browsable without logging in.

    The anonymous home page uses this to decide whether to offer the talks and stats widgets at all:
    with every event hidden there is nothing behind those links, and a stats panel reading "0 talks"
    is worse than no panel.
    """

    def compute() -> bool:
        return Event.objects.filter(
            is_active=True,
            visibility__in=PUBLICLY_LISTED_VISIBILITIES,
        ).exists()

    return _cached("has_public_event", compute, version=version)


#: The files templates/base.html links from an event's ``static/images/<slug>/`` directory.
BRAND_ASSET_FILES: Final = (
    "favicon.ico",
    "apple-touch-icon.png",
    "favicon-32x32.png",
    "favicon-16x16.png",
)


def static_file_exists(path: str) -> bool:
    """
    Return whether ``{% static path %}`` can find *path*.

    With the manifest storage used in production, ``{% static %}`` raises for a file the manifest
    lacks, which turns the whole page into a 500. Other storages hand out a URL either way, so there
    the source directories and STATIC_ROOT are searched instead.
    """
    if isinstance(staticfiles_storage, ManifestFilesMixin):
        try:
            staticfiles_storage.stored_name(path)
        except ValueError:
            return False
        return True
    return bool(finders.find(path)) or staticfiles_storage.exists(path)


@memoize
def brand_assets_subdir(slug: str) -> str:
    """
    Return the directory under ``static/images/`` with the event's icons, or "" if any is missing.

    An event added in the admin has no such directory until someone commits one, and the base
    template must then use the default favicon rather than fail on every page. Static files only
    change with a new release, which restarts the process, so the answer is kept per slug.
    """
    if slug and all(static_file_exists(f"images/{slug}/{name}") for name in BRAND_ASSET_FILES):
        return slug
    return ""


def branding(request: HttpRequest) -> dict[str, Any]:
    """Inject branding and event-related variables into all templates."""
    version = _get_version(_VERSION_KEY)
    event = _current_event_fields(request, version=version)

    has_public_event = _has_publicly_listed_event(version=version)

    if event is None:
        return {
            "has_public_event": has_public_event,
            "brand_event_name": "",
            "brand_event_year": "",
            "brand_title": _("Talks"),
            "brand_meta_description": _("Talks and Schedule"),
            "brand_main_website_url": "",
            "brand_imprint_url": "",
            "brand_code_of_conduct_url": "",
            "brand_privacy_policy_url": "",
            "brand_venue_url": "",
            "brand_transcriptions_url": "",
            "brand_logo_svg_name": "",
            "brand_logo_url": "",
            "brand_theme_color": DEFAULT_THEME_COLOR,
            "brand_media_icons": {},
            "brand_announcements": [],
            "brand_open_spaces_enabled": False,
            "brand_assets_subdir": "",
            "brand_made_by_name": "",
            "brand_made_by_url": "",
            "pretalx_schedule_url": "",
            "pretalx_speakers_url": "",
        }

    event_name = event["name"]
    prefix = f"{event_name} " if event_name else ""

    return {
        "has_public_event": has_public_event,
        "brand_event_name": event_name,
        "brand_event_year": event["year"],
        "brand_title": f"{prefix}{_('Talks')}",
        "brand_meta_description": f"{prefix}{_('Talks and Schedule')}",
        "brand_main_website_url": event["main_website_url"],
        "brand_imprint_url": event["imprint_url"],
        "brand_code_of_conduct_url": event["code_of_conduct_url"],
        "brand_privacy_policy_url": event["privacy_policy_url"],
        "brand_venue_url": event["venue_url"],
        "brand_transcriptions_url": event["transcriptions_url"],
        "brand_logo_svg_name": event["logo_svg_name"],
        "brand_logo_url": event["logo_url"],
        "brand_theme_color": event["theme_color"] or DEFAULT_THEME_COLOR,
        "brand_media_icons": event["media_icons"],
        "brand_announcements": event["announcements"],
        "brand_open_spaces_enabled": event["open_spaces_enabled"],
        "brand_assets_subdir": brand_assets_subdir(event["slug"]),
        "brand_made_by_name": event["made_by_name"],
        "brand_made_by_url": event["made_by_url"],
        "pretalx_schedule_url": event["pretalx_schedule_url"],
        "pretalx_speakers_url": event["pretalx_speakers_url"],
    }
