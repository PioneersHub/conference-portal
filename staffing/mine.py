"""
What one volunteer has going on: their duties, their asks, and the talks they will watch.

This is what the "My duties" page shows. The day grid shows the same facts from the other side: who
is where.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from django.utils import timezone

from . import preferences, services, swaps
from .access import is_staffing_admin, manages_any_staffing, staffing_events
from .duties import Duty, HeldDuty, duty_of, held_duties
from .models import Ask, Availability, SwapOffer, Wish


if TYPE_CHECKING:
    from datetime import date

    from django.db.models import QuerySet

    from events.models import Event
    from users.models import CustomUser

    from .models import Assignment


@dataclass(frozen=True)
class MyDuty:
    """One of the viewer's own duties with all their roles in it, for their list."""

    held: HeldDuty
    # The open swap offers for these roles, by assignment id.
    offers: dict[int, SwapOffer] = field(default_factory=dict)

    @property
    def duty(self) -> Duty:
        """Return the talk or shift."""
        return self.held.duty

    @property
    def assignments(self) -> tuple[Assignment, ...]:
        """Return the viewer's assignments in the duty, one per role."""
        return self.held.assignments

    @property
    def flagged(self) -> bool:
        """Return whether the duty is outside the free time the viewer gave."""
        return any(assignment.flag for assignment in self.assignments)

    @property
    def offered(self) -> list[tuple[Assignment, SwapOffer]]:
        """Return the roles that are offered for swap, each with its offer."""
        return [(a, self.offers[a.pk]) for a in self.assignments if a.pk in self.offers]

    @property
    def not_offered(self) -> list[Assignment]:
        """Return the roles that can still be offered for swap."""
        return [a for a in self.assignments if a.pk not in self.offers]


def _events_of(user: CustomUser, event_id: int | None) -> QuerySet[Event]:
    """Return the events *user* staffs, narrowed to one when the page is filtered."""
    events = staffing_events(user)
    return events.filter(pk=event_id) if event_id else events


def my_duties(user: CustomUser, event_id: int | None) -> list[MyDuty]:
    """
    Return the viewer's duties that have not ended, in time order.

    Without hidden talks. The emails leave those out as well, and nothing on the page would work for
    a talk the viewer cannot open.
    """
    now = timezone.now()
    held = held_duties(services.assignments_of(user, event_id).exclude(talk__hide=True))
    upcoming = [item for item in held if item.duty.end > now]
    offers = swaps.open_swap_by_assignment([a.pk for item in upcoming for a in item.assignments])
    return [MyDuty(item, offers) for item in upcoming]


@dataclass(frozen=True)
class MyAsk:
    """One of the viewer's asks, with its number in their list for the day."""

    ask: Ask
    duty: Duty
    number: int
    # Whether they already hold this very role in this duty.
    granted: bool = False
    # The numbers of the other asks of the day that overlap this one.
    overlaps: tuple[int, ...] = ()
    # Whether the duty falls outside the free time the viewer gave, if they gave any. The ask counts
    # anyway.
    outside_free_time: bool = False


@dataclass(frozen=True)
class AskDay:
    """The viewer's asks of one day at one event, most wanted first."""

    asks: list[MyAsk]
    # The event's name, shown only when the lists cover more than one event: two events can share
    # a date, and each keeps its own list.
    event_name: str = ""

    @property
    def day(self) -> date:
        """Return the day the asks are on."""
        return timezone.localtime(self.asks[0].duty.start).date()


def my_asks(
    user: CustomUser,
    event_id: int | None,
    held: set[tuple[tuple[str, int], int]],
) -> list[AskDay]:
    """
    Return the viewer's asks, one list per day that has not ended, in date order.

    Each ask names the asks of its day that overlap it, since only one of those can be granted and
    the order decides which. An ask for a role the viewer already holds there (*held* holds (duty
    key, role id) pairs) stays, marked, so the numbers of the others still read right.
    """
    events = _events_of(user, event_id)
    by_profile: dict[int, list[Ask]] = defaultdict(list)
    asked = preferences.listed_asks().filter(profile__user=user, profile__event__in=events)
    for ask in asked.select_related("profile__event"):
        by_profile[ask.profile_id].append(ask)
    now = timezone.now()
    free = preferences.ranges_of(by_profile)
    days = []
    for profile_id, asks in by_profile.items():
        given = free.get(profile_id, [])
        for day_asks in preferences.ask_days(asks):
            items = []
            for index, ask in enumerate(day_asks):
                duty = duty_of(ask)  # type: ignore[arg-type]
                items.append(
                    MyAsk(
                        ask,
                        duty,
                        index + 1,
                        (duty.key, ask.role_id) in held,
                        tuple(preferences.overlapping_places(day_asks, index)),
                        bool(given) and not preferences.covers(given, duty.start, duty.end),
                    ),
                )
            if any(item.duty.end > now for item in items):
                days.append(AskDay(items, day_asks[0].profile.event.name))
    if len({day.event_name for day in days}) <= 1:
        days = [AskDay(day.asks) for day in days]
    return sorted(days, key=lambda day: (day.day, day.event_name))


def my_audience(user: CustomUser, event_id: int | None) -> list[tuple[Wish, Duty]]:
    """Return the talks the viewer will watch from the audience that have not ended."""
    events = _events_of(user, event_id)
    found = Wish.objects.filter(
        profile__user=user,
        profile__event__in=events,
        kind=Wish.Kind.ATTEND,
        talk__hide=False,
    ).select_related("talk__room", "talk__event")
    now = timezone.now()
    plans = [(wish, duty_of(wish)) for wish in found]  # type: ignore[arg-type]
    return sorted(
        ((wish, duty) for wish, duty in plans if duty.end > now),
        key=lambda plan: (plan[1].start, plan[1].place_name),
    )


def _gave_free_times(user: CustomUser, event_id: int | None) -> bool:
    """
    Return whether *user* said when they are free, at any event the page covers.

    Not whether they have a profile: asking for one talk creates that too, and says nothing about
    when else they could help.
    """
    events = _events_of(user, event_id)
    return Availability.objects.filter(profile__user=user, profile__event__in=events).exists()


def my_context(user: CustomUser, event_id: int | None) -> dict[str, Any]:
    """Return everything the list on the "My duties" page shows."""
    duties = my_duties(user, event_id)
    held: set[tuple[tuple[str, int], int]] = {
        (item.duty.key, a.role_id) for item in duties for a in item.assignments
    }
    return {
        "my_duties": duties,
        "my_ask_days": my_asks(user, event_id, held),
        "open_now": services.open_now(user, event_id),
        "open_swaps": swaps.open_swaps_for(user, event_id),
        "my_audience": my_audience(user, event_id),
        "gave_free_times": _gave_free_times(user, event_id),
        "is_admin": is_staffing_admin(user, event_id) if event_id else manages_any_staffing(user),
    }
