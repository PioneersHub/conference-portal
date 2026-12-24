"""
The automatic allocation, from the database's point of view.

Reads an event's talks and shifts, roles, assignments, and declared preferences into a
``solver.Problem``, runs the solver, stores the result as a preview, and later applies exactly that
preview. The rules themselves live in ``staffing.solver``, which knows nothing about the database.

The solver sees talks and shifts alike, as duties with an integer id and a place. A talk keeps its
own id and a shift gets its id negated, so the two never collide; rooms and stations are told apart
the same way.
"""

import hashlib
import json
import operator
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import timedelta
from functools import reduce
from typing import TYPE_CHECKING, Any, Self

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.tasks import task
from django.utils import timezone

from talks.models import Talk

from . import preferences, services, solver
from .access import volunteers_of
from .duties import Duty, duty_of, overlapping, sort_duties, with_duty
from .models import (
    AllocationRun,
    Assignment,
    GivenUp,
    Level,
    Shift,
    StaffingSettings,
    StaffRole,
    SwapOffer,
    VolunteerProfile,
)


if TYPE_CHECKING:
    from datetime import date, datetime

    from events.models import Event
    from users.models import CustomUser


logger = structlog.get_logger(__name__)

# A run still marked as running after this long was lost, for example to a restart of the server.
RUN_TIMEOUT_SECONDS = 600

# Search budget per day, in the solver's deterministic work units, by the name an admin picks.
EFFORTS = {"quick": 10, "normal": 30, "thorough": 90}


class RunNotApplicableError(Exception):
    """Raised when a run cannot be applied: it is not a preview, or its inputs changed since."""


class RunInProgressError(Exception):
    """Raised when a run is started for an event that already has one being computed."""

    def __init__(self, run: AllocationRun) -> None:
        """Keep the run in progress, so the caller can lead the user to it."""
        super().__init__(f"Run {run.pk} is still being computed")
        self.run = run


# --------------------------------------------------------------------------------------------------
# From the database to a problem
# --------------------------------------------------------------------------------------------------
def _now() -> datetime:
    """Return the moment that separates the talks that are over from those still to plan."""
    return timezone.now()


def _minute(moment: datetime) -> int:
    """Return a moment as whole minutes on one shared clock."""
    return int(moment.timestamp() // 60)


def _weights(config: StaffingSettings) -> solver.Weights:
    """Return the solver weights for an event, with the fairness terms scaled by its setting."""
    base = solver.Weights()
    return solver.Weights(
        over_share_per_minute=base.over_share_per_minute * config.fairness // 100,
        peak_per_minute=base.peak_per_minute * config.fairness // 100,
    )


def solver_id(duty: Duty) -> int:
    """Return the id the solver knows *duty* by: the talk's id, or the shift's id negated."""
    return duty.pk if duty.kind == "talk" else -duty.pk


def duty_ref(duty_id: int) -> tuple[str, int]:
    """Return ("talk", id) or ("shift", id) for an id the solver used."""
    return ("talk", duty_id) if duty_id > 0 else ("shift", -duty_id)


def _place_id(duty: Duty) -> int:
    """Return the id the solver knows the duty's place by: a room's id, or a station's negated."""
    kind, pk = duty.place
    return int(pk or 0) if kind == "room" else -int(pk or 0)


def _role_scope(kind: str) -> str:
    """Return the scope a role must have to be filled in a duty of *kind*."""
    return StaffRole.Scope.TALKS if kind == "talk" else StaffRole.Scope.SHIFTS


def event_duties(event: Event) -> list[Duty]:
    """
    Return the duties the allocation looks at: the event's shifts, and its talks in a room.

    A hidden or unscheduled talk is left out. Volunteers cannot see it, so nobody is sent there.
    """
    talks = (
        Talk.objects.filter(event=event, room__isnull=False, hide=False)
        .scheduled()
        .select_related("room", "event")
    )
    shifts = Shift.objects.filter(station__event=event).select_related("station__event")
    return sort_duties([*(Duty(t) for t in talks), *(Duty(s) for s in shifts)])


@dataclass(frozen=True)
class AllocationScope:
    """
    Optional day and/or place filter limiting which duties a run may plan or replace.

    Duties outside the scope remain in the problem as fixed load, so existing assignments on other
    days or in other rooms are never touched and still count toward fairness, daily limits,
    overlaps, and tight room changes.
    """

    day: date | None = None
    room_id: int | None = None
    station_id: int | None = None

    @classmethod
    def from_run(cls, run: AllocationRun) -> Self:
        """Build the scope stored on *run*."""
        return cls(
            day=run.scope_date,
            room_id=run.scope_room_id,
            station_id=run.scope_station_id,
        )

    def includes(self, duty: Duty) -> bool:
        """Return whether *duty* falls inside this scope."""
        if self.day is not None and timezone.localtime(duty.start).date() != self.day:
            return False
        if self.room_id is not None and duty.place != ("room", self.room_id):
            return False
        return not (self.station_id is not None and duty.place != ("station", self.station_id))


class _ProblemBuilder:
    """
    Reads one event into a ``solver.Problem``.

    A class only to share what several steps need: the duties, which of them are over, and which
    existing assignments this run has to leave alone.
    """

    def __init__(
        self,
        event: Event,
        mode: str,
        now: datetime,
        scope: AllocationScope | None = None,
    ) -> None:
        """Load the duties and the current assignments of *event*."""
        self.event = event
        self.scope = scope or AllocationScope()
        self.duties = event_duties(event)
        # Duties that already ended or lie outside the scope take part only as load: they are not
        # replanned, and their existing assignments stay fixed for fairness and overlap checks.
        self.over = {d.key for d in self.duties if d.end <= now}
        self.in_scope = {d.key for d in self.duties if self.scope.includes(d)}
        self.coming = [d for d in self.duties if d.key not in self.over and d.key in self.in_scope]
        # Nobody is moved off a duty that is running, or close enough to its start that volunteers
        # may already take open spots in it: the people there are on their way or at work. Such a
        # duty can still get help for an empty slot.
        soon = now + timedelta(minutes=services.take_window_minutes(event))
        self.started = {d.key for d in self.coming if d.start <= soon}
        self.roles = list(StaffRole.objects.filter(event=event))
        self.replaceable: list[Assignment] = []
        self.kept: list[Assignment] = []
        # Assignments in this event's hidden talks: not planned here, but the person is busy then.
        self.outside: list[Assignment] = []
        known = {d.key for d in self.duties}
        # A role that was switched off, or moved from talks to shifts, has no slots to plan here, so
        # its assignments could only be taken away. They stay, as the admin form promises.
        planned_roles = {(role.pk, role.scope) for role in self.roles if role.is_active}
        for assignment in with_duty(
            Assignment.objects.filter(Q(talk__event=event) | Q(shift__station__event=event)),
        ):
            key = duty_of(assignment).key
            if key not in known:
                self.outside.append(assignment)
                continue
            # Only unlocked, unflagged automatic assignments inside the scope, in "plan again" mode.
            may_replace = (
                mode == AllocationRun.Mode.FULL
                and key not in self.over
                and key not in self.started
                and key in self.in_scope
                and (assignment.role_id, _role_scope(key[0])) in planned_roles
                and not assignment.is_kept_on_rerun
                and not assignment.flag
            )
            (self.replaceable if may_replace else self.kept).append(assignment)
        self.profiles = self._profiles()
        self.user_of = {profile.pk: profile.user_id for profile in self.profiles}
        self.known = preferences.declarations(self.profiles, self.coming)

    def _profiles(self) -> list[VolunteerProfile]:
        """
        Return the volunteers who take part, in the order they first answered.

        Only people who declared something, and who are still volunteers of the event: someone who
        lost their staff role since is not planned any more.
        """
        still_volunteers = {user.pk for user in volunteers_of(self.event.pk)}
        return list(
            VolunteerProfile.objects.filter(
                event=self.event,
                submitted_at__isnull=False,
                user_id__in=still_volunteers,
            ).order_by("submitted_at", "pk"),
        )

    def _open_slots(self) -> list[solver.OpenSlots]:
        """Return how many people each role of each coming duty still needs."""
        kept_count: dict[tuple[tuple[str, int], int], int] = defaultdict(int)
        for assignment in self.kept:
            kept_count[duty_of(assignment).key, assignment.role_id] += 1
        staffing = services.staffing_for(self.coming)
        return [
            solver.OpenSlots(
                solver_id(duty),
                row.role.pk,
                len(row.slots) - kept_count[duty.key, row.role.pk],
            )
            for duty in self.coming
            for row in staffing[duty.key]
        ]

    def _given_up_roles(self) -> dict[tuple[int, tuple[str, int]], set[int]]:
        """Return the roles people gave up or swapped away, by user id and duty key."""
        spots = [
            *GivenUp.objects.filter(role__event=self.event).values_list(
                "user_id", "talk_id", "shift_id", "role_id"
            ),
            *SwapOffer.objects.filter(
                status=SwapOffer.Status.ACCEPTED, assignment__role__event=self.event
            ).values_list(
                "offered_by_id",
                "assignment__talk_id",
                "assignment__shift_id",
                "assignment__role_id",
            ),
        ]
        found: dict[tuple[int, tuple[str, int]], set[int]] = defaultdict(set)
        for user_id, talk_id, shift_id, role_id in spots:
            key = ("talk", talk_id) if talk_id else ("shift", shift_id)
            found[user_id, key].add(role_id)
        return found

    def _candidates(self) -> list[solver.CandidateIn]:
        """Return every coming duty each volunteer may be placed in, from what they declared."""
        active_roles = {role.pk for role in self.roles if role.is_active}
        given_up = self._given_up_roles()
        candidates = []
        for profile in self.profiles:
            for duty in self.coming:
                fit = self.known.fit(profile.pk, duty)
                if not fit.is_candidate:
                    continue
                free_here = fit.free and fit.level != Level.NEVER
                # An ask for a role that was switched off since has nothing to fill.
                asks = tuple((role_id, c) for role_id, c in fit.asks if role_id in active_roles)
                listed = tuple((r, n) for r, n in fit.places if r in active_roles)
                if not free_here and not asks:
                    continue
                candidates.append(
                    solver.CandidateIn(
                        volunteer_id=profile.user_id,
                        talk_id=solver_id(duty),
                        place_level=fit.level if free_here else None,
                        asks=asks,
                        listed=listed,
                        given_up=frozenset(given_up.get((profile.user_id, duty.key), ())),
                    ),
                )
        return sorted(candidates, key=lambda c: (c.volunteer_id, c.talk_id))

    def _busy(self) -> list[solver.BusyIn]:
        """
        Return the time each volunteer must be elsewhere.

        That is time they reserved to sit in an audience, and every duty they hold that this run
        does not plan: in a hidden talk of this event, or in another event (a co-located one, say).
        Leaving those out let a run put someone in two places at once.
        """
        busy = [
            solver.BusyIn(self.user_of[profile_id], _minute(start), _minute(end))
            for profile_id, times in self.known.attending.items()
            for start, end in times
        ]
        pool = set(self.user_of.values())
        busy.extend(
            solver.BusyIn(a.user_id, _minute(duty.start), _minute(duty.end), _place_id(duty))
            for a in [*self.outside, *self._assignments_in_other_events(pool)]
            if a.user_id in pool
            for duty in [duty_of(a)]
        )
        return sorted(busy, key=lambda b: (b.volunteer_id, b.start, b.end, b.place_id or 0))

    def _assignments_in_other_events(self, pool: set[int]) -> list[Assignment]:
        """Return the pool's assignments in other events, near enough in time to matter."""
        if not pool or not self.coming:
            return []
        # ``overlapping`` has strict bounds, and the solver counts a gap of exactly the transition
        # time as tight, so reach one minute further or that duty would be left out.
        minutes = StaffingSettings.for_event(self.event).transition_minutes
        reach = timedelta(minutes=minutes + 1)
        start = min(d.start for d in self.coming) - reach
        end = max(d.end for d in self.coming) + reach
        return list(
            with_duty(
                Assignment.objects.filter(user_id__in=pool)
                .exclude(Q(talk__event=self.event) | Q(shift__station__event=self.event))
                .filter(overlapping(start, end)),
            ),
        )

    def _volunteer(self, rank: int, profile: VolunteerProfile) -> solver.VolunteerIn:
        """Return one volunteer as the solver sees them."""
        levels = tuple(
            sorted(
                (role.pk, self.known.role_level(profile.pk, role.pk))
                for role in self.roles
                if self.known.role_level(profile.pk, role.pk) != Level.HAPPY
            ),
        )
        return solver.VolunteerIn(
            id=profile.user_id,
            submit_rank=rank,
            max_minutes_per_day=profile.max_minutes_per_day,
            role_levels=levels,
        )

    def build(self) -> solver.Problem:
        """Return the problem."""
        config = StaffingSettings.for_event(self.event)
        pool = set(self.user_of.values())
        return solver.Problem(
            talks=tuple(
                solver.TalkIn(
                    id=solver_id(duty),
                    room_id=_place_id(duty),
                    start=_minute(duty.start),
                    end=_minute(duty.end),
                    day=timezone.localtime(duty.start).toordinal(),
                )
                for duty in self.duties
            ),
            roles=tuple(
                solver.RoleIn(role.pk, role.importance, role.combinable) for role in self.roles
            ),
            open_slots=tuple(self._open_slots()),
            volunteers=tuple(
                self._volunteer(rank, profile) for rank, profile in enumerate(self.profiles)
            ),
            candidates=tuple(self._candidates()),
            fixed=tuple(
                sorted(
                    (
                        solver.FixedIn(a.user_id, solver_id(duty_of(a)), a.role_id)
                        for a in self.kept
                        if a.user_id in pool
                    ),
                    key=lambda f: (f.volunteer_id, f.talk_id, f.role_id),
                ),
            ),
            busy=tuple(self._busy()),
            previous=frozenset(
                (a.user_id, solver_id(duty_of(a)), a.role_id) for a in self.replaceable
            ),
            weights=_weights(config),
            transition_minutes=config.transition_minutes,
            forbid_tight_changes=config.forbid_tight_changes,
        )


def build_problem(
    event: Event,
    mode: str,
    *,
    now: datetime | None = None,
    scope: AllocationScope | None = None,
) -> solver.Problem:
    """
    Return the allocation problem for *event* as it stands in the database right now.

    Duties that already ended or fall outside *scope* take part only as load: their assignments
    count toward fairness, and their slots are neither filled nor changed.
    """
    return _ProblemBuilder(event, mode, now or _now(), scope=scope).build()


def fingerprint(problem: solver.Problem) -> str:
    """
    Return a hash of everything a plan is computed from.

    Two problems with the same fingerprint give the same plan, so a preview may be applied as long
    as the fingerprint of the current state still matches the one stored with it.
    """

    def plain(value: object) -> object:
        # Sets have no order of their own, so they are written sorted.
        return sorted(value) if isinstance(value, frozenset) else str(value)

    text = json.dumps(asdict(problem), default=plain, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


# --------------------------------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------------------------------
def _ref(duty_id: int) -> dict[str, Any]:
    """Return how a stored plan names a duty: {"duty": "talk" or "shift", "id": ...}."""
    kind, pk = duty_ref(duty_id)
    return {"duty": kind, "id": pk}


def _proposal(problem: solver.Problem, solution: solver.Solution, event: Event) -> dict[str, Any]:
    """
    Return the plan as changes to the current staffing: what to add, keep, and remove.

    "Keep" and "remove" are about the earlier automatic assignments that this run was allowed to
    replace. Everything else that exists stays as it is and is not listed.
    """
    replaceable = {
        (a.user_id, solver_id(duty_of(a)), a.role_id): a.pk
        for a in with_duty(
            Assignment.objects.filter(Q(talk__event=event) | Q(shift__station__event=event)),
        )
        if (a.user_id, solver_id(duty_of(a)), a.role_id) in problem.previous
    }
    candidates = {(c.volunteer_id, c.talk_id): c for c in problem.candidates}
    add, keep = [], []
    for placement in solution.placements:
        key = (placement.volunteer_id, placement.talk_id, placement.role_id)
        candidate = candidates.get((placement.volunteer_id, placement.talk_id))
        entry = {
            "user": placement.volunteer_id,
            **_ref(placement.talk_id),
            "role": placement.role_id,
            "score": [list(item) for item in placement.score],
            # The ask's number in the volunteer's list, so the preview can say "#2 on their list".
            "choice": candidate.number(placement.role_id) if candidate else None,
        }
        if key in replaceable:
            keep.append({**entry, "assignment": replaceable.pop(key)})
        else:
            add.append(entry)
    remove = [
        {"user": user_id, **_ref(duty_id), "role": role_id, "assignment": pk}
        for (user_id, duty_id, role_id), pk in sorted(replaceable.items())
    ]
    return {"add": add, "keep": keep, "remove": remove}


def _report(problem: solver.Problem, solution: solver.Solution) -> dict[str, Any]:
    """Return the explanations and numbers that the preview page shows."""
    open_total = sum(max(slots.count, 0) for slots in problem.open_slots)
    return {
        "open_slots": open_total,
        "filled": len(solution.placements),
        "volunteers": len(problem.volunteers),
        "objective": solution.objective,
        "fair_share": solution.fair_share,
        "loads": {str(user_id): minutes for user_id, minutes in sorted(solution.loads.items())},
        "tight": [
            {"user": user_id, "from": _ref(first), "to": _ref(second)}
            for user_id, first, second in solution.tight_changes
        ],
        "unfilled": [
            {
                **_ref(slot.talk_id),
                "role": slot.role_id,
                "missing": slot.missing,
                "eligible": slot.eligible,
                "reasons": dict(slot.reasons),
            }
            for slot in solver.explain_unfilled(problem, solution)
        ],
        "lost": [
            {
                "user": lost.volunteer_id,
                **_ref(lost.talk_id),
                "role": lost.role_id,
                "reason": lost.reason,
                "blocking": _ref(lost.blocking_talk_id) if lost.blocking_talk_id else None,
                "winners": list(lost.winners),
                "choice": lost.number,
            }
            for lost in solver.explain_lost_requests(problem, solution)
        ],
    }


def execute_run(run_id: int) -> None:
    """
    Compute the plan for a run and store it as a preview.

    Nothing is assigned yet. A failure is recorded on the run and logged instead of raised, because
    this usually runs in a background thread where nobody would see the exception.
    """
    try:
        fields = _plan_fields(AllocationRun.objects.select_related("event").get(pk=run_id))
    except Exception as error:
        logger.exception("staffing_allocation_failed", run_id=run_id)
        fields = _failure_fields(error)
    try:
        _finish_run(run_id, fields)
    except Exception as error:
        # The plan itself could not be stored (a database error, say). Record that much at least,
        # or the run would look busy until it times out.
        logger.exception("staffing_allocation_not_saved", run_id=run_id)
        _finish_run(run_id, _failure_fields(error))


def _plan_fields(run: AllocationRun) -> dict[str, Any]:
    """Compute the plan of *run* and return the fields that store it as a preview."""
    now = _now()
    problem = build_problem(run.event, run.mode, now=now, scope=AllocationScope.from_run(run))
    solution = solver.solve(problem, effort=run.effort, workers=settings.STAFFING_SOLVER_WORKERS)
    return {
        "input_hash": fingerprint(problem),
        "planned_at": now,
        "solver_status": solution.status,
        "seconds": solution.seconds,
        "proposal": _proposal(problem, solution, run.event),
        "report": _report(problem, solution),
        "status": AllocationRun.Status.PREVIEW,
    }


def _failure_fields(error: Exception) -> dict[str, Any]:
    """Return the fields that record *error* on a failed run."""
    return {
        "status": AllocationRun.Status.FAILED,
        "report": {"error": f"{type(error).__name__}: {error}"},
    }


def _finish_run(run_id: int, fields: dict[str, Any]) -> None:
    """
    Store the result of a run, but only while it is still marked as running.

    A run that took longer than ``RUN_TIMEOUT_SECONDS`` may have been marked failed meanwhile, so
    that a new run could start. Its late result must not bring it back as a preview.
    """
    running = AllocationRun.objects.filter(pk=run_id, status=AllocationRun.Status.RUNNING)
    if not running.update(**fields):
        logger.warning("staffing_allocation_result_dropped", run_id=run_id)


@task
def execute_run_task(run_id: int) -> None:
    """Django 6 task wrapper around ``execute_run``."""
    execute_run(run_id)


def running_run(event: Event) -> AllocationRun | None:
    """
    Return the run of *event* that is being computed right now, if there is one.

    A run still marked as running after ``RUN_TIMEOUT_SECONDS`` lost its thread, most often to a
    restart during a deploy. It is marked failed here, so it stops blocking new runs and a thread
    that does finish late cannot turn it into a preview.
    """
    running = AllocationRun.objects.filter(event=event, status=AllocationRun.Status.RUNNING)
    cutoff = timezone.now() - timedelta(seconds=RUN_TIMEOUT_SECONDS)
    if running.filter(created_at__lt=cutoff).update(
        status=AllocationRun.Status.FAILED,
        report={"error": "The computation did not finish. It may have been stopped by a restart."},
    ):
        logger.warning("staffing_allocation_timed_out", event_id=event.pk)
    return running.first()


def _running_elsewhere(event: Event) -> AllocationRun | None:
    """Return a run of another event that is being computed, leaving out those that got lost."""
    cutoff = timezone.now() - timedelta(seconds=RUN_TIMEOUT_SECONDS)
    running = AllocationRun.objects.filter(status=AllocationRun.Status.RUNNING)
    return running.filter(created_at__gte=cutoff).exclude(event=event).first()


def create_run(
    event: Event,
    user: CustomUser | None,
    mode: str,
    effort: int,
    *,
    scope: AllocationScope | None = None,
) -> AllocationRun:
    """
    Create a run that is still to be computed, unless another one is being computed.

    Only one run may be computed at a time, because each search keeps several processor cores of the
    web server busy. The check and the insert happen under the event's staffing lock, so two clicks
    that arrive together cannot both pass the check. Raises ``RunInProgressError`` for the second
    one. Two runs of different events that start at the same instant still can: that is rare, and
    only makes the pages slower for a while.
    """
    resolved = scope or AllocationScope()
    with transaction.atomic():
        services.lock_staffing(event.pk)
        running = running_run(event) or _running_elsewhere(event)
        if running is not None:
            raise RunInProgressError(running)
        return AllocationRun.objects.create(
            event=event,
            created_by=user,
            mode=mode,
            effort=effort,
            scope_date=resolved.day,
            scope_room_id=resolved.room_id,
            scope_station_id=resolved.station_id,
        )


def start_run(
    event: Event,
    user: CustomUser,
    mode: str,
    effort: int,
    *,
    scope: AllocationScope | None = None,
) -> AllocationRun:
    """
    Create a run and compute its plan, in the background unless the setting says otherwise.

    The search can take longer than a web request is allowed to. The thread starts only after the
    request's transaction commits, because it uses its own connection and would not see the run
    before that. Raises ``RunInProgressError`` like ``create_run``.
    """
    run = create_run(event, user, mode, effort, scope=scope)
    execute_run_task.enqueue(run.pk)
    run.refresh_from_db()
    return run


def has_timed_out(run: AllocationRun) -> bool:
    """Return whether a run has been "running" for longer than any search can take."""
    age = (timezone.now() - run.created_at).total_seconds()
    return run.status == AllocationRun.Status.RUNNING and age > RUN_TIMEOUT_SECONDS


def is_stale(run: AllocationRun) -> bool:
    """
    Return whether the schedule, staffing, or preferences changed since the preview.

    Evaluates the problem at ``run.planned_at``, the moment the plan was built at, so unrelated
    wall-clock ticks (another talk ending or entering its take window) do not invalidate a preview
    while an admin is reviewing it. The clock still matters for the duties the plan changes: see
    ``_removes_a_duty_about_to_start`` and ``_adds_a_finished_duty``.
    """
    # Runs from before ``planned_at`` existed were planned moments after they were created.
    planned_at = run.planned_at or run.created_at
    if (
        fingerprint(
            build_problem(
                run.event,
                run.mode,
                now=planned_at,
                scope=AllocationScope.from_run(run),
            ),
        )
        != run.input_hash
    ):
        return True
    proposal = run.proposal or {}
    return _removes_a_duty_about_to_start(run, proposal) or _adds_a_finished_duty(proposal)


def _removes_a_duty_about_to_start(run: AllocationRun, proposal: dict[str, Any]) -> bool:
    """Return whether the plan takes someone off a duty that has entered its take window."""
    removed_ids = [item["assignment"] for item in proposal.get("remove", [])]
    if not removed_ids:
        return False
    soon = _now() + timedelta(minutes=services.take_window_minutes(run.event))
    return any(
        duty_of(assignment).start <= soon
        for assignment in with_duty(Assignment.objects.filter(pk__in=removed_ids))
    )


def _adds_a_finished_duty(proposal: dict[str, Any]) -> bool:
    """
    Return whether the plan puts someone on a duty that has ended since it was planned.

    The planner leaves ended duties alone, so a fresh run would not propose these. Applying would
    hand out work that is already over.
    """
    added = proposal.get("add", [])
    talk_ids = {item["id"] for item in added if item["duty"] == "talk"}
    shift_ids = {item["id"] for item in added if item["duty"] == "shift"}
    duties = [Duty(talk) for talk in Talk.objects.filter(pk__in=talk_ids)]
    duties += [Duty(shift) for shift in Shift.objects.filter(pk__in=shift_ids)]
    now = _now()
    return any(duty.end <= now for duty in duties)


# --------------------------------------------------------------------------------------------------
# Applying
# --------------------------------------------------------------------------------------------------
def _free_index(taken: set[int]) -> int:
    """Return the lowest slot number that is not in *taken*, and mark it as taken."""
    index = 0
    while index in taken:
        index += 1
    taken.add(index)
    return index


def apply_run(run: AllocationRun, user: CustomUser | None) -> AllocationRun:
    """
    Turn a preview into assignments, exactly as previewed.

    Refused when the run is not a preview or when anything it was computed from changed in the
    meantime. Other previews of the event are discarded, since they describe a state that no longer
    exists once this one is applied.
    """
    with transaction.atomic():
        # The event lock comes first, before the run's own row, and before the check, so no other
        # change can slip in between check and write. Every writer takes the event lock first.
        # Locking the run first would let two admins applying two previews deadlock: each holds
        # its own run, one waits for the event, and the other waits for the first run's row when
        # it discards the other previews.
        services.lock_staffing(run.event_id)
        run = AllocationRun.objects.select_for_update().select_related("event").get(pk=run.pk)
        proposal = run.proposal
        services.lock_users(item["user"] for item in (proposal or {}).get("add", []))
        if run.status != AllocationRun.Status.PREVIEW or is_stale(run):
            raise RunNotApplicableError

        removed = [item["assignment"] for item in proposal["remove"]]
        kept = [item["assignment"] for item in proposal["keep"]]
        Assignment.objects.filter(pk__in=removed).delete()
        Assignment.objects.filter(pk__in=kept).update(run=run)
        taken: dict[tuple[str, int, int], set[int]] = defaultdict(set)
        for talk_id, shift_id, role_id, index in Assignment.objects.filter(
            Q(talk_id__in=[i["id"] for i in proposal["add"] if i["duty"] == "talk"])
            | Q(shift_id__in=[i["id"] for i in proposal["add"] if i["duty"] == "shift"]),
        ).values_list("talk_id", "shift_id", "role_id", "slot_index"):
            key = ("talk", talk_id) if talk_id else ("shift", shift_id)
            taken[(*key, role_id)].add(index)  # type: ignore[arg-type]
        created = Assignment.objects.bulk_create(
            [
                Assignment(
                    **{f"{item['duty']}_id": item["id"]},
                    role_id=item["role"],
                    slot_index=_free_index(taken[item["duty"], item["id"], item["role"]]),
                    user_id=item["user"],
                    source=Assignment.Source.AUTO,
                    created_by=user,
                    run=run,
                )
                for item in proposal["add"]
            ],
        )
        # A slot the plan fills is no longer a spot someone gave up. One delete for all of them,
        # since this runs while the event lock is held.
        filled = [
            Q(
                talk_id=assignment.talk_id,
                shift_id=assignment.shift_id,
                role_id=assignment.role_id,
                slot_index=assignment.slot_index,
            )
            for assignment in created
        ]
        if filled:
            GivenUp.objects.filter(reduce(operator.or_, filled)).delete()
        run.status = AllocationRun.Status.APPLIED
        run.applied_at = timezone.now()
        run.save(update_fields=["status", "applied_at"])
        AllocationRun.objects.filter(
            event=run.event,
            status=AllocationRun.Status.PREVIEW,
        ).update(status=AllocationRun.Status.DISCARDED)
    return run


def discard_run(run: AllocationRun) -> None:
    """
    Mark a preview as discarded.

    An applied run stays applied.
    """
    AllocationRun.objects.filter(pk=run.pk, status=AllocationRun.Status.PREVIEW).update(
        status=AllocationRun.Status.DISCARDED,
    )
