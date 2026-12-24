"""
Turns the Discord roles someone holds into rights.

Which role gives what at an event is set in the table on the event's admin page. The roles in
``DISCORD_ADMIN_ROLES`` make someone a superuser.
"""

from typing import TYPE_CHECKING

import structlog
from django.contrib.auth import get_user_model
from django.db import transaction

from events.models import DiscordRoleRights, Event

from .models import RIGHT_RELATIONS, DiscordRightGrant, EventAccessGrant, grant_event_access


if TYPE_CHECKING:
    from .models import CustomUser


logger = structlog.get_logger(__name__)

#: What an admin role switches on.
_ADMIN_FLAGS = ("is_superuser", "is_staff")

# One right at one event: (event id, right).
type Right = tuple[int, str]


def _wanted(role_names: set[str]) -> set[Right]:
    """Return the rights these roles give, at the active events."""
    rows = DiscordRoleRights.objects.filter(role__in=role_names, event__is_active=True)
    return {(row.event_id, right) for row in rows for right in row.rights()}


@transaction.atomic
def sync_discord_rights(user: CustomUser, role_names: set[str]) -> None:
    """
    Give *user* the rights of the Discord roles they hold now, and take back those of lost roles.

    Only what changed since the last Discord login is touched. So a right given by hand is never
    taken away here, and one an administrator removed does not return at every login. Rights at an
    event that is over (inactive) stay as they are.
    """
    # Two logins at once would both see the same difference. Not ``type(user)``: when a signed-in
    # user connects Discord, this is ``request.user``, a lazy wrapper whose class has no manager.
    get_user_model().objects.select_for_update().filter(pk=user.pk).first()
    grants = DiscordRightGrant.objects.filter(user=user, event__is_active=True)
    known: set[Right] = set(grants.values_list("event_id", "right"))
    wanted = _wanted(role_names)
    if known == wanted:
        return

    events = Event.objects.in_bulk({event_id for event_id, _right in known ^ wanted})
    gained = [
        f"{events[event_id].slug}:{right}"
        for event_id, right in sorted(wanted - known)
        if _give(user, events[event_id], right)
    ]
    lost = [
        f"{events[grant.event_id].slug}:{grant.right}"
        for grant in grants.order_by("event_id", "right")
        if (grant.event_id, grant.right) not in wanted and _take_back(user, grant)
    ]
    user.forget_event_rights()
    logger.info("Synced event rights with Discord roles", user_pk=user.pk, gained=gained, lost=lost)


def _give(user: CustomUser, event: Event, right: str) -> bool:
    """Give *user* the right unless they have it, and return whether that was needed."""
    relation = getattr(user, RIGHT_RELATIONS[right])
    is_new = not relation.filter(pk=event.pk).exists()
    if is_new:
        # The right is of no use at an event they cannot open.
        grant_event_access(user, event, EventAccessGrant.Source.DISCORD_ROLE)
        relation.add(event)
    DiscordRightGrant.objects.create(user=user, event=event, right=right, was_given=is_new)
    return is_new


def _take_back(user: CustomUser, grant: DiscordRightGrant) -> bool:
    """
    Forget the grant and remove its right, unless they had that before.

    Return if it went.
    """
    if grant.was_given:
        getattr(user, RIGHT_RELATIONS[grant.right]).remove(grant.event_id)
    grant.delete()
    return grant.was_given


def give_admin_flags(user: CustomUser) -> None:
    """Switch the admin flags on, and remember which of them were off before."""
    given = [flag for flag in _ADMIN_FLAGS if not getattr(user, flag)]
    if given:
        user.discord_admin_flags = sorted({*user.discord_admin_flags, *given})
        _set_admin_flags(user, given, value=True)


def take_back_admin_flags(user: CustomUser) -> None:
    """
    Switch off the admin flags that a Discord role switched on.

    Flags set by hand stay, and so do those from before the origin was recorded.
    """
    given, user.discord_admin_flags = user.discord_admin_flags, []
    if given:
        _set_admin_flags(user, given, value=False)


def _set_admin_flags(user: CustomUser, flags: list[str], *, value: bool) -> None:
    for flag in flags:
        setattr(user, flag, value)
    user.save(update_fields=[*flags, "discord_admin_flags"])
    logger.info("Changed admin flags by Discord role", user_pk=user.pk, flags=flags, value=value)
