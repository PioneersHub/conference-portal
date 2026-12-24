"""
Ask the ticket API again about people who are members of an event because of their ticket.

One successful check is normally enough: whoever has access keeps it, and the API is not asked
again. An organizer can switch on ``Event.recheck_tickets`` for an event whose tickets are often
cancelled or passed on. Each sign-in then asks again, and access ends with the ticket.

This runs after the sign-in, not while somebody only types an address. Otherwise strangers could
make the portal call the API for other people, and the longer wait would tell that an address has a
ticket.
"""

from datetime import timedelta
from typing import TYPE_CHECKING

import structlog
from allauth.account.models import EmailAddress
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from events.models import Event
from users.models import EventAccessGrant


if TYPE_CHECKING:
    from collections.abc import Callable

    from users.models import CustomUser


logger = structlog.get_logger(__name__)


def _events_to_check(user: CustomUser) -> list[Event]:
    """
    Return the events whose access *user* can lose.

    Only access that came from a ticket. What an administrator, a Discord role or a merged account
    gave does not depend on the ticket API. People with a right at the event are part of its team:
    an administrator may have given them that right by hand, so an administrator takes it away.
    """
    # Access younger than a sign-in code came with this very sign-in, from an answer of the API just
    # now. A public event is open to everyone, so there is no access to take back.
    just_checked = timezone.now() - timedelta(seconds=settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT)
    events = Event.objects.filter(
        is_active=True,
        recheck_tickets=True,
        users=user,
        access_grants__user=user,
        access_grants__source=EventAccessGrant.Source.TICKET,
        access_grants__created_at__lt=just_checked,
    ).exclude(visibility=Event.Visibility.PUBLIC)
    return [event for event in events if event.pk not in user.team_event_ids]


def proven_addresses(user: CustomUser) -> list[str]:
    """Return every proven address of *user*: the ticket can be on an older one."""
    verified = EmailAddress.objects.filter(user=user, verified=True).values_list("email", flat=True)
    return sorted({user.email.lower(), *(email.lower() for email in verified)})


def _take_back(user: CustomUser, event: Event) -> None:
    """Remove the access and the ticket, which somebody else may hold by now."""
    with transaction.atomic():
        user.events.remove(event)
        EventAccessGrant.objects.filter(user=user, event=event).delete()
        user.tickets.filter(event=event).delete()
    logger.warning("Took back access: no valid ticket", user_pk=user.pk, event_slug=event.slug)


def recheck_tickets(user: CustomUser, ask: Callable[[str, Event], bool | None]) -> list[Event]:
    """
    Take back access of *user* where the ticket API no longer knows a ticket; return those events.

    Asks about all such events, not only the one picked on the form. Otherwise people could pick
    another event to sign in, and keep the access.

    ``ask`` returns None when the API gave no clear answer. That changes nothing: nobody loses
    access because the API is down.
    """
    if user.is_superuser or not user.is_active:
        return []
    lost = []
    for event in _events_to_check(user):
        # ``all`` stops at the first address that has a ticket, or that got no clear answer.
        if all(ask(address, event) is False for address in proven_addresses(user)):
            _take_back(user, event)
            lost.append(event)
    return lost
