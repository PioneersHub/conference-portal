"""
Administrator pages for the automatic allocation.

The overview shows how well an event is staffed, which duties need attention (flagged by their
volunteer, or no longer matching what the volunteer declared), and who declared what. It starts a
run. A run is computed in the background and shown as a preview: what it would add and remove, what
it could not fill and why. Nothing changes until the administrator applies it.
"""

from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import (
    gettext as _,
    ngettext,
)
from django.views.decorators.http import require_POST, require_safe

from talks.models import Room, Talk
from talks.utils import parse_iso_date, wants_htmx_fragment
from utils.params import parse_id

from . import allocation, notices, preferences, services
from .access import managed_staffing_events, staffing_admin, volunteers_of
from .duties import Duty, duty_of, with_duty
from .models import (
    AllocationRun,
    Assignment,
    GivenUp,
    Level,
    Shift,
    StaffRole,
    Station,
    VolunteerProfile,
)
from .views import respond
from .views_availability import resolve_single_event


if TYPE_CHECKING:
    from django.http import HttpRequest

    from events.models import Event
    from users.models import CustomUser


# Why a placement scored, in words. "fill" is left out: every placement fills a slot.
_SCORE_WORDS = {
    "request": lambda: _("asked for this"),
    "place": lambda: _("likes this place"),
    "role": lambda: _("likes this role"),
    "keep": lambda: _("was already assigned here"),
    "continuity": lambda: _("stays in the same place after a duty they already have"),
    "double_up": lambda: _("already here in another role"),
}


def _event_assignments(event: Event) -> list[Assignment]:
    """Return every assignment of the event, talks and shifts, with its duty loaded."""
    return list(
        with_duty(
            Assignment.objects.filter(
                Q(talk__event=event) | Q(shift__station__event=event),
            ).select_related("user"),
        ),
    )


# --------------------------------------------------------------------------------------------------
# Overview
# --------------------------------------------------------------------------------------------------
@dataclass
class RoleCoverage:
    """How many slots of one role exist in an event, and how many are filled."""

    role: StaffRole
    total: int = 0
    filled: int = 0

    @property
    def percent(self) -> int:
        """Return the filled share as a whole percentage, 100 when there is nothing to fill."""
        return round(100 * self.filled / self.total) if self.total else 100


@dataclass
class VolunteerRow:
    """One volunteer on the overview: what they declared and how much they do."""

    user: CustomUser
    profile: VolunteerProfile | None = None
    free_for: int = 0
    wishes: int = 0
    minutes: int = 0


@dataclass(frozen=True)
class Attention:
    """A spot an administrator should look at, and why: an assignment, or a spot given up."""

    user: CustomUser
    duty: Duty
    role: StaffRole
    reason: str


def _coverage(duties: list[Duty]) -> list[RoleCoverage]:
    """Return the slot counts per role over the given duties, in role order."""
    by_role: dict[int, RoleCoverage] = {}
    for rows in services.staffing_for(duties).values():
        for row in rows:
            coverage = by_role.setdefault(row.role.pk, RoleCoverage(row.role))
            coverage.total += len(row.slots)
            coverage.filled += len(row.slots) - row.open_count
    return sorted(by_role.values(), key=lambda c: (c.role.scope, c.role.order, c.role.name))


def _volunteer_rows(
    event: Event,
    duties: list[Duty],
    assignments: list[Assignment],
) -> list[VolunteerRow]:
    """Return every volunteer of the event, those who declared something first."""
    rows = {user.pk: VolunteerRow(user) for user in volunteers_of(event.pk)}
    profiles = [
        profile
        for profile in VolunteerProfile.objects.filter(event=event, user_id__in=rows)
        if profile.submitted_at
    ]
    known = preferences.declarations(profiles, duties)
    for profile in profiles:
        row = rows[profile.user_id]
        row.profile = profile
        fits = [known.fit(profile.pk, duty) for duty in duties]
        row.free_for = sum(1 for fit in fits if fit.is_candidate)
        row.wishes = sum(1 for fit in fits if fit.wants)
    seen: set[tuple[int, tuple[str, int]]] = set()
    for assignment in assignments:
        duty = duty_of(assignment)
        # Two roles in one duty are still one stretch of the person's time.
        if assignment.user_id in rows and (assignment.user_id, duty.key) not in seen:
            seen.add((assignment.user_id, duty.key))
            rows[assignment.user_id].minutes += duty.minutes
    return sorted(rows.values(), key=lambda r: (r.profile is None, r.user.label().lower()))


def _needs_attention(event: Event, assignments: list[Assignment]) -> list[Attention]:
    """
    Return the assignments an administrator should look at, in time order.

    A spot a volunteer gave up is listed while it stays open, with their reason. A coming duty held
    by a deactivated account needs someone else, since that person can no longer log in to see it.
    The same goes for someone who is no longer a volunteer, for example after losing the Discord
    role: they get no reminder and do not see the duty.
    A flag means the volunteer's free time no longer covers the duty. A mismatch comes from
    comparing the assignment with what they declared since: a place or role they ruled out, or a
    talk they will sit in the audience of.
    """
    profiles = {
        p.user_id: p
        for p in VolunteerProfile.objects.filter(
            event=event,
            user_id__in={a.user_id for a in assignments},
        )
    }
    duties = [duty_of(a) for a in assignments]
    known = preferences.declarations(profiles.values(), duties)
    volunteer_ids = {volunteer.pk for volunteer in volunteers_of(event.pk)}
    found = []
    now = timezone.now()
    for assignment, duty in zip(assignments, duties, strict=True):
        reason = ""
        if not assignment.user.is_active and duty.end > now:
            reason = _("The account is deactivated.")
        elif assignment.user_id not in volunteer_ids and duty.end > now:
            reason = _("No longer a volunteer for this event.")
        elif assignment.flag:
            reason = _("No longer free at this time.")
        elif assignment.user_id in profiles:
            reason = _mismatch(known, profiles[assignment.user_id], assignment, duty)
        if reason:
            found.append(Attention(assignment.user, duty, assignment.role, reason))
    found += _given_up_and_open(event)
    return sorted(found, key=lambda item: (item.duty.start, item.duty.place_name))


def _mismatch(
    known: preferences.Declarations,
    profile: VolunteerProfile,
    assignment: Assignment,
    duty: Duty,
) -> str:
    """Return how *assignment* goes against what the volunteer declared, or "" when it does not."""
    fit = known.fit(profile.pk, duty)
    # An ask covers only the role asked for, so it is checked against the role held.
    asked = fit.choice(assignment.role_id) is not None
    if fit.attending:
        return _("Plans to be in an audience at this time.")
    if not asked and fit.duty_level == Level.NEVER:
        return _("Ruled out this duty.")
    if not asked and fit.place_level == Level.NEVER:
        return _("Ruled out this place.")
    if not asked and known.role_level(profile.pk, assignment.role_id) == Level.NEVER:
        return _("Ruled out this role.")
    return ""


def _given_up_and_open(event: Event) -> list[Attention]:
    """Return the spots volunteers gave up that are still open and not over, with their reasons."""
    given = list(
        GivenUp.objects.filter(
            Q(talk__event=event) | Q(shift__station__event=event)
        ).select_related("user", "role", "talk__room", "talk__event", "shift__station__event"),
    )
    duties = {duty_of(item).key: duty_of(item) for item in given}  # type: ignore[arg-type]
    staffing = services.staffing_for(duties.values())
    now = timezone.now()
    found = []
    for item in given:
        duty = duty_of(item)  # type: ignore[arg-type]
        still_open = any(
            row.role.pk == item.role_id and row.is_open(item.slot_index)
            for row in staffing[duty.key]
        )
        if still_open and duty.end > now:
            reason = _("Gave up the spot: %(reason)s") % {
                "reason": item.reason or _("no reason given"),
            }
            found.append(Attention(item.user, duty, item.role, reason))
    return found


@require_safe
def allocation_view(request: HttpRequest) -> HttpResponse:
    """Render the allocation overview of one event."""
    user = staffing_admin(request)
    event = resolve_single_event(request, managed_staffing_events(user))
    duties = allocation.event_duties(event)
    assignments = _event_assignments(event)
    volunteers = _volunteer_rows(event, duties, assignments)
    scope_dates = sorted({timezone.localtime(duty.start).date() for duty in duties})
    scope_rooms = list(
        Room.objects.filter(
            event=event,
            pk__in={duty.obj.room_id for duty in duties if isinstance(duty.obj, Talk)},
        ).order_by("name"),
    )
    scope_stations = list(
        Station.objects.filter(
            event=event,
            pk__in={duty.obj.station_id for duty in duties if isinstance(duty.obj, Shift)},
        ).order_by("order", "name"),
    )
    context = {
        "event": event,
        "events": managed_staffing_events(user),
        "selected_event": str(event.pk),
        "is_admin": True,
        "coverage": _coverage(duties),
        "attention": _needs_attention(event, assignments),
        "volunteers": volunteers,
        "declared_count": sum(1 for row in volunteers if row.profile),
        "runs": AllocationRun.objects.filter(event=event).select_related(
            "created_by", "scope_room", "scope_station"
        )[:10],
        "modes": AllocationRun.Mode.choices,
        "scope_dates": scope_dates,
        "scope_rooms": scope_rooms,
        "scope_stations": scope_stations,
        "run_url": f"{reverse('staffing_allocation_run')}?event={event.pk}",
    }
    return render(request, "staffing/allocation.html", context)


def _parse_scope(request: HttpRequest, event: Event) -> allocation.AllocationScope:
    """Parse optional day and room/station scope fields from POST, scoped to *event*."""
    scope_date = parse_iso_date(request.POST.get("scope_date"))
    room_id: int | None = None
    station_id: int | None = None
    raw_place = request.POST.get("scope_place", "")
    if raw_place.startswith("room:"):
        candidate = parse_id(raw_place.removeprefix("room:"))
        if candidate is not None and Room.objects.filter(pk=candidate, event=event).exists():
            room_id = candidate
    elif raw_place.startswith("station:"):
        candidate = parse_id(raw_place.removeprefix("station:"))
        if candidate is not None and Station.objects.filter(pk=candidate, event=event).exists():
            station_id = candidate
    return allocation.AllocationScope(day=scope_date, room_id=room_id, station_id=station_id)


@require_POST
def start_run_view(request: HttpRequest) -> HttpResponse:
    """Start a run for one event and go to its page, where the preview appears when ready."""
    user = staffing_admin(request)
    event = resolve_single_event(request, managed_staffing_events(user))
    mode = request.POST.get("mode", "")
    if mode not in AllocationRun.Mode.values:
        mode = AllocationRun.Mode.FULL
    effort = allocation.EFFORTS.get(request.POST.get("effort", ""), allocation.EFFORTS["normal"])
    scope = _parse_scope(request, event)
    # One search at a time: each one uses several processor cores, and a second click on the button
    # should lead to the run in progress, not start another.
    try:
        run = allocation.start_run(event, user, mode, effort, scope=scope)
    except allocation.RunInProgressError as error:
        if error.run.event_id != event.pk:
            # No name and no link: the person may not know about the other event.
            messages.info(
                request,
                _("A plan for another event is being computed. Try again in a few minutes."),
            )
            return redirect(f"{reverse('staffing_allocation')}?event={event.pk}")
        messages.info(request, _("A plan for this event is already being computed."))
        return redirect("staffing_allocation_detail", run_id=error.run.pk)
    return redirect("staffing_allocation_detail", run_id=run.pk)


# --------------------------------------------------------------------------------------------------
# One run
# --------------------------------------------------------------------------------------------------
@dataclass
class Change:
    """One line of the preview: a person added to, or removed from, a role of a duty."""

    kind: str
    user: CustomUser | None
    role: StaffRole | None
    why: list[str] = field(default_factory=list)


@dataclass
class DutyChanges:
    """Every change the plan makes to one duty."""

    duty: Duty
    changes: list[Change] = field(default_factory=list)


@dataclass
class Gap:
    """A role of a duty that the plan leaves short, with the reasons in words."""

    duty: Duty
    role: StaffRole | None
    missing: int
    reasons: list[str]


@dataclass
class Lost:
    """A wish the plan does not grant, with the reason in words."""

    user: CustomUser | None
    duty: Duty
    role: StaffRole | None
    reason: str
    # The number of the ask in the volunteer's list for the day.
    choice: int = 1


@dataclass
class Load:
    """A volunteer's minutes on duty after the plan, with a bar length for the chart."""

    user: CustomUser | None
    minutes: int
    percent: int
    over: bool


Ref = tuple[str, int]


def _ref(item: dict[str, Any] | None) -> Ref | None:
    """Return the (kind, id) a stored plan names a duty by, or None."""
    return (item["duty"], item["id"]) if item else None


class _Lookup:
    """Resolves the ids stored in a run to users, duties, and roles, with four queries."""

    def __init__(self, run: AllocationRun, viewer: CustomUser) -> None:
        """Collect every id the run mentions and load the objects behind them."""
        self.viewer = viewer
        proposal, report = run.proposal, run.report
        entries = [*proposal.get("add", []), *proposal.get("keep", []), *proposal.get("remove", [])]
        refs: set[Ref] = {(i["duty"], i["id"]) for i in entries}
        user_ids = {item["user"] for item in entries}
        for lost in report.get("lost", []):
            user_ids |= {lost["user"], *lost["winners"]}
            refs.add((lost["duty"], lost["id"]))
            if lost.get("blocking"):
                refs.add((lost["blocking"]["duty"], lost["blocking"]["id"]))
        refs |= {(slot["duty"], slot["id"]) for slot in report.get("unfilled", [])}
        for change in report.get("tight", []):
            user_ids.add(change["user"])
            refs |= {(change["from"]["duty"], change["from"]["id"])}
            refs |= {(change["to"]["duty"], change["to"]["id"])}
        user_ids |= {int(user_id) for user_id in report.get("loads", {})}

        self.users = get_user_model().objects.in_bulk(user_ids)
        talks = Talk.objects.select_related("room", "event").in_bulk(
            {pk for kind, pk in refs if kind == "talk"},
        )
        shifts = Shift.objects.select_related("station__event").in_bulk(
            {pk for kind, pk in refs if kind == "shift"},
        )
        self.duties: dict[Ref, Duty] = {
            **{("talk", pk): Duty(talk) for pk, talk in talks.items()},
            **{("shift", pk): Duty(shift) for pk, shift in shifts.items()},
        }
        self.roles = StaffRole.objects.filter(event=run.event).in_bulk()

    def user(self, user_id: int) -> CustomUser | None:
        """Return a user, or None for an account deleted since the run."""
        return cast("CustomUser | None", self.users.get(user_id))

    def label(self, user_id: int) -> str:
        """Return a user's name, or a placeholder for an account deleted since the run."""
        user = self.user(user_id)
        return user.label() if user else _("(deleted user)")

    def duty(self, item: dict[str, Any] | None) -> Duty | None:
        """Return the duty a stored item names, or None when it was deleted since the run."""
        ref = _ref(item)
        return self.duties.get(ref) if ref else None


def _why(score: list[list[Any]], choice: int | None = None) -> list[str]:
    """Return the reasons a placement scored, in words, strongest first, with the choice number."""
    named = [(points, name) for name, points in score if name in _SCORE_WORDS]
    words = []
    for _points, name in sorted(named, key=lambda p: -abs(p[0])):
        if name == "request" and choice:
            words.append(_("asked for this, #%(number)s on their list") % {"number": choice})
        else:
            words.append(_SCORE_WORDS[name]())
    return words


def _changes(run: AllocationRun, lookup: _Lookup) -> list[DutyChanges]:
    """Return what the plan adds and removes, grouped by duty in time order."""
    by_duty: dict[Ref, DutyChanges] = {}
    for kind in ("add", "remove"):
        for item in run.proposal.get(kind, []):
            duty = lookup.duty(item)
            if duty is None:
                continue
            group = by_duty.setdefault(duty.key, DutyChanges(duty))
            group.changes.append(
                Change(
                    kind=kind,
                    user=lookup.user(item["user"]),
                    role=lookup.roles.get(item["role"]),
                    why=_why(item.get("score", []), item.get("choice")),
                ),
            )
    return sorted(by_duty.values(), key=lambda g: (g.duty.start, g.duty.place_name))


def _gap_reasons(slot: dict[str, Any]) -> list[str]:
    """Return, in words, why the people who could fill a short slot are not in it."""
    if not slot["eligible"]:
        return [_("Nobody is free here at this time.")]
    texts = {
        "elsewhere": lambda n: ngettext(
            "%(n)s volunteer is on duty elsewhere at that time",
            "%(n)s volunteers are on duty elsewhere at that time",
            n,
        ),
        "limit": lambda n: ngettext(
            "%(n)s volunteer has reached their daily limit",
            "%(n)s volunteers have reached their daily limit",
            n,
        ),
        "tight": lambda n: ngettext(
            "%(n)s volunteer would have to change places too quickly",
            "%(n)s volunteers would have to change places too quickly",
            n,
        ),
        "same_talk": lambda n: ngettext(
            "%(n)s volunteer already has another role here",
            "%(n)s volunteers already have another role here",
            n,
        ),
        "balance": lambda n: ngettext(
            "%(n)s volunteer already does a fair share",
            "%(n)s volunteers already do a fair share",
            n,
        ),
        "other": lambda n: ngettext(
            "%(n)s volunteer fits better elsewhere in the plan",
            "%(n)s volunteers fit better elsewhere in the plan",
            n,
        ),
    }
    # In the order of ``texts``, not the stored one: PostgreSQL's jsonb returns object keys sorted
    # by length, so the stored order differs between databases. An unknown code from a newer run
    # is left out rather than raising.
    counts = slot["reasons"]
    return [texts[code](counts[code]) % {"n": counts[code]} for code in texts if code in counts]


def _lost_reason(lost: dict[str, Any], lookup: _Lookup) -> str:
    """Return, in words, why a wish was not granted."""
    winners = ", ".join(lookup.label(user_id) for user_id in lost["winners"])
    if lost["reason"] == "full":
        return _("The role was already filled by an assignment that stays.")
    if lost["reason"] == "own_choice":
        return _("Gets another of their asks at that time instead.")
    if lost["reason"] == "elsewhere":
        blocking = lookup.duty(lost.get("blocking"))
        return _("Needed at the same time in: %(talk)s") % {
            "talk": services.label_for(lookup.viewer, blocking) if blocking else "?",
        }
    if lost["reason"] == "contested":
        return _(
            "%(winners)s also asked for it, and has a lower load or answered earlier.",
        ) % {"winners": winners}
    if winners:
        return _("The plan works out better with %(winners)s here.") % {"winners": winners}
    return _("It did not fit the rest of the plan, for example a daily limit or a change of place.")


def _loads(run: AllocationRun, lookup: _Lookup) -> list[Load]:
    """Return the minutes per volunteer after the plan, the busiest first."""
    loads = {int(user_id): minutes for user_id, minutes in run.report.get("loads", {}).items()}
    longest = max(loads.values(), default=0) or 1
    share = run.report.get("fair_share", 0)
    return [
        Load(
            user=lookup.user(user_id),
            minutes=minutes,
            percent=round(100 * minutes / longest),
            over=minutes > share,
        )
        for user_id, minutes in sorted(loads.items(), key=lambda item: (-item[1], item[0]))
    ]


def _report_rows(run: AllocationRun, lookup: _Lookup) -> dict[str, Any]:
    """Return the gaps, lost wishes, and tight changes of a run, in words."""
    report = run.report
    gaps = []
    for slot in report.get("unfilled", []):
        duty = lookup.duty(slot)
        if duty is not None:
            gaps.append(
                Gap(duty, lookup.roles.get(slot["role"]), slot["missing"], _gap_reasons(slot)),
            )
    lost = []
    for item in report.get("lost", []):
        duty = lookup.duty(item)
        if duty is not None:
            lost.append(
                Lost(
                    lookup.user(item["user"]),
                    duty,
                    lookup.roles.get(item["role"]),
                    _lost_reason(item, lookup),
                    item.get("choice", 1),
                ),
            )
    tight = [
        (lookup.label(change["user"]), lookup.duty(change["from"]), lookup.duty(change["to"]))
        for change in report.get("tight", [])
    ]
    return {"gaps": gaps, "lost": lost, "tight": tight}


def _run_context(run: AllocationRun, viewer: CustomUser) -> dict[str, Any]:
    """Build the context of a run's page from the ids stored with it."""
    lookup = _Lookup(run, viewer)
    is_preview = run.status == AllocationRun.Status.PREVIEW
    return {
        "run": run,
        "event": run.event,
        "selected_event": str(run.event_id),
        "is_admin": True,
        "is_running": run.status == AllocationRun.Status.RUNNING
        and not allocation.has_timed_out(run),
        "timed_out": allocation.has_timed_out(run),
        "is_preview": is_preview,
        "is_stale": is_preview and allocation.is_stale(run),
        "emails_changes": is_preview and notices.is_on(run.event),
        "changes": _changes(run, lookup),
        "added": len(run.proposal.get("add", [])),
        "removed": len(run.proposal.get("remove", [])),
        "kept": len(run.proposal.get("keep", [])),
        **_report_rows(run, lookup),
        "loads": _loads(run, lookup),
    }


def _get_run(request: HttpRequest, run_id: int) -> AllocationRun:
    """Return a run of an event the administrator can see, or raise 404."""
    user = staffing_admin(request)
    return get_object_or_404(
        AllocationRun.objects.select_related("event", "created_by", "scope_room", "scope_station"),
        pk=run_id,
        event__in=managed_staffing_events(user),
    )


@require_safe
def run_detail_view(request: HttpRequest, run_id: int) -> HttpResponse:
    """Render one run: still computing, a preview to apply or discard, or the record of it."""
    run = _get_run(request, run_id)
    if (
        wants_htmx_fragment(request)
        and run.status == AllocationRun.Status.RUNNING
        and not allocation.has_timed_out(run)
    ):
        return HttpResponse(status=HTTPStatus.NO_CONTENT)
    context = _run_context(run, cast("CustomUser", request.user))
    if wants_htmx_fragment(request):
        return render(request, "staffing/allocation_run.html#run-body", context)
    return render(request, "staffing/allocation_run.html", context)


@require_POST
def apply_run_view(request: HttpRequest, run_id: int) -> HttpResponse:
    """Apply a preview exactly as shown, unless something changed since it was computed."""
    run = _get_run(request, run_id)
    try:
        allocation.apply_run(run, cast("CustomUser", request.user))
    except allocation.RunNotApplicableError:
        messages.error(
            request,
            _(
                "This plan was not applied. Something changed since it was computed, or it was "
                "already applied or discarded. Start a new run.",
            ),
        )
    else:
        messages.success(request, _("The plan is applied."))
        if notices.is_on(run.event):
            notices.send_changes_task.enqueue(run.event_id, request.build_absolute_uri("/"))
            messages.info(request, _("Everyone whose duties changed gets an email."))
    return redirect("staffing_allocation_detail", run_id=run.pk)


@require_POST
def discard_run_view(request: HttpRequest, run_id: int) -> HttpResponse:
    """Discard a preview and return to the overview."""
    run = _get_run(request, run_id)
    allocation.discard_run(run)
    return redirect(f"{reverse('staffing_allocation')}?event={run.event_id}")


# --------------------------------------------------------------------------------------------------
# Locks
# --------------------------------------------------------------------------------------------------
@require_POST
def toggle_lock_view(request: HttpRequest, assignment_id: int) -> HttpResponse:
    """
    Lock or unlock one assignment, so the next automatic run keeps it or may replace it.

    Only automatic assignments can be replaced at all, so only they have a lock to toggle.
    """
    user = staffing_admin(request)
    events = managed_staffing_events(user)
    assignment = with_duty(
        Assignment.objects.filter(pk=assignment_id, source=Assignment.Source.AUTO).filter(
            Q(talk__event__in=events) | Q(shift__station__event__in=events),
        ),
    ).first()
    if assignment is None:
        raise Http404
    duty = duty_of(assignment)
    with transaction.atomic():
        # Under the event's staffing lock, like every other change to assignments. Otherwise a lock
        # set while a plan is being applied could commit after the plan's staleness check, and the
        # plan would still replace the assignment that was just locked.
        services.lock_staffing(duty.event_id)
        current = Assignment.objects.filter(pk=assignment.pk).first()
        if current is None:
            raise Http404
        current.locked = not current.locked
        current.save(update_fields=["locked"])
    return respond(request, duty, services.Outcome())
