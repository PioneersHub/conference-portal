"""
Staffing grid views (volunteers only).

Renders a day grid (times on the left, rooms and then stations across the top) showing who fills
each staff role of each talk and shift. Volunteers ask for an open spot right where they see it, and
rank each duty on its card against the others at the same time. Their duties, asks, and audience
plans are listed above the grid, with the open spots they could take now; they can give up a duty
they cannot make, which frees it at once. Administrators put people into slots.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.db.models.functions import TruncDate
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_safe

from events.session import ALL_EVENTS, event_param, resolve_default_event
from talks.grid_utils import build_grid_slices, build_time_labels, grid_line_name
from talks.utils import parse_iso_date, wants_htmx_fragment
from utils.params import parse_id

from . import notices, preferences, services, swaps, views_ical
from .access import (
    event_volunteers,
    is_staffing_admin,
    is_volunteer_for,
    require_staffing_admin,
    require_volunteer,
    staffable_shifts,
    staffable_talks,
    staffing_events,
)
from .duties import Duty, HeldDuty, duty_of, get_duty, held_duties, sort_duties
from .models import Ask, Assignment, GivenUp, Level, Shift, StaffRole, Station, SwapOffer, Wish


if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from talks.models import Talk
    from users.models import CustomUser

    from .services import Outcome, RoleSlots


GRID_TABLE_TEMPLATE = "staffing/grid.html#grid-table"
# The value of the event filter that asks for every event. An empty value cannot mean that: it is
# what a link without a filter sends, which shows the default event.


@dataclass
class GridItem:
    """One card on the staffing grid: a talk, or a shift at a station."""

    duty: Duty
    grid_area: str
    duration_min: int
    roles: list[RoleSlots]
    # Whether the viewer holds any role here.
    mine: bool
    block_id: str = ""
    # Whether the duty has ended, so nobody asks for it or ranks it any more.
    is_over: bool = False
    # Whether volunteers may take its open spots themselves now, shortly before the start.
    can_take: bool = False
    # The viewer's own level or audience plan for this duty, if any.
    my_wish: Wish | None = None
    # Who asked for which role here, with their choice numbers. Filled for administrators only.
    asks: list[AskedBy] = field(default_factory=list)

    @property
    def my_choice(self) -> str:
        """Return the viewer's answer as the value of the menu on the card."""
        wish = self.my_wish
        if wish is None:
            return ""
        if wish.kind == Wish.Kind.ATTEND:
            return services.AUDIENCE
        return str(wish.level) if wish.level else ""

    @property
    def has_my_asks(self) -> bool:
        """Return whether the viewer asked for any role here."""
        return any(row.my_choice for row in self.roles)

    @property
    def is_fully_staffed(self) -> bool:
        """Return whether the duty has roles and none of their slots is open."""
        return bool(self.roles) and not any(row.open_count for row in self.roles)

    @property
    def flagged(self) -> bool:
        """Return whether someone here is no longer free at that time."""
        return any(row.flagged for row in self.roles)


@dataclass(frozen=True)
class AskedBy:
    """One volunteer's asks for one duty, for an administrator: each role with its choice number."""

    user: CustomUser
    roles: list[tuple[StaffRole, int]]


@dataclass(frozen=True)
class Column:
    """One column of the grid: a talk room or a station."""

    key: tuple[str, int]
    name: str
    is_station: bool = False


@dataclass(frozen=True)
class _Span:
    """The two attributes the shared grid helpers read from a talk."""

    start_time: datetime
    duration: timedelta


# --------------------------------------------------------------------------------------------------
# Grid
# --------------------------------------------------------------------------------------------------
def grid_dates(user: CustomUser, event_id: int | None) -> list[date]:
    """Return the days with talks or shifts, scoped to the user's access."""
    talks_qs = staffable_talks(user).scheduled()
    shifts_qs = staffable_shifts(user)
    if event_id:
        talks_qs = talks_qs.filter(event_id=event_id)
        shifts_qs = shifts_qs.filter(station__event_id=event_id)
    days = set(talks_qs.annotate(d=TruncDate("start_time")).values_list("d", flat=True))
    days |= set(shifts_qs.annotate(d=TruncDate("start")).values_list("d", flat=True))
    return sorted(days)


def resolve_event_id(request: HttpRequest) -> int | None:
    """
    Return the event id to scope the grid by, or None for a cross-event view.

    The default event is only used when the user moderates it. Someone who is staff for a different
    event would otherwise land on an empty grid; they get the cross-event view instead, which shows
    exactly the events they are staff for.
    """
    choice = event_param(request)
    if isinstance(choice, int):
        return choice
    if choice == ALL_EVENTS:
        return None
    default_event = resolve_default_event(request)
    if default_event is None or not is_volunteer_for(
        cast("CustomUser", request.user),
        default_event,
    ):
        return None
    return cast("int", default_event.pk)


def resolve_selected_date(request: HttpRequest, available_dates: list[date]) -> date | None:
    """Pick the grid date: user's ?date, then today, then the first available date."""
    selected = parse_iso_date(request.GET.get("date"))
    if selected in available_dates:
        return selected
    today = timezone.localdate()
    if today in available_dates:
        return today
    return available_dates[0] if available_dates else None


def assign_block_ids(talks: list[Talk]) -> None:
    """
    Tag each talk with a ``block_id`` attribute identifying its contiguous block.

    Talks in the same room whose neighbors are within the room-change tolerance share a block id, so
    the grid can highlight a whole stretch of back-to-back sessions together. The id is a transient
    view-only attribute, never persisted.
    """
    talks_by_room: dict[int, list[Talk]] = {}
    for talk in talks:
        if talk.room_id:
            talks_by_room.setdefault(talk.room_id, []).append(talk)

    tolerance_by_event: dict[int, timedelta] = {}
    for room_id, room_talks in talks_by_room.items():
        room_talks.sort(key=lambda t: t.start_time)
        block_index = 0
        prev_end: datetime | None = None
        for talk in room_talks:
            if talk.event_id not in tolerance_by_event:
                tolerance_by_event[talk.event_id] = timedelta(
                    minutes=services.transition_minutes(talk.event),
                )
            if (
                prev_end is not None
                and talk.start_time - prev_end > tolerance_by_event[talk.event_id]
            ):
                block_index += 1
            talk.block_id = f"{room_id}-{block_index}"  # type: ignore[attr-defined]
            prev_end = talk.start_time + talk.duration


def day_talks(user: CustomUser, event_id: int | None, selected_date: date) -> list[Talk]:
    """Return the scheduled talks of one day that *user* may staff, in grid order."""
    talks_qs = (
        staffable_talks(user)
        .filter(start_time__date=selected_date, room__isnull=False)
        .scheduled()
        .select_related("room", "event")
        .order_by("start_time", "room__name")
    )
    if event_id:
        talks_qs = talks_qs.filter(event_id=event_id)
    return list(talks_qs)


def day_shifts(user: CustomUser, event_id: int | None, selected_date: date) -> list[Shift]:
    """Return the shifts of one day that *user* may staff, in grid order."""
    shifts_qs = (
        staffable_shifts(user)
        .filter(start__date=selected_date)
        .select_related("station__event")
        .order_by("start", "station__order", "station__name")
    )
    if event_id:
        shifts_qs = shifts_qs.filter(station__event_id=event_id)
    return list(shifts_qs)


def columns_of(talks: list[Talk], shifts: list[Shift]) -> list[Column]:
    """Return the grid columns: the rooms of *talks* by name, then the stations of *shifts*."""
    rooms = {talk.room_id: talk.room for talk in talks if talk.room is not None}
    stations: dict[int, Station] = {shift.station_id: shift.station for shift in shifts}
    return [
        *(Column(("room", r.pk), r.name) for r in sorted(rooms.values(), key=lambda r: r.name)),
        *(
            Column(("station", st.pk), st.name, is_station=True)
            for st in sorted(stations.values(), key=lambda st: (st.order, st.name))
        ),
    ]


def grid_area(duty: Duty, column: dict[tuple[str, int], int]) -> str:
    """Return the CSS ``grid-area`` that places *duty* in its column and time rows."""
    col = column.get(cast("tuple[str, int]", duty.place), 2)
    return f"{grid_line_name(duty.start)} / {col} / {grid_line_name(duty.end)}"


def _wishes_for(duties: list[Duty], user: CustomUser) -> dict[tuple[str, int], Wish]:
    """Return the viewer's own level or audience plan for each of *duties* that has one."""
    wishes = Wish.objects.filter(profile__user=user).filter(_of_duties(duties))
    return {
        (("talk", wish.talk_id) if wish.talk_id else ("shift", wish.shift_id)): wish  # type: ignore[misc]
        for wish in wishes
    }


def _of_duties(duties: list[Duty]) -> Q:
    """Return the filter for rows about any of *duties*."""
    return Q(talk_id__in=[d.pk for d in duties if d.kind == "talk"]) | Q(
        shift_id__in=[d.pk for d in duties if d.kind == "shift"],
    )


# Per duty, per asking user id: the roles they asked for there, each with its choice number.
AskIndex = dict[tuple[str, int], dict[int, list[tuple[StaffRole, int]]]]
UsersById = dict[int, "CustomUser"]


def _asks_for(
    duties: list[Duty],
    user: CustomUser,
    *,
    everyone: bool,
) -> tuple[AskIndex, UsersById]:
    """
    Return the asks for *duties*: everyone's for administrators, else only the viewer's.

    The first value maps a duty to each asking user's roles with their numbers in that user's list
    for the day. The second holds the users, by id.
    """
    asks = Ask.objects.filter(_of_duties(duties)).select_related("profile__user", "role")
    if not everyone:
        asks = asks.filter(profile__user=user)
    # A deactivated account cannot be given the duty, so its ask would only invite a refused click.
    asks = asks.filter(profile__user__is_active=True)
    asks = list(asks)
    choices = preferences.choices_of({ask.profile_id for ask in asks})
    found: AskIndex = {}
    users: UsersById = {}
    for ask in asks:
        key = ("talk", ask.talk_id) if ask.talk_id else ("shift", ask.shift_id)
        listed = {role_id: number for role_id, _c, number in choices.get((ask.profile_id, key), [])}  # type: ignore[arg-type]
        choice = listed.get(ask.role_id, ask.rank)
        user_id = ask.profile.user_id
        users[user_id] = ask.profile.user
        found.setdefault(key, {}).setdefault(user_id, []).append((ask.role, choice))  # type: ignore[arg-type]
    return found, users


def _attach_given_up(duties: list[Duty], staffing: dict[tuple[str, int], list[RoleSlots]]) -> None:
    """
    Note on each role who gave up which of its slots, and why, while that slot is still open.

    For administrators: a spot a volunteer gave up is open again, and this says how it got that way.
    Filling the slot deletes the note, so it cannot come back when the slot is cleared later.
    """
    for given in GivenUp.objects.filter(_of_duties(duties)).select_related("user"):
        key = ("talk", given.talk_id) if given.talk_id else ("shift", given.shift_id)
        for row in staffing.get(key, []):  # type: ignore[arg-type]
            if row.role.pk == given.role_id and row.is_open(given.slot_index):
                row.given_up.append(given)


@dataclass(frozen=True)
class _Viewing:
    """What every card of one grid shares: who looks, the asking users, and the take windows."""

    user: CustomUser
    everyone: bool
    users: UsersById
    windows: dict[int, int]


def _grid_item(
    duty: Duty,
    rows: list[RoleSlots],
    wish: Wish | None,
    by_user: dict[int, list[tuple[StaffRole, int]]],
    viewing: _Viewing,
) -> GridItem:
    """Return one card of the grid, with the viewer's own answers and, for admins, all asks."""
    user, users = viewing.user, viewing.users
    mine = {role.pk: choice for role, choice in by_user.get(user.pk, [])}
    for row in rows:
        row.mine = row.held_by(user.pk)
        row.my_choice = mine.get(row.role.pk)
    return GridItem(
        duty=duty,
        grid_area="",
        duration_min=duty.minutes,
        roles=rows,
        mine=any(row.mine for row in rows),
        block_id=getattr(duty.obj, "block_id", f"shift-{duty.pk}"),
        is_over=duty.end <= timezone.now(),
        can_take=services.can_take_now(duty, viewing.windows[duty.event_id]),
        my_wish=wish,
        asks=[
            AskedBy(users[user_id], sorted(roles, key=lambda item: item[1]))
            for user_id, roles in sorted(by_user.items(), key=lambda item: users[item[0]].label())
        ]
        if viewing.everyone
        else [],
    )


def _build_grid(
    selected_date: date,
    user: CustomUser,
    event_id: int | None,
) -> tuple[list[Column], list[GridItem], str, list[dict[str, str]]]:
    """
    Build the grid data using the same CSS Grid layout as the schedule view.

    Returns ``(columns, grid_items, grid_template_rows, time_labels)``.
    """
    talks = day_talks(user, event_id, selected_date)
    shifts = day_shifts(user, event_id, selected_date)
    columns = columns_of(talks, shifts)
    column_of = {column.key: idx + 2 for idx, column in enumerate(columns)}
    assign_block_ids(talks)
    duties = sort_duties([*(Duty(t) for t in talks), *(Duty(s) for s in shifts)])
    spans = [_Span(d.start, d.end - d.start) for d in duties]
    sorted_bounds, grid_template_rows = build_grid_slices(spans)  # type: ignore[arg-type]
    staffing = services.staffing_for(duties)
    wishes = _wishes_for(duties, user)
    everyone = is_staffing_admin(user)
    asks, users = _asks_for(duties, user, everyone=everyone)
    if everyone:
        _attach_given_up(duties, staffing)
    viewing = _Viewing(
        user,
        everyone,
        users,
        services.take_windows({duty.event_id for duty in duties}),
    )
    items = []
    for duty in duties:
        item = _grid_item(
            duty,
            staffing[duty.key],
            wishes.get(duty.key),
            asks.get(duty.key, {}),
            viewing,
        )
        item.grid_area = grid_area(duty, column_of)
        items.append(item)
    return columns, items, grid_template_rows, build_time_labels(sorted_bounds)


@dataclass(frozen=True)
class MyDuty:
    """One of the viewer's own duties with all their roles in it, for the list above the grid."""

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


def _events_of(user: CustomUser, event_id: int | None) -> Any:
    """Return the events *user* staffs, narrowed to one when the grid is filtered."""
    events = staffing_events(user)
    return events.filter(pk=event_id) if event_id else events


def my_duties(user: CustomUser, event_id: int | None) -> list[MyDuty]:
    """Return the viewer's duties that have not ended, in time order."""
    now = timezone.now()
    held = held_duties(services.assignments_of(user, event_id))
    upcoming = [item for item in held if item.duty.end > now]
    offers = swaps.open_swap_by_assignment([a.pk for item in upcoming for a in item.assignments])
    return [MyDuty(item, offers) for item in upcoming]


@dataclass(frozen=True)
class MyAsk:
    """One of the viewer's asks, with its number in their list for the day, for the list above."""

    ask: Ask
    duty: Duty
    number: int
    # Whether they already hold this very role in this duty.
    granted: bool = False
    # The numbers of the other asks of the day that overlap this one.
    overlaps: tuple[int, ...] = ()
    # Whether the duty falls outside the free time the viewer gave. The ask counts anyway.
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
    for ask in Ask.objects.filter(profile__user=user, profile__event__in=events).select_related(
        "profile__event",
        "role",
        "talk__room",
        "talk__event",
        "shift__station__event",
    ):
        by_profile[ask.profile_id].append(ask)
    now = timezone.now()
    free = preferences.ranges_of(by_profile)
    days = []
    for profile_id, asks in by_profile.items():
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
                        not preferences.covers(free.get(profile_id, []), duty.start, duty.end),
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
    ).select_related("talk__room", "talk__event")
    now = timezone.now()
    plans = [(wish, duty_of(wish)) for wish in found]  # type: ignore[arg-type]
    return sorted(
        ((wish, duty) for wish, duty in plans if duty.end > now),
        key=lambda plan: (plan[1].start, plan[1].place_name),
    )


def _grid_context(
    user: CustomUser,
    selected_event_id: int | None,
    selected_date: date | None,
    outcome: Outcome | None = None,
) -> dict[str, Any]:
    """Build the template context shared by the full grid page and the HTMX table fragment."""
    available_dates = grid_dates(user, selected_event_id)
    columns: list[Column] = []
    grid_items: list[GridItem] = []
    grid_template_rows = ""
    time_labels: list[dict[str, str]] = []
    if selected_date:
        columns, grid_items, grid_template_rows, time_labels = _build_grid(
            selected_date,
            user,
            selected_event_id,
        )

    duties = my_duties(user, selected_event_id)
    return {
        "my_duties": duties,
        "my_ask_days": my_asks(
            user,
            selected_event_id,
            {(item.duty.key, a.role_id) for item in duties for a in item.assignments},
        ),
        "open_now": services.open_now(user, selected_event_id),
        "open_swaps": swaps.open_swaps_for(user, selected_event_id),
        "my_audience": my_audience(user, selected_event_id),
        "levels": Level.choices,
        "audience_choice": services.AUDIENCE,
        "available_dates": available_dates,
        "selected_date": selected_date,
        "has_multiple_years": len({d.year for d in available_dates}) > 1,
        "columns": columns,
        "grid_items": grid_items,
        "grid_template_rows": grid_template_rows,
        "time_labels": time_labels,
        "has_grid": bool(grid_items),
        "events": staffing_events(user),
        "selected_event": str(selected_event_id) if selected_event_id else ALL_EVENTS,
        "current_user_id": user.pk,
        "is_admin": is_staffing_admin(user),
        "staffing_error": outcome.error if outcome else None,
        "staffing_warning": outcome.warning if outcome else None,
    }


def layout_choice(request: HttpRequest) -> str:
    """
    Return "grid" when the visitor asked for the room grid at every width, else an empty string.

    Empty lets the viewport decide: a single-column agenda on a phone, the grid from md up.
    """
    return "grid" if request.GET.get("view") == "grid" else ""


@require_safe
def staffing_grid_view(request: HttpRequest) -> HttpResponse:
    """Render the volunteers-only staffing day grid: times left, rooms across the top."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)

    selected_event_id = resolve_event_id(request)
    available_dates = grid_dates(user, selected_event_id)
    selected_date = resolve_selected_date(request, available_dates)

    context = _grid_context(user, selected_event_id, selected_date)
    context["schedule_layout"] = layout_choice(request)
    context["calendar_feed_url"] = views_ical.signed_feed_url(request, user)
    context["emails_changes"] = context["is_admin"] and any(
        notices.is_on(event) for event in context["events"] if selected_event_id in {None, event.pk}
    )
    return render(request, "staffing/grid.html", context)


def staffing_grid_url(duty: Duty) -> str:
    """Return the address of the grid on the day of *duty*, for its event."""
    params = {"event": duty.event_id, "date": timezone.localtime(duty.start).date().isoformat()}
    return f"{reverse('staffing_grid')}?{urlencode(params)}"


@require_safe
def legacy_chair_grid_redirect(request: HttpRequest) -> HttpResponse:
    """Send the old ``/talks/chairs/`` address to the staffing grid, keeping the query string."""
    url = reverse("staffing_grid")
    query = request.META.get("QUERY_STRING", "")
    return redirect(f"{url}?{query}" if query else url, permanent=True)


# --------------------------------------------------------------------------------------------------
# Changes
# --------------------------------------------------------------------------------------------------
def duty_or_404(user: CustomUser, kind: str, duty_id: int) -> Duty:
    """
    Return the duty a change is about, or raise 404.

    A talk or shift of an event the user does not staff is a 404, like one that does not exist.
    """
    duty = get_duty(kind, duty_id, talks=staffable_talks(user), shifts=staffable_shifts(user))
    if duty is None:
        raise Http404
    return duty


def duty_and_role(
    user: CustomUser, kind: str, duty_id: int, role_id: int
) -> tuple[Duty, StaffRole]:
    """
    Return the duty and role a change is about, or raise 404.

    Like ``duty_or_404``, and a role of another event, one of the wrong scope, or one that was
    switched off is a 404 too.
    """
    duty = duty_or_404(user, kind, duty_id)
    scope = StaffRole.Scope.TALKS if duty.kind == "talk" else StaffRole.Scope.SHIFTS
    role = get_object_or_404(
        StaffRole,
        pk=role_id,
        event_id=duty.event_id,
        scope=scope,
        is_active=True,
    )
    return duty, role


def respond_with_grid(request: HttpRequest, duty: Duty, outcome: Outcome) -> HttpResponse:
    """Answer a change: the refreshed grid table for HTMX, a redirect to the grid otherwise."""
    user = cast("CustomUser", request.user)
    selected_event = request.POST.get("event", "")
    # The day on screen, so a change made from the list above the grid does not jump to another.
    on_screen = parse_iso_date(request.POST.get("date"))
    selected_date = on_screen or timezone.localtime(duty.start).date()
    if wants_htmx_fragment(request):
        event_id = parse_id(selected_event)
        context = _grid_context(user, event_id, selected_date, outcome)
        # The list above the grid changes too, so it comes along and HTMX swaps it out of band.
        context["refresh_my_list"] = True
        return render(request, GRID_TABLE_TEMPLATE, context)

    if outcome.error:
        messages.error(request, outcome.error)
    if outcome.warning:
        messages.warning(request, outcome.warning)
    params = {"date": selected_date.isoformat()}
    if parse_id(selected_event) is not None or selected_event == ALL_EVENTS:
        params["event"] = selected_event
    return redirect(f"{reverse('staffing_grid')}?{urlencode(params)}")


@require_POST
def assign_view(
    request: HttpRequest,
    kind: str,
    duty_id: int,
    role_id: int,
    slot_index: int,
) -> HttpResponse:
    """
    Put a chosen volunteer into a slot, or clear it.

    Administrators only.
    """
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    require_staffing_admin(user)
    duty, role = duty_and_role(user, kind, duty_id, role_id)

    target_id = parse_id(request.POST.get("user_id"))
    target: CustomUser | None = None
    if target_id is not None:
        UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
        target = get_object_or_404(UserModel, pk=target_id)
    return respond_with_grid(request, duty, services.assign(user, duty, role, slot_index, target))


@require_safe
def slot_editor_view(
    request: HttpRequest,
    kind: str,
    duty_id: int,
    role_id: int,
    slot_index: int,
) -> HttpResponse:
    """
    Render the picker that lets an administrator choose who fills one slot.

    Loaded on demand, one slot at a time. Rendering a full list of volunteers into every slot of the
    grid would make the page many times larger than the schedule it shows.
    """
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    require_staffing_admin(user)
    duty, role = duty_and_role(user, kind, duty_id, role_id)

    current = Assignment.objects.filter(
        role=role,
        slot_index=slot_index,
        **duty.filter(),  # type: ignore[misc]
    ).first()
    choice = event_param(request)
    context = {
        "duty": duty,
        "role": role,
        "slot_index": slot_index,
        "groups": services.slot_candidates(event_volunteers(user, duty.event_id), duty, role),
        "current_user_id": user.pk,
        "assigned_user_id": current.user_id if current else None,
        # Echoed into an attribute that HTMX reads as JSON, so only a number or "all" is passed on,
        # and only a real date.
        "selected_event": "" if choice is None else str(choice),
        "selected_date": parse_iso_date(request.GET.get("date")),
    }
    return render(request, "staffing/partials/slot_editor.html", context)


# --------------------------------------------------------------------------------------------------
# A volunteer's own duties
# --------------------------------------------------------------------------------------------------
def _own_assignment(user: CustomUser, assignment_id: int) -> Assignment:
    """Return one of the user's own assignments in an event they staff, or raise 404."""
    found = services.assignments_of(user).filter(pk=assignment_id).first()
    if found is None:
        raise Http404
    return found


def chosen_spots(
    request: HttpRequest, user: CustomUser, assignment: Assignment
) -> list[Assignment]:
    """
    Return which of the viewer's roles in one duty a change is about.

    With several roles in a duty the form has a checkbox for each, and says so with ``pick``, so
    that no checked box means none of them. Without it, the change is about *assignment* alone.
    """
    if "pick" not in request.POST:
        return [assignment]
    picked = {parse_id(value) for value in request.POST.getlist("spot")}
    duty = duty_of(assignment)
    mine = services.assignments_of(user).filter(**duty.filter())  # type: ignore[arg-type]
    return [spot for spot in mine if spot.pk in picked]


def no_role_picked() -> Outcome:
    """Return the refusal for a form sent with none of its roles checked."""
    return services.Outcome(error=_("Choose at least one of your roles."))


def _back_to_grid(request: HttpRequest, outcome: services.Outcome) -> HttpResponse:
    """Return to the grid with the outcome as a message, keeping the event and the day."""
    # A refused change (giving up a duty that is already over, say) must say so; showing only
    # warnings left the volunteer back on the grid with nothing changed and no reason given.
    if outcome.error:
        messages.error(request, outcome.error)
    if outcome.warning:
        messages.info(request, outcome.warning)
    event, day = request.POST.get("event", ""), request.POST.get("date", "")
    params = {}
    if parse_id(event) is not None or event == ALL_EVENTS:
        params["event"] = event
    if parse_iso_date(day):
        params["date"] = day
    url = reverse("staffing_grid")
    return redirect(f"{url}?{urlencode(params)}" if params else url)


@require_POST
def give_up_view(request: HttpRequest, assignment_id: int) -> HttpResponse:
    """Give up one of the volunteer's own spots: it is free at once, and the organizers see why."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    assignment = _own_assignment(user, assignment_id)
    spots = chosen_spots(request, user, assignment)
    if spots:
        reason = request.POST.get("reason", "")
        outcome = services.give_up(user, spots[0], reason, also=spots[1:])
    else:
        outcome = no_role_picked()
    return _back_to_grid(request, outcome)


@require_POST
def take_view(
    request: HttpRequest,
    kind: str,
    duty_id: int,
    role_id: int,
    slot_index: int,
) -> HttpResponse:
    """Take an open spot shortly before the start, without waiting for an administrator."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    duty, role = duty_and_role(user, kind, duty_id, role_id)
    return respond_with_grid(request, duty, services.take(user, duty, role, slot_index))


# --------------------------------------------------------------------------------------------------
# A volunteer's asks and levels
# --------------------------------------------------------------------------------------------------
@require_POST
def ask_view(request: HttpRequest, kind: str, duty_id: int, role_id: int) -> HttpResponse:
    """
    Ask to fill one role in one talk or shift.

    An administrator decides.
    """
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    duty, role = duty_and_role(user, kind, duty_id, role_id)
    return respond_with_grid(request, duty, services.ask(user, duty, role))


@require_POST
def take_back_view(request: HttpRequest, kind: str, duty_id: int, role_id: int) -> HttpResponse:
    """
    Take back an ask for one role in one talk or shift.

    The role may have been switched off since the ask, so that alone is no reason to refuse.
    """
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    duty = duty_or_404(user, kind, duty_id)
    role = get_object_or_404(StaffRole, pk=role_id, event_id=duty.event_id)
    return respond_with_grid(request, duty, services.take_back(user, duty, role))


@require_POST
def move_ask_view(request: HttpRequest, ask_id: int) -> HttpResponse:
    """Move one of the volunteer's asks one place earlier ("up") or later in its group."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    ask = get_object_or_404(
        Ask.objects.select_related("profile", "talk__room", "talk__event", "shift__station__event"),
        pk=ask_id,
        profile__user=user,
        profile__event__in=staffing_events(user),
    )
    step = -1 if request.POST.get("step") == "up" else 1
    return respond_with_grid(request, duty_of(ask), services.move(user, ask, step))  # type: ignore[arg-type]


@require_POST
def choice_view(request: HttpRequest, kind: str, duty_id: int) -> HttpResponse:
    """Store the volunteer's level for one talk or shift, or their plan to watch a talk."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    duty = duty_or_404(user, kind, duty_id)
    choice = request.POST.get("choice", "")
    allowed = {"", *(str(level) for level in Level.values)}
    if duty.kind == "talk":
        allowed.add(services.AUDIENCE)
    if choice not in allowed:
        raise Http404
    return respond_with_grid(request, duty, services.choose(user, duty, choice))
