"""
Staffing views (volunteers only): "My duties" and the day grid.

"My duties" lists what the volunteer does, asked for, and will watch, with the open spots they could
take now. They can give up a duty they cannot make, which frees it at once.

The day grid (times on the left, rooms and then stations across the top) shows who fills each staff
role of each talk and shift. Volunteers ask for an open spot right where they see it. Administrators
put people into slots.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode, urlsplit

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.db.models.functions import TruncDate
from django.http import Http404, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_safe

from events.session import ALL_EVENTS, event_param, resolve_default_event
from talks.grid_utils import build_grid_slices, build_time_labels, grid_line_name
from talks.utils import htmx_details, parse_iso_date, wants_htmx_fragment
from utils.params import parse_id

from . import notices, preferences, services, views_ical
from .access import (
    event_volunteers,
    is_staffing_admin,
    is_volunteer_for,
    manages_any_staffing,
    require_staffing_admin,
    require_volunteer,
    staffable_shifts,
    staffable_talks,
    staffing_events,
)
from .duties import Duty, duty_of, get_duty, sort_duties
from .mine import my_context
from .models import Ask, Assignment, GivenUp, Shift, StaffRole, Station, Wish


if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from talks.models import Talk
    from users.models import CustomUser

    from .services import Outcome, RoleSlots


GRID_TABLE_TEMPLATE = "staffing/grid.html#grid-table"
MINE_TEMPLATE = "staffing/partials/my_duties.html"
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
    # Whether the duty has ended, so nobody asks for it any more.
    is_over: bool = False
    # Whether volunteers may take its open spots themselves now, shortly before the start.
    can_take: bool = False
    # Whether the viewer plans to sit in the audience.
    watching: bool = False
    # Whether the viewer administers the staffing of this card's event. Not the same for the whole
    # grid: it can show several events, and someone may manage one and only volunteer at another.
    is_admin: bool = False
    # Who asked for which role here, with their choice numbers. Filled for administrators only.
    asks: list[AskedBy] = field(default_factory=list)

    @property
    def can_watch(self) -> bool:
        """Return whether the viewer could still plan to sit in the audience."""
        return self.duty.kind == "talk" and not self.is_over and not self.mine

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


def _page_query(request: HttpRequest) -> QueryDict:
    """
    Return the query of the grid page the visitor is on, as a copy that can be changed.

    A change made over HTMX goes to another address, but HTMX says which page it came from.
    """
    details = htmx_details(request)
    page = details.current_url_abs_path if details else None
    if page is None or "past" in request.GET:
        return request.GET.copy()
    return QueryDict(urlsplit(page).query, mutable=True)


@dataclass(frozen=True)
class _Finished:
    """The duties of today that are over: how many, whether they show, and the link to switch."""

    count: int
    shown: bool
    url: str


def _split_finished(
    duties: list[Duty],
    selected_date: date,
    query: QueryDict,
) -> tuple[list[Duty], _Finished | None]:
    """
    Return the duties the grid shows, and what to say about today's finished ones, if there are any.

    In the afternoon of a conference day the page began with a whole morning nobody can change any
    more. Another day is one the visitor chose, so it is always shown whole.
    """
    now = timezone.now()
    coming = [duty for duty in duties if duty.end > now]
    count = len(duties) - len(coming)
    if not count or selected_date != timezone.localdate():
        return duties, None
    shown = query.get("past") == "1"
    query["past"] = "0" if shown else "1"
    query["date"] = selected_date.isoformat()
    return duties if shown else coming, _Finished(count, shown, f"?{query.urlencode()}")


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


def _watched(duties: list[Duty], user: CustomUser) -> set[tuple[str, int]]:
    """Return the keys of the talks among *duties* whose audience the viewer plans to sit in."""
    plans = Wish.objects.filter(_of_duties(duties), profile__user=user, kind=Wish.Kind.ATTEND)
    return {("talk", talk_id) for talk_id in plans.values_list("talk_id", flat=True)}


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
    managed: set[int],
) -> tuple[AskIndex, UsersById]:
    """
    Return the asks for *duties*: everyone's at the *managed* events, else only the viewer's.

    The first value maps a duty to each asking user's roles with their numbers in that user's list
    for the day. The second holds the users, by id.
    """
    asks = Ask.objects.filter(_of_duties(duties)).select_related("profile__user", "role")
    asks = asks.filter(Q(profile__user=user) | Q(profile__event__in=managed))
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
    # The events on the grid whose staffing the viewer administers.
    managed: set[int]
    users: UsersById
    windows: dict[int, int]
    # The talks whose audience the viewer plans to sit in.
    watched: set[tuple[str, int]]


def _grid_item(
    duty: Duty,
    rows: list[RoleSlots],
    by_user: dict[int, list[tuple[StaffRole, int]]],
    viewing: _Viewing,
) -> GridItem:
    """Return one card of the grid, with the viewer's own asks and, for admins, everyone's."""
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
        watching=duty.key in viewing.watched,
        is_admin=duty.event_id in viewing.managed,
        asks=[
            AskedBy(users[user_id], sorted(roles, key=lambda item: item[1]))
            for user_id, roles in sorted(by_user.items(), key=lambda item: users[item[0]].label())
        ]
        if duty.event_id in viewing.managed
        else [],
    )


def _build_grid(
    selected_date: date,
    user: CustomUser,
    event_id: int | None,
    query: QueryDict,
) -> dict[str, Any]:
    """Build the context of one day, using the same CSS Grid layout as the schedule view."""
    talks = day_talks(user, event_id, selected_date)
    shifts = day_shifts(user, event_id, selected_date)
    assign_block_ids(talks)
    duties, finished = _split_finished(
        sort_duties([*(Duty(t) for t in talks), *(Duty(s) for s in shifts)]),
        selected_date,
        query,
    )
    columns = columns_of(
        [duty.talk for duty in duties if duty.talk],
        [duty.shift for duty in duties if duty.shift],
    )
    column_of = {column.key: idx + 2 for idx, column in enumerate(columns)}
    spans = [_Span(d.start, d.end - d.start) for d in duties]
    sorted_bounds, grid_template_rows = build_grid_slices(spans)  # type: ignore[arg-type]
    staffing = services.staffing_for(duties)
    event_ids = {duty.event_id for duty in duties}
    managed = {pk for pk in event_ids if is_staffing_admin(user, pk)}
    asks, users = _asks_for(duties, user, managed)
    if managed:
        _attach_given_up([duty for duty in duties if duty.event_id in managed], staffing)
    viewing = _Viewing(
        user,
        managed,
        users,
        services.take_windows(event_ids),
        _watched(duties, user),
    )
    items = []
    for duty in duties:
        item = _grid_item(
            duty,
            staffing[duty.key],
            asks.get(duty.key, {}),
            viewing,
        )
        item.grid_area = grid_area(duty, column_of)
        items.append(item)
    return {
        "columns": columns,
        "grid_items": items,
        "grid_template_rows": grid_template_rows,
        "time_labels": build_time_labels(sorted_bounds),
        "has_grid": bool(items),
        "finished": finished,
    }


def _grid_context(
    request: HttpRequest,
    selected_event_id: int | None,
    selected_date: date | None,
    outcome: Outcome | None = None,
) -> dict[str, Any]:
    """Build the template context shared by the full grid page and the HTMX table fragment."""
    user = cast("CustomUser", request.user)
    available_dates = grid_dates(user, selected_event_id)
    day: dict[str, Any] = {"columns": [], "grid_items": [], "has_grid": False}
    if selected_date:
        day = _build_grid(selected_date, user, selected_event_id, _page_query(request))

    return {
        **day,
        "available_dates": available_dates,
        "selected_date": selected_date,
        "has_multiple_years": len({d.year for d in available_dates}) > 1,
        "events": staffing_events(user),
        "selected_event": str(selected_event_id) if selected_event_id else ALL_EVENTS,
        "current_user_id": user.pk,
        "is_admin": is_staffing_admin(user, selected_event_id)
        if selected_event_id
        else manages_any_staffing(user),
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

    context = _grid_context(request, selected_event_id, selected_date)
    context["schedule_layout"] = layout_choice(request)
    context["emails_changes"] = context["is_admin"] and any(
        notices.is_on(event) for event in context["events"] if selected_event_id in {None, event.pk}
    )
    return render(request, "staffing/grid.html", context)


def _mine_context(
    user: CustomUser,
    event_id: int | None,
    outcome: Outcome | None = None,
) -> dict[str, Any]:
    """Build the context shared by the "My duties" page and the fragment HTMX swaps in."""
    return {
        **my_context(user, event_id),
        "selected_event": str(event_id) if event_id else ALL_EVENTS,
        "staffing_error": outcome.error if outcome else None,
        "staffing_warning": outcome.warning if outcome else None,
    }


@require_safe
def mine_view(request: HttpRequest) -> HttpResponse:
    """
    Render the viewer's own duties and asks: the page volunteers land on.

    Most of them only want to know where they have to be next, which on the grid means looking for
    their own name in every room of every day.
    """
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    context = _mine_context(user, resolve_event_id(request))
    context["events"] = staffing_events(user)
    context["calendar_feed_url"] = views_ical.signed_feed_url(request, user)
    return render(request, "staffing/mine.html", context)


def mine_url(selected_event: str) -> str:
    """Return the address of "My duties", keeping the event filter when there is a valid one."""
    url = reverse("staffing_mine")
    if parse_id(selected_event) is None and selected_event != ALL_EVENTS:
        return url
    return f"{url}?{urlencode({'event': selected_event})}"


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


def _flash(request: HttpRequest, outcome: Outcome) -> None:
    """Keep the outcome of a change as messages, for the page the visitor is sent to next."""
    if outcome.error:
        messages.error(request, outcome.error)
    if outcome.warning:
        messages.warning(request, outcome.warning)


def respond(request: HttpRequest, duty: Duty, outcome: Outcome) -> HttpResponse:
    """
    Answer a change: the refreshed part of the page for HTMX, a redirect to the page otherwise.

    Most changes can be made both on the grid and on "My duties". The latter sends ``page=mine``.
    """
    user = cast("CustomUser", request.user)
    selected_event = request.POST.get("event", "")
    if request.POST.get("page") == "mine":
        if wants_htmx_fragment(request):
            context = _mine_context(user, parse_id(selected_event), outcome)
            return render(request, MINE_TEMPLATE, context)
        _flash(request, outcome)
        return redirect(mine_url(selected_event))
    if request.POST.get("page") == "availability":
        # The list of ratings given earlier, which only takes back.
        _flash(request, outcome)
        return redirect(f"{reverse('staffing_availability')}?event={duty.event_id}#rated")

    # The day on screen, so the grid does not jump to another one.
    on_screen = parse_iso_date(request.POST.get("date"))
    selected_date = on_screen or timezone.localtime(duty.start).date()
    if wants_htmx_fragment(request):
        event_id = parse_id(selected_event)
        context = _grid_context(request, event_id, selected_date, outcome)
        return render(request, GRID_TABLE_TEMPLATE, context)

    _flash(request, outcome)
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
    duty, role = duty_and_role(user, kind, duty_id, role_id)
    require_staffing_admin(user, duty.event_id)

    target_id = parse_id(request.POST.get("user_id"))
    target: CustomUser | None = None
    if target_id is not None:
        UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
        target = get_object_or_404(UserModel, pk=target_id)
        # The same answer as for an unknown id. The messages behind it name the person, so a manager
        # of one event could look up everybody that way. The picker offers nobody else.
        if not user.is_superuser and not is_volunteer_for(target, duty.event):
            raise Http404
    return respond(request, duty, services.assign(user, duty, role, slot_index, target))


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
    duty, role = duty_and_role(user, kind, duty_id, role_id)
    require_staffing_admin(user, duty.event_id)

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
    return respond(request, duty_of(assignment), outcome)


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
    return respond(request, duty, services.take(user, duty, role, slot_index))


# --------------------------------------------------------------------------------------------------
# A volunteer's asks and audience plans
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
    return respond(request, duty, services.ask(user, duty, role))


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
    return respond(request, duty, services.take_back(user, duty, role))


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
    return respond(request, duty_of(ask), services.move(user, ask, step))  # type: ignore[arg-type]


@require_POST
def choice_view(request: HttpRequest, kind: str, duty_id: int) -> HttpResponse:
    """Store the volunteer's plan to watch a talk ("attend"), or take back their answer ("")."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    duty = duty_or_404(user, kind, duty_id)
    match request.POST.get("choice", ""):
        case "":
            outcome = services.clear_answer(user, duty)
        case Wish.Kind.ATTEND if duty.kind == "talk":
            outcome = services.watch(user, duty)
        case _:
            raise Http404
    return respond(request, duty, outcome)
