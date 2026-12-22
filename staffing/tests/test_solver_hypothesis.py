"""Property-based tests for hard invariants of ``staffing.solver.solve``."""

from collections import defaultdict

from hypothesis import (
    given,
    settings,
    strategies as st,
)

from staffing.solver import (
    FAVORITE,
    HAPPY,
    IF_NEEDED,
    NEVER,
    BusyIn,
    CandidateIn,
    FixedIn,
    OpenSlots,
    Problem,
    RoleIn,
    Solution,
    TalkIn,
    VolunteerIn,
    solve,
)


def _draw_talks(draw: st.DrawFn) -> list[TalkIn]:
    """Generate 2-6 talks in 2 rooms, on 1-2 days, some of them running into the second day."""
    n_talks = draw(st.integers(min_value=2, max_value=6))
    talks: list[TalkIn] = []
    for talk_id in range(1, n_talks + 1):
        day = draw(st.integers(min_value=1, max_value=2))
        room_id = draw(st.integers(min_value=1, max_value=2))
        day_base = (day - 1) * 1440
        start = day_base + draw(st.sampled_from([0, 30, 60, 90, 120, 1380, 1410]))
        duration = draw(st.sampled_from([30, 45, 60]))
        talks.append(
            TalkIn(id=talk_id, room_id=room_id, start=start, end=start + duration, day=day),
        )
    return talks


def _draw_volunteers(draw: st.DrawFn, roles: tuple[RoleIn, ...]) -> list[VolunteerIn]:
    """Generate 2-4 volunteers with random daily minute caps and role levels."""
    n_volunteers = draw(st.integers(min_value=2, max_value=4))
    volunteers: list[VolunteerIn] = []
    for vol_id in range(1, n_volunteers + 1):
        max_min = draw(st.sampled_from([None, 60, 90, 120]))
        role_levels = tuple(
            (role.id, draw(st.sampled_from([FAVORITE, HAPPY, IF_NEEDED, NEVER]))) for role in roles
        )
        volunteers.append(
            VolunteerIn(
                id=vol_id,
                submit_rank=vol_id,
                max_minutes_per_day=max_min,
                role_levels=role_levels,
            ),
        )
    return volunteers


@st.composite
def _problem_strategy(draw: st.DrawFn, *, forbid_tight: bool = True) -> Problem:
    """Generate small, realistic CP-SAT staffing problems with mixed constraints."""
    roles = (
        RoleIn(id=1, importance=100, combinable=True),
        RoleIn(id=2, importance=100, combinable=False),
    )
    talks = _draw_talks(draw)
    volunteers = _draw_volunteers(draw, roles)

    open_slots = [
        OpenSlots(talk_id=talk.id, role_id=role.id, count=count)
        for talk in talks
        for role in roles
        if (count := draw(st.integers(min_value=0, max_value=2))) > 0
    ]
    candidates = [
        CandidateIn(
            volunteer_id=vol.id,
            talk_id=talk.id,
            place_level=draw(st.sampled_from([FAVORITE, HAPPY, IF_NEEDED])),
        )
        for vol in volunteers
        for talk in talks
        if draw(st.booleans())
    ]

    busy: tuple[BusyIn, ...] = ()
    if draw(st.booleans()):
        busy_start = draw(st.sampled_from([0, 30, 60]))
        busy = (BusyIn(volunteer_id=1, start=busy_start, end=busy_start + 30, place_id=99),)

    # Optional fixed assignment on the last talk for volunteer 2 to verify fixed duties stay
    # untouched and prevent overlapping or non-combinable conflicts.
    fixed: tuple[FixedIn, ...] = ()
    if draw(st.booleans()):
        fixed = (FixedIn(volunteer_id=2, talk_id=talks[-1].id, role_id=2),)

    return Problem(
        talks=tuple(talks),
        roles=roles,
        open_slots=tuple(open_slots),
        volunteers=tuple(volunteers),
        candidates=tuple(candidates),
        fixed=fixed,
        busy=busy,
        transition_minutes=5,
        forbid_tight_changes=forbid_tight,
    )


def _assert_capacity_and_eligibility(
    problem: Problem,
    solution: Solution,
) -> dict[tuple[int, int], list[int]]:
    """Verify slot capacities, candidate membership, and NEVER role exclusion."""
    vols_by_id = {v.id: v for v in problem.volunteers}
    slots_by_key = {(s.talk_id, s.role_id): s.count for s in problem.open_slots}
    candidate_pairs = {(c.volunteer_id, c.talk_id) for c in problem.candidates}

    filled_counts: dict[tuple[int, int], int] = defaultdict(int)
    placed_by_vol_talk: dict[tuple[int, int], list[int]] = defaultdict(list)
    for p in solution.placements:
        key = (p.talk_id, p.role_id)
        assert key in slots_by_key
        assert (p.volunteer_id, p.talk_id) in candidate_pairs
        assert vols_by_id[p.volunteer_id].role_level(p.role_id) != NEVER
        filled_counts[key] += 1
        placed_by_vol_talk[(p.volunteer_id, p.talk_id)].append(p.role_id)

    for key, count in filled_counts.items():
        assert count <= slots_by_key[key]
    return placed_by_vol_talk


def _assert_role_exclusivity(
    problem: Problem,
    placed_by_vol_talk: dict[tuple[int, int], list[int]],
) -> None:
    """Verify non-combinable roles are never doubled up on the same talk."""
    roles_by_id = {r.id: r for r in problem.roles}
    all_roles: dict[tuple[int, int], list[int]] = defaultdict(list)
    for (vol_id, talk_id), rids in placed_by_vol_talk.items():
        all_roles[(vol_id, talk_id)].extend(rids)
    for fx in problem.fixed:
        all_roles[(fx.volunteer_id, fx.talk_id)].append(fx.role_id)

    for (vol_id, talk_id), rids in all_roles.items():
        if len(rids) > 1 and (vol_id, talk_id) in placed_by_vol_talk:
            assert all(roles_by_id[rid].combinable for rid in rids)


def _assert_no_overlaps_or_tight_changes(
    active_talks: list[TalkIn],
    placed_talk_ids: set[int],
    transition_minutes: int,
) -> None:
    """Verify no overlapping duties or forbidden tight room changes."""
    for idx, earlier in enumerate(active_talks):
        for later in active_talks[idx + 1 :]:
            if earlier.id not in placed_talk_ids and later.id not in placed_talk_ids:
                continue
            assert earlier.end <= later.start
            if earlier.room_id != later.room_id:
                assert later.start - earlier.end > transition_minutes


def _assert_daily_cap(
    vol: VolunteerIn,
    active_talks: list[TalkIn],
    placed_talk_ids: set[int],
) -> None:
    """Verify total daily minutes do not exceed max_minutes_per_day when a duty is placed."""
    if vol.max_minutes_per_day is None:
        return
    day_minutes: dict[int, int] = defaultdict(int)
    day_has_placed: dict[int, bool] = defaultdict(bool)
    for talk in active_talks:
        day_minutes[talk.day] += talk.minutes
        if talk.id in placed_talk_ids:
            day_has_placed[talk.day] = True
    for day, minutes in day_minutes.items():
        if day_has_placed[day]:
            assert minutes <= vol.max_minutes_per_day


def _assert_volunteer_schedules(
    problem: Problem,
    placed_by_vol_talk: dict[tuple[int, int], list[int]],
) -> None:
    """Verify time non-overlap, busy windows, tight changes, and daily caps per volunteer."""
    talks_by_id = {t.id: t for t in problem.talks}
    busy_by_vol: dict[int, list[BusyIn]] = defaultdict(list)
    for b in problem.busy:
        busy_by_vol[b.volunteer_id].append(b)
    fixed_by_vol: dict[int, set[int]] = defaultdict(set)
    for fx in problem.fixed:
        fixed_by_vol[fx.volunteer_id].add(fx.talk_id)

    for vol in problem.volunteers:
        placed_talk_ids = {tid for (vid, tid) in placed_by_vol_talk if vid == vol.id}
        active_talks = sorted(
            (talks_by_id[tid] for tid in placed_talk_ids | fixed_by_vol[vol.id]),
            key=lambda t: (t.start, t.end),
        )
        _assert_no_overlaps_or_tight_changes(
            active_talks,
            placed_talk_ids,
            problem.transition_minutes,
        )
        for tid in placed_talk_ids:
            talk = talks_by_id[tid]
            for b in busy_by_vol[vol.id]:
                assert talk.end <= b.start or b.end <= talk.start
        _assert_daily_cap(vol, active_talks, placed_talk_ids)


class TestSolverHardInvariants:
    """Every feasible/optimal solution from ``solve`` obeys every hard constraint."""

    @settings(max_examples=60, deadline=None)
    @given(problem=_problem_strategy(forbid_tight=True))
    def test_hard_constraints_hold_for_generated_problems(self, problem: Problem) -> None:
        """Verify capacity, non-overlap, daily cap, NEVER roles, exclusivity, and tight changes."""
        solution = solve(problem, time_limit=2.0)
        assert solution.status in {"optimal", "feasible"}
        placed_by_vol_talk = _assert_capacity_and_eligibility(problem, solution)
        _assert_role_exclusivity(problem, placed_by_vol_talk)
        _assert_volunteer_schedules(problem, placed_by_vol_talk)
        assert solution.tight_changes == ()
