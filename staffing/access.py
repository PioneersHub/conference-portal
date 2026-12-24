"""
Who may see and do what in the staffing pages.

Volunteers of an event are superusers, the users who are staff for that particular event (its
``staff_events``), and those who manage its volunteers (``managed_events``). Everything here is
scoped per event, so being staff at one conference shows nothing of the roster of another. Staff
status (``is_staff``) is not part of it: that flag opens the admin site and belongs to the account,
while volunteering belongs to one event.
"""

from typing import TYPE_CHECKING, cast

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.urls import reverse

from talks.models import Talk, TalkQuerySet

from .models import Shift


if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpRequest

    from events.models import Event
    from users.models import CustomUser


def require_volunteer(user: CustomUser) -> None:
    """
    Raise PermissionDenied unless the user is a volunteer of at least one event.

    This only opens the door to the staffing pages. Which talks the user then sees and may staff is
    decided per event, by ``staffable_talks``.
    """
    if not getattr(user, "volunteers_at_any_event", False):
        raise PermissionDenied


def staffing_home(user: CustomUser) -> str:
    """
    Return the staffing page a menu link leads to.

    A volunteer wants to know where they have to be, an administrator whether every spot is filled.
    """
    return reverse("staffing_grid" if manages_any_staffing(user) else "staffing_mine")


def is_staffing_admin(user: CustomUser, event_id: int) -> bool:
    """
    Return whether *user* may assign anyone at this event and run its automatic allocation.

    Superusers may at every event. Others need the right for this one, so that whoever runs the
    volunteer desk does not have to hold an account that may do everything everywhere.
    """
    return user.is_superuser or event_id in _managed_event_ids(user)


def manages_any_staffing(user: CustomUser) -> bool:
    """Return whether *user* is a staffing administrator of at least one event."""
    return user.is_superuser or bool(_managed_event_ids(user))


def _managed_event_ids(user: CustomUser) -> frozenset[int]:
    """Return the events whose volunteers *user* manages; none for a visitor without an account."""
    return getattr(user, "managed_event_ids", frozenset())


def require_staffing_admin(user: CustomUser, event_id: int) -> None:
    """Raise PermissionDenied unless *user* is a staffing administrator of the event."""
    if not is_staffing_admin(user, event_id):
        raise PermissionDenied


def staffing_admin(request: HttpRequest) -> CustomUser:
    """
    Return the requesting user, refusing anyone who administers no event's staffing.

    This only opens the door. The event is then one of ``managed_staffing_events``.
    """
    user = cast("CustomUser", request.user)
    if not manages_any_staffing(user):
        raise PermissionDenied
    return user


def managed_staffing_events(user: CustomUser) -> QuerySet[Event]:
    """Return the events whose staffing *user* administers."""
    events = user.visible_events()
    if user.is_superuser:
        return events
    return events.filter(pk__in=user.managed_event_ids)


def is_volunteer_for(user: CustomUser, event: Event) -> bool:
    """
    Return whether *user* may take staff roles in talks of *event*.

    Moderating its Q&A is a separate right. A deactivated account is left out.
    """
    # A deactivated account cannot log in, so it must not be given duties either.
    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    return bool(user.is_superuser or event.pk in user.volunteer_event_ids)


def _volunteer_events(user: CustomUser) -> Q:
    """Return the filter on events for the ones *user* is a volunteer of (not for superusers)."""
    return Q(pk__in=user.volunteer_event_ids)


def staffing_events(user: CustomUser) -> QuerySet[Event]:
    """
    Return the events whose staffing *user* may see: the ones they are a volunteer of.

    A superuser gets every event they can see. Anyone else gets the events they are staff for or
    whose volunteers they manage.
    """
    events = user.visible_events()
    if user.is_superuser:
        return events
    return events.filter(_volunteer_events(user))


def staffable_talks(user: CustomUser) -> TalkQuerySet:
    """Return the talks whose staffing *user* may see and act on, scoped like the events."""
    talks = Talk.objects.accessible_to(user)
    if user.is_superuser:
        return talks
    return talks.filter(event__in=staffing_events(user))


def staffable_shifts(user: CustomUser) -> QuerySet[Shift]:
    """Return the shifts whose staffing *user* may see and act on, scoped like the events."""
    return Shift.objects.filter(station__event__in=staffing_events(user))


def volunteers_of(event_id: int) -> list[CustomUser]:
    """
    Return the users who may take staff roles in one event, ordered by name.

    Superusers are always included (they have implicit access to all events), plus the users who are
    staff for this event or manage its volunteers. Deactivated accounts are left out, so they are
    neither offered for a slot nor planned by the automatic allocation.
    """
    UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
    in_scope = Q(staff_events__id=event_id) | Q(managed_events__id=event_id)
    qs = UserModel.objects.filter(Q(is_superuser=True) | in_scope, is_active=True)
    return list(qs.order_by("display_name", "email").distinct())


def event_volunteers(viewer: CustomUser, event_id: int | None) -> list[CustomUser]:
    """
    Return the users who may take staff roles in the given event scope, ordered by name.

    With an event, that is ``volunteers_of`` it. When no event is selected, it is the volunteers of
    any event visible to *viewer*.
    """
    if event_id:
        return volunteers_of(event_id)
    UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
    accessible = viewer.visible_events()
    in_scope = Q(staff_events__in=accessible) | Q(managed_events__in=accessible)
    qs = UserModel.objects.filter(Q(is_superuser=True) | in_scope, is_active=True)
    return list(qs.order_by("display_name", "email").distinct())
