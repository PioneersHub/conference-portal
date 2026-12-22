"""
Tests for the allocation core.

Every test builds a tiny problem by hand, so each rule is checked on its own and a run takes
milliseconds. Times are minutes on one clock: a talk at 0 lasting 30 runs from 0 to 30.
"""

from dataclasses import replace

import pytest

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
    Weights,
    explain_lost_requests,
    explain_unfilled,
    solve,
)


CHAIR, TIMER, AV = 1, 2, 3
ROOM_A, ROOM_B = 10, 20
ANN, BOB, CAT = 1, 2, 3


def talk(
    talk_id: int, start: int, *, room: int = ROOM_A, minutes: int = 30, day: int = 0
) -> TalkIn:
    """Return a talk starting at *start* minutes."""
    return TalkIn(talk_id, room, start, start + minutes, day)


def problem(
    talks: list[TalkIn],
    candidates: list[CandidateIn],
    *,
    volunteers: list[VolunteerIn] | None = None,
    roles: list[RoleIn] | None = None,
    slots: list[OpenSlots] | None = None,
    **extra: object,
) -> Problem:
    """
    Return a problem with sensible defaults: one chair slot per talk, volunteers from candidates.

    Volunteers get their id as submission rank, so a lower id answered earlier.
    """
    roles = roles or [RoleIn(CHAIR)]
    if slots is None:
        slots = [OpenSlots(t.id, role.id, 1) for t in talks for role in roles]
    if volunteers is None:
        ids = sorted({c.volunteer_id for c in candidates})
        volunteers = [VolunteerIn(v, submit_rank=v) for v in ids]
    return Problem(
        talks=tuple(talks),
        roles=tuple(roles),
        open_slots=tuple(slots),
        volunteers=tuple(volunteers),
        candidates=tuple(candidates),
        **extra,  # type: ignore[arg-type]
    )


def plan(solution: Solution) -> set[tuple[int, int, int]]:
    """Return the placements as (volunteer, talk, role) triples."""
    return {(p.volunteer_id, p.talk_id, p.role_id) for p in solution.placements}


def run(prob: Problem) -> Solution:
    """Solve with a small budget, which is plenty for a hand-built problem."""
    return solve(prob, effort=5, time_limit=30)


class TestHardRules:
    """Rules the plan never breaks, whatever it costs."""

    def test_fills_what_it_can(self) -> None:
        """Two talks at different times and one available volunteer: both are filled."""
        solution = run(
            problem([talk(1, 0), talk(2, 60)], [CandidateIn(ANN, 1), CandidateIn(ANN, 2)])
        )

        assert plan(solution) == {(ANN, 1, CHAIR), (ANN, 2, CHAIR)}
        assert solution.status == "optimal"
        assert solution.loads == {ANN: 60}

    def test_nobody_available(self) -> None:
        """With no candidates the plan is empty, and still a valid answer."""
        solution = run(problem([talk(1, 0)], [], volunteers=[VolunteerIn(ANN)]))

        assert plan(solution) == set()
        assert solution.status == "optimal"
        assert solution.fair_share == 0

    def test_never_placed_where_not_declared(self) -> None:
        """A volunteer is only ever placed in a talk they are a candidate for."""
        solution = run(problem([talk(1, 0), talk(2, 60)], [CandidateIn(ANN, 1)]))

        assert plan(solution) == {(ANN, 1, CHAIR)}

    def test_one_place_at_a_time(self) -> None:
        """
        Parallel talks need two people.

        One volunteer gets only one of them.
        """
        talks = [talk(1, 0), talk(2, 0, room=ROOM_B)]

        solution = run(problem(talks, [CandidateIn(ANN, 1), CandidateIn(ANN, 2)]))

        assert len(plan(solution)) == 1

    def test_partial_overlap_counts(self) -> None:
        """A talk that starts while another still runs cannot share a volunteer with it."""
        talks = [talk(1, 0, minutes=60), talk(2, 45, room=ROOM_B)]

        solution = run(problem(talks, [CandidateIn(ANN, 1), CandidateIn(ANN, 2)]))

        assert len(plan(solution)) == 1

    def test_slot_count_is_respected(self) -> None:
        """Two slots take two people and leave the third free."""
        candidates = [CandidateIn(v, 1) for v in (ANN, BOB, CAT)]

        solution = run(problem([talk(1, 0)], candidates, slots=[OpenSlots(1, CHAIR, 2)]))

        assert len(plan(solution)) == 2  # noqa: PLR2004

    def test_role_without_slots_is_not_filled(self) -> None:
        """A role that needs nobody in a talk gets nobody."""
        roles = [RoleIn(CHAIR), RoleIn(TIMER)]
        slots = [OpenSlots(1, CHAIR, 1), OpenSlots(1, TIMER, 0)]

        solution = run(problem([talk(1, 0)], [CandidateIn(ANN, 1)], roles=roles, slots=slots))

        assert plan(solution) == {(ANN, 1, CHAIR)}

    def test_a_role_ruled_out_is_never_given(self) -> None:
        """Someone who said "never" to timekeeping is not made timekeeper, even to fill a slot."""
        volunteers = [VolunteerIn(ANN, role_levels=((TIMER, NEVER),))]

        solution = run(
            problem(
                [talk(1, 0)],
                [CandidateIn(ANN, 1)],
                volunteers=volunteers,
                roles=[RoleIn(TIMER)],
            ),
        )

        assert plan(solution) == set()

    def test_a_role_given_up_here_is_not_given_back(self) -> None:
        """Someone who kept their other role in the talk may still do that one, unless they ask."""
        roles = [RoleIn(CHAIR), RoleIn(TIMER)]
        given_up = CandidateIn(ANN, 1, given_up=frozenset({TIMER}))
        asked_again = CandidateIn(ANN, 1, given_up=frozenset({TIMER}), asks=((TIMER, 1),))

        assert plan(run(problem([talk(1, 0)], [given_up], roles=roles))) == {(ANN, 1, CHAIR)}
        assert (ANN, 1, TIMER) in plan(run(problem([talk(1, 0)], [asked_again], roles=roles)))

    def test_role_asked_for_by_name_beats_never(self) -> None:
        """A request for one role in one talk is allowed, even for a role ruled out in general."""
        volunteers = [VolunteerIn(ANN, role_levels=((TIMER, NEVER),))]
        candidates = [CandidateIn(ANN, 1, place_level=None, asks=((TIMER, 1),))]

        solution = run(
            problem([talk(1, 0)], candidates, volunteers=volunteers, roles=[RoleIn(TIMER)])
        )

        assert plan(solution) == {(ANN, 1, TIMER)}

    def test_request_for_one_role_does_not_open_other_roles(self) -> None:
        """Asking to chair a friend's talk, without marking the time, never means "be A/V"."""
        candidates = [CandidateIn(ANN, 1, place_level=None, asks=((CHAIR, 1),))]

        solution = run(problem([talk(1, 0)], candidates, roles=[RoleIn(AV)]))

        assert plan(solution) == set()

    def test_reserved_time_is_never_used(self) -> None:
        """A volunteer who reserved the time to attend a talk is not placed during it."""
        solution = run(
            problem(
                [talk(1, 0), talk(2, 60)],
                [CandidateIn(ANN, 1), CandidateIn(ANN, 2)],
                busy=(BusyIn(ANN, 15, 45),),
            ),
        )

        assert plan(solution) == {(ANN, 2, CHAIR)}

    def test_daily_limit(self) -> None:
        """Three half-hour talks and a limit of one hour: two are taken."""
        talks = [talk(1, 0), talk(2, 60), talk(3, 120), talk(4, 0, day=1)]
        candidates = [CandidateIn(ANN, t.id) for t in talks]
        volunteers = [VolunteerIn(ANN, max_minutes_per_day=60)]

        solution = run(problem(talks, candidates, volunteers=volunteers))

        on_day_0 = {p.talk_id for p in solution.placements} - {4}
        assert len(on_day_0) == 2  # noqa: PLR2004
        # The limit is per day, so the next day is still open.
        assert (ANN, 4, CHAIR) in plan(solution)

    def test_daily_limit_counts_fixed_duties(self) -> None:
        """A claimed talk uses up the limit, and a limit already exceeded allows nothing more."""
        talks = [talk(1, 0), talk(2, 60), talk(3, 120)]
        base = problem(
            talks,
            [CandidateIn(ANN, 2), CandidateIn(ANN, 3)],
            volunteers=[VolunteerIn(ANN, max_minutes_per_day=60)],
            slots=[OpenSlots(2, CHAIR, 1), OpenSlots(3, CHAIR, 1)],
            fixed=(FixedIn(ANN, 1, CHAIR),),
        )
        over = replace(base, volunteers=(VolunteerIn(ANN, max_minutes_per_day=20),))

        assert len(plan(run(base))) == 1
        assert plan(run(over)) == set()


class TestFixedAssignments:
    """Claimed, manual and locked assignments are inputs that the plan works around."""

    def test_no_new_duty_overlapping_a_fixed_one(self) -> None:
        """A volunteer who claimed a talk is not placed in a parallel one."""
        talks = [talk(1, 0), talk(2, 0, room=ROOM_B)]

        solution = run(
            problem(
                talks,
                [CandidateIn(ANN, 2)],
                slots=[OpenSlots(2, CHAIR, 1)],
                fixed=(FixedIn(ANN, 1, CHAIR),),
            ),
        )

        assert plan(solution) == set()
        assert solution.loads == {ANN: 30}

    def test_fixed_load_counts_for_fairness(self) -> None:
        """Whoever already claimed two talks does not also get the open one."""
        talks = [talk(1, 0), talk(2, 60), talk(3, 120)]

        solution = run(
            problem(
                talks,
                [CandidateIn(ANN, 3), CandidateIn(BOB, 3)],
                slots=[OpenSlots(3, CHAIR, 1)],
                fixed=(FixedIn(ANN, 1, CHAIR), FixedIn(ANN, 2, CHAIR)),
            ),
        )

        assert plan(solution) == {(BOB, 3, CHAIR)}
        assert solution.loads == {ANN: 60, BOB: 30}
        assert solution.fair_share == 45  # noqa: PLR2004

    def test_fixed_assignment_of_an_unknown_talk_is_ignored(self) -> None:
        """A leftover assignment to a talk that is not in the problem changes nothing."""
        solution = run(
            problem([talk(1, 0)], [CandidateIn(ANN, 1)], fixed=(FixedIn(ANN, 99, CHAIR),)),
        )

        assert plan(solution) == {(ANN, 1, CHAIR)}


class TestDoublingUp:
    """One person in two roles of a talk is the fallback, not the plan."""

    ROLES = (RoleIn(CHAIR), RoleIn(TIMER))

    def test_separate_people_when_there_are_enough(self) -> None:
        """With two volunteers each role gets its own person."""
        solution = run(
            problem(
                [talk(1, 0)], [CandidateIn(ANN, 1), CandidateIn(BOB, 1)], roles=list(self.ROLES)
            ),
        )

        assert {p.volunteer_id for p in solution.placements} == {ANN, BOB}
        assert {p.role_id for p in solution.placements} == {CHAIR, TIMER}

    def test_one_person_takes_both_when_alone(self) -> None:
        """In a small room with one volunteer, the chair also keeps the time."""
        solution = run(problem([talk(1, 0)], [CandidateIn(ANN, 1)], roles=list(self.ROLES)))

        assert plan(solution) == {(ANN, 1, CHAIR), (ANN, 1, TIMER)}
        # Two roles in one talk are still thirty minutes of the person's time.
        assert solution.loads == {ANN: 30}

    def test_exclusive_role_is_never_doubled(self) -> None:
        """A role that needs full attention is left empty before it is combined."""
        roles = [RoleIn(CHAIR, importance=200), RoleIn(AV, combinable=False)]

        solution = run(problem([talk(1, 0)], [CandidateIn(ANN, 1)], roles=roles))

        assert plan(solution) == {(ANN, 1, CHAIR)}

    def test_second_role_can_be_added_to_a_fixed_one(self) -> None:
        """Someone who claimed the chair can be given the timekeeping of the same talk."""
        solution = run(
            problem(
                [talk(1, 0)],
                [CandidateIn(ANN, 1)],
                roles=list(self.ROLES),
                slots=[OpenSlots(1, TIMER, 1)],
                fixed=(FixedIn(ANN, 1, CHAIR),),
            ),
        )

        assert plan(solution) == {(ANN, 1, TIMER)}
        assert dict(solution.placements[0].score)["double_up"] < 0
        assert solution.loads == {ANN: 30}

    def test_nothing_is_added_to_a_fixed_exclusive_role(self) -> None:
        """Someone fixed in an exclusive role gets no second role in that talk."""
        roles = [RoleIn(AV, combinable=False), RoleIn(TIMER)]

        solution = run(
            problem(
                [talk(1, 0)],
                [CandidateIn(ANN, 1)],
                roles=roles,
                slots=[OpenSlots(1, TIMER, 1)],
                fixed=(FixedIn(ANN, 1, AV),),
            ),
        )

        assert plan(solution) == set()

    def test_exclusive_role_is_not_added_to_a_fixed_role(self) -> None:
        """Someone who chairs is not also given a role that cannot be combined."""
        roles = [RoleIn(CHAIR), RoleIn(AV, combinable=False)]

        solution = run(
            problem(
                [talk(1, 0)],
                [CandidateIn(ANN, 1)],
                roles=roles,
                slots=[OpenSlots(1, AV, 1)],
                fixed=(FixedIn(ANN, 1, CHAIR),),
            ),
        )

        assert plan(solution) == set()


class TestRoomChanges:
    """A volunteer should not have to be in two rooms five minutes apart."""

    TALKS = (talk(1, 0), talk(2, 35, room=ROOM_B))
    CANDIDATES = (CandidateIn(ANN, 1), CandidateIn(ANN, 2))

    def test_forbidden_by_default(self) -> None:
        """With one volunteer, one of the two talks stays empty."""
        solution = run(problem(list(self.TALKS), list(self.CANDIDATES)))

        assert len(plan(solution)) == 1
        assert solution.tight_changes == ()

    def test_allowed_at_a_cost_and_reported(self) -> None:
        """When tight changes are allowed, both talks are filled and the change is reported."""
        solution = run(
            problem(list(self.TALKS), list(self.CANDIDATES), forbid_tight_changes=False),
        )

        assert len(plan(solution)) == 2  # noqa: PLR2004
        assert solution.tight_changes == ((ANN, 1, 2),)

    def test_avoided_when_someone_else_can_take_it(self) -> None:
        """Allowed is not preferred: with a second volunteer nobody has to hurry."""
        candidates = [*self.CANDIDATES, CandidateIn(BOB, 2)]

        solution = run(problem(list(self.TALKS), candidates, forbid_tight_changes=False))

        assert plan(solution) == {(ANN, 1, CHAIR), (BOB, 2, CHAIR)}
        assert solution.tight_changes == ()

    def test_same_room_is_not_a_room_change(self) -> None:
        """Back-to-back talks in one room are fine for one person."""
        talks = [talk(1, 0), talk(2, 35)]

        solution = run(problem(talks, list(self.CANDIDATES)))

        assert len(plan(solution)) == 2  # noqa: PLR2004

    def test_long_gap_is_fine(self) -> None:
        """Twenty minutes are enough to walk to another room."""
        talks = [talk(1, 0), talk(2, 50, room=ROOM_B)]

        solution = run(problem(talks, list(self.CANDIDATES)))

        assert len(plan(solution)) == 2  # noqa: PLR2004

    def test_tight_change_from_a_fixed_duty(self) -> None:
        """A fixed duty next door rules the talk out, or is reported when changes are allowed."""
        base = problem(
            list(self.TALKS),
            [CandidateIn(ANN, 2)],
            slots=[OpenSlots(2, CHAIR, 1)],
            fixed=(FixedIn(ANN, 1, CHAIR),),
        )

        forbidden = run(base)
        allowed = run(replace(base, forbid_tight_changes=False))

        assert plan(forbidden) == set()
        assert plan(allowed) == {(ANN, 2, CHAIR)}
        assert allowed.tight_changes == ((ANN, 1, 2),)

    def test_tight_change_from_a_duty_elsewhere_costs_when_allowed(self) -> None:
        """A duty this run does not plan weighs like a fixed one: someone else takes the talk."""
        base = problem(
            [talk(2, 35, room=ROOM_B)],
            [CandidateIn(ANN, 2), CandidateIn(BOB, 2)],
            busy=(BusyIn(ANN, 0, 30, ROOM_A),),
            forbid_tight_changes=False,
        )

        assert plan(run(base)) == {(BOB, 2, CHAIR)}
        assert plan(run(replace(base, busy=()))) == {(ANN, 2, CHAIR)}


class TestWishes:
    """What the plan prefers when the hard rules leave a choice."""

    def test_request_beats_plain_availability(self) -> None:
        """Whoever asked for the talk gets it, even from an earlier submitter who prefers it."""
        candidates = [
            CandidateIn(ANN, 1, place_level=FAVORITE),
            CandidateIn(BOB, 1, place_level=HAPPY, asks=((CHAIR, 1),)),
        ]

        solution = run(problem([talk(1, 0)], candidates))

        assert plan(solution) == {(BOB, 1, CHAIR)}
        # An asked role scores by the order alone: no points for the place or the role on top.
        # The filled slot is worth its 1000 plus the most that 30 minutes can cost in fairness.
        assert dict(solution.placements[0].score) == {"fill": 1090, "request": 400}

    def test_the_order_beats_the_levels_of_places_and_roles(self) -> None:
        """
        Ann's first choice is in a room and a role she likes least; her second in her favorites.

        She gets the first: liking a room or a role does not reorder what she asked for.
        """
        talks = [talk(1, 0), talk(2, 0, room=ROOM_B)]
        roles = [RoleIn(CHAIR), RoleIn(TIMER)]
        candidates = [
            CandidateIn(ANN, 1, place_level=IF_NEEDED, asks=((TIMER, 1),)),
            CandidateIn(ANN, 2, place_level=FAVORITE, asks=((CHAIR, 2),)),
        ]
        volunteers = [VolunteerIn(ANN, role_levels=((TIMER, IF_NEEDED), (CHAIR, FAVORITE)))]
        slots = [OpenSlots(1, TIMER, 1), OpenSlots(2, CHAIR, 1)]

        solution = run(problem(talks, candidates, roles=roles, slots=slots, volunteers=volunteers))

        assert plan(solution) == {(ANN, 1, TIMER)}

    def test_request_for_a_role_only_counts_for_that_role(self) -> None:
        """A request to chair gives no bonus for keeping the time."""
        roles = [RoleIn(CHAIR), RoleIn(TIMER)]
        candidates = [
            CandidateIn(ANN, 1, asks=((CHAIR, 1),)),
            CandidateIn(BOB, 1),
        ]

        solution = run(problem([talk(1, 0)], candidates, roles=roles))

        assert plan(solution) == {(ANN, 1, CHAIR), (BOB, 1, TIMER)}

    def test_coverage_beats_a_request(self) -> None:
        """A request is not granted when that would leave another talk empty."""
        talks = [talk(1, 0), talk(2, 0, room=ROOM_B)]
        # Ann asked for talk 1 but is the only one who can take talk 2. Bob can only take talk 1.
        candidates = [
            CandidateIn(ANN, 1, asks=((CHAIR, 1),)),
            CandidateIn(ANN, 2),
            CandidateIn(BOB, 1),
        ]

        solution = run(problem(talks, candidates))

        assert plan(solution) == {(ANN, 2, CHAIR), (BOB, 1, CHAIR)}

    def test_favorite_place_beats_a_place_they_are_happy_with(self) -> None:
        """Between two rooms at the same time, each volunteer gets the one they like more."""
        talks = [talk(1, 0), talk(2, 0, room=ROOM_B)]
        candidates = [
            CandidateIn(ANN, 1, place_level=HAPPY),
            CandidateIn(ANN, 2, place_level=FAVORITE),
            CandidateIn(BOB, 1, place_level=FAVORITE),
            CandidateIn(BOB, 2, place_level=IF_NEEDED),
        ]

        solution = run(problem(talks, candidates))

        assert plan(solution) == {(ANN, 2, CHAIR), (BOB, 1, CHAIR)}

    def test_favorite_role(self) -> None:
        """Each volunteer gets the role they like more, when both can be pleased."""
        roles = [RoleIn(CHAIR), RoleIn(TIMER)]
        volunteers = [
            VolunteerIn(ANN, submit_rank=1, role_levels=((TIMER, FAVORITE), (CHAIR, IF_NEEDED))),
            VolunteerIn(BOB, submit_rank=2, role_levels=((CHAIR, FAVORITE),)),
        ]

        solution = run(
            problem(
                [talk(1, 0)],
                [CandidateIn(ANN, 1), CandidateIn(BOB, 1)],
                volunteers=volunteers,
                roles=roles,
            ),
        )

        assert plan(solution) == {(ANN, 1, TIMER), (BOB, 1, CHAIR)}

    def test_a_ranking_with_ties(self) -> None:
        """
        Levels give a ranking with ties: chair over timekeeper, timekeeper over A/V.

        Three volunteers who all rank the roles the same way, and three talks that each need one
        role: everyone gets a role, and the plan's score shows the levels behind each placement.
        """
        roles = [RoleIn(CHAIR), RoleIn(TIMER), RoleIn(AV)]
        levels = ((CHAIR, FAVORITE), (TIMER, HAPPY), (AV, IF_NEEDED))
        volunteers = [VolunteerIn(ANN, 1, role_levels=levels)]
        slots = [OpenSlots(1, CHAIR, 1), OpenSlots(2, TIMER, 1), OpenSlots(3, AV, 1)]
        talks = [talk(1, 0), talk(2, 60), talk(3, 120)]

        solution = run(
            problem(
                talks,
                [CandidateIn(ANN, t.id) for t in talks],
                volunteers=volunteers,
                roles=roles,
                slots=slots,
            ),
        )

        role_points = {p.role_id: dict(p.score)["role"] for p in solution.placements}
        assert role_points == {CHAIR: 30, TIMER: 15, AV: 5}

    def test_essential_role_is_filled_first(self) -> None:
        """With one exclusive pair of roles and one volunteer, the more important one is filled."""
        roles = [RoleIn(AV, importance=50, combinable=False), RoleIn(CHAIR, importance=200)]

        solution = run(problem([talk(1, 0)], [CandidateIn(ANN, 1)], roles=roles))

        assert plan(solution) == {(ANN, 1, CHAIR)}

    def test_same_person_stays_for_back_to_back_talks(self) -> None:
        """Two adjacent talks in a room go to one person, the next block to the other."""
        talks = [talk(1, 0), talk(2, 30), talk(3, 120), talk(4, 150)]
        candidates = [CandidateIn(v, t.id) for v in (ANN, BOB) for t in talks]

        solution = run(problem(talks, candidates))

        by_talk = {p.talk_id: p.volunteer_id for p in solution.placements}
        assert by_talk[1] == by_talk[2]
        assert by_talk[3] == by_talk[4]
        assert by_talk[1] != by_talk[3]

    def test_staying_next_to_a_fixed_duty_is_rewarded(self) -> None:
        """Whoever claimed the first talk of a block is the natural choice for the second."""
        talks = [talk(1, 0), talk(2, 30)]
        base = problem(
            talks,
            [CandidateIn(ANN, 2), CandidateIn(BOB, 2)],
            slots=[OpenSlots(2, CHAIR, 1)],
            fixed=(FixedIn(BOB, 1, CHAIR),),
            # Without the fairness terms, which would otherwise send the talk to Ann.
            weights=Weights(over_share_per_minute=0, peak_per_minute=0),
        )
        before = replace(
            base,
            talks=(talk(1, 30), talk(2, 0)),
        )

        assert plan(run(base)) == {(BOB, 2, CHAIR)}
        assert dict(run(base).placements[0].score)["continuity"] == 25  # noqa: PLR2004
        assert plan(run(before)) == {(BOB, 2, CHAIR)}

    def test_previous_automatic_assignment_is_kept(self) -> None:
        """A second run does not move someone who was already told where to be."""
        candidates = [CandidateIn(ANN, 1), CandidateIn(BOB, 1)]
        base = problem([talk(1, 0)], candidates)

        first = run(base)
        again = run(replace(base, previous=frozenset({(BOB, 1, CHAIR)})))

        assert plan(first) == {(ANN, 1, CHAIR)}
        assert plan(again) == {(BOB, 1, CHAIR)}
        assert dict(again.placements[0].score)["keep"] == 80  # noqa: PLR2004


class TestAcrossMidnight:
    """The days are planned one by one, but a person is in one place at a time all the same."""

    # 22:00 to 01:00, and the next day's first duty.
    LATE = talk(1, 1320, minutes=180)

    def test_a_duty_past_midnight_blocks_an_overlapping_one_the_next_day(self) -> None:
        """Free all night, the only volunteer still gets just one of two overlapping shifts."""
        early = talk(2, 1470, room=ROOM_B, minutes=150, day=1)

        solution = run(problem([self.LATE, early], [CandidateIn(ANN, 1), CandidateIn(ANN, 2)]))

        assert plan(solution) == {(ANN, 1, CHAIR)}

    def test_a_tight_change_across_midnight_is_forbidden_too(self) -> None:
        """No time to change places is no time to change places, whatever the date."""
        early = talk(2, 1500, room=ROOM_B, day=1)

        solution = run(problem([self.LATE, early], [CandidateIn(ANN, 1), CandidateIn(ANN, 2)]))

        assert plan(solution) == {(ANN, 1, CHAIR)}

    def test_other_people_and_later_duties_are_not_affected(self) -> None:
        """Only the person on the late duty is kept out, and only while it runs."""
        early = talk(2, 1470, room=ROOM_B, minutes=30, day=1)
        later = talk(3, 1800, room=ROOM_B, day=1)
        candidates = [CandidateIn(ANN, 1), CandidateIn(BOB, 2), CandidateIn(ANN, 3)]

        solution = run(problem([self.LATE, early, later], candidates))

        assert plan(solution) == {(ANN, 1, CHAIR), (BOB, 2, CHAIR), (ANN, 3, CHAIR)}


class TestFairnessAndTies:
    """The load is spread, and ties go to whoever answered first."""

    def test_load_is_spread(self) -> None:
        """Four talks and two equally available volunteers: two each."""
        talks = [talk(n, n * 60) for n in range(1, 5)]
        candidates = [CandidateIn(v, t.id) for v in (ANN, BOB) for t in talks]

        solution = run(problem(talks, candidates))

        assert solution.loads == {ANN: 60, BOB: 60}
        assert solution.fair_share == 60  # noqa: PLR2004

    @pytest.mark.parametrize("fairness", [100, 300])
    @pytest.mark.parametrize("importance", [50, 100, 200])
    def test_an_even_load_never_leaves_a_long_shift_empty(
        self,
        importance: int,
        fairness: int,
    ) -> None:
        """
        Only Ann can do the two long shifts, and she gets both, whatever the fairness setting.

        Fairness is charged per minute, so three hours above the even share used to cost more than a
        filled slot was worth, and the second shift stayed empty with Ann free.
        """
        base = Weights()
        prob = problem(
            [talk(1, 0, minutes=180), talk(2, 200, minutes=180), talk(3, 0, room=ROOM_B)],
            [CandidateIn(ANN, 1), CandidateIn(ANN, 2), CandidateIn(BOB, 3)],
            roles=[RoleIn(CHAIR, importance=importance)],
            weights=replace(
                base,
                over_share_per_minute=base.over_share_per_minute * fairness // 100,
                peak_per_minute=base.peak_per_minute * fairness // 100,
            ),
        )

        assert plan(run(prob)) == {(ANN, 1, CHAIR), (ANN, 2, CHAIR), (BOB, 3, CHAIR)}

    def test_fairness_carries_over_days(self) -> None:
        """Whoever worked the first day alone gets the lighter share of the second."""
        talks = [talk(1, 0, day=0), talk(2, 60, day=0), talk(3, 0, day=1), talk(4, 60, day=1)]
        candidates = [
            CandidateIn(ANN, 1),
            CandidateIn(ANN, 2),
            *(CandidateIn(v, t) for v in (ANN, BOB) for t in (3, 4)),
        ]

        solution = run(problem(talks, candidates))

        assert plan(solution) >= {(BOB, 3, CHAIR), (BOB, 4, CHAIR)}
        assert solution.loads == {ANN: 60, BOB: 60}

    def test_earlier_submission_wins_a_plain_tie(self) -> None:
        """One talk and two identical volunteers: the one who answered first gets it."""
        volunteers = [VolunteerIn(ANN, submit_rank=5), VolunteerIn(BOB, submit_rank=2)]

        solution = run(
            problem(
                [talk(1, 0)], [CandidateIn(ANN, 1), CandidateIn(BOB, 1)], volunteers=volunteers
            ),
        )

        assert plan(solution) == {(BOB, 1, CHAIR)}

    def test_contested_request_goes_to_the_lower_load_then_the_earlier_submission(self) -> None:
        """
        Two people ask for one talk.

        Fairness decides, and submission time breaks a draw.
        """
        talks = [talk(1, 0), talk(2, 60)]
        ask = ((CHAIR, 1),)
        both_ask = [CandidateIn(ANN, 2, asks=ask), CandidateIn(BOB, 2, asks=ask)]
        equal = problem(talks, both_ask, slots=[OpenSlots(2, CHAIR, 1)])
        # Ann, who answered first, already has a duty, so the request goes to Bob.
        ann_is_loaded = replace(equal, fixed=(FixedIn(ANN, 1, CHAIR),))

        assert plan(run(equal)) == {(ANN, 2, CHAIR)}
        assert plan(run(ann_is_loaded)) == {(BOB, 2, CHAIR)}

    def test_the_first_choice_among_overlapping_asks_wins(self) -> None:
        """Asks for two talks at the same time: the one the volunteer put first is granted."""
        talks = [talk(1, 0), talk(2, 10, room=ROOM_B)]
        asks = [
            CandidateIn(ANN, 1, place_level=None, asks=((CHAIR, 2),)),
            CandidateIn(ANN, 2, place_level=None, asks=((CHAIR, 1),)),
        ]

        solution = run(problem(talks, asks))

        assert plan(solution) == {(ANN, 2, CHAIR)}
        (lost,) = explain_lost_requests(problem(talks, asks), solution)
        assert (lost.talk_id, lost.reason, lost.number) == (1, "own_choice", 2)

    def test_the_first_choice_among_roles_of_one_talk_wins(self) -> None:
        """Timekeeper first, chair second: Ann keeps the time, and someone free chairs."""
        roles = [RoleIn(CHAIR, combinable=False), RoleIn(TIMER, combinable=False)]
        candidates = [
            CandidateIn(ANN, 1, asks=((CHAIR, 2), (TIMER, 1))),
            CandidateIn(BOB, 1),
        ]

        solution = run(problem([talk(1, 0)], candidates, roles=roles))

        assert plan(solution) == {(ANN, 1, TIMER), (BOB, 1, CHAIR)}

    def test_a_later_choice_still_beats_no_ask(self) -> None:
        """Ann's third choice wins over Bob, who is free but did not ask."""
        candidates = [CandidateIn(ANN, 1, asks=((CHAIR, 3),)), CandidateIn(BOB, 1)]

        assert plan(run(problem([talk(1, 0)], candidates))) == {(ANN, 1, CHAIR)}

    def test_same_problem_gives_the_same_plan(self) -> None:
        """Two runs agree, placement for placement, on a problem with many equal choices."""
        talks = [talk(n, n * 40, room=ROOM_A if n % 2 else ROOM_B) for n in range(1, 9)]
        candidates = [
            CandidateIn(v, t.id, place_level=1 + (v + t.id) % 3) for v in range(1, 6) for t in talks
        ]
        prob = problem(talks, candidates, roles=[RoleIn(CHAIR), RoleIn(TIMER)])

        first, second = run(prob), run(prob)

        assert first.placements == second.placements
        assert first.objective == second.objective


class TestExplanations:
    """Why a slot is short and why a request was not granted."""

    def test_nobody_declared(self) -> None:
        """A slot nobody is available for is reported with zero eligible people."""
        prob = problem([talk(1, 0)], [], volunteers=[VolunteerIn(ANN)])

        (slot,) = explain_unfilled(prob, run(prob))

        assert (slot.talk_id, slot.role_id, slot.missing, slot.eligible) == (1, CHAIR, 1, 0)
        assert slot.reasons == ()

    def test_everyone_is_elsewhere(self) -> None:
        """Three parallel talks and two volunteers: the empty one names why both are missing."""
        talks = [talk(1, 0), talk(2, 0, room=ROOM_B), talk(3, 0, room=30)]
        candidates = [CandidateIn(v, t.id) for v in (ANN, BOB) for t in talks]
        prob = problem(talks, candidates)

        (slot,) = explain_unfilled(prob, run(prob))

        assert (slot.missing, slot.eligible) == (1, 2)
        assert slot.reasons == (("elsewhere", 2),)

    def test_tight_change_and_daily_limit_reasons(self) -> None:
        """A room change that is too tight and a used-up daily limit are each named."""
        talks = [talk(1, 0), talk(2, 35, room=ROOM_B), talk(3, 120), talk(4, 180)]
        volunteers = [VolunteerIn(ANN, submit_rank=1), VolunteerIn(BOB, 2, max_minutes_per_day=30)]
        candidates = [
            # Ann asks for talk 1, so talk 2 next door, five minutes later, is the one left out.
            CandidateIn(ANN, 1, asks=((CHAIR, 1),)),
            CandidateIn(ANN, 2),
            # Bob asks for talk 3, which uses up his half hour.
            CandidateIn(BOB, 3, asks=((CHAIR, 1),)),
            CandidateIn(BOB, 4),
        ]
        prob = problem(talks, candidates, volunteers=volunteers)
        solution = run(prob)
        assert plan(solution) == {(ANN, 1, CHAIR), (BOB, 3, CHAIR)}

        short = {s.talk_id: dict(s.reasons) for s in explain_unfilled(prob, solution)}

        assert short == {2: {"tight": 1}, 4: {"limit": 1}}

    def test_a_duty_elsewhere_is_named_as_the_reason(self) -> None:
        """A duty this run does not plan explains the gap, not "fits better elsewhere"."""
        talks = [talk(1, 0), talk(2, 60, room=ROOM_B)]
        candidates = [CandidateIn(ANN, 1), CandidateIn(BOB, 2)]
        busy = (BusyIn(ANN, 0, 30, ROOM_B), BusyIn(BOB, 30, 55, ROOM_A))
        prob = problem(talks, candidates, busy=busy)
        solution = run(prob)
        assert plan(solution) == set()

        short = {s.talk_id: dict(s.reasons) for s in explain_unfilled(prob, solution)}

        assert short == {1: {"elsewhere": 1}, 2: {"tight": 1}}

    def test_time_without_a_place_is_named_as_the_reason(self) -> None:
        """A seat reserved in an audience during the talk explains the gap, without a room."""
        prob = problem([talk(1, 0)], [CandidateIn(ANN, 1)], busy=(BusyIn(ANN, 10, 20),))
        solution = run(prob)
        assert plan(solution) == set()

        short = {s.talk_id: dict(s.reasons) for s in explain_unfilled(prob, solution)}

        assert short == {1: {"elsewhere": 1}}

    def test_same_talk_reason(self) -> None:
        """Someone already in the talk in a role that cannot be combined explains the gap."""
        roles = [RoleIn(CHAIR, importance=200), RoleIn(AV, combinable=False)]
        prob = problem([talk(1, 0)], [CandidateIn(ANN, 1)], roles=roles)

        (slot,) = explain_unfilled(prob, run(prob))

        assert (slot.role_id, slot.reasons) == (AV, (("same_talk", 1),))

    def test_balance_and_other_reasons(self) -> None:
        """A slot left empty by choice says whether the person is at their share or not."""
        # A weight set where an empty slot is better than a filled one, to force the gap.
        prob = problem(
            [talk(1, 0), talk(2, 60)],
            [CandidateIn(ANN, 1), CandidateIn(ANN, 2), CandidateIn(BOB, 2)],
            slots=[OpenSlots(1, CHAIR, 1), OpenSlots(2, CHAIR, 0), OpenSlots(2, TIMER, 1)],
            roles=[RoleIn(CHAIR), RoleIn(TIMER, importance=0)],
            weights=Weights(place=(0, 0, 0), role=(0, 0, 0), over_share_per_minute=50),
        )
        solution = run(prob)
        assert plan(solution) == {(ANN, 1, CHAIR)}

        (slot,) = explain_unfilled(prob, solution)

        assert dict(slot.reasons) == {"balance": 1, "other": 1}

    def test_lost_request_reasons(self) -> None:
        """A request can lose to a full role, to another duty, or to someone who also asked."""
        talks = [talk(1, 0), talk(2, 0, room=ROOM_B), talk(3, 60), talk(4, 120)]
        candidates = [
            # Full: talk 1 has no open chair slot left.
            CandidateIn(ANN, 1, place_level=None, asks=((CHAIR, 1),)),
            # Elsewhere: Ann is needed in talk 2 at the time of talk 1... and asks for talk 3 too.
            CandidateIn(ANN, 3, asks=((CHAIR, 1),)),
            CandidateIn(BOB, 3, asks=((CHAIR, 1),)),
            # Granted.
            CandidateIn(BOB, 4, asks=((CHAIR, 1),)),
        ]
        prob = problem(
            talks,
            candidates,
            slots=[OpenSlots(3, CHAIR, 1), OpenSlots(4, CHAIR, 1)],
            fixed=(FixedIn(ANN, 2, CHAIR),),
        )
        solution = run(prob)
        assert plan(solution) == {(BOB, 3, CHAIR), (BOB, 4, CHAIR)} or plan(solution) == {
            (ANN, 3, CHAIR),
            (BOB, 4, CHAIR),
        }

        lost = {(r.volunteer_id, r.talk_id): r for r in explain_lost_requests(prob, solution)}

        assert lost[ANN, 1].reason == "full"
        assert (BOB, 4) not in lost
        contested = lost.get((ANN, 3)) or lost[BOB, 3]
        assert contested.reason == "contested"
        assert len(contested.winners) == 1

    def test_lost_request_elsewhere_and_other(self) -> None:
        """A volunteer needed in a parallel talk, or held back by a limit, is told so."""
        talks = [talk(1, 0), talk(2, 0, room=ROOM_B), talk(3, 60)]
        volunteers = [VolunteerIn(ANN, 1, max_minutes_per_day=30), VolunteerIn(BOB, 2)]
        candidates = [
            CandidateIn(ANN, 1, asks=((CHAIR, 1),)),
            CandidateIn(ANN, 2),
            CandidateIn(ANN, 3, asks=((CHAIR, 1),)),
            CandidateIn(BOB, 1),
            CandidateIn(BOB, 3),
        ]
        prob = problem(talks, candidates, volunteers=volunteers)
        solution = run(prob)
        assert plan(solution) == {(ANN, 2, CHAIR), (BOB, 1, CHAIR), (BOB, 3, CHAIR)}

        lost = {(r.volunteer_id, r.talk_id): r for r in explain_lost_requests(prob, solution)}

        assert (lost[ANN, 1].reason, lost[ANN, 1].blocking_talk_id) == ("elsewhere", 2)
        assert lost[ANN, 1].winners == (BOB,)
        assert lost[ANN, 3].reason == "other"


@pytest.mark.parametrize("count", [0, -1])
def test_slots_without_a_positive_count_are_ignored(count: int) -> None:
    """A zero or nonsensical slot count offers nothing to fill."""
    prob = problem([talk(1, 0)], [CandidateIn(ANN, 1)], slots=[OpenSlots(1, CHAIR, count)])

    assert plan(run(prob)) == set()
    assert explain_unfilled(prob, run(prob)) == []


def test_candidates_for_unknown_volunteers_or_talks_are_ignored() -> None:
    """A candidate that points at nothing in the problem is dropped, not an error."""
    prob = problem(
        [talk(1, 0)],
        [CandidateIn(ANN, 1), CandidateIn(ANN, 99), CandidateIn(77, 1)],
        volunteers=[VolunteerIn(ANN)],
    )

    assert plan(run(prob)) == {(ANN, 1, CHAIR)}
