"""
What volunteers declared, and what it means for one duty.

A volunteer answers three separate questions, plus exceptions:

- When are you free? Time ranges, per day (``Availability``).
- Where would you like to be? A level per room and per station (``PlacePreference``).
- What would you like to do? A level per role (``RolePreference``).
- About one talk or shift (``Wish``): a plan to sit in a talk's audience. Older answers may hold a
  level for the duty itself, from a menu the cards no longer have. It still counts ("Never" rules
  the duty out) until the volunteer takes it back.
- Asks (``Ask``): a role in a talk or shift the volunteer would like to fill. The volunteer puts
  the asks of each day in order; the order decides between asks that overlap, since only one of
  those can be granted.

``declarations`` reads all of it back for a batch of volunteers and duties in a handful of queries.
The interval helpers are plain functions on plain values, so the rules for joining time ranges can
be tested without a database.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .duties import Duty, duty_of, overlapping, with_duty
from .models import (
    Ask,
    Assignment,
    Availability,
    Level,
    PlacePreference,
    RolePreference,
    VolunteerProfile,
    Wish,
)


if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date

    from django.db.models import QuerySet

    from events.models import Event
    from users.models import CustomUser

    from .models import StaffRole


Range = tuple[datetime, datetime]
Place = tuple[str, int | None]
# Per (profile id, duty key): the volunteer's asks there, as (role id, choice, place in the list).
AskChoices = dict[tuple[int, tuple[str, int]], list[tuple[int, int, int]]]


# --------------------------------------------------------------------------------------------------
# Intervals
# --------------------------------------------------------------------------------------------------
def merge(ranges: Iterable[Range]) -> list[Range]:
    """Return *ranges* sorted, with overlapping and touching ranges joined into one."""
    merged: list[Range] = []
    for start, end in sorted(r for r in ranges if r[0] < r[1]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def covers(ranges: Iterable[Range], start: datetime, end: datetime) -> bool:
    """
    Return whether *ranges* together cover the whole time from *start* to *end*.

    The edges are strict: someone free until 17:00 is not free for a duty that ends at 17:05.
    """
    return any(r_start <= start and end <= r_end for r_start, r_end in merge(ranges))


def overlaps_any(ranges: Iterable[Range], start: datetime, end: datetime) -> bool:
    """Return whether any of *ranges* shares time with the stretch from *start* to *end*."""
    return any(r_start < end and start < r_end for r_start, r_end in ranges)


def day_bounds(day: date) -> Range:
    """Return the start and end of a calendar day in the site's time zone."""
    start = timezone.make_aware(datetime.combine(day, time.min))
    return start, start + timedelta(days=1)


# --------------------------------------------------------------------------------------------------
# Profiles
# --------------------------------------------------------------------------------------------------
def get_profile(user: CustomUser, event: Event) -> VolunteerProfile | None:
    """Return the volunteer's profile for *event*, or None when they never declared anything."""
    return VolunteerProfile.objects.filter(user=user, event=event).first()


def get_or_create_profile(user: CustomUser, event: Event) -> VolunteerProfile:
    """
    Return the volunteer's profile for *event*, creating it and stamping the submission time.

    Called only when the volunteer declares something, so ``submitted_at`` is the moment of their
    first declaration. The automatic allocation uses it to break ties in favor of whoever answered
    first.
    """
    profile, _created = VolunteerProfile.objects.get_or_create(
        user=user,
        event=event,
        defaults={"submitted_at": timezone.now()},
    )
    if profile.submitted_at is None:
        profile.submitted_at = timezone.now()
        profile.save(update_fields=["submitted_at", "updated_at"])
    return profile


# --------------------------------------------------------------------------------------------------
# Free time
# --------------------------------------------------------------------------------------------------
def ranges_of(profile_ids: Iterable[int]) -> dict[int, list[Range]]:
    """Return the free time of each profile, merged and in order."""
    found: dict[int, list[Range]] = defaultdict(list)
    for profile_id, start, end in Availability.objects.filter(
        profile_id__in=list(profile_ids),
    ).values_list("profile_id", "start", "end"):
        found[profile_id].append((start, end))
    return {profile_id: merge(ranges) for profile_id, ranges in found.items()}


def day_ranges(profile: VolunteerProfile | None, day: date) -> list[Range]:
    """
    Return the volunteer's free time that starts on *day*, joined where it touches.

    A range belongs to the day it starts on and may run past midnight, because a talk that starts in
    the evening can end the next day.
    """
    if profile is None:
        return []
    day_start, day_end = day_bounds(day)
    return merge(
        Availability.objects.filter(
            profile=profile,
            start__gte=day_start,
            start__lt=day_end,
        ).values_list("start", "end"),
    )


def set_day_ranges(profile: VolunteerProfile, day: date, ranges: Iterable[Range]) -> list[Range]:
    """
    Replace the volunteer's free time that starts on *day*, and return what was stored.

    Only ranges that start on *day* are kept; they may end the next day. They are joined where they
    touch or overlap. Free time that starts on other days is left alone.
    """
    day_start, day_end = day_bounds(day)
    stored = merge((start, end) for start, end in ranges if day_start <= start < day_end)
    Availability.objects.filter(profile=profile, start__gte=day_start, start__lt=day_end).delete()
    Availability.objects.bulk_create(
        [Availability(profile=profile, start=start, end=end) for start, end in stored],
    )
    return stored


# --------------------------------------------------------------------------------------------------
# Where and what: levels
# --------------------------------------------------------------------------------------------------
def place_levels(profile_ids: Iterable[int]) -> dict[tuple[int, Place], int]:
    """
    Return the level of each place each profile set.

    Places without one are "Happy to".
    """
    result: dict[tuple[int, Place], int] = {}
    for profile_id, room_id, station_id, level in PlacePreference.objects.filter(
        profile_id__in=list(profile_ids),
    ).values_list("profile_id", "room_id", "station_id", "level"):
        place: Place = ("room", room_id) if room_id else ("station", station_id)
        result[profile_id, place] = level
    return result


def role_levels(profile_ids: Iterable[int]) -> dict[tuple[int, int], int]:
    """
    Return the level of each role each profile set.

    Roles without one are "Happy to".
    """
    return {
        (profile_id, role_id): level
        for profile_id, role_id, level in RolePreference.objects.filter(
            profile_id__in=list(profile_ids),
        ).values_list("profile_id", "role_id", "level")
    }


def set_place_level(profile: VolunteerProfile, kind: str, place_id: int, level: int) -> None:
    """Store how much the volunteer likes one room (*kind* "room") or station ("station")."""
    if kind == "room":
        PlacePreference.objects.update_or_create(
            profile=profile,
            room_id=place_id,
            defaults={"level": level},
        )
    else:
        PlacePreference.objects.update_or_create(
            profile=profile,
            station_id=place_id,
            defaults={"level": level},
        )


def set_role_level(profile: VolunteerProfile, role: StaffRole, level: int) -> None:
    """Store how much the volunteer likes one role."""
    RolePreference.objects.update_or_create(profile=profile, role=role, defaults={"level": level})


# --------------------------------------------------------------------------------------------------
# Answers for one duty: a level, an audience plan, or "declined"
# --------------------------------------------------------------------------------------------------
def _wish_of(profile: VolunteerProfile, duty: Duty) -> Wish:
    """Return the volunteer's row for *duty*, or a new unsaved one."""
    found = Wish.objects.filter(profile=profile, **duty.filter()).first()  # type: ignore[misc]
    return found or Wish(profile=profile, talk=duty.talk, shift=duty.shift)


def _keep(wish: Wish) -> None:
    """
    Save *wish*, or delete it when it no longer says anything.

    A new row goes through ``update_or_create``: a double click sends two requests that both found
    no row, and the second plain insert failed the unique constraint with a 500.
    """
    if wish.kind or wish.level is not None:
        if wish.pk is None:
            Wish.objects.update_or_create(
                profile=wish.profile,
                talk=wish.talk,
                shift=wish.shift,
                defaults={"kind": wish.kind, "level": wish.level},
            )
        else:
            wish.save()
    elif wish.pk:
        wish.delete()


def set_wish(profile: VolunteerProfile, duty: Duty, kind: str | None) -> list[Duty]:
    """
    Record that the volunteer will sit in a talk's audience or could not do *duty*, or clear it.

    Returns the duties whose asks this took back. Nobody can sit in the audience of one talk and
    help at the same time, so attending takes back every ask that overlaps the talk, the talk's own
    included. Having declined a duty takes back the asks for it. The level the volunteer gave the
    duty stays, except that nobody gives a level to a talk they only watch.
    """
    wish = _wish_of(profile, duty)
    replaced: list[Duty] = []
    if kind == Wish.Kind.ATTEND:
        replaced = _take_back_asks(profile, overlapping(duty.start, duty.end))
        wish.level = None
    elif kind == Wish.Kind.DECLINED:
        _take_back_asks(profile, Q(**duty.filter()))
    wish.kind = kind or ""
    _keep(wish)
    return replaced


def clear_answer(profile: VolunteerProfile, duty: Duty) -> None:
    """
    Drop a plan to sit in the audience of *duty*, and the level it was given, if any.

    The level of its room or station then counts again. Having declined the duty is no answer they
    chose here, so it stays.
    """
    wish = _wish_of(profile, duty)
    if wish.kind == Wish.Kind.ATTEND:
        wish.kind = ""
    wish.level = None
    _keep(wish)


def rated_duties(profile: VolunteerProfile) -> list[tuple[Wish, Duty]]:
    """
    Return the coming talks and shifts the volunteer gave a level of their own, in time order.

    The cards on the grid used to have a menu for that. The levels still count in every plan, so the
    volunteer has to be able to see them and take them back.
    """
    wishes = (
        Wish.objects.filter(profile=profile, level__isnull=False)
        .exclude(talk__hide=True)
        .select_related("talk__room", "talk__event", "shift__station__event")
    )
    rated = [(wish, duty_of(wish)) for wish in wishes]  # type: ignore[arg-type]
    now = timezone.now()
    return sorted(
        ((wish, duty) for wish, duty in rated if duty.end > now),
        key=lambda item: (item[1].start, item[1].place_name),
    )


def note_declined(user: CustomUser, duty: Duty, role_ids: Iterable[int] = ()) -> None:
    """
    Remember that *user* could not do *duty*, so the allocation does not put them back.

    Written after a volunteer gave a spot up or swapped it away. Without it, a later automatic run
    could assign the same duty to the same person. Someone who keeps another role in the duty did
    not decline it: only their asks for *role_ids*, the roles they gave away, are taken back.
    """
    profile = get_or_create_profile(user, duty.event)
    if Assignment.objects.filter(user=user, **duty.filter()).exists():
        _take_back_asks(profile, Q(role_id__in=list(role_ids), **duty.filter()))
        return
    set_wish(profile, duty, Wish.Kind.DECLINED)


def forget_declined(user: CustomUser, duty: Duty) -> None:
    """
    Drop an old "declined" for *duty*, now that *user* chose to do it after all.

    Written when a volunteer takes a spot themselves or accepts a swap.
    """
    profile = get_profile(user, duty.event)
    if profile is not None:
        set_wish(profile, duty, None)


def attended_times(profile_ids: Iterable[int]) -> dict[int, list[Range]]:
    """Return the time of every talk each volunteer reserved to sit in the audience of."""
    found: dict[int, list[Range]] = defaultdict(list)
    for wish in Wish.objects.filter(
        profile_id__in=list(profile_ids),
        kind=Wish.Kind.ATTEND,
    ).select_related("talk"):
        talk = wish.talk
        if talk is not None:
            found[wish.profile_id].append((talk.start_time, talk.start_time + talk.duration))
    return found


# --------------------------------------------------------------------------------------------------
# Asks, and their order
# --------------------------------------------------------------------------------------------------
_ASK_DUTY = ("role", "talk__room", "talk__event", "shift__station__event")


def ask_days(asks: Iterable[Ask]) -> list[list[Ask]]:
    """
    Group one volunteer's asks by day, each day in the volunteer's order, the days in date order.

    The order is one list per day, most wanted first. It only decides between asks that overlap,
    because only one of those can be granted; see ``competing_choice``.
    """
    by_day: dict[date, list[Ask]] = defaultdict(list)
    for ask in asks:
        by_day[timezone.localtime(duty_of(ask).start).date()].append(ask)  # type: ignore[arg-type]
    return [
        sorted(day_asks, key=lambda a: (a.rank, a.created_at, a.pk))
        for _day, day_asks in sorted(by_day.items())
    ]


def overlapping_places(day_asks: list[Ask], index: int) -> list[int]:
    """Return the places (1 for the first) of the other asks of the day that overlap one ask."""
    duty = duty_of(day_asks[index])  # type: ignore[arg-type]
    return [
        place
        for place, other in enumerate(day_asks, start=1)
        if place != index + 1 and duty_of(other).overlaps(duty.start, duty.end)  # type: ignore[arg-type]
    ]


def competing_choice(day_asks: list[Ask], index: int) -> int:
    """
    Return which choice one ask is among the asks it competes with: 1 when none above overlaps it.

    An ask at 15:00 is a first choice when the asks the volunteer put above it are all in the
    morning, however far down the day's list it is.
    """
    return 1 + sum(1 for place in overlapping_places(day_asks, index) if place <= index)


def listed_asks() -> QuerySet[Ask]:
    """
    Return the asks that count and have a number, with what ``duty_of`` and the role names need.

    Not those for a hidden talk: volunteers cannot see it and no plan fills it. Such an ask keeps
    its row and its rank, and is back in its place once the talk is shown again.
    """
    return Ask.objects.exclude(talk__hide=True).select_related(*_ASK_DUTY)


def _renumber(profile: VolunteerProfile) -> list[list[Ask]]:
    """Give the asks of each day the ranks 1, 2, 3 in their order, and return the days."""
    days = ask_days(listed_asks().filter(profile=profile))
    for day_asks in days:
        for rank, ask in enumerate(day_asks, start=1):
            if ask.rank != rank:
                ask.rank = rank
                ask.save(update_fields=["rank"])
    return days


def _take_back_asks(profile: VolunteerProfile, where: Q) -> list[Duty]:
    """Delete the volunteer's asks that match *where*, and return their duties, once each."""
    found = Ask.objects.filter(profile=profile).filter(where).select_related(*_ASK_DUTY)
    duties = {duty_of(ask).key: duty_of(ask) for ask in found}  # type: ignore[arg-type]
    if duties:
        found.delete()
        _renumber(profile)
    return list(duties.values())


def add_ask(profile: VolunteerProfile, duty: Duty, role: StaffRole) -> list[Duty]:
    """
    Ask for *role* in *duty*, as the volunteer's last ask that day, and return what it replaced.

    An ask means the volunteer would help here, so it lifts a "Never" or a "declined" on the duty
    and takes back plans to sit in an audience at the same time, which it returns. Asking twice
    changes nothing.
    """
    if Ask.objects.filter(profile=profile, role=role, **duty.filter()).exists():  # type: ignore[misc]
        return []
    attending = (
        Wish.objects.filter(profile=profile, kind=Wish.Kind.ATTEND)
        .filter(overlapping(duty.start, duty.end))
        .select_related("talk__room", "talk__event")
    )
    replaced = [duty_of(wish) for wish in attending if duty_of(wish).key != duty.key]  # type: ignore[arg-type]
    for wish in attending:
        wish.kind = ""
        _keep(wish)
    wish = _wish_of(profile, duty)
    # Asking again after giving the spot up means the old "declined" no longer holds, as in
    # ``services.take``. Left in place, it kept the volunteer out of every automatic allocation for
    # this duty while their ask showed as waiting, and they never appeared as a lost ask either.
    lifted = False
    if wish.level == Level.NEVER:
        wish.level, lifted = None, True
    if wish.kind == Wish.Kind.DECLINED:
        wish.kind, lifted = "", True
    if lifted:
        _keep(wish)
    # Last of its day: the renumbering below closes the gap. In a savepoint, because a double click
    # sends two requests that both passed the check above, and the second insert fails the unique
    # constraint. That one changes nothing: the first request recorded the same ask.
    try:
        with transaction.atomic():
            Ask.objects.create(
                profile=profile, talk=duty.talk, shift=duty.shift, role=role, rank=999
            )
    except IntegrityError:
        return []
    _renumber(profile)
    return replaced


def take_back_ask(profile: VolunteerProfile, duty: Duty, role: StaffRole) -> bool:
    """Take back the ask for *role* in *duty*, and return whether there was one."""
    return bool(_take_back_asks(profile, Q(role=role, **duty.filter())))


def move_ask(profile: VolunteerProfile, ask_id: int, step: int) -> bool:
    """
    Move one of the volunteer's asks *step* places within its day (-1 earlier, 1 later).

    Returns whether it moved. The first ask cannot move earlier, nor the last one later.
    """
    for day_asks in _renumber(profile):
        ids = [ask.pk for ask in day_asks]
        if ask_id not in ids:
            continue
        here = ids.index(ask_id)
        there = here + step
        if not 0 <= there < len(day_asks):
            return False
        mine, other = day_asks[here], day_asks[there]
        mine.rank, other.rank = other.rank, mine.rank
        Ask.objects.bulk_update([mine, other], ["rank"])
        return True
    return False


def choices_of(profile_ids: Iterable[int]) -> AskChoices:
    """
    Return each volunteer's asks per duty, as (role id, choice, place).

    The place is the ask's number in the volunteer's list for the day, as they see it. The choice is
    what the allocation uses: 1 when no ask they put above it overlaps it, 2 when one does, and so
    on. Both are counted from the times as they are now.
    """
    by_profile: dict[int, list[Ask]] = defaultdict(list)
    for ask in listed_asks().filter(profile_id__in=list(profile_ids)):
        by_profile[ask.profile_id].append(ask)
    found: AskChoices = defaultdict(list)
    for profile_id, asks in by_profile.items():
        for day_asks in ask_days(asks):
            for index, ask in enumerate(day_asks):
                key = duty_of(ask).key  # type: ignore[arg-type]
                choice = competing_choice(day_asks, index)
                found[profile_id, key].append((ask.role_id, choice, index + 1))
    return found


# --------------------------------------------------------------------------------------------------
# Reading it back, per duty
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Fit:
    """What one volunteer's declarations say about one duty."""

    # Whether their free time covers the whole duty.
    free: bool = False
    # How much they like the duty's place: a ``Level``. See ``level`` for the one that counts.
    place_level: int = Level.HAPPY
    # Their level, audience plan, or "declined" for this duty, if any.
    wish: Wish | None = None
    # Whether they will sit in the audience of a talk (this one or another) during the duty.
    attending: bool = False
    # Their asks for this duty, as (role id, choice): 1 when no ask they put above it overlaps it.
    asks: tuple[tuple[int, int], ...] = ()
    # The number of each of those asks in their list for the day, as (role id, place).
    places: tuple[tuple[int, int], ...] = ()

    @property
    def kind(self) -> str:
        """Return the wish kind, or an empty string when there is no wish."""
        return self.wish.kind if self.wish else ""

    @property
    def duty_level(self) -> int | None:
        """Return the level they gave this duty itself, or None."""
        return self.wish.level if self.wish else None

    @property
    def level(self) -> int:
        """Return how much they like this duty: its own level, else its place's."""
        return self.duty_level or self.place_level

    @property
    def wants(self) -> bool:
        """Return whether the volunteer asked for any role in this duty."""
        return bool(self.asks)

    def choice(self, role_id: int) -> int | None:
        """Return the choice number of their ask for *role_id* here, or None without one."""
        return dict(self.asks).get(role_id)

    def place(self, role_id: int) -> int | None:
        """Return the number of their ask for *role_id* in their list for the day, or None."""
        return dict(self.places).get(role_id)

    @property
    def is_candidate(self) -> bool:
        """
        Return whether the automatic allocation may put the volunteer in this duty at all.

        An ask is enough on its own: nobody has to also mark the time as free for a duty they asked
        for. Otherwise they must be free, must not have ruled the duty or its place out, and must
        not be in an audience then or have said they could not do this duty.
        """
        if self.kind == Wish.Kind.DECLINED or self.attending:
            return False
        if self.wants:
            return True
        return self.free and self.level != Level.NEVER

    def is_candidate_for(self, role_id: int) -> bool:
        """
        Return whether the volunteer may be put in this duty in one particular role.

        An ask opens the duty only for the role asked for. Someone who asked to chair a talk in a
        room they ruled out is not thereby free to do its A/V; the solver sees it the same way.
        """
        if self.kind == Wish.Kind.DECLINED or self.attending:
            return False
        if self.choice(role_id) is not None:
            return True
        return self.free and self.level != Level.NEVER


@dataclass
class Declarations:
    """Everything a batch of volunteers declared, indexed for ``fit``."""

    ranges: dict[int, list[Range]] = field(default_factory=dict)
    places: dict[tuple[int, Place], int] = field(default_factory=dict)
    roles: dict[tuple[int, int], int] = field(default_factory=dict)
    wishes: dict[tuple[int, tuple[str, int]], Wish] = field(default_factory=dict)
    attending: dict[int, list[Range]] = field(default_factory=dict)
    asks: AskChoices = field(default_factory=dict)

    def fit(self, profile_id: int, duty: Duty) -> Fit:
        """Return what one volunteer declared about one duty."""
        return Fit(
            free=covers(self.ranges.get(profile_id, []), duty.start, duty.end),
            place_level=self.places.get((profile_id, duty.place), Level.HAPPY),
            wish=self.wishes.get((profile_id, duty.key)),
            attending=overlaps_any(self.attending.get(profile_id, []), duty.start, duty.end),
            asks=tuple(sorted((r, c) for r, c, _p in self.asks.get((profile_id, duty.key), []))),
            places=tuple(sorted((r, p) for r, _c, p in self.asks.get((profile_id, duty.key), []))),
        )

    def role_level(self, profile_id: int, role_id: int) -> int:
        """Return how much one volunteer likes one role."""
        return self.roles.get((profile_id, role_id), Level.HAPPY)


def declarations(profiles: Iterable[VolunteerProfile], duties: Iterable[Duty]) -> Declarations:
    """Load what *profiles* declared, with their answers for *duties*, in seven queries."""
    profile_ids = [profile.pk for profile in profiles]
    duties = list(duties)
    talk_ids = [duty.pk for duty in duties if duty.kind == "talk"]
    shift_ids = [duty.pk for duty in duties if duty.kind == "shift"]
    wishes: dict[tuple[int, tuple[str, int]], Wish] = {}
    for wish in Wish.objects.filter(profile_id__in=profile_ids).filter(
        Q(talk_id__in=talk_ids) | Q(shift_id__in=shift_ids),
    ):
        key = ("talk", wish.talk_id) if wish.talk_id else ("shift", wish.shift_id)
        wishes[wish.profile_id, key] = wish  # type: ignore[index]
    return Declarations(
        ranges=ranges_of(profile_ids),
        places=place_levels(profile_ids),
        roles=role_levels(profile_ids),
        wishes=wishes,
        attending=attended_times(profile_ids),
        asks=choices_of(profile_ids),
    )


# --------------------------------------------------------------------------------------------------
# Duties against declarations
# --------------------------------------------------------------------------------------------------
def duties_of(user: CustomUser, event: Event) -> list[Assignment]:
    """Return *user*'s assignments in *event*, talks and shifts, with their duties loaded."""
    return list(
        with_duty(
            Assignment.objects.filter(user=user).filter(
                Q(talk__event=event) | Q(shift__station__event=event),
            ),
        ),
    )


def _requested(profile: VolunteerProfile) -> set[tuple[tuple[str, int], int]]:
    """Return the duties and roles the volunteer asked for, as (duty key, role id)."""
    return {
        (duty_of(ask).key, ask.role_id)  # type: ignore[arg-type]
        for ask in Ask.objects.filter(profile=profile).select_related(*_ASK_DUTY)
    }


def sync_duty_flags(profile: VolunteerProfile) -> list[Assignment]:
    """
    Flag the volunteer's duties that their free time no longer covers, and unflag the ones it does.

    Called after the volunteer changes their free time. A change of free time is often a slip, so it
    never removes a duty: it raises a flag for an administrator to act on, and giving the time back
    lowers it. Returns the assignments that were newly flagged.

    A duty the volunteer asked for, took themselves, or accepted in a swap is never flagged. They
    chose that duty and that time, which is a newer and more specific answer than their free time,
    just as an ask counts for the allocation without the time being marked as free.

    The caller holds the staffing lock, so a plan that is applied at the same moment cannot miss the
    change. Each write still names the volunteer as well as the row: an assignment cleared or
    swapped since it was read is left alone.
    """
    ranges = ranges_of([profile.pk]).get(profile.pk, [])
    requested = _requested(profile)
    now = timezone.now()
    newly: list[Assignment] = []
    for assignment in duties_of(profile.user, profile.event):
        duty = duty_of(assignment)
        if duty.end <= now:
            continue
        free = (
            assignment.source in {Assignment.Source.TAKEN, Assignment.Source.SWAPPED}
            or (duty.key, assignment.role_id) in requested
            or covers(ranges, duty.start, duty.end)
        )
        still_theirs = Assignment.objects.filter(pk=assignment.pk, user_id=assignment.user_id)
        if not free and not assignment.flag:
            if still_theirs.update(flag=Assignment.Flag.AVAILABILITY, flagged_at=now):
                newly.append(assignment)
        elif free and assignment.flag == Assignment.Flag.AVAILABILITY:
            still_theirs.update(flag="", flagged_at=None)
    return newly
