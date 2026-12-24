"""
Signal handlers that keep the cached branding context in step with events.

Connected in ``EventsConfig.ready()`` rather than where the cache lives, so a process that never
renders a template (a management command, a worker) still invalidates the shared cache when it
changes an event.

The cache is dropped only once the change is committed. Requests run in a transaction
(``ATOMIC_REQUESTS``), so dropping it at once let another request render in between, read the old
row and cache it again until the TTL ran out.
"""

from typing import Any

from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import receiver

from users.models import CustomUser

from .branding import remove_event_icons
from .branding_cache import invalidate_branding_cache, invalidate_user_branding_cache
from .models import Announcement, Event


@receiver(post_save, sender=Event, dispatch_uid="events.branding.event_saved")
@receiver(post_save, sender=Announcement, dispatch_uid="events.branding.announcement_saved")
@receiver(post_delete, sender=Announcement, dispatch_uid="events.branding.announcement_deleted")
def invalidate_branding_on_event_change(**kwargs: Any) -> None:  # noqa: ARG001
    """Drop the cached branding, so edits to events or announcements reach the next render."""
    transaction.on_commit(invalidate_branding_cache)


@receiver(post_delete, sender=Event, dispatch_uid="events.branding.event_deleted")
def cleanup_branding_on_event_delete(instance: Event, **kwargs: Any) -> None:  # noqa: ARG001
    """Drop cached branding and remove generated favicon files after an event is deleted."""
    slug = instance.slug

    def _cleanup() -> None:
        remove_event_icons(slug)
        invalidate_branding_cache()

    transaction.on_commit(_cleanup)


@receiver(m2m_changed, sender=CustomUser.events.through, dispatch_uid="events.branding.members")
@receiver(m2m_changed, sender=CustomUser.staff_events.through, dispatch_uid="events.branding.staff")
@receiver(
    m2m_changed,
    sender=CustomUser.moderated_events.through,
    dispatch_uid="events.branding.moderate",
)
@receiver(
    m2m_changed, sender=CustomUser.edited_events.through, dispatch_uid="events.branding.editors"
)
@receiver(
    m2m_changed, sender=CustomUser.managed_events.through, dispatch_uid="events.branding.managers"
)
def invalidate_branding_on_membership_change(
    action: str,
    instance: Any,
    *,
    reverse: bool,
    pk_set: set[int] | None,
    **kwargs: Any,  # noqa: ARG001
) -> None:
    """
    Drop the cached branding for affected users when event memberships or rights change.

    Only the ``post_*`` actions: the ``pre_*`` ones fire before the rows change, and a render in
    between would cache the old membership again. Scoped to the affected user(s) when known so one
    attendee logging in does not evict everyone else's branding cache.
    """
    if not action.startswith("post_"):
        return
    if not reverse:
        user_id = instance.pk
        transaction.on_commit(lambda: invalidate_user_branding_cache([user_id]))
    elif pk_set:
        user_ids = list(pk_set)
        transaction.on_commit(lambda: invalidate_user_branding_cache(user_ids))
    else:
        transaction.on_commit(invalidate_branding_cache)
