"""
The automatic allocation, as a pure function from a problem to a solution.

Nothing here touches Django or the database: the input and the output are plain frozen values, with
times as whole minutes. That keeps the rules testable in milliseconds and lets the same core run
from a web request, a management command, or a test.

The model is a constraint program solved with CP-SAT from OR-Tools. A plain assignment or min-cost
flow formulation does not fit, because three of the rules link several decisions of one person:
talks of different lengths overlap partially, fairness depends on a person's total load, and the
room-change rule couples pairs of talks. CP-SAT states all three directly. The days are solved one
after the other, which keeps each model small: a day with 80 volunteers and 200 slots takes about
ten seconds.
"""

import time
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations, pairwise

from ortools.sat.python import cp_model


# Levels of liking a place or a role, as in ``staffing.models.Level``: favorite, happy to, if
# needed, never. Repeated here so this module stays free of Django.
FAVORITE, HAPPY, IF_NEEDED, NEVER = 1, 2, 3, 4


# --------------------------------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Weights:
    """
    How many points each wish is worth in the score that the plan maximizes.

    The orders of magnitude are the design. Filling a slot beats any wish, a request for one talk
    beats general preferences, and fairness only decides between otherwise similar plans. Doubling
    up (one person in two roles of a talk) costs less than the least important filled slot is worth,
    so it happens only when nobody else is free, and never leaves a slot empty to avoid it.

    Fairness is charged per minute, so on its own it would outgrow ``fill`` for a long duty: three
    hours above the even share cost 1620 points on the strict setting. ``_fill_points`` raises
    ``fill`` for such a problem.
    """

    fill: int = 1000
    # An ask that is granted: the volunteer's first choice among asks at the same time gets
    # ``request``, each later choice ``later_choice`` less, and never less than ``least_request``.
    request: int = 400
    later_choice: int = 50
    least_request: int = 200
    keep: int = 80
    # Points for a place and for a role the volunteer likes: favorite, happy to, if needed.
    place: tuple[int, int, int] = (60, 30, 10)
    role: tuple[int, int, int] = (30, 15, 5)
    continuity: int = 25
    double_up: int = 300
    tight_change: int = 450
    over_share_per_minute: int = 2
    peak_per_minute: int = 1


@dataclass(frozen=True)
class TalkIn:
    """A talk, with its time as minutes on a shared clock and the day it belongs to."""

    id: int
    room_id: int
    start: int
    end: int
    day: int

    @property
    def minutes(self) -> int:
        """Return the length of the talk."""
        return self.end - self.start


@dataclass(frozen=True)
class RoleIn:
    """
    A staff role.

    ``importance`` is a percentage of the normal weight of a filled slot.
    """

    id: int
    importance: int = 100
    combinable: bool = True


@dataclass(frozen=True)
class OpenSlots:
    """How many people a role of a talk still needs, after the assignments that stay."""

    talk_id: int
    role_id: int
    count: int


@dataclass(frozen=True)
class VolunteerIn:
    """
    A volunteer who declared something.

    A lower ``submit_rank`` answered earlier.
    """

    id: int
    submit_rank: int = 0
    max_minutes_per_day: int | None = None
    # (role id, level) for each role the volunteer gave a level. Any other role is "happy to".
    role_levels: tuple[tuple[int, int], ...] = ()

    def role_level(self, role_id: int) -> int:
        """Return how much the volunteer likes a role."""
        return dict(self.role_levels).get(role_id, HAPPY)


@dataclass(frozen=True)
class CandidateIn:
    """
    A duty a volunteer may be placed in.

    ``place_level`` is how much they like the duty (``FAVORITE``, ``HAPPY`` or ``IF_NEEDED``): the
    level they gave it, else the one of its place. None when the only reason is that they asked for
    this duty. ``asks`` holds the roles they asked for here, each as (role id, choice), where the
    choice is 1 when no ask they put above it overlaps it, 2 when one does, and so on. ``listed``
    holds the number of each ask in their list for the day, (role id, number), which the scoring
    ignores: it is there so that explanations can use the number the volunteer sees. ``given_up``
    holds the roles they gave up or swapped away here while they kept another one.
    """

    volunteer_id: int
    talk_id: int
    place_level: int | None = HAPPY
    asks: tuple[tuple[int, int], ...] = ()
    listed: tuple[tuple[int, int], ...] = ()
    given_up: frozenset[int] = frozenset()

    @property
    def wants(self) -> bool:
        """Return whether the volunteer asked for any role here."""
        return bool(self.asks)

    def choice(self, role_id: int) -> int | None:
        """Return the choice number of the ask for *role_id*, or None when it was not asked for."""
        return dict(self.asks).get(role_id)

    def number(self, role_id: int) -> int | None:
        """Return the number of the ask for *role_id* in the volunteer's list, if it is known."""
        return dict(self.listed).get(role_id)


@dataclass(frozen=True)
class FixedIn:
    """An existing assignment of a volunteer that this run must leave alone."""

    volunteer_id: int
    talk_id: int
    role_id: int


@dataclass(frozen=True)
class BusyIn:
    """
    Time a volunteer must be somewhere else: in an audience, or on a duty this run does not plan.

    ``place_id`` is set for a duty elsewhere (a hidden talk, another event's talk or shift), so a
    change of place right before or after it counts as tight, like one next to a fixed duty.
    """

    volunteer_id: int
    start: int
    end: int
    place_id: int | None = None


@dataclass(frozen=True)
class Problem:
    """Everything the allocation needs to know, and nothing it has to look up."""

    talks: tuple[TalkIn, ...]
    roles: tuple[RoleIn, ...]
    open_slots: tuple[OpenSlots, ...]
    volunteers: tuple[VolunteerIn, ...]
    candidates: tuple[CandidateIn, ...]
    fixed: tuple[FixedIn, ...] = ()
    busy: tuple[BusyIn, ...] = ()
    # (volunteer, talk, role) of the automatic assignments being replaced. Keeping one is rewarded,
    # so a second run does not reshuffle people who were already told where to be.
    previous: frozenset[tuple[int, int, int]] = frozenset()
    weights: Weights = field(default_factory=Weights)
    # Two duties in different rooms with at most this many minutes between them are a tight change.
    transition_minutes: int = 5
    # True refuses a tight change outright. False allows one, at a cost, to keep a slot filled.
    forbid_tight_changes: bool = True


# --------------------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Placement:
    """One new assignment, with the points each wish contributed to it."""

    volunteer_id: int
    talk_id: int
    role_id: int
    score: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Solution:
    """The plan the allocation settled on."""

    placements: tuple[Placement, ...]
    # "optimal" is proven best. "feasible" is the best found when the time ran out.
    status: str
    objective: int
    # Minutes on duty per volunteer, counting the assignments that stay.
    loads: dict[int, int]
    fair_share: int
    # (volunteer, earlier talk, later talk) for each tight room change in the plan.
    tight_changes: tuple[tuple[int, int, int], ...]
    seconds: float


@dataclass(frozen=True)
class UnfilledSlot:
    """A role of a talk that the plan leaves short, with why each eligible person is not in it."""

    talk_id: int
    role_id: int
    missing: int
    eligible: int
    # Reason code to number of volunteers: elsewhere, limit, tight, same_talk, balance.
    reasons: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class LostRequest:
    """A request to staff a talk that the plan does not grant, with a reason code."""

    volunteer_id: int
    talk_id: int
    role_id: int | None
    # full, elsewhere, own_choice, contested, or other.
    reason: str
    # The talk that keeps the volunteer busy, for "elsewhere".
    blocking_talk_id: int | None = None
    # Who the plan put there instead.
    winners: tuple[int, ...] = ()
    # The number of this ask in the volunteer's list for the day (1 first).
    number: int = 1


# --------------------------------------------------------------------------------------------------
# Preparation: which (volunteer, talk, role) choices exist at all
# --------------------------------------------------------------------------------------------------
def _overlap(a: TalkIn, b: TalkIn) -> bool:
    """Return whether two different talks share any time."""
    return a.id != b.id and a.start < b.end and b.start < a.end


def _is_tight(a: TalkIn, b: TalkIn, tolerance: int) -> bool:
    """Return whether going from one talk to the other means a hurried change of rooms."""
    if a.room_id == b.room_id:
        return False
    gap = max(b.start - a.end, a.start - b.end)
    return 0 <= gap <= tolerance


@dataclass
class _Prepared:
    """The problem indexed for model building, with impossible choices already removed."""

    problem: Problem
    talks: dict[int, TalkIn]
    roles: dict[int, RoleIn]
    open_count: dict[tuple[int, int], int]
    # Talks each volunteer is fixed in, with the roles held there.
    fixed_roles: dict[int, dict[int, set[int]]]
    # (volunteer, talk) -> the candidate, for the talks that survived pruning.
    candidates: dict[tuple[int, int], CandidateIn]
    # (volunteer, talk) -> role ids the volunteer may take there.
    choices: dict[tuple[int, int], list[int]]
    # Time each volunteer has to be elsewhere: reserved, or a duty this run does not plan.
    busy: dict[int, list[BusyIn]] = field(default_factory=dict)
    # Points for a filled slot of normal importance.
    fill: int = 0


def _eligible_roles(
    volunteer: VolunteerIn,
    candidate: CandidateIn,
    open_roles: list[RoleIn],
    held_roles: list[RoleIn],
) -> list[int]:
    """
    Return the roles of a talk that a volunteer may be given, in role order.

    A role the volunteer asked for by name is always allowed, even one they otherwise ruled out. A
    role cannot be added to one already held in the same talk unless both allow combining.
    """
    if any(not role.combinable for role in held_roles):
        return []
    held_ids = {role.id for role in held_roles}
    result = []
    for role in open_roles:
        if role.id in held_ids or (held_roles and not role.combinable):
            continue
        asked_by_name = candidate.choice(role.id) is not None
        if candidate.place_level is None and not asked_by_name:
            # Not free in general: only here for the roles they asked for.
            continue
        ruled_out = role.id in candidate.given_up or volunteer.role_level(role.id) == NEVER
        if asked_by_name or not ruled_out:
            result.append(role.id)
    return result


def _is_ruled_out(
    problem: Problem,
    talk: TalkIn,
    other_fixed: list[TalkIn],
    reserved: list[BusyIn],
) -> bool:
    """
    Return whether a volunteer cannot work in *talk* because of where they already have to be.

    That is the case during time they reserved, during another duty that stays, and, when tight room
    changes are forbidden, right before or after a duty in another place: one that stays, or one
    this run does not plan at all.
    """
    if any(item.start < talk.end and talk.start < item.end for item in reserved):
        return True
    if any(_overlap(talk, other) for other in other_fixed):
        return True
    return problem.forbid_tight_changes and any(
        _is_tight(talk, other, problem.transition_minutes)
        for other in [*other_fixed, *_elsewhere(reserved)]
    )


def _elsewhere(reserved: list[BusyIn]) -> list[TalkIn]:
    """
    Return the duties this run does not plan, as talks on the same clock.

    That way the same tight-change rule applies to them as to a duty that stays. Id 0 is never a
    talk id, so one never counts as the same talk. Time reserved for an audience has no place and is
    left out.
    """
    return [
        TalkIn(0, item.place_id, item.start, item.end, 0)
        for item in reserved
        if item.place_id is not None
    ]


def _fill_points(
    weights: Weights,
    talks: dict[int, TalkIn],
    roles: dict[int, RoleIn],
    open_count: dict[tuple[int, int], int],
) -> int:
    """
    Return the points for a filled slot, high enough that fairness never leaves one empty.

    One more duty costs at most its length times both fairness charges. The least important slot
    still has to be worth its plain ``fill`` share after that charge, for the longest open duty.
    Scaling the points of every slot by the same factor keeps the roles' importance in proportion.
    """
    # The keys are (talk, role) pairs, so items() would give nothing useful here.
    weights_in_use = [
        w
        for _talk, role_id in open_count  # NOSONAR
        if (w := roles[role_id].importance) > 0
    ]
    if not weights_in_use:
        return weights.fill
    # The keys are (talk, role) pairs, so items() would give nothing useful here.
    longest = max(talks[talk_id].minutes for talk_id, _role in open_count)  # NOSONAR
    charge = (weights.over_share_per_minute + weights.peak_per_minute) * longest
    return weights.fill + -(-charge * 100 // min(weights_in_use))


def _prepare(problem: Problem) -> _Prepared:
    """Index the problem and drop every choice that a hard rule already rules out."""
    talks = {talk.id: talk for talk in problem.talks}
    roles = {role.id: role for role in problem.roles}
    open_count = {
        (slots.talk_id, slots.role_id): slots.count
        for slots in problem.open_slots
        if slots.count > 0 and slots.talk_id in talks and slots.role_id in roles
    }
    roles_by_talk: dict[int, list[RoleIn]] = defaultdict(list)
    for talk_id, role_id in sorted(open_count):
        roles_by_talk[talk_id].append(roles[role_id])

    fixed_roles: dict[int, dict[int, set[int]]] = {}
    for item in problem.fixed:
        if item.talk_id in talks:
            held = fixed_roles.setdefault(item.volunteer_id, {})
            held.setdefault(item.talk_id, set()).add(item.role_id)
    busy: dict[int, list[BusyIn]] = defaultdict(list)
    for reserved in problem.busy:
        busy[reserved.volunteer_id].append(reserved)

    volunteers = {volunteer.id: volunteer for volunteer in problem.volunteers}
    candidates: dict[tuple[int, int], CandidateIn] = {}
    choices: dict[tuple[int, int], list[int]] = {}
    for candidate in sorted(problem.candidates, key=lambda c: (c.volunteer_id, c.talk_id)):
        volunteer = volunteers.get(candidate.volunteer_id)
        talk = talks.get(candidate.talk_id)
        if volunteer is None or talk is None:
            continue
        fixed_here = fixed_roles.get(volunteer.id, {})
        other_fixed = [talks[talk_id] for talk_id in fixed_here if talk_id != talk.id]
        if _is_ruled_out(problem, talk, other_fixed, busy.get(volunteer.id, [])):
            continue
        held_roles = [roles[role_id] for role_id in sorted(fixed_here.get(talk.id, ()))]
        eligible = _eligible_roles(volunteer, candidate, roles_by_talk[talk.id], held_roles)
        if eligible:
            candidates[volunteer.id, talk.id] = candidate
            choices[volunteer.id, talk.id] = eligible
    return _Prepared(
        problem=problem,
        talks=talks,
        roles=roles,
        open_count=open_count,
        fixed_roles=fixed_roles,
        candidates=candidates,
        choices=choices,
        busy=busy,
        fill=_fill_points(problem.weights, talks, roles, open_count),
    )


def _reserve(prepared: _Prepared, placements: list[Placement]) -> None:
    """
    Treat the duties just planned as time their people are taken, for the days still to plan.

    Each day has its own model, which knows nothing of the others. A duty that runs past midnight
    would otherwise not keep anyone out of one that starts early the next day.
    """
    taken: dict[int, list[BusyIn]] = defaultdict(list)
    for volunteer_id, talk_id in {(p.volunteer_id, p.talk_id) for p in placements}:
        talk = prepared.talks[talk_id]
        taken[volunteer_id].append(BusyIn(volunteer_id, talk.start, talk.end, talk.room_id))
    for volunteer_id, reserved in taken.items():
        prepared.busy.setdefault(volunteer_id, []).extend(reserved)
    # A copy, because the loop deletes from prepared.choices.
    for volunteer_id, talk_id in list(prepared.choices):  # NOSONAR
        reserved = taken.get(volunteer_id, [])
        if _is_ruled_out(prepared.problem, prepared.talks[talk_id], [], reserved):
            del prepared.choices[volunteer_id, talk_id]
            del prepared.candidates[volunteer_id, talk_id]


# --------------------------------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------------------------------
def _fixed_minutes(prepared: _Prepared, volunteer_id: int) -> dict[int, int]:
    """Return the minutes a volunteer is already on duty, per day."""
    minutes: dict[int, int] = defaultdict(int)
    for talk_id in prepared.fixed_roles.get(volunteer_id, {}):
        talk = prepared.talks[talk_id]
        minutes[talk.day] += talk.minutes
    return minutes


def _active_volunteers(prepared: _Prepared) -> list[int]:
    """
    Return the volunteers who take part at all: those with a possible or an existing duty.

    Someone who declared nothing usable is left out, so they do not make everyone else look
    overloaded when the work is divided.
    """
    # The keys are (volunteer, talk) pairs.
    active = {key[0] for key in prepared.candidates}
    active |= {v for v, held in prepared.fixed_roles.items() if held}
    return sorted(active)


def _work_by_day(prepared: _Prepared, active: list[int]) -> dict[int, int]:
    """Return the minutes of duty per day: the open slots plus what is already assigned."""
    work: dict[int, int] = defaultdict(int)
    for (talk_id, _role), count in prepared.open_count.items():
        talk = prepared.talks[talk_id]
        work[talk.day] += talk.minutes * count
    for volunteer_id in active:
        for day, minutes in _fixed_minutes(prepared, volunteer_id).items():
            work[day] += minutes
    return work


def _level_points(points: tuple[int, int, int], level: int) -> int:
    """
    Return the points for a level: favorite, happy to, or if needed.

    Never scores nothing.
    """
    return points[level - 1] if FAVORITE <= level <= IF_NEEDED else 0


class _DayModel:
    """
    The CP-SAT model for the talks of one day.

    Nearly every hard rule is about one day: a person is in one place at a time, room changes, and
    the daily limit. What an earlier day's duty past midnight rules out is taken out of the choices
    beforehand (``_reserve``). Fairness looks across days too, and it is carried in through
    ``base_minutes`` (what each volunteer already does up to this day) and ``share`` (the even share
    up to this day).
    Solving day by day keeps each model small enough to solve well in seconds.
    """

    def __init__(
        self,
        prepared: _Prepared,
        day: int,
        base_minutes: dict[int, int],
        share: int,
    ) -> None:
        """
        Create an empty model for *day*.

        Call ``build`` to fill it.
        """
        self.prepared = prepared
        self.problem = prepared.problem
        self.weights = prepared.problem.weights
        self.day = day
        self.base_minutes = base_minutes
        self.share = share
        self.model = cp_model.CpModel()
        # (volunteer, talk, role) -> 1 when the volunteer takes that role.
        self.takes: dict[tuple[int, int, int], cp_model.IntVar] = {}
        # (volunteer, talk) -> 1 when the volunteer newly works in that talk.
        self.works: dict[tuple[int, int], cp_model.IntVar] = {}
        # Named points per choice, kept to explain each placement afterwards.
        self.points: dict[tuple[int, int, int], list[tuple[str, int]]] = {}
        self.talk_points: dict[tuple[int, int], list[tuple[str, int]]] = defaultdict(list)
        # (volunteer, earlier talk, later talk) -> 1 when an allowed tight change happens.
        self.tight: dict[tuple[int, int, int], cp_model.IntVar] = {}
        self.load: dict[int, cp_model.LinearExprT] = {}
        self.terms: list[cp_model.LinearExprT] = []
        # Talks of this day in which each volunteer has a choice.
        self.talks_of: dict[int, list[TalkIn]] = defaultdict(list)

    # ----------------------------------------------------------------------------------------------
    def build(self) -> None:
        """Add every variable, rule, and objective term for the day."""
        volunteers = {volunteer.id: volunteer for volunteer in self.problem.volunteers}
        for (volunteer_id, talk_id), role_ids in self.prepared.choices.items():
            talk = self.prepared.talks[talk_id]
            if talk.day == self.day:
                self.talks_of[volunteer_id].append(talk)
                self._add_choice(volunteers[volunteer_id], talk, role_ids)
        self._add_capacity()
        for volunteer_id in self.talks_of:
            volunteer = volunteers[volunteer_id]
            free = [t for t in self.talks_of[volunteer_id] if (volunteer_id, t.id) in self.works]
            self._add_one_place_at_a_time(volunteer_id, free)
            self._add_room_changes(volunteer_id, free)
            self._add_daily_limit(volunteer, free)
        self._add_continuity()
        self._add_fairness()

    @property
    def score(self) -> cp_model.LinearExprT:
        """Return the total of all weighted wishes, the number the plan is judged by."""
        return sum(self.terms)

    # ----------------------------------------------------------------------------------------------
    def _choice_points(
        self,
        volunteer: VolunteerIn,
        candidate: CandidateIn,
        role_id: int,
    ) -> list[tuple[str, int]]:
        """Return the named points for giving one role of a talk to a volunteer."""
        weights = self.weights
        points = [("fill", self.prepared.fill * self.prepared.roles[role_id].importance // 100)]
        choice = candidate.choice(role_id)
        if choice is not None:
            # An asked role is scored by the volunteer's order alone. Points for liking the duty or
            # the role would let a lower choice in a favorite room beat the first choice.
            request = weights.request - weights.later_choice * (choice - 1)
            points.append(("request", max(request, weights.least_request)))
        else:
            role_points = _level_points(weights.role, volunteer.role_level(role_id))
            if role_points:
                points.append(("role", role_points))
        if (volunteer.id, candidate.talk_id, role_id) in self.problem.previous:
            points.append(("keep", weights.keep))
        return points

    def _add_choice(self, volunteer: VolunteerIn, talk: TalkIn, role_ids: list[int]) -> None:
        """Add the variables for one volunteer in one talk, with the points of each role."""
        model = self.model
        candidate = self.prepared.candidates[volunteer.id, talk.id]
        role_vars = []
        for role_id in role_ids:
            var = model.new_bool_var(f"x_{volunteer.id}_{talk.id}_{role_id}")
            self.takes[volunteer.id, talk.id, role_id] = var
            role_vars.append(var)
            points = self._choice_points(volunteer, candidate, role_id)
            self.points[volunteer.id, talk.id, role_id] = points
            self.terms.append(sum(value for _name, value in points) * var)
        # A role that cannot be combined excludes every other role of the talk for this person.
        exclusive = [r for r in role_ids if not self.prepared.roles[r].combinable]
        for role_id in exclusive:
            for other_id in role_ids:
                if other_id != role_id:
                    model.add_at_most_one(
                        [
                            self.takes[volunteer.id, talk.id, role_id],
                            self.takes[volunteer.id, talk.id, other_id],
                        ],
                    )

        if talk.id in self.prepared.fixed_roles.get(volunteer.id, {}):
            # Already in the talk: every role taken here is doubling up, and adds no time.
            self.terms.append(-self.weights.double_up * sum(role_vars))
            for role_id in role_ids:
                self.points[volunteer.id, talk.id, role_id].append(
                    ("double_up", -self.weights.double_up),
                )
            return
        works = model.new_bool_var(f"y_{volunteer.id}_{talk.id}")
        self.works[volunteer.id, talk.id] = works
        model.add_max_equality(works, role_vars)
        self._add_place_points(volunteer, talk, candidate, role_ids, works)
        if len(role_vars) > 1:
            self.terms.append(-self.weights.double_up * (sum(role_vars) - works))

    def _add_place_points(
        self,
        volunteer: VolunteerIn,
        talk: TalkIn,
        candidate: CandidateIn,
        role_ids: list[int],
        works: cp_model.IntVar,
    ) -> None:
        """
        Add the points for how much the volunteer likes the duty, in the roles they did not ask for.

        The level ranks duties the volunteer did not ask for; an asked role already carries their
        order. A person who is not free or ruled the place out is here only for asked roles, so they
        get nothing here.
        """
        unasked = [role_id for role_id in role_ids if candidate.choice(role_id) is None]
        if not unasked or candidate.place_level is None:
            return
        place_points = _level_points(self.weights.place, candidate.place_level)
        if not place_points:
            return
        if len(unasked) == len(role_ids):
            in_unasked_role = works
        else:
            in_unasked_role = self.model.new_bool_var(f"u_{volunteer.id}_{talk.id}")
            self.model.add_max_equality(
                in_unasked_role,
                [self.takes[volunteer.id, talk.id, role_id] for role_id in unasked],
            )
        self.terms.append(place_points * in_unasked_role)
        for role_id in unasked:
            self.points[volunteer.id, talk.id, role_id].append(("place", place_points))

    def _add_capacity(self) -> None:
        """Let each role of each talk take at most as many people as it still needs."""
        takers: dict[tuple[int, int], list[cp_model.IntVar]] = defaultdict(list)
        for (_volunteer_id, talk_id, role_id), var in self.takes.items():
            takers[talk_id, role_id].append(var)
        for key, role_vars in takers.items():
            self.model.add(sum(role_vars) <= self.prepared.open_count[key])

    def _add_one_place_at_a_time(self, volunteer_id: int, free: list[TalkIn]) -> None:
        """
        Forbid two overlapping talks for one volunteer.

        Two talks overlap exactly when one of them is running at the moment the other starts, so one
        rule per start time covers every overlapping pair.
        """
        for talk in free:
            running = [other for other in free if other.start <= talk.start < other.end]
            if len(running) > 1:
                self.model.add_at_most_one(self.works[volunteer_id, other.id] for other in running)

    def _add_room_changes(self, volunteer_id: int, free: list[TalkIn]) -> None:
        """Forbid, or charge for, two duties in different rooms with too little time between."""
        self._add_tight_pairs(volunteer_id, free)
        if self.problem.forbid_tight_changes:
            # Talks that would be a tight change from a fixed duty were already removed.
            return
        self._charge_tight_to_fixed(volunteer_id, free)
        self._charge_tight_to_elsewhere(volunteer_id, free)

    def _add_tight_pairs(self, volunteer_id: int, free: list[TalkIn]) -> None:
        """Forbid, or mark for a charge, each tight pair among the duties this run can plan."""
        tolerance = self.problem.transition_minutes
        for first, second in combinations(sorted(free, key=lambda t: (t.start, t.id)), 2):
            if not _is_tight(first, second, tolerance):
                continue
            both = [self.works[volunteer_id, first.id], self.works[volunteer_id, second.id]]
            if self.problem.forbid_tight_changes:
                self.model.add_at_most_one(both)
            else:
                hurried = self.model.new_bool_var(f"tight_{volunteer_id}_{first.id}_{second.id}")
                self.model.add(hurried >= both[0] + both[1] - 1)
                self.tight[volunteer_id, first.id, second.id] = hurried

    def _charge_tight_to_fixed(self, volunteer_id: int, free: list[TalkIn]) -> None:
        """Mark each planned duty that is a tight change from one of the person's fixed duties."""
        tolerance = self.problem.transition_minutes
        fixed_talks = [
            self.prepared.talks[talk_id]
            for talk_id in self.prepared.fixed_roles.get(volunteer_id, {})
        ]
        for talk in free:
            for other in fixed_talks:
                if _is_tight(talk, other, tolerance):
                    earlier, later = sorted((talk, other), key=lambda t: (t.start, t.id))
                    self.tight[volunteer_id, earlier.id, later.id] = self.works[
                        volunteer_id,
                        talk.id,
                    ]

    def _charge_tight_to_elsewhere(self, volunteer_id: int, free: list[TalkIn]) -> None:
        """
        Charge a planned duty for each tight change from a duty this run does not plan.

        Such a duty costs the same as one that stays. It has no talk id to report the change under,
        so it only weighs on the plan.
        """
        tolerance = self.problem.transition_minutes
        elsewhere = _elsewhere(self.prepared.busy.get(volunteer_id, []))
        for talk in free:
            hurried = sum(1 for other in elsewhere if _is_tight(talk, other, tolerance))
            if hurried:
                self.terms.append(
                    -self.weights.tight_change * hurried * self.works[volunteer_id, talk.id],
                )

    def _add_daily_limit(self, volunteer: VolunteerIn, free: list[TalkIn]) -> None:
        """Keep a volunteer within their daily limit, counting what is already assigned."""
        if volunteer.max_minutes_per_day is None or not free:
            return
        already = _fixed_minutes(self.prepared, volunteer.id).get(self.day, 0)
        room = max(0, volunteer.max_minutes_per_day - already)
        self.model.add(
            sum(talk.minutes * self.works[volunteer.id, talk.id] for talk in free) <= room,
        )

    def _add_continuity(self) -> None:
        """
        Reward keeping one person in a room for back-to-back talks.

        A chair who stays for the whole block is better for the room and for the chair than a new
        face every half hour.
        """
        reward = self.weights.continuity
        by_room: dict[int, list[TalkIn]] = defaultdict(list)
        for talk in self.prepared.talks.values():
            if talk.day == self.day:
                by_room[talk.room_id].append(talk)
        for room_talks in by_room.values():
            room_talks.sort(key=lambda t: (t.start, t.id))
            for first, second in pairwise(room_talks):
                if 0 <= second.start - first.end <= self.problem.transition_minutes:
                    for volunteer_id in self.talks_of:
                        self._reward_staying(volunteer_id, first, second, reward)

    def _reward_staying(
        self,
        volunteer_id: int,
        first: TalkIn,
        second: TalkIn,
        reward: int,
    ) -> None:
        """Add the reward for one volunteer working two back-to-back talks in a room."""
        fixed = self.prepared.fixed_roles.get(volunteer_id, {})
        first_var = self.works.get((volunteer_id, first.id))
        second_var = self.works.get((volunteer_id, second.id))
        if first_var is not None and second_var is not None:
            stays = self.model.new_bool_var(f"stay_{volunteer_id}_{first.id}_{second.id}")
            self.model.add_implication(stays, first_var)
            self.model.add_implication(stays, second_var)
            self.terms.append(reward * stays)
        elif first_var is not None and second.id in fixed:
            self.terms.append(reward * first_var)
            self.talk_points[volunteer_id, first.id].append(("continuity", reward))
        elif second_var is not None and first.id in fixed:
            self.terms.append(reward * second_var)
            self.talk_points[volunteer_id, second.id].append(("continuity", reward))

    def _add_fairness(self) -> None:
        """Charge a little for minutes above the even share, and for the highest load."""
        self.terms.extend(-self.weights.tight_change * var for var in self.tight.values())
        horizon = sum(self.base_minutes.values(), 0) + sum(
            talk.minutes for talk in self.prepared.talks.values() if talk.day == self.day
        )
        peak = self.model.new_int_var(0, horizon + 1, "peak")
        for volunteer_id, talks in self.talks_of.items():
            load = self.base_minutes.get(volunteer_id, 0) + sum(
                talk.minutes * self.works[volunteer_id, talk.id]
                for talk in talks
                if (volunteer_id, talk.id) in self.works
            )
            self.load[volunteer_id] = load
            over = self.model.new_int_var(0, horizon + 1, f"over_{volunteer_id}")
            self.model.add(over >= load - self.share)
            self.model.add(peak >= load)
            self.terms.append(-self.weights.over_share_per_minute * over)
        self.terms.append(-self.weights.peak_per_minute * peak)


# --------------------------------------------------------------------------------------------------
# Solve
# --------------------------------------------------------------------------------------------------
_STATUS = {cp_model.OPTIMAL: "optimal", cp_model.FEASIBLE: "feasible"}


def _solver(effort: float, seconds: float, workers: int) -> cp_model.CpSolver:
    """
    Return a solver set up to give the same answer for the same problem, on any machine.

    ``interleave_search`` makes the parallel workers take turns in a fixed order, and the budget is
    counted in the solver's own deterministic work units, not in seconds. Free-running workers are
    no faster here, and whichever of them finishes first would decide between equally good plans.
    The wall-clock limit is only a safety net: when it cuts a run short, the answer is still valid
    but may differ between machines.
    """
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = workers
    solver.parameters.interleave_search = True
    solver.parameters.random_seed = 0
    solver.parameters.max_deterministic_time = effort
    solver.parameters.max_time_in_seconds = max(seconds, 1.0)
    return solver


@dataclass
class _DayResult:
    """What solving one day produced."""

    placements: list[Placement] = field(default_factory=list)
    status: str = "optimal"
    score: int = 0
    tight_changes: list[tuple[int, int, int]] = field(default_factory=list)


def _solve_day(day_model: _DayModel, solver: cp_model.CpSolver) -> _DayResult:
    """
    Solve one day and return its placements, status, score, and tight room changes.

    One objective holds both the score and the tie-break: the score is scaled up so far that no
    amount of tie-breaking can outweigh a single point of it, and the remainder prefers volunteers
    who answered earlier. Fairness is part of the score, so ties are broken by fairness first and by
    submission time second.
    """
    if not day_model.takes:
        return _DayResult()
    ranks = {v.id: v.submit_rank for v in day_model.problem.volunteers}
    tie_cap = max(ranks.values(), default=0) * len(day_model.takes) + 1
    # One weighted sum: the score terms scaled up, then each choice minus its submission rank.
    expressions = [*day_model.terms, *day_model.takes.values()]
    coefficients = [
        *([tie_cap] * len(day_model.terms)),
        *(-ranks[volunteer_id] for volunteer_id, _talk, _role in day_model.takes),
    ]
    day_model.model.maximize(cp_model.LinearExpr.weighted_sum(expressions, coefficients))
    status = solver.solve(day_model.model)
    if status not in _STATUS:  # pragma: no cover - the empty plan is always allowed
        return _DayResult(status="none")

    placements = []
    for (volunteer_id, talk_id, role_id), var in sorted(day_model.takes.items()):
        if solver.value(var):
            score = (
                *day_model.points[volunteer_id, talk_id, role_id],
                *day_model.talk_points.get((volunteer_id, talk_id), ()),
            )
            placements.append(Placement(volunteer_id, talk_id, role_id, tuple(score)))
    return _DayResult(
        placements=placements,
        status=_STATUS[status],
        score=solver.value(day_model.score),
        tight_changes=[key for key, var in day_model.tight.items() if solver.value(var)],
    )


def solve(
    problem: Problem,
    *,
    effort: float = 30.0,
    time_limit: float = 170.0,
    workers: int = 8,
) -> Solution:
    """
    Return the best allocation found for *problem*.

    The days are planned one after the other. *effort* is the search budget per day in the solver's
    deterministic work units (about a third of a second each on a current machine), and *time_limit*
    is the wall-clock limit in seconds for the whole run.
    """
    started = time.monotonic()
    prepared = _prepare(problem)
    active = _active_volunteers(prepared)
    work = _work_by_day(prepared, active)
    days = sorted({talk.day for talk in problem.talks})
    fixed = {volunteer_id: _fixed_minutes(prepared, volunteer_id) for volunteer_id in active}
    by_talk = prepared.talks

    placements: list[Placement] = []
    tight: list[tuple[int, int, int]] = []
    statuses: list[str] = []
    objective = 0
    placed_minutes: dict[int, int] = defaultdict(int)
    # Days that have no open slots are already decided (past days, or days outside a partial
    # single-day/single-room re-allocation). Count their fixed load from the start so fairness on
    # the planned day sees each volunteer's full conference commitment, even on later days.
    # The keys are (talk, role) pairs, so items() would give nothing useful here.
    planned_days = {by_talk[talk_id].day for talk_id, _role in prepared.open_count}  # NOSONAR
    solve_days = [day for day in days if day in planned_days]
    work_so_far = sum(minutes for day, minutes in work.items() if day not in planned_days)
    for index, day in enumerate(solve_days):
        work_so_far += work.get(day, 0)
        base = {
            volunteer_id: placed_minutes[volunteer_id]
            + sum(
                minutes
                for fixed_day, minutes in fixed[volunteer_id].items()
                if fixed_day <= day or fixed_day not in planned_days
            )
            for volunteer_id in active
        }
        day_model = _DayModel(prepared, day, base, work_so_far // len(active) if active else 0)
        day_model.build()
        remaining = time_limit - (time.monotonic() - started)
        solver = _solver(effort, remaining / (len(solve_days) - index), workers)
        result = _solve_day(day_model, solver)
        statuses.append(result.status)
        objective += result.score
        placements.extend(result.placements)
        _reserve(prepared, result.placements)
        tight.extend(result.tight_changes)
        for volunteer_id, talk_id in {(p.volunteer_id, p.talk_id) for p in result.placements}:
            if talk_id not in prepared.fixed_roles.get(volunteer_id, {}):
                placed_minutes[volunteer_id] += by_talk[talk_id].minutes

    return Solution(
        placements=tuple(placements),
        status="optimal" if all(status == "optimal" for status in statuses) else "feasible",
        objective=objective,
        loads={
            volunteer_id: placed_minutes[volunteer_id] + sum(fixed[volunteer_id].values())
            for volunteer_id in active
        },
        fair_share=sum(work.values()) // len(active) if active else 0,
        tight_changes=tuple(sorted(tight)),
        seconds=time.monotonic() - started,
    )


# --------------------------------------------------------------------------------------------------
# Explain
# --------------------------------------------------------------------------------------------------
def _working_talks(problem: Problem, solution: Solution) -> dict[int, set[int]]:
    """Return, per volunteer, every talk they are in after the plan, old and new."""
    working: dict[int, set[int]] = defaultdict(set)
    for item in problem.fixed:
        working[item.volunteer_id].add(item.talk_id)
    for placement in solution.placements:
        working[placement.volunteer_id].add(placement.talk_id)
    return working


def _place_conflict(
    problem: Problem,
    talk: TalkIn,
    mine: list[TalkIn],
    reserved: list[BusyIn],
) -> tuple[str, int | None] | None:
    """
    Return why being somewhere else keeps a volunteer out of *talk*, or None if nothing does.

    A duty this run does not plan keeps the volunteer out just the same, though it has no talk id to
    name: its id is 0, given back as None.
    """
    nearby = [*mine, *_elsewhere(reserved)]
    for other in nearby:
        if _overlap(talk, other):
            return "elsewhere", other.id or None
    # Time with no place (a seat in an audience, a duty in a talk without a room) is left out of
    # nearby, which is only right for the tight-change check. It still keeps the volunteer out.
    if any(item.start < talk.end and talk.start < item.end for item in reserved):
        return "elsewhere", None
    for other in nearby:
        if problem.forbid_tight_changes and _is_tight(talk, other, problem.transition_minutes):
            return "tight", other.id or None
    return None


def _why_not(
    prepared: _Prepared,
    solution: Solution,
    working: dict[int, set[int]],
    volunteer: VolunteerIn,
    talk: TalkIn,
) -> tuple[str, int | None]:
    """Return why a volunteer who could have taken a slot in *talk* is not in it."""
    problem = prepared.problem
    mine = [prepared.talks[talk_id] for talk_id in sorted(working.get(volunteer.id, ()))]
    if any(other.id == talk.id for other in mine):
        return "same_talk", talk.id
    blocked = _place_conflict(problem, talk, mine, prepared.busy.get(volunteer.id, []))
    if blocked is not None:
        return blocked
    if volunteer.max_minutes_per_day is not None:
        that_day = sum(other.minutes for other in mine if other.day == talk.day)
        if that_day + talk.minutes > volunteer.max_minutes_per_day:
            return "limit", None
    if solution.loads.get(volunteer.id, 0) >= solution.fair_share:
        return "balance", None
    return "other", None


def explain_unfilled(problem: Problem, solution: Solution) -> list[UnfilledSlot]:
    """
    Return every role of a talk that the plan leaves short, with a count of reasons.

    The reasons are worked out after the fact from the finished plan. They describe what keeps each
    eligible person out of the slot now, which is what an organizer needs in order to act, and they
    are not a proof that no other plan could have filled it.
    """
    prepared = _prepare(problem)
    volunteers = {volunteer.id: volunteer for volunteer in problem.volunteers}
    working = _working_talks(problem, solution)
    placed: dict[tuple[int, int], set[int]] = defaultdict(set)
    for placement in solution.placements:
        placed[placement.talk_id, placement.role_id].add(placement.volunteer_id)
    # Eligibility is judged on what was declared, before other duties ruled anyone out.
    declared = _prepare(
        Problem(
            talks=problem.talks,
            roles=problem.roles,
            open_slots=problem.open_slots,
            volunteers=problem.volunteers,
            candidates=problem.candidates,
        ),
    )

    result = []
    for (talk_id, role_id), count in sorted(prepared.open_count.items()):
        missing = count - len(placed[talk_id, role_id])
        if missing <= 0:
            continue
        eligible = sorted(
            volunteer_id
            for (volunteer_id, candidate_talk), role_ids in declared.choices.items()
            if candidate_talk == talk_id
            and role_id in role_ids
            and volunteer_id not in placed[talk_id, role_id]
        )
        reasons: dict[str, int] = defaultdict(int)
        for volunteer_id in eligible:
            code, _blocker = _why_not(
                prepared,
                solution,
                working,
                volunteers[volunteer_id],
                prepared.talks[talk_id],
            )
            reasons[code] += 1
        result.append(
            UnfilledSlot(talk_id, role_id, missing, len(eligible), tuple(sorted(reasons.items()))),
        )
    return result


def explain_lost_requests(problem: Problem, solution: Solution) -> list[LostRequest]:
    """
    Return every ask to fill a role that the plan does not grant, with a reason code.

    ``full`` means the role had no open slot left, ``own_choice`` that the volunteer got another of
    their asks at the same time (another role in the same talk, or an overlapping duty),
    ``elsewhere`` that they are on duty in another talk at that time, ``contested`` that someone
    else who also asked got it, and ``other`` that the plan scored better with someone else, for
    example because of a daily limit.
    """
    prepared = _prepare(problem)
    working = _working_talks(problem, solution)
    placed: dict[tuple[int, int], list[int]] = defaultdict(list)
    for placement in solution.placements:
        placed[placement.talk_id, placement.role_id].append(placement.volunteer_id)
    granted = {(p.volunteer_id, p.talk_id, p.role_id) for p in solution.placements}
    asks = {
        (c.volunteer_id, c.talk_id, role_id): c.number(role_id) or choice
        for c in problem.candidates
        if c.talk_id in prepared.talks
        for role_id, choice in c.asks
    }
    asked_by = {(volunteer_id, talk_id, role_id) for volunteer_id, talk_id, role_id in asks}

    result = []
    for (volunteer_id, talk_id, role_id), number in sorted(asks.items()):
        if (volunteer_id, talk_id, role_id) in granted:
            continue
        talk = prepared.talks[talk_id]
        winners = tuple(sorted(placed[talk_id, role_id]))
        got_own = any(
            (volunteer_id, other_talk, other_role) in asked_by
            and (other_talk == talk_id or _overlap(talk, prepared.talks[other_talk]))
            for v, other_talk, other_role in granted
            if v == volunteer_id
        )
        blocker = next(
            (
                other_id
                for other_id in sorted(working.get(volunteer_id, ()))
                if _overlap(talk, prepared.talks[other_id])
            ),
            None,
        )
        if (talk_id, role_id) not in prepared.open_count:
            reason = "full"
        elif got_own:
            reason = "own_choice"
        elif blocker is not None:
            reason = "elsewhere"
        elif any((winner, talk_id, role_id) in asked_by for winner in winners):
            reason = "contested"
        else:
            reason = "other"
        result.append(
            LostRequest(volunteer_id, talk_id, role_id, reason, blocker, winners, number),
        )
    return result
