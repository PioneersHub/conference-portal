"""
Fake volunteers for generate_fake_talks: accounts, roles, stations with shifts, and declarations.

Gives the staffing pages something to show in development. The volunteers answer the way real ones
do: most are free for part of each day, like some rooms more than others, have a favorite role, and
some ask for spots, in order, or want to sit in an audience. Some never answer at all.
"""

import random
from datetime import datetime, time
from typing import TYPE_CHECKING

from allauth.account.models import EmailAddress
from django.utils import timezone

from staffing import preferences
from staffing.duties import Duty
from staffing.models import (
    Level,
    Shift,
    ShiftRoleSlots,
    StaffRole,
    Station,
    VolunteerProfile,
    Wish,
)
from talks.models import Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from datetime import date

    from faker import Faker

    from events.models import Event


# ruff: noqa: S311
# Seeded pseudo-random fake data for development, like the rest of this package.

# Talk roles added to the event's own "Session Chair", so a talk shows more than one role.
EXTRA_ROLES = (
    ("Timekeeper", "Shows the speaker how much time is left.", True),
    ("A/V", "Checks microphones, slides, and the stream.", False),
)
# Shift roles, needed at the stations below.
SHIFT_ROLES = (
    ("Badge check", "Checks tickets and hands out badges."),
    ("Questions", "Answers questions at the desk."),
    ("T-shirts", "Hands out the T-shirts in the right sizes."),
)
# Places that are not talk rooms: name, description, opening hours, and the people per shift.
STATIONS = (
    ("Reception", "At the main entrance.", (8, 18), (("Questions", 1),)),
    ("Badge control", "Before the doors to the rooms.", (8, 18), (("Badge check", 2),)),
    ("T-shirt desk", "Next to the reception.", (9, 15), (("T-shirts", 1),)),
)
OPENS, CLOSES, SHIFT_HOURS = 8, 18, 3
SILENT_PROBABILITY = 0.2
DAY_OFF_PROBABILITY = 0.25
WISH_PROBABILITY = 0.3
ATTEND_PROBABILITY = 0.3
DAILY_LIMIT_PROBABILITY = 0.25
DAILY_LIMIT_CHOICES = (120, 180, 240)
LIKED_LEVELS = (Level.FAVORITE, Level.HAPPY, Level.HAPPY, Level.IF_NEEDED, Level.NEVER)


def create_fake_roles(event: Event) -> list[StaffRole]:
    """Add the extra talk roles and the shift roles of the stations, and return all active roles."""
    for order, (name, description, combinable) in enumerate(EXTRA_ROLES, start=1):
        StaffRole.objects.get_or_create(
            event=event,
            name=name,
            defaults={"description": description, "combinable": combinable, "order": order},
        )
    for order, (name, description) in enumerate(SHIFT_ROLES, start=10):
        StaffRole.objects.get_or_create(
            event=event,
            name=name,
            defaults={"description": description, "scope": StaffRole.Scope.SHIFTS, "order": order},
        )
    return list(StaffRole.objects.filter(event=event, is_active=True))


def _create_shifts(station: Station, days: list[date], hours: tuple[int, int]) -> list[Shift]:
    """Cut the opening *hours* of *station* on each of *days* into shifts of three hours."""
    shifts = []
    opens, closes = hours
    for day in days:
        hour = opens
        while hour < closes:
            end_hour = min(hour + SHIFT_HOURS, closes)
            shifts.append(
                Shift.objects.create(
                    station=station,
                    start=timezone.make_aware(datetime.combine(day, time(hour))),
                    end=timezone.make_aware(datetime.combine(day, time(end_hour))),
                ),
            )
            hour = end_hour
    return shifts


def create_fake_stations(event: Event, days: list[date]) -> list[Shift]:
    """
    Create the stations with their shifts on each day of the event, and return all their shifts.

    A station that exists already keeps the shifts it has.
    """
    roles = {role.name: role for role in StaffRole.objects.filter(event=event)}
    shifts: list[Shift] = []
    for order, (name, description, hours, needs) in enumerate(STATIONS):
        station, created = Station.objects.get_or_create(
            event=event,
            name=name,
            defaults={"description": description, "order": order},
        )
        if not created:
            shifts.extend(Shift.objects.filter(station=station))
            continue
        made = _create_shifts(station, days, hours)
        ShiftRoleSlots.objects.bulk_create(
            [
                ShiftRoleSlots(shift=shift, role=roles[role_name], slots=count)
                for shift in made
                for role_name, count in needs
            ],
        )
        shifts.extend(made)
    return shifts


def _free_time(profile: VolunteerProfile, days: list[date]) -> None:
    """Mark the volunteer free for a stretch of most days: the morning, the afternoon, or all."""
    for day in days:
        if random.random() < DAY_OFF_PROBABILITY:
            continue
        opens = timezone.make_aware(datetime.combine(day, time(OPENS)))
        closes = timezone.make_aware(datetime.combine(day, time(CLOSES + 1)))
        midday = timezone.make_aware(datetime.combine(day, time(13)))
        stretch = random.choice([(opens, closes), (opens, midday), (midday, closes)])
        preferences.set_day_ranges(profile, day, [stretch])


def _declare(volunteer: CustomUser, event: Event, duties: list[Duty], days: list[date]) -> None:
    """Let one volunteer answer the availability page, and ask for a few duties."""
    profile = preferences.get_or_create_profile(volunteer, event)
    if random.random() < DAILY_LIMIT_PROBABILITY:
        profile.max_minutes_per_day = random.choice(DAILY_LIMIT_CHOICES)
        profile.save(update_fields=["max_minutes_per_day", "updated_at"])
    _free_time(profile, days)

    places = {duty.place for duty in duties}
    for kind, place_id in sorted(places, key=str):
        if place_id is not None:
            preferences.set_place_level(profile, kind, place_id, random.choice(LIKED_LEVELS))
    roles = list(StaffRole.objects.filter(event=event, is_active=True))
    favorite = random.choice(roles) if roles else None
    for role in roles:
        level = Level.FAVORITE if role == favorite else random.choice(LIKED_LEVELS)
        preferences.set_role_level(profile, role, level)

    talks = [duty for duty in duties if duty.kind == "talk"]
    if duties and random.random() < WISH_PROBABILITY:
        _ask_a_few(profile, duties, roles)
    if talks and random.random() < ATTEND_PROBABILITY:
        preferences.set_wish(profile, random.choice(talks), Wish.Kind.ATTEND)


def _ask_a_few(profile: VolunteerProfile, duties: list[Duty], roles: list[StaffRole]) -> None:
    """
    Ask for one or two roles in one duty, and now and then in duties at the same time too.

    That gives the list on My duties a group of asks to put in order, as real volunteers do.
    """
    first = random.choice(duties)
    same_time = [d for d in duties if d.key != first.key and d.overlaps(first.start, first.end)]
    for duty in [first, *random.sample(same_time, min(2, len(same_time)))]:
        scope = StaffRole.Scope.TALKS if duty.kind == "talk" else StaffRole.Scope.SHIFTS
        fitting = [role for role in roles if role.scope == scope]
        for role in random.sample(fitting, min(random.randint(1, 2), len(fitting))):
            preferences.add_ask(profile, duty, role)


def _get_or_create_account(email: str, name: str) -> CustomUser:
    """
    Return the account for *email*, creating it the way every other account is created.

    ``create_user`` also stores the verified email address that the login needs. An account made
    with a plain ``get_or_create`` lacks it, and logging in with it then fails: the login tries to
    send a verification link, which this site has no page for. An account left behind like that by
    an earlier run is repaired here.
    """
    volunteer = CustomUser.objects.filter(email=email).first()
    if volunteer is None:
        volunteer = CustomUser.objects.create_user(email=email)
        volunteer.display_name = name
        volunteer.save(update_fields=["display_name"])
    EmailAddress.objects.get_or_create(
        user=volunteer,
        email=email,
        defaults={"primary": True, "verified": True},
    )
    return volunteer


def create_fake_volunteers(event: Event, fake: Faker, count: int) -> list[CustomUser]:
    """
    Create *count* volunteers who are staff for *event*, and let most of them declare availability.

    Also gives the event stations (reception, badge control, T-shirt desk) with shifts. The accounts
    are ``volunteer<n>@example.com``, so a second run reuses them instead of piling up new ones.
    """
    talks = list(
        Talk.objects.filter(event=event, room__isnull=False)
        .scheduled()
        .select_related("room", "event")
        .order_by("start_time"),
    )
    days = sorted({timezone.localtime(talk.start_time).date() for talk in talks})
    shifts = create_fake_stations(event, days)
    duties = [*(Duty(t) for t in talks), *(Duty(s) for s in shifts)]

    volunteers = []
    for number in range(1, count + 1):
        volunteer = _get_or_create_account(f"volunteer{number}@example.com", fake.name()[:100])
        volunteer.events.add(event)
        volunteer.staff_events.add(event)
        volunteers.append(volunteer)
        if duties and random.random() >= SILENT_PROBABILITY:
            _declare(volunteer, event, duties, days)
    return volunteers
