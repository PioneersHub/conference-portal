"""Tests for the automatic allocation against the database: build, preview, apply, and re-run."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing import allocation, preferences, services, solver
from staffing.allocation import RunNotApplicableError
from staffing.duties import Duty
from staffing.models import (
    AllocationRun,
    Assignment,
    GivenUp,
    Level,
    StaffingSettings,
    StaffRole,
    TalkRoleSlots,
    Wish,
)
from staffing.tests._helpers import rate
from talks.models import Room, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pytest_django import DjangoCaptureOnCommitCallbacks, Settings

    from staffing.tests._helpers import TalkFactory
    from staffing.tests.conftest import Declare


def _chair(event: Event) -> StaffRole:
    """Return the "Session Chair" role that every event starts with."""
    return StaffRole.objects.get(event=event, name="Session Chair")


FULL = AllocationRun.Mode.FULL
FILL_GAPS = AllocationRun.Mode.FILL_GAPS
# Every talk made by ``make_talk`` starts at 10:00 today or later. Planning "from yesterday" keeps
# them all in the future whatever time the tests run at.
EARLIER = timezone.now() - timedelta(days=1)


@pytest.fixture(autouse=True)
def _plan_from_yesterday() -> Iterator[None]:
    """Make the allocation treat every test talk as still to come."""
    with mock.patch("staffing.allocation._now", return_value=EARLIER):
        yield


def _run(event: Event, user: CustomUser, mode: str = FULL) -> AllocationRun:
    return allocation.start_run(event, user, mode, effort=5)


def _staff(talk: Talk) -> set[tuple[str, str, str]]:
    """Return who staffs a talk as (email, role name, source)."""
    return {
        (a.user.email, a.role.name, a.source)
        for a in Assignment.objects.filter(talk=talk).select_related("user", "role")
    }


@pytest.mark.django_db
class TestBuildProblem:
    """What the allocation reads from the database, and what it leaves out."""

    def test_shape(
        self,
        event: Event,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Declare,
    ) -> None:
        """Talks, roles, open slots, and the volunteers in the order they answered."""
        first, second = make_talk("One"), make_talk("Two", offset=60)
        declare(other_moderator, first)
        profile = declare(moderator, first, second)
        profile.max_minutes_per_day = 90
        profile.save()
        preferences.set_place_level(profile, "room", first.room_id, Level.FAVORITE)  # type: ignore[arg-type]
        preferences.set_role_level(profile, chair_role, Level.NEVER)

        problem = allocation.build_problem(event, FULL)

        assert [t.id for t in problem.talks] == [first.pk, second.pk]
        assert problem.talks[0].end - problem.talks[0].start == 30  # noqa: PLR2004
        assert problem.roles == (solver.RoleIn(chair_role.pk, 100, combinable=True),)
        assert problem.open_slots == (
            solver.OpenSlots(first.pk, chair_role.pk, 1),
            solver.OpenSlots(second.pk, chair_role.pk, 1),
        )
        assert problem.volunteers == (
            solver.VolunteerIn(other_moderator.pk, submit_rank=0),
            solver.VolunteerIn(
                moderator.pk,
                submit_rank=1,
                max_minutes_per_day=90,
                role_levels=((chair_role.pk, Level.NEVER),),
            ),
        )
        assert set(problem.candidates) == {
            solver.CandidateIn(moderator.pk, first.pk, place_level=Level.FAVORITE),
            solver.CandidateIn(moderator.pk, second.pk, place_level=Level.FAVORITE),
            solver.CandidateIn(other_moderator.pk, first.pk, place_level=Level.HAPPY),
        }
        assert problem.transition_minutes == 5  # noqa: PLR2004
        assert problem.forbid_tight_changes is True

    def test_levels_given_to_single_talks_rank_them(
        self,
        event: Event,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        declare: Declare,
    ) -> None:
        """Room 1 over room 2 at the same time, and a "Never" for one talk keeps them out of it."""
        first = make_talk("First")
        second = make_talk("Second", room=other_room)
        third = make_talk("Third", offset=60)
        profile = declare(moderator, first, second, third)
        rate(profile, Duty(first), Level.FAVORITE)
        rate(profile, Duty(second), Level.IF_NEEDED)
        rate(profile, Duty(third), Level.NEVER)

        problem = allocation.build_problem(event, FULL)

        assert set(problem.candidates) == {
            solver.CandidateIn(moderator.pk, first.pk, place_level=Level.FAVORITE),
            solver.CandidateIn(moderator.pk, second.pk, place_level=Level.IF_NEEDED),
        }

    def test_leaves_out_talks_that_are_hidden_unscheduled_or_have_no_room(
        self,
        event: Event,
        make_talk: TalkFactory,
    ) -> None:
        """Only talks a volunteer could actually be sent to are planned."""
        shown = make_talk("Shown")
        hidden = make_talk("Hidden", offset=60)
        hidden.hide = True
        hidden.save()
        make_talk("No room", room=None, offset=120)
        baker.make("talks.Talk", event=event, room=shown.room, title="Unscheduled")

        problem = allocation.build_problem(event, FULL)

        assert [t.id for t in problem.talks] == [shown.pk]

    def test_volunteers_must_have_declared_and_still_be_staff(
        self,
        event: Event,
        moderator: CustomUser,
        other_moderator: CustomUser,
        regular_user: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """Someone who declared nothing, or lost their staff role since, is not planned."""
        declare(moderator, talk)
        declare(regular_user, talk)
        former = baker.make(CustomUser, email="former@example.com")
        former.events.add(event)
        former.staff_events.add(event)
        declare(former, talk)
        former.staff_events.remove(event)

        problem = allocation.build_problem(event, FULL)

        assert [v.id for v in problem.volunteers] == [moderator.pk]
        assert other_moderator.pk not in {c.volunteer_id for c in problem.candidates}

    def test_wishes_reservations_and_declines(
        self,
        event: Event,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Declare,
    ) -> None:
        """A request makes a candidate, a reservation makes busy time, a decline makes neither."""
        wanted = make_talk("Wanted")
        watched = make_talk("Watched", offset=60)
        declined = make_talk("Declined", offset=120)
        profile = declare(moderator, watched, declined)
        preferences.add_ask(profile, Duty(wanted), chair_role)
        preferences.set_wish(profile, Duty(watched), Wish.Kind.ATTEND)
        preferences.note_declined(moderator, Duty(declined))

        problem = allocation.build_problem(event, FULL)

        assert problem.candidates == (
            solver.CandidateIn(
                moderator.pk,
                wanted.pk,
                place_level=None,
                asks=((chair_role.pk, 1),),
                listed=((chair_role.pk, 1),),
            ),
        )
        (busy,) = problem.busy
        assert (busy.volunteer_id, busy.end - busy.start) == (moderator.pk, 30)

    def test_an_ask_for_a_role_that_was_switched_off_is_left_out(
        self,
        event: Event,
        moderator: CustomUser,
        talk: Talk,
        timekeeper_role: StaffRole,
        declare: Declare,
    ) -> None:
        """That role has nothing to fill, and without free time the ask was the only way in."""
        preferences.add_ask(declare(moderator), Duty(talk), timekeeper_role)
        timekeeper_role.is_active = False
        timekeeper_role.save()

        assert allocation.build_problem(event, FULL).candidates == ()

    def test_asks_carry_their_order(
        self,
        event: Event,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
        declare: Declare,
    ) -> None:
        """Each ask reaches the solver with its place in the volunteer's own order."""
        first = make_talk("First")
        second = make_talk("Second", room=other_room)
        profile = declare(moderator)
        preferences.add_ask(profile, Duty(second), chair_role)
        preferences.add_ask(profile, Duty(first), timekeeper_role)
        preferences.add_ask(profile, Duty(first), chair_role)

        candidates = {c.talk_id: c.asks for c in allocation.build_problem(event, FULL).candidates}

        assert candidates == {
            first.pk: tuple(sorted(((timekeeper_role.pk, 2), (chair_role.pk, 3)))),
            second.pk: ((chair_role.pk, 1),),
        }

    def test_existing_assignments_by_mode(
        self,
        event: Event,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """
        Claimed and locked assignments are fixed.

        Unlocked automatic ones depend on the mode.
        """
        claimed, locked, auto = (make_talk(str(n), offset=n * 60) for n in range(3))
        declare(moderator, claimed, locked, auto)
        put(moderator, claimed)
        put(moderator, locked, source=Assignment.Source.AUTO).__class__.objects.filter(
            talk=locked,
        ).update(locked=True)
        put(moderator, auto, source=Assignment.Source.AUTO)

        full = allocation.build_problem(event, FULL)
        gaps = allocation.build_problem(event, FILL_GAPS)

        assert {f.talk_id for f in full.fixed} == {claimed.pk, locked.pk}
        assert full.previous == frozenset({(moderator.pk, auto.pk, chair_role.pk)})
        assert {s.talk_id: s.count for s in full.open_slots} == {
            claimed.pk: 0,
            locked.pk: 0,
            auto.pk: 1,
        }
        assert {f.talk_id for f in gaps.fixed} == {claimed.pk, locked.pk, auto.pk}
        assert gaps.previous == frozenset()
        assert all(s.count == 0 for s in gaps.open_slots)

    def test_talks_that_are_over_are_not_replanned(
        self,
        event: Event,
        moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """A finished talk keeps its automatic assignment and offers no slot."""
        past, coming = make_talk("Past"), make_talk("Coming", offset=120)
        declare(moderator, past, coming)
        put(moderator, past, source=Assignment.Source.AUTO)

        after_first = past.start_time + past.duration + timedelta(minutes=1)

        problem = allocation.build_problem(event, FULL, now=after_first)

        assert [s.talk_id for s in problem.open_slots] == [coming.pk]
        assert [c.talk_id for c in problem.candidates] == [coming.pk]
        assert [f.talk_id for f in problem.fixed] == [past.pk]
        assert problem.previous == frozenset()

    @pytest.mark.parametrize(
        ("minutes_before_start", "replaceable"),
        [(-1, False), (0, False), ("window", False), (24 * 60, True)],
    )
    def test_nobody_is_moved_off_a_running_or_imminent_talk(
        self,
        event: Event,
        moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
        put: Callable[..., Assignment],
        minutes_before_start: int | str,
        replaceable: bool,  # noqa: FBT001
    ) -> None:
        """
        "Plan again" keeps the automatic chair of a talk that runs or starts within the take window.

        A fresh ask outranks the keep bonus, so without this a re-run mid-conference could swap the
        chair of a talk that had already begun.
        """
        talk = make_talk("Soon", offset=48 * 60)
        declare(moderator, talk)
        put(moderator, talk, source=Assignment.Source.AUTO)
        before = (
            services.take_window_minutes(event)
            if minutes_before_start == "window"
            else int(minutes_before_start)
        )

        problem = allocation.build_problem(
            event, FULL, now=talk.start_time - timedelta(minutes=before)
        )

        assert (talk.pk in {f.talk_id for f in problem.fixed}) is not replaceable
        assert bool(problem.previous) is replaceable

    def test_assignment_in_a_switched_off_role_still_takes_the_persons_time(
        self,
        event: Event,
        moderator: CustomUser,
        talk: Talk,
        timekeeper_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Switching a role off hides its slots, but whoever holds it is still in the room."""
        declare(moderator, talk)
        put(moderator, talk, timekeeper_role)
        timekeeper_role.is_active = False
        timekeeper_role.save()

        problem = allocation.build_problem(event, FULL)

        assert timekeeper_role.pk not in {s.role_id for s in problem.open_slots}
        assert problem.fixed == (solver.FixedIn(moderator.pk, talk.pk, timekeeper_role.pk),)
        assert timekeeper_role.pk in {r.id for r in problem.roles}

    def test_event_settings(self, event: Event, talk: Talk) -> None:
        """The room-change time, the tight-change switch, and fairness come from the event."""
        StaffingSettings.objects.create(
            event=event,
            transition_minutes=12,
            forbid_tight_changes=False,
            fairness=StaffingSettings.Fairness.STRICT,
        )

        problem = allocation.build_problem(event, FULL)

        assert problem.transition_minutes == 12  # noqa: PLR2004
        assert problem.forbid_tight_changes is False
        assert (problem.weights.over_share_per_minute, problem.weights.peak_per_minute) == (6, 3)
        assert str(StaffingSettings.objects.get()) == "Staffing settings for Staffing"

    def test_fingerprint_is_stable_and_sensitive(
        self,
        event: Event,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """The same state gives the same fingerprint, and any declared change gives another."""
        before = allocation.fingerprint(allocation.build_problem(event, FULL))
        same = allocation.fingerprint(allocation.build_problem(event, FULL))
        declare(moderator, talk)
        after = allocation.fingerprint(allocation.build_problem(event, FULL))

        assert before == same
        assert before != after


@pytest.mark.django_db
class TestPreviewAndApply:
    """
    A run is a preview first.

    Only applying it changes who is assigned.
    """

    def test_preview_assigns_nothing_and_apply_assigns_exactly_that(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        declare: Declare,
    ) -> None:
        """Two parallel talks and two volunteers: previewed, then applied as automatic."""
        here, there = make_talk("Here"), make_talk("There", room=other_room)
        declare(moderator, here)
        declare(other_moderator, here, there)

        run = _run(event, admin_user)

        assert run.status == AllocationRun.Status.PREVIEW
        assert run.solver_status == "optimal"
        assert not Assignment.objects.exists()
        assert {(item["user"], item["id"]) for item in run.proposal["add"]} == {
            (moderator.pk, here.pk),
            (other_moderator.pk, there.pk),
        }
        assert (run.report["open_slots"], run.report["filled"]) == (2, 2)
        assert run.report["loads"] == {str(moderator.pk): 30, str(other_moderator.pk): 30}
        assert str(run).endswith("(preview)")

        applied = allocation.apply_run(run, admin_user)

        assert applied.status == AllocationRun.Status.APPLIED
        assert applied.applied_at is not None
        assert _staff(here) == {("mod@example.com", "Session Chair", "auto")}
        assert _staff(there) == {("mod2@example.com", "Session Chair", "auto")}
        made = Assignment.objects.get(talk=here)
        assert (made.run, made.created_by, made.locked) == (applied, admin_user, False)

    def test_applying_twice_is_refused(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """An applied run is not a preview any more."""
        declare(moderator, talk)
        run = allocation.apply_run(_run(event, admin_user), admin_user)

        with pytest.raises(RunNotApplicableError):
            allocation.apply_run(run, admin_user)

        assert Assignment.objects.count() == 1

    def test_stale_preview_is_refused(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Someone claims the slot between preview and apply: the plan is not forced over it."""
        declare(moderator, talk)
        run = _run(event, admin_user)
        assert not allocation.is_stale(run)
        put(other_moderator, talk)

        assert allocation.is_stale(run)
        with pytest.raises(RunNotApplicableError):
            allocation.apply_run(run, admin_user)

        assert _staff(talk) == {("mod2@example.com", "Session Chair", "manual")}
        run.refresh_from_db()
        assert run.status == AllocationRun.Status.PREVIEW

    def test_applying_discards_other_previews(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """A second preview describes a state that is gone once the first is applied."""
        declare(moderator, talk)
        first, second = _run(event, admin_user), _run(event, admin_user)

        allocation.apply_run(first, admin_user)

        second.refresh_from_db()
        assert second.status == AllocationRun.Status.DISCARDED

    def test_event_lock_is_taken_before_the_run_row(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """Two previews applied at once would deadlock if each locked its own run first."""
        declare(moderator, talk)
        run = _run(event, admin_user)
        calls = mock.Mock()
        lock_run = AllocationRun.objects.select_for_update
        calls.lock_run.side_effect = lock_run
        with (
            mock.patch("staffing.allocation.services.lock_staffing", calls.lock_event),
            mock.patch.object(AllocationRun.objects, "select_for_update", calls.lock_run),
        ):
            allocation.apply_run(run, admin_user)

        assert [name for name, *_ in calls.mock_calls][:2] == ["lock_event", "lock_run"]

    def test_discard(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """
        A preview can be discarded.

        An applied run stays applied.
        """
        declare(moderator, talk)
        preview = _run(event, admin_user)
        allocation.discard_run(preview)
        preview.refresh_from_db()
        applied = allocation.apply_run(_run(event, admin_user), admin_user)

        allocation.discard_run(applied)

        applied.refresh_from_db()
        assert preview.status == AllocationRun.Status.DISCARDED
        assert applied.status == AllocationRun.Status.APPLIED

    def test_second_slot_gets_the_free_slot_number(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """A new assignment takes a slot number that the kept one does not use."""
        chair_role.default_slots = 2
        chair_role.save()
        put(other_moderator, talk, slot_index=0)
        declare(moderator, talk)

        allocation.apply_run(_run(event, admin_user), admin_user)

        assert list(
            Assignment.objects.filter(talk=talk)
            .order_by("slot_index")
            .values_list(
                "user__email",
                "slot_index",
            ),
        ) == [("mod2@example.com", 0), ("mod@example.com", 1)]

    def test_one_volunteer_doubles_up_in_a_small_room(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        timekeeper_role: StaffRole,
        declare: Declare,
    ) -> None:
        """With one volunteer and two combinable roles, the chair also keeps the time."""
        declare(moderator, talk)

        allocation.apply_run(_run(event, admin_user), admin_user)

        assert _staff(talk) == {
            ("mod@example.com", "Session Chair", "auto"),
            ("mod@example.com", "Timekeeper", "auto"),
        }


@pytest.mark.django_db
class TestRerun:
    """A later run works around what people decided by hand."""

    def test_claimed_manual_and_locked_survive_and_unlocked_auto_is_replanned(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Only the unlocked automatic assignment moves, here to someone who asked for the talk."""
        claimed, manual, locked, auto = (make_talk(str(n), offset=n * 60) for n in range(4))
        for kept_talk, source in ((claimed, "claimed"), (manual, "manual"), (locked, "auto")):
            put(moderator, kept_talk, source=source)
        Assignment.objects.filter(talk=locked).update(locked=True)
        put(moderator, auto, source=Assignment.Source.AUTO)
        declare(moderator, claimed, manual, locked, auto)
        profile = declare(other_moderator, auto)
        preferences.add_ask(profile, Duty(auto), _chair(event))

        run = _run(event, admin_user)
        allocation.apply_run(run, admin_user)

        assert [item["user"] for item in run.proposal["remove"]] == [moderator.pk]
        assert [item["user"] for item in run.proposal["add"]] == [other_moderator.pk]
        assert _staff(claimed) == {("mod@example.com", "Session Chair", "claimed")}
        assert _staff(manual) == {("mod@example.com", "Session Chair", "manual")}
        assert _staff(locked) == {("mod@example.com", "Session Chair", "auto")}
        assert _staff(auto) == {("mod2@example.com", "Session Chair", "auto")}

    def test_people_in_a_switched_off_role_are_left_alone(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        timekeeper_role: StaffRole,
        put: Callable[..., Assignment],
        declare: Declare,
    ) -> None:
        """
        Switching a role off keeps its assignments, as the admin form promises.

        The role has no slots to plan any more, so "plan again" could only take its people away.
        """
        declare(moderator, talk)
        put(moderator, talk, timekeeper_role, source=Assignment.Source.AUTO)
        StaffRole.objects.filter(pk=timekeeper_role.pk).update(is_active=False)

        run = _run(event, admin_user)
        run.refresh_from_db()
        allocation.apply_run(run, admin_user)

        assert (moderator.email, "Timekeeper", "auto") in _staff(talk)

    def test_unchanged_automatic_assignment_is_kept_in_place(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """Running again with nothing changed keeps the same row, now linked to the new run."""
        declare(moderator, talk)
        allocation.apply_run(_run(event, admin_user), admin_user)
        original = Assignment.objects.get()

        second = _run(event, admin_user)
        allocation.apply_run(second, admin_user)

        assert (second.proposal["add"], second.proposal["remove"]) == ([], [])
        assert [item["assignment"] for item in second.proposal["keep"]] == [original.pk]
        kept = Assignment.objects.get()
        assert (kept.pk, kept.run) == (original.pk, second)

    def test_fill_gaps_changes_no_existing_assignment(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """In fill-gaps mode an automatic assignment stays, even when someone asked for its talk."""
        taken, empty = make_talk("Taken"), make_talk("Empty", offset=60)
        put(moderator, taken, source=Assignment.Source.AUTO)
        profile = declare(other_moderator, taken, empty)
        preferences.add_ask(profile, Duty(taken), _chair(event))

        run = _run(event, admin_user, FILL_GAPS)
        allocation.apply_run(run, admin_user)

        assert _staff(taken) == {("mod@example.com", "Session Chair", "auto")}
        assert _staff(empty) == {("mod2@example.com", "Session Chair", "auto")}
        assert [(lost["user"], lost["reason"]) for lost in run.report["lost"]] == [
            (other_moderator.pk, "full"),
        ]

    def test_someone_who_stepped_down_is_not_put_back(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
    ) -> None:
        """Someone who gave the spot up is left out of that talk next time."""
        # Tomorrow: nobody can give up a duty that is over, and the 10:00 talk ends at 10:30.
        talk = make_talk("Tomorrow", offset=24 * 60)
        declare(moderator, talk)
        allocation.apply_run(_run(event, admin_user), admin_user)
        assignment = Assignment.objects.get()
        assert assignment.user == moderator

        services.give_up(moderator, assignment, "Ill")
        run = _run(event, admin_user)

        assert run.proposal["add"] == []
        (short,) = run.report["unfilled"]
        assert (short["duty"], short["id"], short["eligible"]) == ("talk", talk.pk, 0)

    def test_lowered_slot_count_keeps_people_and_opens_nothing(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """A role that now needs fewer people than it has is left as it is, never emptied."""
        put(moderator, talk, slot_index=0)
        put(other_moderator, talk, slot_index=1)
        TalkRoleSlots.objects.create(talk=talk, role=chair_role, slots=1)
        third = baker.make(CustomUser, email="mod3@example.com")
        third.events.add(event)
        third.staff_events.add(event)
        declare(third, talk)

        run = _run(event, admin_user)

        assert run.proposal == {"add": [], "keep": [], "remove": []}
        assert Assignment.objects.filter(talk=talk).count() == 2  # noqa: PLR2004


@pytest.mark.django_db
class TestReports:
    """The preview explains what it could not do."""

    def test_all_volunteers_unavailable(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_talk: TalkFactory,
    ) -> None:
        """With nothing declared the run succeeds, fills nothing, and says why."""
        first, second = make_talk("One"), make_talk("Two", offset=60)

        run = _run(event, admin_user)

        assert run.status == AllocationRun.Status.PREVIEW
        assert run.proposal == {"add": [], "keep": [], "remove": []}
        assert (run.report["open_slots"], run.report["filled"], run.report["volunteers"]) == (
            2,
            0,
            0,
        )
        assert [(s["id"], s["missing"], s["eligible"]) for s in run.report["unfilled"]] == [
            (first.pk, 1, 0),
            (second.pk, 1, 0),
        ]

    def test_conflicting_requests(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """Two people ask for one talk: the earlier answer wins, and the other is told who won."""
        preferences.add_ask(declare(moderator), Duty(talk), _chair(event))
        preferences.add_ask(declare(other_moderator), Duty(talk), _chair(event))

        run = _run(event, admin_user)

        assert [item["user"] for item in run.proposal["add"]] == [moderator.pk]
        assert dict(run.proposal["add"][0]["score"])["request"] == 400  # noqa: PLR2004
        assert run.report["lost"] == [
            {
                "user": other_moderator.pk,
                "duty": "talk",
                "id": talk.pk,
                "role": _chair(event).pk,
                "reason": "contested",
                "blocking": None,
                "winners": [moderator.pk],
                "choice": 1,
            },
        ]

    def test_reserved_time_is_respected(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        declare: Declare,
    ) -> None:
        """A volunteer who wants to watch a talk is not placed in the room next door meanwhile."""
        watching = make_talk("Friend's talk")
        parallel = make_talk("Parallel", room=other_room)
        profile = declare(moderator, parallel)
        preferences.set_wish(profile, Duty(watching), Wish.Kind.ATTEND)

        run = _run(event, admin_user)

        assert run.proposal["add"] == []

    def test_tight_change_is_reported_when_allowed(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        declare: Declare,
    ) -> None:
        """
        By default the second talk stays empty.

        When the event allows it, both are filled.
        """
        first, next_door = make_talk("First"), make_talk("Next door", room=other_room, offset=35)
        declare(moderator, first, next_door)

        strict = _run(event, admin_user)
        StaffingSettings.objects.create(event=event, forbid_tight_changes=False)
        relaxed = _run(event, admin_user)

        assert len(strict.proposal["add"]) == 1
        assert strict.report["unfilled"][0]["reasons"] == {"tight": 1}
        assert len(relaxed.proposal["add"]) == 2  # noqa: PLR2004
        assert relaxed.report["tight"] == [
            {
                "user": moderator.pk,
                "from": {"duty": "talk", "id": first.pk},
                "to": {"duty": "talk", "id": next_door.pk},
            },
        ]


@pytest.mark.django_db
class TestRunLifecycle:
    """Failures, the background thread, and runs that never finish."""

    def test_failure_is_recorded_on_the_run(
        self,
        event: Event,
        admin_user: CustomUser,
        talk: Talk,
    ) -> None:
        """An error in the search marks the run as failed instead of leaving it running."""
        with mock.patch("staffing.allocation.solver.solve", side_effect=RuntimeError("boom")):
            run = _run(event, admin_user)

        assert run.status == AllocationRun.Status.FAILED
        assert run.report == {"error": "RuntimeError: boom"}

    def test_background_thread_starts_after_commit(
        self,
        settings: Settings,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
        event: Event,
        admin_user: CustomUser,
    ) -> None:
        """With ThreadTaskBackend, the run returns still running and a daemon thread is queued."""
        settings.TASKS = {"default": {"BACKEND": "utils.task_backends.ThreadTaskBackend"}}

        with (
            mock.patch("utils.task_backends.threading.Thread") as thread_class,
            django_capture_on_commit_callbacks(execute=True),
        ):
            run = _run(event, admin_user)

        assert run.status == AllocationRun.Status.RUNNING
        thread_class.assert_called_once()
        assert thread_class.call_args.kwargs["daemon"] is True
        thread_class.return_value.start.assert_called_once_with()

    def test_thread_body_runs_and_closes_its_connections(
        self,
        settings: Settings,
        event: Event,
        admin_user: CustomUser,
        talk: Talk,
    ) -> None:
        """The task thread computes the preview and gives its database connection back."""
        settings.TASKS = {"default": {"BACKEND": "utils.task_backends.ThreadTaskBackend"}}
        run = AllocationRun.objects.create(event=event, created_by=admin_user, effort=5)

        with mock.patch("utils.task_backends.threading.Thread") as thread_class:
            allocation.execute_run_task.enqueue(run.pk)

        target = thread_class.call_args.kwargs["target"]
        args = thread_class.call_args.kwargs["args"]
        with mock.patch("utils.task_backends.connections.close_all") as close_all:
            target(*args)

        run.refresh_from_db()
        assert run.status == AllocationRun.Status.PREVIEW
        close_all.assert_called_once_with()

    def test_run_that_never_finished_times_out(self, event: Event, admin_user: CustomUser) -> None:
        """A run still "running" after ten minutes is treated as lost."""
        fresh = AllocationRun.objects.create(event=event, created_by=admin_user)
        old = AllocationRun.objects.create(event=event, created_by=admin_user)
        AllocationRun.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(minutes=11),
        )
        old.refresh_from_db()

        assert not allocation.has_timed_out(fresh)
        assert allocation.has_timed_out(old)

    def test_a_lost_run_is_marked_failed_and_no_longer_blocks(
        self, event: Event, admin_user: CustomUser
    ) -> None:
        """A run whose thread died in a restart must not refuse new runs for ten minutes more."""
        lost = AllocationRun.objects.create(event=event, created_by=admin_user)
        AllocationRun.objects.filter(pk=lost.pk).update(
            created_at=timezone.now() - timedelta(seconds=allocation.RUN_TIMEOUT_SECONDS + 1),
        )

        assert allocation.running_run(event) is None
        lost.refresh_from_db()
        assert lost.status == AllocationRun.Status.FAILED
        assert "did not finish" in lost.report["error"]
        assert allocation.create_run(event, admin_user, FULL, 1).status == "running"

    def test_a_late_result_does_not_revive_a_failed_run(
        self, event: Event, admin_user: CustomUser
    ) -> None:
        """A thread that finishes after its run was given up on leaves the run failed."""
        run = AllocationRun.objects.create(event=event, created_by=admin_user)
        AllocationRun.objects.filter(pk=run.pk).update(status=AllocationRun.Status.FAILED)

        allocation.execute_run(run.pk)

        run.refresh_from_db()
        assert run.status == AllocationRun.Status.FAILED
        assert run.proposal == {}

    def test_a_missing_run_is_logged_not_raised(self) -> None:
        """A run deleted before its thread starts is logged, and the thread ends quietly."""
        with mock.patch.object(allocation, "logger") as logger:
            allocation.execute_run(987654)

        logged = [call.args[0] for call in logger.exception.call_args_list]
        assert "staffing_allocation_failed" in logged

    def test_a_plan_that_cannot_be_saved_still_marks_the_run_failed(
        self, event: Event, admin_user: CustomUser
    ) -> None:
        """When storing the plan fails, the run is marked failed instead of looking busy."""
        run = AllocationRun.objects.create(event=event, created_by=admin_user)
        real_finish = allocation._finish_run
        calls: list[dict[str, Any]] = []
        outage = RuntimeError("database went away")

        def finish(run_id: int, fields: dict[str, Any]) -> None:
            calls.append(fields)
            if len(calls) == 1:
                raise outage
            real_finish(run_id, fields)

        with mock.patch.object(allocation, "_finish_run", side_effect=finish):
            allocation.execute_run(run.pk)

        run.refresh_from_db()
        assert run.status == AllocationRun.Status.FAILED
        assert "database went away" in run.report["error"]

    def test_second_start_is_refused_while_one_is_running(
        self,
        settings: Settings,
        event: Event,
        admin_user: CustomUser,
    ) -> None:
        """A double click must not start a second search for the same event."""
        settings.TASKS = {"default": {"BACKEND": "utils.task_backends.ThreadTaskBackend"}}
        with mock.patch("utils.task_backends.threading.Thread"):
            first = _run(event, admin_user)

            with pytest.raises(allocation.RunInProgressError) as caught:
                _run(event, admin_user)

        assert caught.value.run == first
        assert AllocationRun.objects.filter(event=event).count() == 1

    def test_a_run_of_another_event_blocks(self, event: Event, admin_user: CustomUser) -> None:
        """Each search keeps several cores busy, so two at once would slow every page."""
        other: Event = baker.make("events.Event", slug="other-event")
        running = AllocationRun.objects.create(event=other, created_by=admin_user)

        with pytest.raises(allocation.RunInProgressError) as caught:
            _run(event, admin_user)
        assert caught.value.run == running

        # One that got lost, for example in a restart, must not block every event forever.
        long_ago = timezone.now() - timedelta(seconds=allocation.RUN_TIMEOUT_SECONDS + 1)
        AllocationRun.objects.filter(pk=running.pk).update(created_at=long_ago)
        assert _run(event, admin_user).event == event

    def test_lock_is_taken_before_the_check(self, event: Event, admin_user: CustomUser) -> None:
        """Checking first and locking after would let two requests both pass the check."""
        calls = mock.Mock()
        with (
            mock.patch("staffing.allocation.services.lock_staffing", calls.lock),
            mock.patch("staffing.allocation.running_run", calls.check),
        ):
            calls.check.return_value = None
            _run(event, admin_user)

        assert [name for name, *_ in calls.mock_calls] == ["lock", "check"]
        calls.lock.assert_called_once_with(event.pk)


@pytest.mark.django_db
class TestShifts:
    """Shifts are planned like talks, and one place at a time holds across both."""

    def test_shift_is_planned_and_applied(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_shift: Any,
        badge_role: StaffRole,
        declare: Declare,
    ) -> None:
        """The solver sees the shift under a negative id; applying makes a shift assignment."""
        shift = make_shift(slots=1)
        declare(moderator, shift)

        problem = allocation.build_problem(event, FULL)
        run = _run(event, admin_user)
        allocation.apply_run(run, admin_user)

        assert [t.id for t in problem.talks] == [-shift.pk]
        assert run.proposal["add"][0]["duty"] == "shift"
        made = Assignment.objects.get()
        assert (made.shift, made.role, made.source) == (shift, badge_role, "auto")

    def test_reception_and_a_talk_at_the_same_time(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_shift: Any,
        talk: Talk,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """At the reception from 09:00 to 12:00 means the 10:00 talk goes to nobody else free."""
        shift = make_shift(offset=-60, minutes=180)
        declare(moderator, shift, talk)
        put(moderator, shift)

        run = _run(event, admin_user)

        assert run.proposal["add"] == []
        (short,) = run.report["unfilled"]
        assert (short["id"], short["eligible"], short["reasons"]) == (talk.pk, 1, {"elsewhere": 1})

    def test_flagged_automatic_assignment_is_kept_for_an_admin(
        self,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """A run never quietly swaps out a duty someone flagged: an administrator decides."""
        flagged = put(moderator, talk, source=Assignment.Source.AUTO)
        Assignment.objects.filter(pk=flagged.pk).update(flag=Assignment.Flag.AVAILABILITY)
        declare(other_moderator, talk)

        run = _run(event, admin_user)

        assert run.proposal == {"add": [], "keep": [], "remove": []}


@pytest.mark.django_db
def test_assignment_in_a_hidden_talk_is_left_out(
    event: Event,
    moderator: CustomUser,
    talk: Talk,
    declare: Declare,
    put: Callable[..., Assignment],
) -> None:
    """A talk hidden after it was staffed is not planned, and its assignment is not touched."""
    put(moderator, talk, source=Assignment.Source.AUTO)
    talk.hide = True
    talk.save()
    declare(moderator, talk)

    problem = allocation.build_problem(event, FULL)

    assert (problem.talks, problem.fixed, problem.previous) == ((), (), frozenset())


@pytest.mark.django_db
def test_each_event_sets_its_take_window(event: Event, make_talk: TalkFactory) -> None:
    """30 minutes unless the event says otherwise; 0 turns taking spots off."""
    talk = make_talk("In 45 minutes")
    talk.start_time = timezone.now() + timedelta(minutes=45)
    talk.save()

    by_default = services.can_take_now(Duty(talk))
    StaffingSettings.objects.create(event=event, take_window_minutes=60)
    wider = services.can_take_now(Duty(talk))
    StaffingSettings.objects.filter(event=event).update(take_window_minutes=0)
    off = services.can_take_now(Duty(talk))

    assert (by_default, wider, off) == (False, True, False)


@pytest.mark.django_db
def test_applying_a_plan_ends_the_note_for_a_slot_it_fills(
    event: Event,
    admin_user: CustomUser,
    moderator: CustomUser,
    other_moderator: CustomUser,
    make_talk: TalkFactory,
    declare: Declare,
    put: Callable[..., Assignment],
) -> None:
    """A spot someone gave up and the plan filled is not reported as given up any more."""
    talk = make_talk("Tomorrow", offset=24 * 60)
    services.give_up(moderator, put(moderator, talk), "Ill")
    declare(other_moderator, talk)

    allocation.apply_run(_run(event, admin_user), admin_user)

    assert [a.user for a in Assignment.objects.all()] == [other_moderator]
    assert not GivenUp.objects.exists()


@pytest.mark.django_db
class TestDutiesOutsideThePlan:
    """A duty the run does not plan still keeps its holder busy, so nobody is in two places."""

    def _placed(self, event: Event) -> set[tuple[int, int]]:
        problem = allocation.build_problem(event, FULL)
        return {(p.volunteer_id, p.talk_id) for p in solver.solve(problem, workers=1).placements}

    def test_a_hidden_talk_blocks_an_overlapping_one(
        self,
        event: Event,
        moderator: CustomUser,
        make_talk: TalkFactory,
        other_room: Room,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Someone chairing a hidden talk is not also planned into a talk at the same time."""
        hidden = make_talk("Hidden keynote", offset=24 * 60)
        hidden.hide = True
        hidden.save()
        put(moderator, hidden)
        visible = make_talk("Same time", room=other_room, offset=24 * 60)
        declare(moderator, visible)

        assert (moderator.pk, visible.pk) not in self._placed(event)

    def test_another_events_duty_blocks_an_overlapping_one(
        self,
        event: Event,
        moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """A co-located event's duty at the same time keeps the volunteer out of this one."""
        talk = make_talk("Here", offset=24 * 60)
        declare(moderator, talk)
        other_event = Event.objects.create(slug="co-located", name="Co-located", year=2026)
        other_role = StaffRole.objects.get(event=other_event)
        other_talk = baker.make(
            Talk,
            event=other_event,
            room=baker.make(Room, event=other_event, name="Their hall"),
            start_time=talk.start_time,
            duration=talk.duration,
        )
        put(moderator, other_talk, other_role)

        assert (moderator.pk, talk.pk) not in self._placed(event)

    def test_a_tight_change_after_a_duty_elsewhere_is_refused(
        self,
        event: Event,
        moderator: CustomUser,
        make_talk: TalkFactory,
        other_room: Room,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Ending a hidden duty in one room and starting at once in another is the tight rule."""
        hidden = make_talk("Hidden", offset=24 * 60, minutes=30)
        hidden.hide = True
        hidden.save()
        put(moderator, hidden)
        right_after = make_talk("Right after", room=other_room, offset=24 * 60 + 30)
        declare(moderator, right_after)

        assert (moderator.pk, right_after.pk) not in self._placed(event)

    def test_a_change_from_another_event_exactly_at_the_limit_is_seen(
        self,
        event: Event,
        moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """A duty elsewhere ending exactly the transition time before is still a tight change."""
        talk = make_talk("Here", offset=24 * 60)
        declare(moderator, talk)
        other_event = Event.objects.create(slug="co-located", name="Co-located", year=2026)
        minutes = services.transition_minutes(event)
        other_talk = baker.make(
            Talk,
            event=other_event,
            room=baker.make(Room, event=other_event, name="Their hall"),
            start_time=talk.start_time - timedelta(minutes=30 + minutes),
            duration=timedelta(minutes=30),
        )
        put(moderator, other_talk, StaffRole.objects.get(event=other_event))

        problem = allocation.build_problem(event, FULL)

        assert [b.volunteer_id for b in problem.busy] == [moderator.pk]
        assert (moderator.pk, talk.pk) not in self._placed(event)

    def test_without_a_duty_elsewhere_the_volunteer_is_planned(
        self,
        event: Event,
        moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
    ) -> None:
        """The control case: the same declaration with nothing elsewhere gets the slot."""
        talk = make_talk("Here", offset=24 * 60)
        declare(moderator, talk)

        assert (moderator.pk, talk.pk) in self._placed(event)


@pytest.mark.django_db
def test_preview_survives_unrelated_clock_tick_but_stales_when_removed_duty_starts(
    event: Event,
    admin_user: CustomUser,
    moderator: CustomUser,
    other_moderator: CustomUser,
    make_talk: TalkFactory,
    declare: Declare,
    put: Callable[..., Assignment],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep a preview valid on unrelated clock ticks; stale it if a removed duty starts."""
    unrelated = make_talk("Unrelated", offset=45)
    target = make_talk("Target", offset=180)
    put(moderator, target, source=Assignment.Source.AUTO)
    # Nobody is free for the unrelated talk, so the plan leaves it alone. A plan that staffed it
    # would go stale once it ended, because applying would hand out finished work.
    declare(moderator, target)
    profile = declare(other_moderator, target)
    preferences.add_ask(profile, Duty(target), _chair(event))

    run = _run(event, admin_user)
    assert run.proposal["remove"]
    assert all(item["id"] != unrelated.pk for item in run.proposal["add"])

    # Advance past the unrelated talk's start and end: preview stays valid.
    after_unrelated = unrelated.start_time + unrelated.duration + timedelta(minutes=5)
    monkeypatch.setattr(allocation, "_now", lambda: after_unrelated)
    assert allocation.is_stale(run) is False

    # Advance into the target duty's take window: removing moderator is unsafe, so stale.
    monkeypatch.setattr(allocation, "_now", lambda: target.start_time - timedelta(minutes=5))
    assert allocation.is_stale(run) is True


@pytest.mark.django_db
@pytest.mark.parametrize("stored", [True, False], ids=["planned_at", "created_at_fallback"])
def test_staleness_rebuilds_the_problem_at_the_moment_the_plan_was_built(
    stored: bool,  # noqa: FBT001
    event: Event,
    admin_user: CustomUser,
    moderator: CustomUser,
    make_talk: TalkFactory,
    declare: Declare,
) -> None:
    """A preview stays valid even when its row was saved after a talk in the plan ended."""
    talk = make_talk("Talk")
    declare(moderator, talk)
    run = _run(event, admin_user)
    assert run.planned_at == EARLIER

    # Without a stored moment, an old run falls back to its creation time.
    after_talk = talk.start_time + talk.duration + timedelta(hours=1)
    runs = AllocationRun.objects.filter(pk=run.pk)
    if stored:
        runs.update(created_at=after_talk)
    else:
        runs.update(created_at=EARLIER, planned_at=None)
    run.refresh_from_db()

    assert allocation.is_stale(run) is False


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["talk", "shift"])
def test_preview_is_stale_once_a_duty_it_adds_has_ended(
    kind: str,
    event: Event,
    admin_user: CustomUser,
    moderator: CustomUser,
    make_talk: TalkFactory,
    make_shift: Any,
    declare: Declare,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Applying would give out work that is already over, which a fresh run would never plan."""
    duty = make_talk("Talk") if kind == "talk" else make_shift(slots=1)
    declare(moderator, duty)
    run = _run(event, admin_user)
    assert [item["duty"] for item in run.proposal["add"]] == [kind]
    end = Duty(duty).end

    monkeypatch.setattr(allocation, "_now", lambda: end - timedelta(minutes=1))
    assert allocation.is_stale(run) is False

    monkeypatch.setattr(allocation, "_now", lambda: end)
    assert allocation.is_stale(run) is True
    with pytest.raises(RunNotApplicableError):
        allocation.apply_run(run, admin_user)
    assert not Assignment.objects.exists()
