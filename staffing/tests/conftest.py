"""Shared fixtures for the staffing tests."""

from datetime import timedelta
from typing import TYPE_CHECKING, Protocol

import pytest
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing import preferences
from staffing.duties import Duty
from staffing.models import Assignment, Shift, ShiftRoleSlots, StaffRole, Station
from staffing.tests._helpers import ShiftFactory, TalkFactory, morning
from talks.models import Room, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_django import Settings

    from staffing.models import VolunteerProfile


class Declare(Protocol):
    """Signature of the ``declare`` fixture."""

    def __call__(self, user: CustomUser, *duties: Talk | Shift) -> VolunteerProfile:
        """Mark the user free for the time of each talk or shift and return their profile."""
        ...  # pragma: no cover


@pytest.fixture(autouse=True)
def _allocation_runs_inline(settings: Settings) -> None:
    """
    Compute allocation runs inside the request instead of in a background thread.

    A test runs in a transaction that a second thread, with its own connection, cannot see.
    """
    settings.TASKS = {
        "default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"},
    }


@pytest.fixture(autouse=True)
def _before_the_talks(request: pytest.FixtureRequest) -> None:
    """Start every staffing test before the talks that ``make_talk`` puts at 10:00."""
    request.getfixturevalue("early_in_the_day")


# Talks and rooms are event-scoped and access is gated on event membership, so every fixture shares
# one active event and the volunteers join it.
@pytest.fixture
def event() -> Event:
    """Return the single active event the staffing fixtures share."""
    return Event.objects.create(slug="staffing", name="Staffing", year=2099)


@pytest.fixture
def chair_role(event: Event) -> StaffRole:
    """Return the "Session Chair" role that every new event gets."""
    return StaffRole.objects.get(event=event, name="Session Chair")


@pytest.fixture
def timekeeper_role(event: Event) -> StaffRole:
    """Add a second role, with one slot per talk, to the shared event."""
    return StaffRole.objects.create(event=event, name="Timekeeper", order=1)


@pytest.fixture
def moderator(event: Event) -> CustomUser:
    """Create a volunteer: staff for the shared event, with access to it."""
    user = baker.make(CustomUser, email="mod@example.com")
    user.events.add(event)
    user.staff_events.add(event)
    return user


@pytest.fixture
def other_moderator(event: Event) -> CustomUser:
    """Create a second volunteer with access to the shared event."""
    user = baker.make(CustomUser, email="mod2@example.com")
    user.events.add(event)
    user.staff_events.add(event)
    return user


@pytest.fixture
def admin_user(event: Event) -> CustomUser:
    """Create a superuser with access to the shared event."""
    user = CustomUser.objects.create_superuser(
        email="admin@example.com",
        password="staffing-grid-2099!",
    )
    user.events.add(event)
    return user


@pytest.fixture
def regular_user(event: Event) -> CustomUser:
    """Create an attendee, who is not a volunteer, with access to the shared event."""
    user = baker.make(CustomUser, email="user@example.com", is_staff=False)
    user.events.add(event)
    return user


@pytest.fixture
def room(event: Event) -> Room:
    """Create a room in the shared event."""
    return baker.make(Room, name="Main Hall", event=event)


@pytest.fixture
def other_room(event: Event) -> Room:
    """Create a second room in the shared event."""
    return baker.make(Room, name="Side Room", event=event)


@pytest.fixture
def make_talk(event: Event, room: Room) -> TalkFactory:
    """Return a factory for talks in the shared event, placed relative to 10:00."""

    def _make(
        title: str = "A talk",
        *,
        room: Room | None = room,
        offset: int = 0,
        minutes: int = 30,
    ) -> Talk:
        return baker.make(
            Talk,
            title=title,
            room=room,
            event=event,
            start_time=morning() + timedelta(minutes=offset),
            duration=timedelta(minutes=minutes),
        )

    return _make


@pytest.fixture
def talk(make_talk: TalkFactory) -> Talk:
    """Create a single talk at 10:00 in the main hall."""
    return make_talk("Staffing Test Talk")


@pytest.fixture
def station(event: Event) -> Station:
    """Return the reception of the shared event."""
    return Station.objects.create(event=event, name="Reception")


@pytest.fixture
def badge_role(event: Event) -> StaffRole:
    """Add a shift role to the shared event."""
    return StaffRole.objects.create(event=event, name="Badge check", scope=StaffRole.Scope.SHIFTS)


@pytest.fixture
def make_shift(station: Station, badge_role: StaffRole) -> ShiftFactory:
    """Return a factory for reception shifts, placed relative to 10:00, needing badge checkers."""

    def _make(*, offset: int = 0, minutes: int = 180, slots: int = 1) -> Shift:
        start = morning() + timedelta(minutes=offset)
        shift = Shift.objects.create(
            station=station,
            start=start,
            end=start + timedelta(minutes=minutes),
        )
        ShiftRoleSlots.objects.create(shift=shift, role=badge_role, slots=slots)
        return shift

    return _make


@pytest.fixture
def put(chair_role: StaffRole) -> Callable[..., Assignment]:
    """Return a helper that assigns a user directly: to a talk (as chair by default) or a shift."""

    def _put(
        user: CustomUser,
        duty: Talk | Shift,
        role: StaffRole | None = None,
        *,
        slot_index: int = 0,
        source: str = Assignment.Source.MANUAL,
    ) -> Assignment:
        if isinstance(duty, Shift):
            role = role or ShiftRoleSlots.objects.filter(shift=duty).first().role  # type: ignore[union-attr]
            return Assignment.objects.create(
                shift=duty,
                role=role,
                slot_index=slot_index,
                user=user,
                source=source,
            )
        return Assignment.objects.create(
            talk=duty,
            role=role or chair_role,
            slot_index=slot_index,
            user=user,
            source=source,
        )

    return _put


@pytest.fixture
def declare(event: Event) -> Declare:
    """Return a helper that marks a volunteer free for the time of some talks or shifts."""

    def _declare(user: CustomUser, *duties: Talk | Shift) -> VolunteerProfile:
        profile = preferences.get_or_create_profile(user, event)
        ranges = list(preferences.ranges_of([profile.pk]).get(profile.pk, []))
        ranges += [(Duty(d).start, Duty(d).end) for d in duties]
        days = {timezone.localtime(start).date() for start, _end in ranges}
        for day in days:
            preferences.set_day_ranges(profile, day, ranges)
        return profile

    return _declare
