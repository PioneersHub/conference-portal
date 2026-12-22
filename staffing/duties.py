"""
Talks and shifts seen the same way: as duties, with a place and a stretch of time.

Most staffing rules do not care whether someone chairs a talk or checks badges at the reception: a
person is in one place at a time, needs a few minutes to change places, and has only so many hours
in a day. ``Duty`` wraps either kind so those rules are written once.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from django.db.models import Q
from django.urls import reverse

from talks.models import Talk

from .models import Assignment, Shift


if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from django.db.models import QuerySet

    from events.models import Event


DutyKind = Literal["talk", "shift"]


@dataclass(frozen=True, eq=False)
class Duty:
    """A talk or a shift, with what the staffing rules need to know about it."""

    obj: Talk | Shift

    @property
    def kind(self) -> DutyKind:
        """Return "talk" or "shift"."""
        return "talk" if isinstance(self.obj, Talk) else "shift"

    @property
    def pk(self) -> int:
        """Return the primary key of the talk or shift."""
        return cast("int", self.obj.pk)

    @property
    def key(self) -> tuple[DutyKind, int]:
        """Return a key that tells a talk and a shift with the same id apart."""
        return self.kind, self.pk

    @property
    def talk(self) -> Talk | None:
        """Return the talk, or None for a shift."""
        return self.obj if isinstance(self.obj, Talk) else None

    @property
    def shift(self) -> Shift | None:
        """Return the shift, or None for a talk."""
        return self.obj if isinstance(self.obj, Shift) else None

    @property
    def event(self) -> Event:
        """Return the event the duty belongs to."""
        if isinstance(self.obj, Talk):
            return cast("Event", self.obj.event)
        return cast("Event", self.obj.station.event)

    @property
    def event_id(self) -> int:
        """Return the id of the event the duty belongs to."""
        if isinstance(self.obj, Talk):
            return cast("int", self.obj.event_id)
        return cast("int", self.obj.station.event_id)

    @property
    def start(self) -> datetime:
        """Return when the duty begins."""
        return self.obj.start_time if isinstance(self.obj, Talk) else self.obj.start

    @property
    def end(self) -> datetime:
        """Return when the duty ends."""
        if isinstance(self.obj, Talk):
            return self.obj.start_time + self.obj.duration
        return self.obj.end

    @property
    def minutes(self) -> int:
        """Return the length of the duty in minutes."""
        return int((self.end - self.start).total_seconds() // 60)

    @property
    def place(self) -> tuple[str, int | None]:
        """Return ("room", id) or ("station", id): where the duty happens."""
        if isinstance(self.obj, Talk):
            return "room", self.obj.room_id
        return "station", self.obj.station_id

    @property
    def place_name(self) -> str:
        """Return the name of the room or station."""
        if isinstance(self.obj, Talk):
            return self.obj.room.name if self.obj.room else "?"
        return self.obj.station.name

    @property
    def title(self) -> str:
        """Return the talk title, or the station name for a shift."""
        return self.obj.title if isinstance(self.obj, Talk) else self.obj.station.name

    @property
    def label(self) -> str:
        """Return the duty as a message names it: "Title (Room)", or "Station hh:mm-hh:mm"."""
        if isinstance(self.obj, Talk):
            return f"{self.title} ({self.place_name})"
        return f"{self.title} {local_time(self.start)}-{local_time(self.end)}"

    @property
    def url(self) -> str:
        """Return the talk page, or an empty string for a shift, which has no page."""
        return reverse("talk_detail", args=[self.pk]) if isinstance(self.obj, Talk) else ""

    def filter(self) -> dict[str, Talk | Shift]:
        """Return the keyword that selects this duty's assignments or wishes: talk or shift."""
        return {self.kind: self.obj}

    def overlaps(self, start: datetime, end: datetime) -> bool:
        """Return whether the duty shares any time with the stretch from *start* to *end*."""
        return self.start < end and start < self.end


def local_time(moment: datetime) -> str:
    """Return a moment as HH:MM in the site's time zone."""
    from django.utils import timezone  # noqa: PLC0415

    return timezone.localtime(moment).strftime("%H:%M")


def duty_of(assignment: Assignment) -> Duty:
    """Return the duty an assignment (or a wish) is about."""
    return Duty(cast("Talk | Shift", assignment.talk or assignment.shift))


@dataclass(frozen=True)
class HeldDuty:
    """
    One duty with every role one person has in it.

    Someone who chairs a talk and keeps its time holds two assignments, but has one place to be.
    Everything shown or sent to people goes by this, so nobody reads about one talk twice.
    """

    duty: Duty
    assignments: tuple[Assignment, ...]

    @property
    def role_names(self) -> str:
        """Return the names of the roles, as "Session Chair, Timekeeper"."""
        return ", ".join(assignment.role.name for assignment in self.assignments)


def held_duties(assignments: Iterable[Assignment]) -> list[HeldDuty]:
    """
    Group the assignments of one person by duty, in time order, the roles in the grid's order.

    Needs the relations ``with_duty`` loads.
    """
    found: dict[tuple[DutyKind, int], list[Assignment]] = {}
    for assignment in assignments:
        found.setdefault(duty_of(assignment).key, []).append(assignment)
    held = [
        HeldDuty(
            duty_of(group[0]),
            tuple(sorted(group, key=lambda a: (a.role.order, a.role.name, a.slot_index))),
        )
        for group in found.values()
    ]
    return sorted(held, key=lambda item: (item.duty.start, item.duty.place_name, item.duty.key))


def get_duty(kind: str, pk: int, *, talks: QuerySet[Talk], shifts: QuerySet[Shift]) -> Duty | None:
    """Return the duty of *kind* with *pk* from the given querysets, or None."""
    if kind == "talk":
        talk = talks.filter(pk=pk).select_related("event", "room").first()
        return Duty(talk) if talk else None
    if kind == "shift":
        shift = shifts.filter(pk=pk).select_related("station__event").first()
        return Duty(shift) if shift else None
    return None


def overlapping(start: datetime, end: datetime) -> Q:
    """Return a filter on assignments or wishes for a talk or shift overlapping the stretch."""
    return Q(talk__start_time__lt=end, talk__end_time__gt=start) | Q(
        shift__start__lt=end,
        shift__end__gt=start,
    )


def with_duty(queryset: QuerySet[Assignment]) -> QuerySet[Assignment]:
    """Load what ``duty_of`` and ``Duty.label`` read, so a list of assignments costs one query."""
    return queryset.select_related("talk__room", "talk__event", "shift__station__event", "role")


def sort_duties(duties: Iterable[Duty]) -> list[Duty]:
    """Return duties in time order, talks before shifts at the same moment."""
    return sorted(duties, key=lambda d: (d.start, d.kind, d.place_name, d.pk))
