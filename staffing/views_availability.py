"""
The volunteer's own availability page.

One question matters, and comes first: when are you free? Then how many hours a day at most. Which
rooms, stations and roles someone likes is optional, so it sits in a box that is closed to begin
with. Each answer is saved as soon as it is given, except the limit and the note, which have a
button.

Anything about one particular talk or shift is answered on its card on the grid.
"""

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_safe

from events.session import event_param
from talks.models import Room
from talks.utils import parse_iso_date, wants_htmx_fragment
from utils.params import parse_id, parse_int

from . import preferences, services
from .access import (
    is_staffing_admin,
    require_volunteer,
    staffable_shifts,
    staffable_talks,
    staffing_events,
)
from .duties import duty_of
from .forms import VolunteerProfileForm
from .models import Level, StaffRole, Station, VolunteerProfile
from .views import resolve_event_id


if TYPE_CHECKING:
    from datetime import date

    from django.db.models import QuerySet
    from django.http import HttpRequest

    from events.models import Event
    from users.models import CustomUser


Range = tuple[datetime, datetime]

# Where "morning" ends and "afternoon" begins, for the shortcuts of a day.
MIDDAY = time(13, 0)
# A range typed with its end before its start runs into the next day, but only up to this time. A
# later end is far more likely a typo ("13:00 to 09:00") than a 20-hour shift.
NIGHT_ENDS = time(6, 0)


# --------------------------------------------------------------------------------------------------
# Which event
# --------------------------------------------------------------------------------------------------
def resolve_single_event(request: HttpRequest, events: QuerySet[Event] | None = None) -> Event:
    """
    Return the event the page is about: the one asked for, else the default, else the first.

    Availability is declared per event, so there is no cross-event view. An event that is not among
    *events* is a 404, like one that does not exist. Without *events*, those are the events the user
    is a volunteer for.
    """
    if events is None:
        events = staffing_events(cast("CustomUser", request.user))
    event_id = resolve_event_id(request)
    # "All events" from the grid means no choice here.
    if isinstance(event_param(request), int):
        return get_object_or_404(events, pk=event_id)
    event = events.filter(pk=event_id).first() if event_id else None
    event = event or events.first()
    if event is None:
        raise Http404
    return event


def _page_url(event: Event, anchor: str = "") -> str:
    """Return the address of the availability page for one event, at one section."""
    url = f"{reverse('staffing_availability')}?{urlencode({'event': event.pk})}"
    return f"{url}#{anchor}" if anchor else url


# --------------------------------------------------------------------------------------------------
# Context
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class DayRanges:
    """One day of the event, with the volunteer's free time on it."""

    day: date
    # (from, to, whether "to" is on the next day), the times as HH:MM, for the time inputs.
    ranges: list[tuple[str, str, bool]]
    # The first start and last end of anything happening that day, as HH:MM. The end may be on the
    # next day, when a talk runs past midnight; it then says so.
    opens: str
    closes: str

    @property
    def rows(self) -> list[tuple[str, str, bool]]:
        """Return the stored ranges followed by one empty row for a new range."""
        return [*self.ranges, ("", "", False)]


@dataclass(frozen=True)
class LevelChoice:
    """One room, station or role with the volunteer's level for it."""

    kind: str
    pk: int
    name: str
    description: str
    level: int


def _hhmm(moment: datetime) -> str:
    """Return a moment as HH:MM in the site's time zone."""
    return timezone.localtime(moment).strftime("%H:%M")


def _day_spans(user: CustomUser, event: Event) -> dict[date, Range]:
    """Return {day: (first_start, last_end)} for every day of *event* in two queries."""
    per_day: dict[date, list[Range]] = {}
    for start, duration in (
        staffable_talks(user).filter(event=event).scheduled().values_list("start_time", "duration")
    ):
        day = timezone.localtime(start).date()
        per_day.setdefault(day, []).append((start, start + duration))
    for start, end in (
        staffable_shifts(user).filter(station__event=event).values_list("start", "end")
    ):
        day = timezone.localtime(start).date()
        per_day.setdefault(day, []).append((start, end))
    return {
        day: (min(s for s, _ in spans), max(e for _, e in spans)) for day, spans in per_day.items()
    }


def _day_span(user: CustomUser, event: Event, day: date) -> Range | None:
    """Return the first start and last end of the talks and shifts of *day*, or None."""
    spans = [
        (talk.start_time, talk.start_time + talk.duration)
        for talk in staffable_talks(user).filter(event=event, start_time__date=day).scheduled()
    ]
    spans += [
        (shift.start, shift.end)
        for shift in staffable_shifts(user).filter(station__event=event, start__date=day)
    ]
    if not spans:
        return None
    return min(start for start, _end in spans), max(end for _start, end in spans)


def _next_day(day: date, moment: datetime) -> bool:
    """Return whether *moment* falls after *day*, which a range or a talk past midnight does."""
    return timezone.localtime(moment).date() > day


def _days(user: CustomUser, event: Event, profile: VolunteerProfile | None) -> list[DayRanges]:
    """Return every day of the event with the volunteer's free time on it."""
    spans_by_day = _day_spans(user, event)
    ranges_by_day: dict[date, list[Range]] = {}
    if profile is not None:
        for start, end in preferences.ranges_of([profile.pk]).get(profile.pk, []):
            ranges_by_day.setdefault(timezone.localtime(start).date(), []).append((start, end))
    days = []
    for day in sorted(spans_by_day):
        span = spans_by_day[day]
        stored = ranges_by_day.get(day, [])
        days.append(
            DayRanges(
                day=day,
                ranges=[(_hhmm(start), _hhmm(end), _next_day(day, end)) for start, end in stored],
                opens=_hhmm(span[0]),
                closes=_hhmm(span[1]) + (" " + _("(next day)") if _next_day(day, span[1]) else ""),
            ),
        )
    return days


def _places(event: Event, profile: VolunteerProfile | None) -> list[LevelChoice]:
    """Return the event's rooms with talks, then its stations, with the volunteer's levels."""
    levels = preferences.place_levels([profile.pk]) if profile else {}
    pid = profile.pk if profile else 0
    rooms = Room.objects.filter(event=event, talks__isnull=False).distinct().order_by("name")
    choices = [
        LevelChoice("room", r.pk, r.name, "", levels.get((pid, ("room", r.pk)), Level.HAPPY))
        for r in rooms
    ]
    choices += [
        LevelChoice(
            "station",
            st.pk,
            st.name,
            st.description,
            levels.get((pid, ("station", st.pk)), Level.HAPPY),
        )
        for st in Station.objects.filter(event=event)
    ]
    return choices


def _roles(event: Event, profile: VolunteerProfile | None) -> list[LevelChoice]:
    """Return the event's active roles, talk roles first, with the volunteer's levels."""
    levels = preferences.role_levels([profile.pk]) if profile else {}
    pid = profile.pk if profile else 0
    roles = StaffRole.objects.filter(event=event, is_active=True).order_by(
        "-scope",
        "order",
        "name",
    )
    return [
        LevelChoice("role", r.pk, r.name, r.description, levels.get((pid, r.pk), Level.HAPPY))
        for r in roles
    ]


def _context(request: HttpRequest, event: Event) -> dict[str, Any]:
    """
    Build the context of the whole page.

    Each section's partial uses a part of it.
    """
    user = cast("CustomUser", request.user)
    profile = preferences.get_profile(user, event)
    return {
        "event": event,
        "events": staffing_events(user),
        "selected_event": str(event.pk),
        "is_admin": is_staffing_admin(user, event.pk),
        "profile": profile,
        "days": _days(user, event, profile),
        "places": _places(event, profile),
        "roles": _roles(event, profile),
        "rated": preferences.rated_duties(profile) if profile else [],
        "levels": Level.choices,
        "midday": MIDDAY.strftime("%H:%M"),
        "query": urlencode({"event": event.pk}),
    }


@require_safe
def availability_view(request: HttpRequest) -> HttpResponse:
    """Render the volunteer's availability page for one event."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    event = resolve_single_event(request)
    context = _context(request, event)
    context["profile_form"] = VolunteerProfileForm(instance=context["profile"])
    return render(request, "staffing/availability.html", context)


def _respond(
    request: HttpRequest,
    event: Event,
    section: str,
    message: str = "",
    *,
    is_error: bool = False,
) -> HttpResponse:
    """
    Answer a change: the refreshed section for HTMX, a redirect to the page otherwise.

    *section* names the partial template and the anchor. *message* is shown in the section, or as a
    flash message after a redirect.
    """
    if wants_htmx_fragment(request):
        context = _context(request, event)
        context["message"] = message
        context["message_is_error"] = is_error
        return render(request, f"staffing/partials/availability_{section}.html", context)
    if message:
        (messages.error if is_error else messages.info)(request, message)
    return redirect(_page_url(event, section))


# --------------------------------------------------------------------------------------------------
# When
# --------------------------------------------------------------------------------------------------
# A 24-hour time as people type it: "16:20", "16.20", "16h20", "1620", or just "16".
_TYPED_TIME = re.compile(r"^(\d{1,2})(?:[:.h]?(\d{2}))?$")


def _parse_time(value: str) -> time | None:
    """Return a typed 24-hour time, or None when it is empty or not a time of day."""
    found = _TYPED_TIME.match(value.strip().lower())
    if found is None:
        return None
    hour, minute = int(found[1]), int(found[2] or 0)
    if hour > 23 or minute > 59:  # noqa: PLR2004
        return None
    return time(hour, minute)


def _rows(request: HttpRequest) -> list[tuple[str, str]]:
    """
    Return the (start, end) text of each row of the day, without the row the volunteer removed.

    "Remove" on a row submits its number, so a range goes in one tap instead of clearing two fields.
    """
    rows = list(zip(request.POST.getlist("start"), request.POST.getlist("end"), strict=False))
    removed = parse_int(request.POST.get("remove"), high=len(rows) - 1)
    if removed is not None:
        del rows[removed]
    return rows


def _has_half_row(rows: list[tuple[str, str]]) -> bool:
    """Return whether a row has a start but no end, or the other way round."""
    return any(bool(start.strip()) != bool(end.strip()) for start, end in rows)


def _at(day: date, moment: time) -> datetime:
    """Return a time on *day* in the site's time zone."""
    return timezone.make_aware(datetime.combine(day, moment))


def _preset_ranges(preset: str, day: date, opens: datetime, closes: datetime) -> list[Range]:
    """Return the ranges of a shortcut: the whole day, the morning, the afternoon, or none."""
    midday = _at(day, MIDDAY)
    if preset == "all":
        return [(opens, closes)]
    if preset == "morning" and opens < midday:
        return [(opens, midday)]
    if preset == "afternoon" and closes > midday:
        return [(midday, closes)]
    return []


def _typed_ranges(rows: list[tuple[str, str]], day: date) -> tuple[list[Range], str]:
    """
    Return the ranges typed into a day's rows, and an error for the first bad row.

    An end before the start runs into the next day ("22:00 to 00:30"), up to ``NIGHT_ENDS``.
    """
    ranges = []
    for start_text, end_text in rows:
        if not start_text.strip() and not end_text.strip():
            continue
        start, end = _parse_time(start_text), _parse_time(end_text)
        if start is None or end is None or start == end:
            return [], _("Each range needs a start before its end, as HH:MM.")
        if end < start and end > NIGHT_ENDS:
            return [], _(
                "A range can run past midnight only until %(time)s. Check the start and the end.",
            ) % {"time": NIGHT_ENDS.strftime("%H:%M")}
        end_day = day + timedelta(days=1) if end < start else day
        ranges.append((_at(day, start), _at(end_day, end)))
    return ranges, ""


@require_POST
def day_view(request: HttpRequest) -> HttpResponse:
    """
    Store the volunteer's free time on one day: typed ranges, or a shortcut.

    Duties are never removed by this. A duty that the new free time no longer covers is flagged for
    the organizers, and the volunteer is told which.
    """
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    event = resolve_single_event(request)
    day = parse_iso_date(request.POST.get("date"))
    span = _day_span(user, event, day) if day else None
    if day is None or span is None:
        raise Http404

    preset = request.POST.get("preset", "")
    rows = _rows(request)
    if preset:
        ranges = _preset_ranges(preset, day, *span)
    elif wants_htmx_fragment(request) and _has_half_row(rows):
        # Saved on every change, so leaving the start field of a new range would otherwise answer
        # with an error and redraw the day without what was just typed. Wait for the other end.
        return HttpResponse(status=HTTPStatus.NO_CONTENT)
    else:
        ranges, error = _typed_ranges(rows, day)
        if error:
            return _respond(request, event, "when", error, is_error=True)

    # The same lock as every change to assignments, so a plan applied right now cannot miss this.
    services.lock_staffing(event.pk)
    profile = preferences.get_or_create_profile(user, event)
    preferences.set_day_ranges(profile, day, ranges)
    flagged = preferences.sync_duty_flags(profile)
    # Every change saves at once with nothing else to show, so say that it did.
    message = _("Saved.")
    if flagged:
        names = ", ".join(services.label_for(user, duty_of(a)) for a in flagged)
        message = _(
            "You have a duty outside your free time: %(duties)s. The organizers will see it.",
        ) % {"duties": names}
    return _respond(request, event, "when", message, is_error=bool(flagged))


# --------------------------------------------------------------------------------------------------
# Where and what
# --------------------------------------------------------------------------------------------------
@require_POST
def level_view(request: HttpRequest) -> HttpResponse:
    """Store how much the volunteer likes one room, station or role."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    event = resolve_single_event(request)
    kind = request.POST.get("kind", "")
    level = parse_int(request.POST.get("level"))
    pk = parse_id(request.POST.get("id"))
    if level not in Level.values or pk is None:
        raise Http404

    profile = preferences.get_or_create_profile(user, event)
    if kind == "role":
        role = get_object_or_404(StaffRole, pk=pk, event=event, is_active=True)
        preferences.set_role_level(profile, role, level)
        return _respond(request, event, "roles")
    if kind == "room":
        get_object_or_404(Room, pk=pk, event=event)
    elif kind == "station":
        get_object_or_404(Station, pk=pk, event=event)
    else:
        raise Http404
    preferences.set_place_level(profile, kind, pk, level)
    return _respond(request, event, "places")


# --------------------------------------------------------------------------------------------------
# Limits and note
# --------------------------------------------------------------------------------------------------
@require_POST
def profile_view(request: HttpRequest) -> HttpResponse:
    """Save the volunteer's daily limit and note for the event."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    event = resolve_single_event(request)
    # Not created yet when the form turns out invalid, so a rejected submission leaves no trace.
    profile = preferences.get_profile(user, event) or VolunteerProfile(user=user, event=event)
    form = VolunteerProfileForm(request.POST, instance=profile)
    if form.is_valid():
        profile.submitted_at = profile.submitted_at or timezone.now()
        form.save()
        messages.success(request, _("Your wishes are saved."))
        return redirect(_page_url(event, "limits"))

    context = _context(request, event)
    context["profile_form"] = form
    return render(request, "staffing/availability.html", context, status=400)
