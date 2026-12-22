"""
Tests for what a volunteer says on the grid about one talk or shift.

They ask for an open spot right where they see it, rank each duty on its card against the ones at
the same time, or plan to sit in a talk's audience. One answer per duty, so a card never shows two
that disagree. The My duties page lists their asks and audience plans. Administrators see the asks
on the cards and decide.
"""

from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from staffing import preferences, services
from staffing.duties import Duty
from staffing.models import Ask, Assignment, Level, PlacePreference, StaffRole, Wish
from talks.models import Talk


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test.client import Client

    from staffing.models import Shift
    from staffing.tests._helpers import ShiftFactory, TalkFactory
    from talks.models import Room
    from users.models import CustomUser


TOMORROW = 24 * 60


def _ask(client: Client, duty: Talk | Shift, role: StaffRole, **extra: str) -> Any:
    kind = Duty(duty).kind
    return client.post(
        reverse("staffing_ask", args=[kind, duty.pk, role.pk]),
        extra,
        HTTP_HX_REQUEST="true",
    )


def _take_back(client: Client, duty: Talk | Shift, role: StaffRole) -> Any:
    kind = Duty(duty).kind
    url = reverse("staffing_take_back", args=[kind, duty.pk, role.pk])
    return client.post(url, HTTP_HX_REQUEST="true")


def _move(client: Client, ask: Ask, step: str) -> Any:
    url = reverse("staffing_move_ask", args=[ask.pk])
    return client.post(url, {"step": step, "page": "mine"}, HTTP_HX_REQUEST="true")


def _mine(client: Client) -> Any:
    """Return the page that lists the volunteer's own duties, asks and audience plans."""
    return client.get(reverse("staffing_mine"))


def _asks(response: Any) -> list[list[tuple[str, str, int, tuple[int, ...]]]]:
    """Return the list on My duties: per day, each ask as (title, role, number, overlaps)."""
    return [
        [(e.duty.title, e.ask.role.name, e.number, e.overlaps) for e in day.asks]
        for day in response.context["my_ask_days"]
    ]


def _choose(client: Client, duty: Talk | Shift, choice: str) -> Any:
    kind = Duty(duty).kind
    return client.post(
        reverse("staffing_choice", args=[kind, duty.pk]),
        {"choice": choice},
        HTTP_HX_REQUEST="true",
    )


def _day(talk: Talk) -> str:
    return talk.start_time.date().isoformat()


def _wish(user: CustomUser, duty: Talk | Shift) -> Wish | None:
    return Wish.objects.filter(profile__user=user, **Duty(duty).filter()).first()  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Asking for a spot
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestAsk:
    """A volunteer asks for a role on its first open slot; an administrator decides."""

    def test_ask_shows_on_the_slot_and_in_the_list(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """The slot says "You asked · #1", and My duties lists it."""
        talk = make_talk("Wanted", offset=TOMORROW)
        client.force_login(moderator)

        response = _ask(client, talk, chair_role)

        ask = Ask.objects.get()
        assert (ask.profile.user, ask.talk, ask.role, ask.rank) == (moderator, talk, chair_role, 1)
        assert not Assignment.objects.exists()
        content = response.content.decode()
        assert "You asked · #1" in content
        assert "For the roles you did not ask for." in content
        assert _asks(_mine(client)) == [[("Wanted", "Session Chair", 1, ())]]

    def test_an_open_slot_offers_to_ask_once_per_role(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """Only the first open slot of a role carries the button, in each of the two layouts."""
        chair_role.default_slots = 2
        chair_role.save()
        talk = make_talk("Two chairs", offset=TOMORROW)
        client.force_login(moderator)

        response = client.get(
            reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()}
        )

        content = response.content.decode()
        ask_url = reverse("staffing_ask", args=["talk", talk.pk, chair_role.pk])
        assert content.count(f'hx-post="{ask_url}"') == 2  # noqa: PLR2004
        # The open slots show as one item, "2 open", in each layout.
        assert content.count("2 open") == 2  # noqa: PLR2004

    def test_admin_fills_open_slots_one_after_the_other(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """One "Assign" for the open slots, aimed at the first of them; filled slots stay listed."""
        chair_role.default_slots = 3
        chair_role.save()
        talk = make_talk("Three chairs", offset=TOMORROW)
        put(moderator, talk, slot_index=1)
        client.force_login(admin_user)

        response = client.get(reverse("staffing_grid"), {"date": _day(talk)})

        content = response.content.decode()

        def editor(index: int) -> str:
            url = reverse("staffing_slot_editor", args=["talk", talk.pk, chair_role.pk, index])
            return f'hx-get="{url}"'

        assert content.count(editor(0)) == 2  # noqa: PLR2004
        assert content.count(editor(1)) == 2  # noqa: PLR2004
        assert editor(2) not in content
        assert content.count("2 open") == 2  # noqa: PLR2004

    def test_the_example_order_and_moving_in_it(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        make_shift: ShiftFactory,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
        badge_role: StaffRole,
    ) -> None:
        """
        Palladium as chair, then as timekeeper, then badge control, all at the same time.

        Each new ask goes last; the arrows put them in the volunteer's order, the list shows the
        numbers, and the slots show each one's place.
        """
        badge = make_shift(offset=TOMORROW - 150, minutes=180)
        palladium = make_talk("Palladium", offset=TOMORROW, minutes=45)
        client.force_login(moderator)
        _ask(client, badge, badge_role)
        _ask(client, palladium, timekeeper_role)
        _ask(client, palladium, chair_role)
        chair = Ask.objects.get(role=chair_role)

        _move(client, chair, "up")
        _move(client, chair, "up")
        response = _move(client, Ask.objects.get(role=timekeeper_role), "up")

        assert _asks(response) == [
            [
                ("Palladium", "Session Chair", 1, (2, 3)),
                ("Palladium", "Timekeeper", 2, (1, 3)),
                ("Reception", "Badge check", 3, (1, 2)),
            ],
        ]
        assert response.templates[0].name == "staffing/partials/my_duties.html"
        grid = client.get(reverse("staffing_grid"), {"date": _day(palladium)}).content.decode()
        assert "You asked · #1" in grid
        assert "You asked · #2" in grid
        content = response.content.decode()
        assert "Where two asks overlap you can get only one" in content
        assert "Overlaps #1, #2" in content

    def test_only_ones_own_ask_moves(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """Someone else's ask is a 404, like one that does not exist."""
        talk = make_talk("Wanted", offset=TOMORROW)
        services.ask(other_moderator, Duty(talk), chair_role)
        client.force_login(moderator)

        assert _move(client, Ask.objects.get(), "up").status_code == HTTPStatus.NOT_FOUND

    def test_take_back_keeps_the_level(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """Taking back an ask leaves the rank the volunteer gave the talk."""
        talk = make_talk("Liked", offset=TOMORROW)
        client.force_login(moderator)
        _choose(client, talk, str(Level.FAVORITE))
        _ask(client, talk, chair_role)

        _take_back(client, talk, chair_role)

        wish = _wish(moderator, talk)
        assert wish is not None
        assert (wish.kind, wish.level) == ("", Level.FAVORITE)
        assert _mine(client).context["my_ask_days"] == []

    def test_take_back_without_an_ask_changes_nothing(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """Nothing to take back is not an error."""
        client.force_login(moderator)

        response = _take_back(client, talk, chair_role)

        assert response.status_code == HTTPStatus.OK
        assert not Wish.objects.exists()

    def test_on_duty_at_the_same_time_is_refused(
        self,
        client: Client,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        make_shift: ShiftFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """At the reception from 09:00 to 12:00 means no ask for a talk at 10:00."""
        put(moderator, make_shift(offset=TOMORROW - 60, minutes=180))
        talk = make_talk("At ten", room=other_room, offset=TOMORROW)
        client.force_login(moderator)

        response = _ask(client, talk, chair_role)

        assert "You are on duty at that time: Reception" in response.context["staffing_error"]
        assert not Wish.objects.exists()

    def test_a_spot_already_held_or_a_duty_that_is_over_is_refused(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Nobody asks for what they already have, or for the past."""
        held = make_talk("Held", offset=TOMORROW)
        put(moderator, held)
        past = make_talk("Past", offset=-TOMORROW)
        client.force_login(moderator)

        assert _ask(client, held, chair_role).context["staffing_error"] == (
            "You already have this spot."
        )
        assert _ask(client, past, chair_role).context["staffing_error"] == ("This is over already.")
        assert not Wish.objects.exists()

    def test_shift_role_on_a_talk_is_404(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        badge_role: StaffRole,
    ) -> None:
        """A role must be of the duty's own kind."""
        client.force_login(moderator)

        assert _ask(client, talk, badge_role).status_code == HTTPStatus.NOT_FOUND

    def test_attendee_cannot_ask(
        self,
        client: Client,
        regular_user: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """Only volunteers of the event ask for spots."""
        client.force_login(regular_user)

        assert _ask(client, talk, chair_role).status_code == HTTPStatus.FORBIDDEN

    def test_ask_for_a_shift(
        self,
        client: Client,
        moderator: CustomUser,
        make_shift: ShiftFactory,
        badge_role: StaffRole,
    ) -> None:
        """Shifts at a station are asked for like talks."""
        shift = make_shift(offset=TOMORROW)
        client.force_login(moderator)

        _ask(client, shift, badge_role)

        assert list(Ask.objects.values_list("shift", "role")) == [(shift.pk, badge_role.pk)]

    def test_without_htmx_the_answer_is_a_redirect_with_a_message(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """A refusal is flashed, and the grid stays on the day that was on screen."""
        past = make_talk("Past", offset=-TOMORROW)
        client.force_login(moderator)
        day = past.start_time.date() + timedelta(days=1)

        response = client.post(
            reverse("staffing_ask", args=["talk", past.pk, chair_role.pk]),
            {"date": day.isoformat()},
            follow=True,
        )

        assert f"date={day.isoformat()}" in response.redirect_chain[0][0]
        assert b"This is over already." in response.content


# ---------------------------------------------------------------------------
# The menu on each card
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestChoice:
    """One menu per card: a level for the duty, the audience, or "Not set"."""

    def test_levels_rank_parallel_talks(
        self,
        client: Client,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
    ) -> None:
        """Room 1 over room 2 at the same time, and the card shows what was chosen."""
        first = make_talk("First", offset=TOMORROW)
        second = make_talk("Second", room=other_room, offset=TOMORROW)
        client.force_login(moderator)

        _choose(client, first, str(Level.FAVORITE))
        response = _choose(client, second, str(Level.IF_NEEDED))

        levels = dict(Wish.objects.values_list("talk__title", "level"))
        assert levels == {"First": Level.FAVORITE, "Second": Level.IF_NEEDED}
        choices = {item.duty.title: item.my_choice for item in response.context["grid_items"]}
        assert choices == {"First": str(Level.FAVORITE), "Second": str(Level.IF_NEEDED)}

    def test_never_takes_back_an_ask_and_an_ask_lifts_never(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """An ask and a "Never" contradict each other, so the newer one wins and says so."""
        talk = make_talk("Changed my mind", offset=TOMORROW)
        client.force_login(moderator)
        _ask(client, talk, chair_role)

        never = _choose(client, talk, str(Level.NEVER))
        after_never = (_wish(moderator, talk), Ask.objects.count())
        _ask(client, talk, chair_role)

        assert never.context["staffing_warning"] == "Your asks for this one are taken back."
        assert after_never[0] is not None
        assert (after_never[0].level, after_never[1]) == (Level.NEVER, 0)
        assert _wish(moderator, talk) is None
        assert Ask.objects.count() == 1

    def test_audience_replaces_a_parallel_ask_and_says_so(
        self,
        client: Client,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """Nobody watches one talk and helps in another at the same time; the newest wins."""
        watched = make_talk("Watched", offset=TOMORROW)
        parallel = make_talk("Parallel", room=other_room, offset=TOMORROW)
        client.force_login(moderator)
        _choose(client, parallel, str(Level.FAVORITE))
        _ask(client, parallel, chair_role)

        response = _choose(client, watched, services.AUDIENCE)

        assert response.context["staffing_warning"] == (
            "This replaces your wish for something at the same time: Parallel (Side Room)"
        )
        assert [duty.title for _wish, duty in _mine(client).context["my_audience"]] == ["Watched"]
        assert _mine(client).context["my_ask_days"] == []
        # The parallel talk keeps its rank; only the ask went.
        kept = _wish(moderator, parallel)
        assert kept is not None
        assert (kept.kind, kept.level) == ("", Level.FAVORITE)

    def test_a_level_ends_the_audience_plan_and_not_set_clears_all(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
    ) -> None:
        """The card shows one answer, so picking another one replaces it."""
        talk = make_talk("Watched", offset=TOMORROW)
        client.force_login(moderator)
        _choose(client, talk, services.AUDIENCE)

        _choose(client, talk, str(Level.HAPPY))
        level = _wish(moderator, talk)
        _choose(client, talk, "")

        assert level is not None
        assert (level.kind, level.level) == ("", Level.HAPPY)
        assert not Wish.objects.exists()

    def test_audience_while_on_duty_is_refused(
        self,
        client: Client,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """Someone chairing next door cannot also plan to watch."""
        put(moderator, make_talk("Chairing", offset=TOMORROW))
        watched = make_talk("Watched", room=other_room, offset=TOMORROW)
        client.force_login(moderator)

        response = _choose(client, watched, services.AUDIENCE)

        assert "You are on duty at that time" in response.context["staffing_error"]
        assert not Wish.objects.exists()

    def test_bad_choices_are_404(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        make_shift: ShiftFactory,
    ) -> None:
        """An unknown value, a shift's audience, or another event's talk is refused."""
        shift = make_shift(offset=TOMORROW)
        foreign: Talk = baker.make(Talk, event=baker.make(Event, is_active=True))
        client.force_login(moderator)

        assert _choose(client, talk, "9").status_code == HTTPStatus.NOT_FOUND
        assert _choose(client, shift, services.AUDIENCE).status_code == HTTPStatus.NOT_FOUND
        assert _choose(client, foreign, "1").status_code == HTTPStatus.NOT_FOUND

    def test_a_duty_that_is_over_keeps_its_answer(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
    ) -> None:
        """The past is not ranked any more, and its card has no menu."""
        past = make_talk("Past", offset=-TOMORROW)
        client.force_login(moderator)

        response = _choose(client, past, str(Level.FAVORITE))

        assert response.context["staffing_error"] == "This is over already."
        assert 'name="choice"' not in response.content.decode()


# ---------------------------------------------------------------------------
# What administrators and others see
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestWhoSeesAsks:
    """Administrators see every ask on the cards; volunteers see only their own."""

    def test_admin_sees_the_asks_and_their_own_menu(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """The card names who asked and for what; the admin also ranks for themselves."""
        talk = make_talk("Wanted", offset=TOMORROW)
        services.ask(moderator, Duty(talk), chair_role)
        client.force_login(admin_user)

        response = client.get(
            reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()}
        )

        content = response.content.decode()
        assert "Asked:" in content
        assert "mod@example.com" in content
        assert "(Session Chair #1)" in content
        assert 'name="choice"' in content
        assert reverse("staffing_ask", args=["talk", talk.pk, chair_role.pk]) not in content

    def test_admin_does_not_see_the_ask_of_a_deactivated_account(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """Nobody can give that person the duty, so their ask is not shown as an option."""
        talk = make_talk("Wanted", offset=TOMORROW)
        services.ask(moderator, Duty(talk), chair_role)
        moderator.is_active = False
        moderator.save(update_fields=["is_active"])
        client.force_login(admin_user)

        response = client.get(
            reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()}
        )

        content = response.content.decode()
        assert "Asked:" not in content
        assert "mod@example.com" not in content

    def test_volunteer_does_not_see_other_asks(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """Another volunteer's ask stays between them and the organizers."""
        talk = make_talk("Wanted", offset=TOMORROW)
        services.ask(moderator, Duty(talk), chair_role)
        client.force_login(other_moderator)

        response = client.get(
            reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()}
        )

        content = response.content.decode()
        assert "Asked:" not in content
        assert "You asked" not in content
        assert _mine(client).context["my_ask_days"] == []

    def test_an_ask_for_a_duty_one_holds_is_marked(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Once an administrator gives the spot, the duty is listed, and the ask says so."""
        talk = make_talk("Granted", offset=TOMORROW)
        services.ask(moderator, Duty(talk), chair_role)
        put(moderator, talk)
        client.force_login(moderator)

        response = _mine(client)

        (group,) = response.context["my_ask_days"]
        assert [(entry.duty.title, entry.granted) for entry in group.asks] == [("Granted", True)]
        assert "you have this spot" in response.content.decode()
        assert [entry.duty.title for entry in response.context["my_duties"]] == ["Granted"]

    def test_picker_puts_a_duty_never_with_the_unwilling(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Callable[..., Any],
    ) -> None:
        """A "Never" on the talk itself counts, even when its room is a favorite."""
        talk = make_talk("Not this one", offset=TOMORROW)
        profile = declare(moderator, talk)
        PlacePreference.objects.create(profile=profile, room=talk.room, level=Level.FAVORITE)
        preferences.set_duty_level(profile, Duty(talk), Level.NEVER)

        groups = services.slot_candidates([moderator], Duty(talk), chair_role)

        assert [(group.key, len(group.candidates)) for group in groups] == [("unavailable", 1)]


@pytest.mark.django_db
def test_admin_is_warned_when_overruling_a_duty_never(
    admin_user: CustomUser,
    moderator: CustomUser,
    make_talk: TalkFactory,
    chair_role: StaffRole,
    declare: Callable[..., Any],
) -> None:
    """Assigning someone to a talk they ruled out works, with a warning that names the talk."""
    talk = make_talk("Not this one", offset=TOMORROW)
    profile = declare(moderator, talk)
    preferences.set_duty_level(profile, Duty(talk), Level.NEVER)

    outcome = services.assign(admin_user, Duty(talk), chair_role, 0, moderator)

    assert outcome.error is None
    assert outcome.warning == "mod@example.com does not want this duty."


@pytest.mark.django_db
class TestAnAskCoversOnlyItsRole:
    """
    Asking to chair a talk in a room one ruled out opens that talk for chairing, nothing else.

    The solver sees it that way, so the picker, the warnings, and the overview must too.
    """

    @pytest.fixture
    def setup(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
    ) -> tuple[Talk, StaffRole, StaffRole]:
        """Return a talk whose room the moderator ruled out, though they asked to chair it."""
        talk = make_talk("Asked as chair", offset=TOMORROW)
        profile = preferences.get_or_create_profile(moderator, talk.event)
        PlacePreference.objects.create(profile=profile, room=talk.room, level=Level.NEVER)
        preferences.add_ask(profile, Duty(talk), chair_role)
        return talk, chair_role, timekeeper_role

    def test_picker_offers_only_the_role_asked_for(
        self,
        moderator: CustomUser,
        setup: tuple[Talk, StaffRole, StaffRole],
    ) -> None:
        """
        Chair: they asked.

        Timekeeper: not free and the room ruled out.
        """
        talk, chair, timekeeper = setup

        as_chair = services.slot_candidates([moderator], Duty(talk), chair)
        as_timekeeper = services.slot_candidates([moderator], Duty(talk), timekeeper)

        assert [(g.key, g.candidates[0].note) for g in as_chair] == [("want", "#1 on their list")]
        assert [(g.key, g.candidates[0].note) for g in as_timekeeper] == [
            ("unavailable", "not free"),
        ]

    def test_assigning_another_role_warns(
        self,
        admin_user: CustomUser,
        moderator: CustomUser,
        setup: tuple[Talk, StaffRole, StaffRole],
    ) -> None:
        """Putting them in as timekeeper is allowed, and says what it overrules."""
        talk, _chair, timekeeper = setup

        outcome = services.assign(admin_user, Duty(talk), timekeeper, 0, moderator)

        assert outcome.error is None
        assert outcome.warning == "mod@example.com did not say they are free at this time."


@pytest.mark.django_db
def test_lists_from_two_events_on_one_date_name_their_event(
    client: Client,
    moderator: CustomUser,
    event: Event,
    make_talk: TalkFactory,
    chair_role: StaffRole,
) -> None:
    """With "All Events", two events on the same date each get a list that says which it is."""
    here = make_talk("Here", offset=TOMORROW)
    other = Event.objects.create(slug="other", name="Other Conference", year=2099)
    moderator.events.add(other)
    moderator.staff_events.add(other)
    there = baker.make(
        Talk,
        title="There",
        event=other,
        room=baker.make("talks.Room", name="Hall", event=other),
        start_time=here.start_time,
        duration=here.duration,
    )
    services.ask(moderator, Duty(here), chair_role)
    services.ask(moderator, Duty(there), StaffRole.objects.get(event=other, name="Session Chair"))
    client.force_login(moderator)

    days = client.get(reverse("staffing_mine"), {"event": "all"}).context["my_ask_days"]

    assert sorted((day.event_name, [e.duty.title for e in day.asks]) for day in days) == [
        ("Other Conference", ["There"]),
        ("Staffing", ["Here"]),
    ]


@pytest.mark.django_db
class TestOutsideFreeTime:
    """An ask outside the free time one gave counts, and says so, in case it was a slip."""

    def test_warns_and_keeps_the_ask(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Callable[..., Any],
    ) -> None:
        """Free in the morning only, asking at 15:00: the ask is stored, with a warning."""
        morning_talk = make_talk("Morning", offset=TOMORROW)
        afternoon = make_talk("Afternoon", offset=TOMORROW + 5 * 60)
        declare(moderator, morning_talk)
        client.force_login(moderator)

        response = _ask(client, afternoon, chair_role)

        assert response.context["staffing_warning"] == (
            "This is outside the free time you gave. Your ask still counts."
        )
        assert Ask.objects.filter(talk=afternoon).exists()
        page = _mine(client)
        (day,) = page.context["my_ask_days"]
        assert [(e.duty.title, e.outside_free_time) for e in day.asks] == [("Afternoon", True)]
        assert "Outside the free time you gave" in page.content.decode()

    def test_no_warning_inside_free_time(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Callable[..., Any],
    ) -> None:
        """An ask for a time the volunteer gave as free says nothing extra."""
        talk = make_talk("Free then", offset=TOMORROW)
        declare(moderator, talk)
        client.force_login(moderator)

        response = _ask(client, talk, chair_role)

        assert response.context["staffing_warning"] is None
        assert "Outside the free time you gave" not in response.content.decode()
