"""Tests for what volunteers declare: free time, levels, asks in order, and audience plans."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from django.db.models import QuerySet
from django.utils import timezone

from staffing import preferences
from staffing.duties import Duty
from staffing.models import Ask, Assignment, Availability, Level, VolunteerProfile, Wish
from staffing.preferences import Fit, covers, merge, overlaps_any
from staffing.tests._helpers import rate


if TYPE_CHECKING:
    from collections.abc import Callable

    from events.models import Event
    from staffing.models import StaffRole, Station
    from staffing.tests._helpers import ShiftFactory, TalkFactory
    from staffing.tests.conftest import Declare
    from talks.models import Room, Talk
    from users.models import CustomUser


def at(hour: int, minute: int = 0) -> datetime:
    """Return a fixed day at the given time."""
    return datetime(2099, 5, 4, hour, minute, tzinfo=UTC)


class TestIntervals:
    """Free time is a list of ranges that are joined where they touch."""

    def test_merge_joins_touching_and_overlapping(self) -> None:
        """Back-to-back and overlapping ranges become one; empty ones are dropped."""
        ranges = [(at(13), at(15)), (at(9), at(10)), (at(10), at(11)), (at(14), at(16))]

        assert merge([*ranges, (at(12), at(12))]) == [(at(9), at(11)), (at(13), at(16))]

    def test_covers_needs_the_whole_duty(self) -> None:
        """Someone free until 17:00 is not free for a duty that ends at 17:05."""
        ranges = [(at(9), at(12)), (at(12), at(17))]

        assert covers(ranges, at(11), at(13))
        assert covers(ranges, at(9), at(17))
        assert not covers(ranges, at(16), at(17, 5))
        assert not covers([], at(9), at(10))

    def test_gap_is_not_free(self) -> None:
        """A lunch break between two ranges is not free time."""
        assert not covers([(at(9), at(12)), (at(13), at(17))], at(11), at(14))

    def test_overlaps_any(self) -> None:
        """Touching is not overlapping."""
        assert overlaps_any([(at(9), at(10))], at(9, 30), at(11))
        assert not overlaps_any([(at(9), at(10))], at(10), at(11))


@pytest.fixture
def profile(moderator: CustomUser, event: Event) -> VolunteerProfile:
    """Return the moderator's profile for the shared event."""
    return preferences.get_or_create_profile(moderator, event)


@pytest.mark.django_db
class TestProfiles:
    """A profile appears with the volunteer's first declaration and remembers when that was."""

    def test_no_profile_until_something_is_declared(
        self,
        moderator: CustomUser,
        event: Event,
    ) -> None:
        """Looking does not create anything."""
        assert preferences.get_profile(moderator, event) is None
        assert preferences.day_ranges(None, timezone.localdate()) == []

    def test_submission_time_is_set_once(self, moderator: CustomUser, event: Event) -> None:
        """The first declaration stamps the time, and later ones keep it."""
        first = preferences.get_or_create_profile(moderator, event)
        again = preferences.get_or_create_profile(moderator, event)

        assert first.submitted_at is not None
        assert again.submitted_at == first.submitted_at
        assert str(first) == "mod@example.com @ Staffing"

    def test_profile_made_elsewhere_gets_stamped(self, moderator: CustomUser, event: Event) -> None:
        """A profile created without a time (in the admin, say) is stamped on first use."""
        VolunteerProfile.objects.create(user=moderator, event=event)

        assert preferences.get_or_create_profile(moderator, event).submitted_at is not None


@pytest.mark.django_db
class TestFreeTime:
    """Free time is stored per day, and a day's ranges replace only that day."""

    def test_set_and_read_a_day(self, profile: VolunteerProfile) -> None:
        """Ranges are joined, cut to the day, and read back for that day only."""
        day = timezone.localdate()
        start = preferences.day_bounds(day)[0]
        nine, noon = start + timedelta(hours=9), start + timedelta(hours=12)

        stored = preferences.set_day_ranges(
            profile,
            day,
            [(nine, noon), (noon, noon + timedelta(hours=2)), (start - timedelta(hours=2), start)],
        )

        assert stored == [(nine, noon + timedelta(hours=2))]
        assert preferences.day_ranges(profile, day) == stored
        assert str(Availability.objects.get()).startswith("mod@example.com: ")

    def test_other_days_are_left_alone(self, profile: VolunteerProfile) -> None:
        """Clearing one day keeps the free time of the next."""
        today = timezone.localdate()
        tomorrow = today + timedelta(days=1)
        for day in (today, tomorrow):
            start = preferences.day_bounds(day)[0]
            preferences.set_day_ranges(profile, day, [(start, start + timedelta(hours=8))])

        preferences.set_day_ranges(profile, today, [])

        assert preferences.day_ranges(profile, today) == []
        assert len(preferences.day_ranges(profile, tomorrow)) == 1


@pytest.mark.django_db
class TestLevels:
    """A place or role without a level counts as "Happy to"."""

    def test_defaults_and_updates(
        self,
        profile: VolunteerProfile,
        station: Station,
        chair_role: StaffRole,
    ) -> None:
        """Setting a level twice updates it, and anything unset reads as happy."""
        preferences.set_role_level(profile, chair_role, Level.FAVORITE)
        preferences.set_role_level(profile, chair_role, Level.NEVER)
        preferences.set_place_level(profile, "station", station.pk, Level.IF_NEEDED)
        known = preferences.declarations([profile], [])

        assert known.role_level(profile.pk, chair_role.pk) == Level.NEVER
        assert known.role_level(profile.pk, 999) == Level.HAPPY
        assert known.places == {(profile.pk, ("station", station.pk)): Level.IF_NEEDED}


@pytest.mark.django_db
class TestWishes:
    """An audience plan or "declined" is about one talk or shift, and clears asks it contradicts."""

    def test_attend_then_clear(self, profile: VolunteerProfile, talk: Talk) -> None:
        """A plan to watch a talk is one row; None clears it."""
        preferences.set_wish(profile, Duty(talk), Wish.Kind.ATTEND)
        attending = Wish.objects.get()
        assert attending.kind == Wish.Kind.ATTEND
        assert str(attending) == f"mod@example.com: attend talk {talk.pk}"

        preferences.set_wish(profile, Duty(talk), None)
        assert not Wish.objects.exists()

    def test_attending_takes_back_the_asks_at_that_time_and_an_ask_ends_attending(
        self,
        profile: VolunteerProfile,
        make_talk: TalkFactory,
        make_shift: ShiftFactory,
        other_room: Room,
        chair_role: StaffRole,
        badge_role: StaffRole,
    ) -> None:
        """The newest wins, and the call says which duties' answers it replaced."""
        watched = make_talk("Watched")
        shift = make_shift(offset=-30, minutes=120)
        parallel = make_talk("Parallel", room=other_room)
        preferences.add_ask(profile, Duty(shift), badge_role)
        preferences.add_ask(profile, Duty(parallel), chair_role)

        replaced = preferences.set_wish(profile, Duty(watched), Wish.Kind.ATTEND)
        back = preferences.add_ask(profile, Duty(parallel), chair_role)

        assert {duty.key for duty in replaced} == {("shift", shift.pk), ("talk", parallel.pk)}
        assert [duty.key for duty in back] == [("talk", watched.pk)]
        assert list(Ask.objects.values_list("talk_id", flat=True)) == [parallel.pk]
        assert not Wish.objects.exists()

    def test_note_declined(
        self,
        moderator: CustomUser,
        make_shift: ShiftFactory,
        badge_role: StaffRole,
    ) -> None:
        """Works for a volunteer without a profile yet, and takes back their asks for the duty."""
        shift = make_shift()
        profile = preferences.get_or_create_profile(moderator, shift.station.event)
        preferences.add_ask(profile, Duty(shift), badge_role)

        preferences.note_declined(moderator, Duty(shift))

        assert Wish.objects.get().kind == Wish.Kind.DECLINED
        assert not Ask.objects.exists()


@pytest.mark.django_db
class TestAsks:
    """Asks at the same time form a group, in the volunteer's order."""

    def test_the_example_from_the_design(
        self,
        profile: VolunteerProfile,
        make_talk: TalkFactory,
        make_shift: ShiftFactory,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
        badge_role: StaffRole,
    ) -> None:
        """
        Palladium as chair, then as timekeeper, then badge control, then a talk at 16:00.

        The day is one list. A new ask goes last; moving it up swaps it with the one before.
        """
        palladium = make_talk("Palladium", offset=30, minutes=45)
        badge = make_shift(offset=-120, minutes=180)
        later = make_talk("Later", offset=6 * 60)
        preferences.add_ask(profile, Duty(badge), badge_role)
        preferences.add_ask(profile, Duty(palladium), timekeeper_role)
        preferences.add_ask(profile, Duty(palladium), chair_role)
        preferences.add_ask(profile, Duty(later), chair_role)
        chair = Ask.objects.get(talk=palladium, role=chair_role)
        timekeeper = Ask.objects.get(talk=palladium, role=timekeeper_role)

        assert preferences.move_ask(profile, chair.pk, -1)
        assert preferences.move_ask(profile, chair.pk, -1)
        assert preferences.move_ask(profile, timekeeper.pk, -1)
        assert not preferences.move_ask(profile, chair.pk, -1)

        (day,) = preferences.ask_days(Ask.objects.filter(profile=profile))
        assert [(a.talk_id or a.shift_id, a.role.name) for a in day] == [
            (palladium.pk, "Session Chair"),
            (palladium.pk, "Timekeeper"),
            (badge.pk, "Badge check"),
            (later.pk, "Session Chair"),
        ]
        # (role, choice, place): the choice counts only the asks above that overlap. The ask at
        # 16:00 is fourth on the list but a first choice, since nothing above it overlaps it.
        choices = preferences.choices_of([profile.pk])
        assert sorted(choices[profile.pk, ("talk", palladium.pk)]) == sorted(
            [(chair_role.pk, 1, 1), (timekeeper_role.pk, 2, 2)],
        )
        assert choices[profile.pk, ("shift", badge.pk)] == [(badge_role.pk, 3, 3)]
        assert choices[profile.pk, ("talk", later.pk)] == [(chair_role.pk, 1, 4)]
        assert preferences.overlapping_places(list(day), 3) == []
        assert preferences.overlapping_places(list(day), 2) == [1, 2]

    def test_take_back_closes_the_gap_and_asking_twice_changes_nothing(
        self,
        profile: VolunteerProfile,
        make_talk: TalkFactory,
        other_room: Room,
        chair_role: StaffRole,
    ) -> None:
        """The asks after a taken-back one move up a place."""
        first, second = make_talk("First"), make_talk("Second", room=other_room)
        third = make_talk("Third", room=other_room, offset=10)
        for talk in (first, second, third):
            preferences.add_ask(profile, Duty(talk), chair_role)
        preferences.add_ask(profile, Duty(first), chair_role)

        assert preferences.take_back_ask(profile, Duty(second), chair_role)
        assert not preferences.take_back_ask(profile, Duty(second), chair_role)

        assert list(Ask.objects.order_by("rank").values_list("talk__title", "rank")) == [
            ("First", 1),
            ("Third", 2),
        ]

    def test_an_ask_lifts_an_older_never(
        self,
        profile: VolunteerProfile,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """The two contradict each other, and the ask is the newer answer."""
        rate(profile, Duty(talk), Level.NEVER)
        preferences.add_ask(profile, Duty(talk), chair_role)

        assert not Wish.objects.exists()
        assert Ask.objects.count() == 1

    def test_an_ask_lifts_declined(
        self, profile: VolunteerProfile, talk: Talk, chair_role: StaffRole
    ) -> None:
        """Asking again after giving a spot up makes the volunteer a candidate again."""
        preferences.set_wish(profile, Duty(talk), Wish.Kind.DECLINED)

        preferences.add_ask(profile, Duty(talk), chair_role)

        fit = preferences.declarations([profile], [Duty(talk)]).fit(profile.pk, Duty(talk))
        assert fit.wants
        assert fit.is_candidate
        assert not Wish.objects.filter(kind=Wish.Kind.DECLINED).exists()

    def test_clearing_drops_a_level_and_an_audience_plan_but_not_declined(
        self, profile: VolunteerProfile, make_talk: TalkFactory
    ) -> None:
        """Having given a spot up is a fact, not an answer the volunteer takes back here."""
        rated, watched, declined = make_talk("Rated"), make_talk("Watched"), make_talk("Declined")
        rate(profile, Duty(rated), Level.FAVORITE)
        preferences.set_wish(profile, Duty(watched), Wish.Kind.ATTEND)
        preferences.set_wish(profile, Duty(declined), Wish.Kind.DECLINED)

        for talk in (rated, watched, declined):
            preferences.clear_answer(profile, Duty(talk))

        assert [wish.talk for wish in Wish.objects.all()] == [declined]


class TestFit:
    """What a declaration means for the automatic allocation."""

    @pytest.mark.parametrize(
        ("fit", "candidate"),
        [
            (Fit(), False),
            (Fit(free=True), True),
            (Fit(free=True, place_level=Level.NEVER), False),
            (Fit(free=True, attending=True), False),
            (Fit(asks=((1, 1),)), True),
            (Fit(free=True, wish=Wish(kind=Wish.Kind.DECLINED)), False),
            (Fit(asks=((1, 1),), place_level=Level.NEVER), True),
            (Fit(free=True, wish=Wish(kind="", level=Level.NEVER)), False),
            (Fit(free=True, place_level=Level.NEVER, wish=Wish(kind="", level=Level.HAPPY)), True),
        ],
    )
    def test_is_candidate(self, fit: Fit, candidate: bool) -> None:  # noqa: FBT001
        """
        An ask is enough.

        Never, an audience, or having declined rules it out.
        """
        assert fit.is_candidate is candidate

    def test_the_duty_level_counts_over_the_place_level(self) -> None:
        """A level given to the duty itself ranks it; without one, its place's level counts."""
        assert Fit(place_level=Level.IF_NEEDED).level == Level.IF_NEEDED
        ranked = Fit(place_level=Level.IF_NEEDED, wish=Wish(kind="", level=Level.FAVORITE))
        assert (ranked.level, ranked.duty_level) == (Level.FAVORITE, Level.FAVORITE)

    def test_choice(self) -> None:
        """Each asked role has its choice number; other roles have none."""
        fit = Fit(asks=((3, 2), (5, 1)))
        assert (fit.wants, fit.choice(3), fit.choice(5), fit.choice(7)) == (True, 2, 1, None)
        assert Fit().wants is False


@pytest.mark.django_db
class TestDeclarations:
    """``declarations`` reads everything back for a batch of volunteers and duties."""

    def test_fit_for_a_talk_and_a_shift(
        self,
        profile: VolunteerProfile,
        moderator: CustomUser,
        talk: Talk,
        make_shift: ShiftFactory,
        station: Station,
        badge_role: StaffRole,
        declare: Declare,
    ) -> None:
        """Free time, the place's level, and the asks all come through, per duty."""
        shift = make_shift(offset=120)
        declare(moderator, talk)
        preferences.set_place_level(profile, "station", station.pk, Level.FAVORITE)
        preferences.add_ask(profile, Duty(shift), badge_role)

        known = preferences.declarations([profile], [Duty(talk), Duty(shift)])

        talk_fit, shift_fit = known.fit(profile.pk, Duty(talk)), known.fit(profile.pk, Duty(shift))
        assert (talk_fit.free, talk_fit.place_level, talk_fit.wants) == (True, Level.HAPPY, False)
        assert (shift_fit.free, shift_fit.place_level, shift_fit.wants) == (
            False,
            Level.FAVORITE,
            True,
        )
        assert shift_fit.is_candidate


@pytest.mark.django_db
class TestDutyFlags:
    """Free time that no longer covers a duty flags it for the organizers, and back."""

    def test_flag_and_unflag(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Removing the free time flags the duty; giving it back lowers the flag again."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        profile = declare(moderator, talk)
        mine = put(moderator, talk)
        day = timezone.localtime(talk.start_time).date()

        preferences.set_day_ranges(profile, day, [])
        newly = preferences.sync_duty_flags(profile)
        mine.refresh_from_db()
        assert [a.pk for a in newly] == [mine.pk]
        assert mine.flag == Assignment.Flag.AVAILABILITY

        declare(moderator, talk)
        assert preferences.sync_duty_flags(profile) == []
        mine.refresh_from_db()
        assert mine.flag == ""

    def test_a_duty_the_volunteer_asked_for_is_not_flagged(
        self,
        moderator: CustomUser,
        chair_role: StaffRole,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """They asked for it outside their free time on purpose, so it is no problem to report."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        profile = preferences.get_or_create_profile(moderator, talk.event)
        preferences.add_ask(profile, Duty(talk), chair_role)
        mine = put(moderator, talk)
        # Flagged before asks were taken into account; the next save lowers it.
        Assignment.objects.filter(pk=mine.pk).update(flag=Assignment.Flag.AVAILABILITY)

        assert preferences.sync_duty_flags(profile) == []
        mine.refresh_from_db()
        assert mine.flag == ""

    def test_an_ask_for_another_role_does_not_cover_the_duty(
        self,
        moderator: CustomUser,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """Asking to chair says nothing about keeping the time in the same talk."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        profile = preferences.get_or_create_profile(moderator, talk.event)
        preferences.add_ask(profile, Duty(talk), chair_role)
        mine = put(moderator, talk, timekeeper_role)

        assert [a.pk for a in preferences.sync_duty_flags(profile)] == [mine.pk]

    def test_a_spot_the_volunteer_took_is_not_flagged(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """Taking an open spot shortly before the start is as deliberate as an ask."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        profile = preferences.get_or_create_profile(moderator, talk.event)
        put(moderator, talk, source=Assignment.Source.TAKEN)

        assert preferences.sync_duty_flags(profile) == []

    def test_past_duties_are_left_alone(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """A duty that is over is not flagged, whatever the free time says now."""
        past = put(moderator, make_talk("Yesterday", offset=-24 * 60))
        profile = preferences.get_or_create_profile(moderator, past.talk.event)  # type: ignore[union-attr]

        assert preferences.sync_duty_flags(profile) == []


@pytest.mark.django_db
class TestDoubleSubmit:
    """A double click sends two requests that both see no row; the second must not 500."""

    def test_second_identical_ask_changes_nothing(
        self,
        profile: VolunteerProfile,
        talk: Talk,
        chair_role: StaffRole,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The racing second ask meets the unique constraint and is dropped quietly."""
        preferences.add_ask(profile, Duty(talk), chair_role)
        # The second request ran its "already asked?" check before the first one committed.
        monkeypatch.setattr(QuerySet, "exists", lambda _self: False)

        assert preferences.add_ask(profile, Duty(talk), chair_role) == []
        assert Ask.objects.count() == 1

    def test_second_new_wish_updates_the_first(self, profile: VolunteerProfile, talk: Talk) -> None:
        """Two requests that both built a new wish for one duty leave one row, not an error."""
        first = Wish(profile=profile, talk=talk, kind=Wish.Kind.ATTEND)
        second = Wish(profile=profile, talk=talk, kind=Wish.Kind.ATTEND)

        preferences._keep(first)
        preferences._keep(second)

        assert Wish.objects.filter(profile=profile, talk=talk).count() == 1
