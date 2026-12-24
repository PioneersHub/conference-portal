"""
On-site volunteer check-in board for staffing organizers.

Shows every duty currently running or starting within the next 60 minutes (configurable up to 4
hours), with each role slot clearly marked as checked in, waiting, or unfilled. Organizers toggle
check-in status with one click over HTMX, and the board refreshes automatically every 30 seconds.
"""

from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST, require_safe

from talks.models import Room, Talk
from talks.utils import wants_htmx_fragment
from utils.params import parse_id

from . import services
from .access import (
    is_volunteer_for,
    managed_staffing_events,
    require_volunteer,
    staffing_admin,
)
from .duties import Duty, HeldDuty, duty_of, sort_duties, with_duty
from .models import Assignment, Shift
from .views_availability import resolve_single_event


if TYPE_CHECKING:
    from datetime import datetime

    from events.models import Event
    from users.models import CustomUser

    from .models import StaffRole


_DEFAULT_WINDOW_MINUTES = 60
_MIN_WINDOW_MINUTES = 15
_MAX_WINDOW_MINUTES = 240
WINDOW_CHOICES = (30, 60, 120)


@dataclass(frozen=True)
class BoardPerson:
    """
    One person expected at a duty, with all their roles there.

    They walk in once, so they are checked in once, for every role they have in the duty.
    """

    user: CustomUser
    held: HeldDuty

    @property
    def assignment(self) -> Assignment:
        """Return one of their assignments, which stands for all of them in the check-in form."""
        return self.held.assignments[0]

    @property
    def checked_in_at(self) -> datetime | None:
        """Return when they were checked in, or None while any of their roles still waits."""
        times = [assignment.checked_in_at for assignment in self.held.assignments]
        return (
            max((time for time in times if time is not None), default=None) if all(times) else None
        )


@dataclass(frozen=True)
class BoardDuty:
    """One duty on the check-in board: who is expected, the unfilled roles, and when it starts."""

    duty: Duty
    people: list[BoardPerson]
    # The roles with open slots, one entry per slot.
    unfilled: list[StaffRole]
    minutes_to_start: int
    is_live: bool
    grid_url: str


def _parse_window(request: HttpRequest) -> int:
    """Return the requested lookahead window in minutes, clamped to a sensible range."""
    raw = request.POST.get("minutes") or request.GET.get("minutes")
    parsed = parse_id(raw)
    if parsed is None:
        return _DEFAULT_WINDOW_MINUTES
    return max(_MIN_WINDOW_MINUTES, min(_MAX_WINDOW_MINUTES, parsed))


def _window_duties(event: Event, window_minutes: int) -> list[Duty]:
    """Return active or upcoming duties of *event* within *window_minutes*."""
    now = timezone.now()
    cutoff = now + timedelta(minutes=window_minutes)
    talks = (
        Talk.objects.filter(
            event=event,
            room__isnull=False,
            hide=False,
            start_time__lte=cutoff,
            end_time__gt=now,
        )
        .scheduled()
        .select_related("room", "event")
    )
    shifts = Shift.objects.filter(
        station__event=event,
        start__lte=cutoff,
        end__gt=now,
    ).select_related("station__event")
    return sort_duties([*(Duty(t) for t in talks), *(Duty(s) for s in shifts)])


def _people(duty: Duty, rows: list[services.RoleSlots]) -> list[BoardPerson]:
    """Return everyone in *duty*, extra people included, in the order of their first role."""
    by_user: dict[int, list[Assignment]] = {}
    for row in rows:
        for assignment in row.rows:
            if assignment is not None:
                # The rows already know the role; without this each name would cost a query.
                assignment.role = row.role
                by_user.setdefault(assignment.user_id, []).append(assignment)
    return [BoardPerson(mine[0].user, HeldDuty(duty, tuple(mine))) for mine in by_user.values()]


def _board_context(user: CustomUser, event: Event, window_minutes: int) -> dict[str, Any]:
    """Build context for both the full check-in page and its HTMX refresh fragment."""
    now = timezone.now()
    duties = _window_duties(event, window_minutes)
    staffing = services.staffing_for(duties)

    board_duties: list[BoardDuty] = []

    for duty in duties:
        rows = staffing[duty.key]
        if not rows:
            continue
        delta_minutes = max(0, int((duty.start - now).total_seconds() // 60))
        day_str = timezone.localtime(duty.start).date().isoformat()
        grid_url = f"{reverse('staffing_grid')}?{urlencode({'event': event.pk, 'date': day_str})}"
        board_duties.append(
            BoardDuty(
                duty=duty,
                people=_people(duty, rows),
                unfilled=[row.role for row in rows for _open in range(row.open_count)],
                minutes_to_start=delta_minutes,
                is_live=duty.start <= now,
                grid_url=grid_url,
            ),
        )

    people = [person for item in board_duties for person in item.people]
    checked_in_count = sum(1 for person in people if person.checked_in_at is not None)
    return {
        "event": event,
        "events": managed_staffing_events(user),
        "selected_event": str(event.pk),
        "is_admin": True,
        "window_minutes": window_minutes,
        "window_choices": WINDOW_CHOICES,
        "board_duties": board_duties,
        "people_count": len(people),
        "checked_in_count": checked_in_count,
        "waiting_count": len(people) - checked_in_count,
        "open_count": sum(len(item.unfilled) for item in board_duties),
    }


@require_safe
def checkin_board_view(request: HttpRequest) -> HttpResponse:
    """Render the next-60-minutes on-site check-in board for staffing organizers."""
    user = staffing_admin(request)
    event = resolve_single_event(request, managed_staffing_events(user))
    window_minutes = _parse_window(request)
    context = _board_context(user, event, window_minutes)
    template = (
        "staffing/checkin.html#checkin-board"
        if wants_htmx_fragment(request)
        else "staffing/checkin.html"
    )
    return render(request, template, context)


@require_POST
def toggle_checkin_view(request: HttpRequest, assignment_id: int) -> HttpResponse:
    """
    Set an assigned volunteer's on-site check-in status to the one the organizer clicked.

    The form posts the wanted state (``checked`` is "1" or "0") instead of asking for a flip. Two
    organizers checking in the same person, a double click, or a click on a board that has not
    refreshed yet would otherwise undo each other. It counts for every role the person has in the
    duty.

    ``holder`` is the person the organizer saw. After a swap the spot is someone else's, and a click
    on the old name must not check them in: the board comes back with the new name instead.
    """
    user = staffing_admin(request)
    assignment = get_object_or_404(with_duty(Assignment.objects.all()), pk=assignment_id)
    duty = duty_of(assignment)
    if not managed_staffing_events(user).filter(pk=duty.event_id).exists():
        raise Http404
    wanted = request.POST.get("checked")
    if wanted not in {"0", "1"}:
        return HttpResponse(status=HTTPStatus.BAD_REQUEST)
    seen = request.POST.get("holder", "")

    with transaction.atomic():
        services.lock_staffing(duty.event_id)
        holder = Assignment.objects.filter(pk=assignment.pk).values("user_id")
        if seen.isdecimal():
            holder = holder.filter(user_id=int(seen))
        mine = Assignment.objects.filter(user_id__in=holder, **duty.filter())  # type: ignore[misc]
        # Only the roles not yet in the wanted state: the others keep who checked them in, and when.
        if wanted == "1":
            mine.filter(checked_in_at__isnull=True).update(
                checked_in_at=timezone.now(), checked_in_by=user
            )
        else:
            mine.update(checked_in_at=None, checked_in_by=None)

    window_minutes = _parse_window(request)
    if wants_htmx_fragment(request):
        return render(
            request,
            "staffing/checkin.html#checkin-board",
            _board_context(user, duty.event, window_minutes),
        )
    params = urlencode({"event": duty.event_id, "minutes": window_minutes})
    return redirect(f"{reverse('staffing_checkin')}?{params}")


@require_POST
def set_room_capacity_view(request: HttpRequest, room_id: int) -> HttpResponse:
    """Update a room's live capacity status (Open / Filling up / Full) as an event volunteer."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    room = get_object_or_404(Room.objects.select_related("event"), pk=room_id)
    if not room.event.is_active or not is_volunteer_for(user, room.event):
        raise Http404

    new_status = request.POST.get("status", "").strip()
    if new_status not in Room.CapacityStatus.values:
        return HttpResponse(status=HTTPStatus.BAD_REQUEST)

    room.capacity_status = new_status
    room.capacity_status_updated_at = timezone.now()
    room.save(update_fields=["capacity_status", "capacity_status_updated_at"])

    if wants_htmx_fragment(request):
        return render(
            request,
            "staffing/partials/room_capacity_controls.html",
            {"room": room, "include_badge_oob": True},
        )
    next_url = request.POST.get("next", "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("staffing_grid")
