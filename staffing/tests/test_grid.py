"""
Tests for the staffing grid and the rules for filling slots by hand.

Volunteers see their own duties above the grid, give up a duty they cannot make, and take open spots
shortly before the start. Administrators put anyone into any slot of a talk or a shift. A
volunteer's asks and levels are in ``test_asks``.
"""

import re
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing import preferences, services
from staffing.duties import Duty
from staffing.models import (
    Assignment,
    GivenUp,
    Level,
    PlacePreference,
    Shift,
    StaffRole,
    TalkRoleSlots,
    Wish,
)
from staffing.templatetags.staffing_tags import duration
from staffing.tests._helpers import morning
from talks.models import Room, Talk
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test.client import Client

    from staffing.models import Station
    from staffing.tests._helpers import ShiftFactory, TalkFactory
    from staffing.tests.conftest import Declare


def _kind(duty: Talk | Shift) -> str:
    return "shift" if isinstance(duty, Shift) else "talk"


def _assign_url(duty: Talk | Shift, role: StaffRole, slot_index: int = 0) -> str:
    return reverse("staffing_assign", args=[_kind(duty), duty.pk, role.pk, slot_index])


def _editor_url(duty: Talk | Shift, role: StaffRole, slot_index: int = 0) -> str:
    return reverse("staffing_slot_editor", args=[_kind(duty), duty.pk, role.pk, slot_index])


def _assign(
    client: Client,
    duty: Talk | Shift,
    role: StaffRole,
    user: CustomUser | None,
    slot_index: int = 0,
) -> Any:
    """Post an administrator's choice for one slot, as the picker does."""
    return client.post(
        _assign_url(duty, role, slot_index),
        {"user_id": str(user.pk) if user else ""},
        HTTP_HX_REQUEST="true",
    )


def _holders(duty: Talk | Shift, role: StaffRole) -> list[int]:
    """Return the ids of the users in *role* of *duty*, in slot order."""
    return list(
        Assignment.objects.filter(role=role, **Duty(duty).filter())  # type: ignore[misc]
        .order_by("slot_index")
        .values_list("user_id", flat=True),
    )


def _duplicate_ids(body: str) -> list[str]:
    """Return every id attribute value that appears more than once in the markup."""
    ids = re.findall(r'\bid="([^"]+)"', body)
    return sorted({value for value in ids if ids.count(value) > 1})


# ---------------------------------------------------------------------------
# What a volunteer sees
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestVolunteerView:
    """Volunteers see who is where, and their own duties, but change nothing on the grid."""

    def test_non_volunteer_forbidden(self, client: Client, regular_user: CustomUser) -> None:
        """An attendee cannot open the staffing grid."""
        client.force_login(regular_user)

        assert client.get(reverse("staffing_grid")).status_code == HTTPStatus.FORBIDDEN

    def test_grid_is_read_only_for_volunteers(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """A volunteer sees names and open spots, and no button that changes them."""
        put(other_moderator, talk)
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"))

        content = response.content.decode()
        assert response.status_code == HTTPStatus.OK
        assert "Staffing Test Talk" in content
        assert response.context["grid_items"][0].roles[0].slots[0].user == other_moderator
        assert "/slots/" not in content
        assert "Take" not in content
        assert "organizers decide who goes where" in content

    def test_my_duties_lists_talks_and_shifts_in_time_order(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        make_shift: ShiftFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """The volunteer's own coming duties are listed on the page they land on."""
        # Tomorrow, so that both are still to come whatever time the suite runs at.
        put(moderator, make_shift(offset=24 * 60 - 120, minutes=60))
        put(moderator, make_talk("Later talk", offset=24 * 60 + 60))
        client.force_login(moderator)

        response = client.get(reverse("staffing_mine"))

        duties = [item.duty for item in response.context["my_duties"]]
        assert [d.kind for d in duties] == ["shift", "talk"]
        assert b"Where you have to be" in response.content
        assert b"I can't make it" in response.content

    def test_no_duties_points_to_the_availability_page(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
    ) -> None:
        """Without duties the list says so and asks when they can help."""
        client.force_login(moderator)

        response = client.get(reverse("staffing_mine"))

        assert response.context["my_duties"] == []
        assert b"Enter my free times" in response.content

    def test_old_address_redirects(self, client: Client, moderator: CustomUser) -> None:
        """The former chair grid address still works and keeps its query string."""
        client.force_login(moderator)

        with_query = client.get(reverse("chair_grid"), {"date": "2099-01-01"})
        without = client.get(reverse("chair_grid"))

        assert with_query.status_code == HTTPStatus.MOVED_PERMANENTLY
        assert with_query.headers["Location"] == f"{reverse('staffing_grid')}?date=2099-01-01"
        assert without.headers["Location"] == reverse("staffing_grid")

    def test_does_not_leak_other_event(self, client: Client, moderator: CustomUser) -> None:
        """Passing another event's id must not reveal its talks."""
        other_event = baker.make(Event, is_active=True)
        when = morning()
        baker.make(
            Talk,
            title="Secret Session",
            room=baker.make(Room, name="Hidden Hall", event=other_event),
            event=other_event,
            start_time=when,
        )
        client.force_login(moderator)

        response = client.get(
            reverse("staffing_grid"),
            {"event": str(other_event.pk), "date": when.date().isoformat()},
        )

        assert response.status_code == HTTPStatus.OK
        assert b"Secret Session" not in response.content

    def test_malformed_event_falls_back_to_the_default(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
    ) -> None:
        """A non-numeric event parameter is no choice, as on every page: the default applies."""
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"), {"event": "abc"})

        assert response.context["selected_event"] == str(talk.event_id)
        assert [item.duty.obj for item in response.context["grid_items"]] == [talk]

    def test_block_talks_share_block_id(
        self,
        client: Client,
        moderator: CustomUser,
        room: Room,
        make_talk: TalkFactory,
    ) -> None:
        """Back-to-back talks in a room share a data-block id so the UI can highlight them."""
        make_talk("Block A")
        make_talk("Block B", offset=30)
        make_talk("After the break", offset=120)
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"), {"date": morning().date().isoformat()})

        content = response.content.decode()
        assert content.count(f'data-block="{room.pk}-0"') == 2  # noqa: PLR2004
        assert content.count(f'data-block="{room.pk}-1"') == 1

    def test_my_talks_are_marked(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """Cells staffed by the current user carry the persistent highlight class."""
        put(moderator, talk)
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"))

        assert b"chair-mine" in response.content
        assert response.context["grid_items"][0].mine

    def test_no_talks_at_all(self, client: Client, moderator: CustomUser) -> None:
        """With nothing scheduled the page says so instead of drawing an empty grid."""
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"))

        assert response.context["has_grid"] is False
        assert b"No sessions scheduled." in response.content

    def test_requested_date_is_used(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
    ) -> None:
        """A valid ?date picks that day, and an unknown one falls back to an available day."""
        client.force_login(moderator)
        day = talk.start_time.date()

        chosen = client.get(reverse("staffing_grid"), {"date": day.isoformat()})
        unknown = client.get(reverse("staffing_grid"), {"date": "1999-01-01"})

        assert chosen.context["selected_date"] == day
        assert unknown.context["selected_date"] == day


# ---------------------------------------------------------------------------
# Stations and shifts on the grid
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestShiftsOnTheGrid:
    """A station is a column after the rooms, and its shifts are cards with their own roles."""

    def test_station_column_and_shift_card(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        make_shift: ShiftFactory,
        badge_role: StaffRole,
        chair_role: StaffRole,
    ) -> None:
        """Rooms come first, then stations, and a shift lists only the roles it needs."""
        shift = make_shift(slots=2)
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"))

        columns = response.context["columns"]
        assert [(c.name, c.is_station) for c in columns] == [
            ("Main Hall", False),
            ("Reception", True),
        ]
        by_kind = {item.duty.kind: item for item in response.context["grid_items"]}
        assert [row.role for row in by_kind["shift"].roles] == [badge_role]
        assert len(by_kind["shift"].roles[0].slots) == 2  # noqa: PLR2004
        assert [row.role for row in by_kind["talk"].roles] == [chair_role]
        assert by_kind["shift"].duty.obj == shift
        assert b"badge-purple" in response.content

    def test_a_day_with_only_shifts_is_offered(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        make_shift: ShiftFactory,
    ) -> None:
        """The day before the talks, when only the reception is open, has its own tab."""
        make_shift(offset=-24 * 60)
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"))

        days = response.context["available_dates"]
        assert days == sorted({talk.start_time.date(), talk.start_time.date() - timedelta(days=1)})

    def test_talk_roles_stay_out_of_shifts(
        self,
        client: Client,
        admin_user: CustomUser,
        make_shift: ShiftFactory,
        chair_role: StaffRole,
        badge_role: StaffRole,
        talk: Talk,
    ) -> None:
        """A role of the wrong scope is a 404, in both directions."""
        shift = make_shift()
        client.force_login(admin_user)

        assert client.get(_editor_url(shift, chair_role)).status_code == HTTPStatus.NOT_FOUND
        assert client.get(_editor_url(talk, badge_role)).status_code == HTTPStatus.NOT_FOUND


# ---------------------------------------------------------------------------
# Several roles and several slots
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestRolesAndSlots:
    """An event can ask for several roles per talk, and several people per role."""

    def test_two_slots_take_two_people(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """With two slots there are two places to fill, and the same person cannot take both."""
        chair_role.default_slots = 2
        chair_role.save()
        client.force_login(admin_user)

        _assign(client, talk, chair_role, moderator, 0)
        twice = _assign(client, talk, chair_role, moderator, 1)
        _assign(client, talk, chair_role, other_moderator, 1)

        assert "already holds this role here" in twice.context["staffing_error"]
        assert _holders(talk, chair_role) == [moderator.pk, other_moderator.pk]

    def test_talk_override_wins_over_role_default(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """A talk that needs nobody in a role shows no row for it, whatever the default."""
        TalkRoleSlots.objects.create(talk=talk, role=chair_role, slots=0)
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"))

        assert response.context["grid_items"][0].roles == []

    def test_one_person_can_hold_two_roles(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
    ) -> None:
        """In a small room the chair may also keep the time: both roles allow combining."""
        client.force_login(admin_user)

        _assign(client, talk, chair_role, moderator)
        response = _assign(client, talk, timekeeper_role, moderator)

        assert response.context["staffing_error"] is None
        assert _holders(talk, timekeeper_role) == [moderator.pk]

    def test_exclusive_role_cannot_be_combined(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
    ) -> None:
        """A role that needs full attention refuses a second role, and the message names it."""
        chair_role.combinable = False
        chair_role.save()
        client.force_login(admin_user)
        _assign(client, talk, chair_role, moderator)

        response = _assign(client, talk, timekeeper_role, moderator)

        assert "is already Session Chair here" in response.context["staffing_error"]
        assert _holders(talk, timekeeper_role) == []

    def test_grid_lists_roles_in_order(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
    ) -> None:
        """Each talk card lists the event's active talk roles, ordered by their position."""
        StaffRole.objects.create(event=talk.event, name="Hidden", is_active=False)
        StaffRole.objects.create(event=talk.event, name="Desk", scope=StaffRole.Scope.SHIFTS)
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"))

        rows = response.context["grid_items"][0].roles
        assert [row.role for row in rows] == [chair_role, timekeeper_role]
        assert b"Hidden" not in response.content

    def test_person_beyond_a_lowered_slot_count_stays_visible(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """Lowering the number of slots never hides or removes someone: they show as extra."""
        put(moderator, talk, slot_index=0)
        put(other_moderator, talk, slot_index=1)
        client.force_login(moderator)

        response = client.get(reverse("staffing_grid"))

        row = response.context["grid_items"][0].roles[0]
        assert [a.user for a in row.extra] == [other_moderator]
        assert b"extra" in response.content


# ---------------------------------------------------------------------------
# Giving up and taking spots
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestGiveUp:
    """A volunteer who cannot make it gives the spot up: it is free at once, and admins see why."""

    def test_give_up_frees_the_spot_and_remembers_it(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """The slot is open, the reason kept, and no automatic run gives it back to them."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        assignment = put(moderator, talk)
        client.force_login(moderator)

        response = client.post(
            reverse("staffing_give_up", args=[assignment.pk]),
            {"reason": "Train delayed", "event": str(talk.event_id), "page": "mine"},
            follow=True,
        )

        assert _holders(talk, chair_role) == []
        given = GivenUp.objects.get()
        assert (given.user, given.talk, given.role, given.reason) == (
            moderator,
            talk,
            chair_role,
            "Train delayed",
        )
        assert Wish.objects.get(profile__user=moderator).kind == Wish.Kind.DECLINED
        assert response.redirect_chain[0][0] == f"{reverse('staffing_mine')}?event={talk.event_id}"
        assert b"Your spot is free again." in response.content

    def test_double_give_up_is_recorded_once(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """Two submits that both loaded the spot record one "given up", not two."""
        assignment = put(moderator, make_talk("Tomorrow", offset=24 * 60))
        first, second = (Assignment.objects.get(pk=assignment.pk) for _ in range(2))

        services.give_up(moderator, first, "Ill")
        services.give_up(moderator, second, "Ill")

        assert GivenUp.objects.count() == 1

    def test_giving_up_a_past_duty_says_why_nothing_happened(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """The refusal reaches the volunteer instead of a silent return to the grid."""
        talk = make_talk("Yesterday", offset=-24 * 60)
        assignment = put(moderator, talk)
        client.force_login(moderator)

        response = client.post(
            reverse("staffing_give_up", args=[assignment.pk]), {"reason": "x"}, follow=True
        )

        assert _holders(talk, chair_role) == [moderator.pk]
        assert b"This is over already." in response.content

    def test_another_volunteer_can_ask_for_it_at_once(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """No admin is needed in between: the open slot offers "Ask for this" to everyone."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        services.give_up(moderator, put(moderator, talk), "")
        client.force_login(other_moderator)

        response = client.get(
            reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()}
        )

        ask_url = reverse("staffing_ask", args=["talk", talk.pk, chair_role.pk])
        assert ask_url in response.content.decode()

    def test_admin_sees_who_gave_it_up_while_it_is_open(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """The open slot says who gave it up and why; volunteers do not see that."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        services.give_up(moderator, put(moderator, talk), "Train delayed")
        note = "Given up by mod@example.com: Train delayed"

        client.force_login(admin_user)
        as_admin = client.get(
            reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()}
        )
        client.force_login(other_moderator)
        as_volunteer = client.get(
            reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()}
        )
        put(other_moderator, talk)
        client.force_login(admin_user)
        refilled = client.get(
            reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()}
        )

        assert note in as_admin.content.decode()
        assert "Given up by" not in as_volunteer.content.decode()
        assert "Given up by" not in refilled.content.decode()

    def test_returns_to_the_day_and_events_on_screen(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """A change made without HTMX keeps the day and the event filter of the grid."""
        assignment = put(moderator, make_talk("Tomorrow", offset=24 * 60))
        on_screen = timezone.localdate().isoformat()
        client.force_login(moderator)

        response = client.post(
            reverse("staffing_give_up", args=[assignment.pk]),
            {"event": "all", "date": on_screen},
        )

        assert response.headers["Location"] == (
            f"{reverse('staffing_grid')}?date={on_screen}&event=all"
        )

    def test_only_the_holder_can_give_up(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """Someone else's duty is a 404, like one that does not exist; the service refuses too."""
        assignment = put(other_moderator, talk)
        client.force_login(moderator)

        response = client.post(reverse("staffing_give_up", args=[assignment.pk]))

        assert response.status_code == HTTPStatus.NOT_FOUND
        with pytest.raises(PermissionDenied):
            services.give_up(moderator, assignment, "")
        assert Assignment.objects.filter(pk=assignment.pk).exists()

    def test_a_duty_that_is_over_is_not_given_up(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """Afterwards there is nothing left to free."""
        assignment = put(moderator, make_talk("Yesterday", offset=-24 * 60))

        outcome = services.give_up(moderator, assignment, "")

        assert outcome.error == "This is over already."
        assert Assignment.objects.filter(pk=assignment.pk).exists()

    def test_non_volunteer_forbidden(
        self,
        client: Client,
        regular_user: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """An attendee cannot give anything up, even an assignment left over in their name."""
        assignment = put(regular_user, talk)
        client.force_login(regular_user)

        response = client.post(reverse("staffing_give_up", args=[assignment.pk]))

        assert response.status_code == HTTPStatus.FORBIDDEN

    def test_clearing_a_slot_leaves_no_note(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """An administrator's own change of plan is not held against the volunteer."""
        put(moderator, talk)
        client.force_login(admin_user)

        _assign(client, talk, chair_role, None)
        _assign(client, talk, chair_role, None)

        assert _holders(talk, chair_role) == []
        assert not Wish.objects.exists()


@pytest.mark.django_db
class TestTake:
    """Shortly before the start, a volunteer takes an open spot themselves."""

    def _soon(self, make_talk: TalkFactory) -> Talk:
        """Return a talk starting in 20 minutes, inside the default 30-minute window."""
        talk = make_talk("Soon")
        talk.start_time = timezone.now() + timedelta(minutes=20)
        talk.save()
        return talk

    def test_take_inside_the_window(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """The slot offers "Take it"; taking it assigns them, marked as taken."""
        talk = self._soon(make_talk)
        client.force_login(moderator)
        take_url = reverse("staffing_take", args=["talk", talk.pk, chair_role.pk, 0])

        grid = client.get(reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()})
        response = client.post(take_url, HTTP_HX_REQUEST="true")

        assert take_url in grid.content.decode()
        held = Assignment.objects.get()
        assert (held.user, held.source, held.created_by) == (
            moderator,
            Assignment.Source.TAKEN,
            moderator,
        )
        assert response.context["staffing_warning"] == (
            "The spot is yours. The organizers will see that you took it."
        )

    def test_not_before_the_window(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """A day ahead the spot is asked for, not taken; a forged request is refused."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        client.force_login(moderator)
        take_url = reverse("staffing_take", args=["talk", talk.pk, chair_role.pk, 0])

        grid = client.get(reverse("staffing_grid"), {"date": talk.start_time.date().isoformat()})
        response = client.post(take_url, HTTP_HX_REQUEST="true")

        assert take_url not in grid.content.decode()
        assert "Ask for it" in response.context["staffing_error"]
        assert not Assignment.objects.exists()

    def test_the_rules_still_hold(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """A filled slot cannot be taken, nor a spot while on duty elsewhere at the same time."""
        talk = self._soon(make_talk)
        parallel = make_talk("Parallel", room=other_room)
        parallel.start_time = talk.start_time
        parallel.save()
        put(other_moderator, talk)
        put(moderator, parallel)
        client.force_login(moderator)

        filled = services.take(moderator, Duty(talk), chair_role, 0)
        Assignment.objects.filter(talk=talk).delete()
        busy = services.take(moderator, Duty(talk), chair_role, 0)

        assert filled.error == "Someone took this spot a moment ago."
        assert "already on duty at the same time" in (busy.error or "")

    def test_taking_back_a_spot_one_gave_up(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Plans changed again: the old "declined" goes, and the spot is theirs."""
        talk = self._soon(make_talk)
        services.give_up(moderator, put(moderator, talk), "")

        outcome = services.take(moderator, Duty(talk), chair_role, 0)

        assert outcome.error is None
        assert not Wish.objects.filter(kind=Wish.Kind.DECLINED).exists()

    def test_open_now_lists_what_one_could_take(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """
        Open spots starting soon, across the event, for whoever is free then.

        Not for someone on duty at that time, nor for a spot one already holds.
        """
        soon = self._soon(make_talk)
        later = make_talk("Later", offset=24 * 60)
        declare(moderator, soon, later)
        declare(other_moderator, soon)
        busy_with = make_talk("Busy", room=other_room)
        busy_with.start_time = soon.start_time
        busy_with.save()
        put(other_moderator, busy_with)

        client.force_login(moderator)
        mine = client.get(reverse("staffing_mine")).context["open_now"]
        client.force_login(other_moderator)
        theirs = client.get(reverse("staffing_mine")).context["open_now"]

        assert [(spot.duty.title, spot.role, spot.slot_index) for spot in mine] == [
            ("Soon", chair_role, 0),
        ]
        assert 0 < mine[0].minutes_to_start <= 20  # noqa: PLR2004
        assert theirs == []


# ---------------------------------------------------------------------------
# Administrator assignment
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestAdminAssignment:
    """Administrators (superusers) can put any volunteer of the event into any slot."""

    def test_assign_replace_and_clear(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """An admin fills a slot, swaps the person (which unlocks it), and clears it."""
        auto = put(moderator, talk, source=Assignment.Source.AUTO)
        Assignment.objects.filter(pk=auto.pk).update(locked=True)
        client.force_login(admin_user)

        _assign(client, talk, chair_role, other_moderator)
        replaced = Assignment.objects.get(talk=talk)
        _assign(client, talk, chair_role, None)

        assert (replaced.user, replaced.source, replaced.locked, replaced.created_by) == (
            other_moderator,
            Assignment.Source.MANUAL,
            False,
            admin_user,
        )
        assert not Assignment.objects.exists()

    def test_assign_to_a_shift(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_shift: ShiftFactory,
        badge_role: StaffRole,
    ) -> None:
        """A shift's slot is filled the same way, and the plain redirect keeps the day."""
        shift = make_shift()
        client.force_login(admin_user)

        response = client.post(_assign_url(shift, badge_role), {"user_id": moderator.pk})

        assert _holders(shift, badge_role) == [moderator.pk]
        assert response.headers["Location"].startswith(f"{reverse('staffing_grid')}?date=")

    def test_choosing_the_same_person_keeps_the_assignment(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Re-selecting whoever is already there does not change how they got there."""
        assignment = put(moderator, talk, source=Assignment.Source.AUTO)
        client.force_login(admin_user)

        _assign(client, talk, chair_role, moderator)

        assignment.refresh_from_db()
        assert assignment.source == Assignment.Source.AUTO

    def test_non_admin_cannot_assign(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """An ordinary volunteer cannot fill a slot, not even with themselves."""
        client.force_login(moderator)

        assign = client.post(_assign_url(talk, chair_role), {"user_id": str(moderator.pk)})
        editor = client.get(_editor_url(talk, chair_role))

        assert assign.status_code == HTTPStatus.FORBIDDEN
        assert editor.status_code == HTTPStatus.FORBIDDEN
        assert not Assignment.objects.exists()

    def test_attendee_and_unknown_user_are_refused(
        self,
        client: Client,
        admin_user: CustomUser,
        regular_user: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """Someone never offered by the picker is a forged request, and a missing id a 404."""
        client.force_login(admin_user)

        attendee = client.post(_assign_url(talk, chair_role), {"user_id": regular_user.pk})
        unknown = client.post(_assign_url(talk, chair_role), {"user_id": "999999"})
        # isdigit() is True for both, but int() refuses one and the database the other. Neither
        # names anyone, so the slot stays empty instead of the request answering 500.
        crafted = [
            client.post(_assign_url(talk, chair_role), {"user_id": raw, "event": raw})
            for raw in ("²", "9" * 30)
        ]

        assert attendee.status_code == HTTPStatus.FORBIDDEN
        assert unknown.status_code == HTTPStatus.NOT_FOUND
        assert [response.status_code for response in crafted] == [HTTPStatus.FOUND] * 2
        assert not Assignment.objects.exists()

    def test_slot_beyond_the_count_is_refused(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """A slot number that the role does not have cannot be filled."""
        client.force_login(admin_user)

        response = _assign(client, talk, chair_role, moderator, 5)

        assert "does not exist any more" in response.context["staffing_error"]
        assert not Assignment.objects.exists()

    def test_unknown_or_foreign_duty_is_404(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        chair_role: StaffRole,
    ) -> None:
        """A missing talk, a role of another event, or an inactive role is a 404."""
        foreign_role = StaffRole.objects.get(event=baker.make(Event, is_active=True))
        inactive = StaffRole.objects.create(event=chair_role.event, name="Off", is_active=False)
        talk = baker.make(Talk, event=chair_role.event, start_time=morning())
        client.force_login(admin_user)

        missing = client.get(reverse("staffing_slot_editor", args=["talk", 999, chair_role.pk, 0]))
        foreign = client.get(_editor_url(talk, foreign_role))
        switched_off = client.get(_editor_url(talk, inactive))

        assert {missing.status_code, foreign.status_code, switched_off.status_code} == {404}


# ---------------------------------------------------------------------------
# Conflicts and warnings
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestConflicts:
    """
    Nobody is in two places at once, whether talk or shift.

    Admins see what they overrule.
    """

    def test_reception_shift_blocks_a_chair_duty(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_shift: ShiftFactory,
        talk: Talk,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """At the reception from 09:00 to 12:00 means no chair duty at 10:00, and the other way."""
        shift = make_shift(offset=-60, minutes=180)
        put(moderator, shift)
        client.force_login(admin_user)

        response = _assign(client, talk, chair_role, moderator)

        assert (
            "is already on duty at the same time: Reception" in response.context["staffing_error"]
        )
        assert _holders(talk, chair_role) == []

    def test_partial_overlap_between_talks_is_a_conflict(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """A talk that starts while another still runs cannot share a person with it."""
        put(moderator, make_talk("Long one", room=other_room, minutes=60))
        overlapping = make_talk("Starts during it", offset=45)
        later = make_talk("Later", offset=120)
        client.force_login(admin_user)

        refused = _assign(client, overlapping, chair_role, moderator)
        _assign(client, later, chair_role, moderator)

        assert "Long one (Side Room)" in refused.context["staffing_error"]
        assert _holders(later, chair_role) == [moderator.pk]

    def test_many_conflicts_are_summarized(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        event: Event,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Only the first few conflicting duties are named, with a note that there are more."""
        for number in range(4):
            side_room = baker.make(Room, name=f"Room {number}", event=event)
            put(
                moderator,
                make_talk(f"Short {number}", room=side_room, offset=number * 10, minutes=10),
            )
        client.force_login(admin_user)

        response = _assign(client, make_talk("Long", minutes=60), chair_role, moderator)

        error = response.context["staffing_error"]
        assert "Short 0" in error
        assert "Short 3" not in error
        assert error.endswith(" and more")

    def test_duty_left_on_an_event_they_lost_does_not_block(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """A duty on an event the volunteer no longer staffs is not a conflict."""
        other_event = baker.make(Event, is_active=True)
        old_talk = baker.make(
            Talk,
            event=other_event,
            room=baker.make(Room, event=other_event),
            start_time=talk.start_time,
            duration=talk.duration,
        )
        volunteer = baker.make(CustomUser, email="event-staff@example.com")
        volunteer.events.add(event, other_event)
        volunteer.staff_events.add(event)
        Assignment.objects.create(
            talk=old_talk,
            role=StaffRole.objects.get(event=other_event),
            user=volunteer,
        )
        client.force_login(admin_user)

        _assign(client, talk, chair_role, volunteer)

        assert _holders(talk, chair_role) == [volunteer.pk]

    def test_tight_change_of_place_warns(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_shift: ShiftFactory,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """From the reception straight into a talk: done, with a warning naming the person."""
        put(moderator, make_shift(offset=-180, minutes=180))
        talk = make_talk("Right after")
        same_room_later = make_talk("Same room", offset=30)
        client.force_login(admin_user)

        tight = _assign(client, talk, chair_role, moderator)
        same_room = _assign(client, same_room_later, chair_role, moderator)

        assert _holders(talk, chair_role) == [moderator.pk]
        warning = tight.context["staffing_warning"]
        assert warning.startswith("mod@example.com will have 5 minutes or less to change places")
        assert "Reception" in warning
        assert same_room.context["staffing_warning"] is None

    @pytest.mark.parametrize(("gap", "warned"), [(5, True), (6, False)])
    def test_gap_equal_to_the_transition_time_warns(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_shift: ShiftFactory,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
        gap: int,
        warned: bool,  # noqa: FBT001
    ) -> None:
        """A gap of exactly the 5 transition minutes is tight, as the solver counts it."""
        put(moderator, make_shift(offset=-180 - gap, minutes=180))
        talk = make_talk("After a short gap")
        client.force_login(admin_user)

        response = _assign(client, talk, chair_role, moderator)

        assert (response.context["staffing_warning"] is not None) is warned

    def test_admin_is_warned_about_each_overruled_declaration(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        event: Event,
        room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Declare,
    ) -> None:
        """Not free, a place or role ruled out, an audience, or stepped down: each is named."""
        not_free = make_talk("Not free", offset=-120)
        free = make_talk("Free")
        watched = make_talk("Watched", offset=60)
        profile = declare(moderator, free)
        client.force_login(admin_user)

        first = _assign(client, not_free, chair_role, moderator).context["staffing_warning"]
        preferences.set_place_level(profile, "room", room.pk, Level.NEVER)
        preferences.set_role_level(profile, chair_role, Level.NEVER)
        second = _assign(client, free, chair_role, moderator).context["staffing_warning"]
        preferences.set_wish(profile, Duty(watched), Wish.Kind.ATTEND)
        third = _assign(client, watched, chair_role, moderator).context["staffing_warning"]

        assert first == "mod@example.com did not say they are free at this time."
        assert second == (
            "mod@example.com does not want to be at Main Hall. "
            "mod@example.com does not want to be Session Chair."
        )
        assert third.startswith("mod@example.com planned to be in an audience at this time.")

    def test_no_warning_for_someone_who_declared_nothing(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """Without a profile there is nothing to go against."""
        client.force_login(admin_user)

        assert _assign(client, talk, chair_role, moderator).context["staffing_warning"] is None


# ---------------------------------------------------------------------------
# The picker
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestPicker:
    """The slot picker groups volunteers by what they declared, the most suitable first."""

    def test_groups(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        event: Event,
        room: Room,
        other_room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Asked for it, favorite, free, nothing declared, ruled out, busy: in that order."""
        talk = make_talk("Target")
        people = {}
        for name in ("wants", "favorite", "free", "never", "busy"):
            person = baker.make(CustomUser, email=f"{name}@example.com")
            person.events.add(event)
            person.staff_events.add(event)
            people[name] = person
        preferences.add_ask(
            preferences.get_or_create_profile(people["wants"], event),
            Duty(talk),
            chair_role,
        )
        favorite = declare(people["favorite"], talk)
        preferences.set_place_level(favorite, "room", room.pk, Level.FAVORITE)
        preferences.set_role_level(favorite, chair_role, Level.FAVORITE)
        declare(people["free"], talk)
        never = declare(people["never"], talk)
        preferences.set_role_level(never, chair_role, Level.NEVER)
        put(people["busy"], make_talk("Parallel", room=other_room, minutes=45))
        put(moderator, talk)
        client.force_login(admin_user)

        response = client.get(_editor_url(talk, chair_role))

        groups = {
            group.key: sorted(c.user.email for c in group.candidates)
            for group in response.context["groups"]
        }
        assert list(groups) == ["want", "favorite", "free", "undeclared", "unavailable", "busy"]
        assert groups["want"] == ["wants@example.com"]
        assert groups["favorite"] == ["favorite@example.com"]
        assert groups["free"] == ["free@example.com"]
        assert groups["unavailable"] == ["never@example.com"]
        assert groups["busy"] == ["busy@example.com"]
        content = response.content.decode()
        assert re.search(rf'value="{people["busy"].pk}"\s+disabled', content)
        assert "(45 min that day)" in content
        assert "(never this role)" in content
        assert response.context["assigned_user_id"] == moderator.pk
        # The slot is filled, so the empty choice clears it, and Cancel closes the picker.
        assert "-- Clear this spot --" in content
        assert "Cancel" in content

    def test_open_slot_picker_prompts_and_ranks_by_fit(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        room: Room,
        talk: Talk,
        chair_role: StaffRole,
        declare: Declare,
    ) -> None:
        """
        On an open slot the empty choice is only a prompt, and the better fit comes first.

        Both are free; the one who wants this room only if needed comes second, with that said.
        """
        reluctant = declare(moderator, talk)
        preferences.set_place_level(reluctant, "room", room.pk, Level.IF_NEEDED)
        declare(other_moderator, talk)
        client.force_login(admin_user)

        response = client.get(_editor_url(talk, chair_role))

        free = next(group for group in response.context["groups"] if group.key == "free")
        assert [(c.user, c.note) for c in free.candidates] == [
            (other_moderator, ""),
            (moderator, "here only if needed"),
        ]
        content = response.content.decode()
        assert re.search(r'<option value="" disabled selected>\s*-- Choose a volunteer --', content)
        assert "-- Clear this spot --" not in content

    def test_picker_passes_on_only_a_numeric_event(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """The event value echoed into the picker cannot carry extra form fields."""
        client.force_login(admin_user)
        url = _editor_url(talk, chair_role)

        numeric = client.get(url, {"event": str(event.pk)})
        crafted = client.get(url, {"event": 'x","user_id":"7'})

        assert numeric.context["selected_event"] == str(event.pk)
        assert crafted.context["selected_event"] == ""

    def test_grid_tells_admins_apart(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """Only an admin gets the picker buttons on the grid."""
        client.force_login(admin_user)
        as_admin = client.get(reverse("staffing_grid"))
        client.force_login(moderator)
        as_volunteer = client.get(reverse("staffing_grid"))

        assert _editor_url(talk, chair_role).encode() in as_admin.content
        assert _editor_url(talk, chair_role).encode() not in as_volunteer.content


# ---------------------------------------------------------------------------
# Talk detail page
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestTalkPage:
    """The talk page shows its staff to volunteers, and links them to the talk's day on the grid."""

    def test_volunteer_sees_staff_and_a_link_to_ask(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        timekeeper_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Staff names per role, and a link to the grid on the talk's day, where asks are made."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        put(baker.make(CustomUser, email="z@example.com", display_name="Chair Person"), talk)
        client.force_login(moderator)

        response = client.get(reverse("talk_detail", args=[talk.pk]))

        content = response.content.decode()
        assert "Session Chair:" in content
        assert "Chair Person" in content
        assert "Timekeeper:" not in content
        day = timezone.localtime(talk.start_time).date().isoformat()
        assert response.context["staff_grid_url"] == (
            f"{reverse('staffing_grid')}?event={talk.event_id}&date={day}"
        )
        assert "Volunteering: ask for a spot in this talk" in content

    def test_admin_link_does_not_offer_to_ask(
        self,
        client: Client,
        admin_user: CustomUser,
        make_talk: TalkFactory,
    ) -> None:
        """An administrator fills spots rather than asking for one, and the link says so."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        client.force_login(admin_user)

        content = client.get(reverse("talk_detail", args=[talk.pk])).content.decode()

        assert "Staffing: this talk on the grid" in content
        assert "ask for a spot" not in content

    def test_attendee_sees_neither(
        self,
        client: Client,
        regular_user: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """An attendee never sees who staffs a talk, nor the link to the grid."""
        put(baker.make(CustomUser, email="z@example.com", display_name="Chair Person"), talk)
        client.force_login(regular_user)

        response = client.get(reverse("talk_detail", args=[talk.pk]))

        assert b"Chair Person" not in response.content
        assert response.context["staff_grid_url"] == ""

    def test_no_link_for_a_talk_that_is_over(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
    ) -> None:
        """A talk that already ended offers nothing to ask for."""
        old = make_talk("Yesterday", offset=-24 * 60)
        client.force_login(moderator)

        response = client.get(reverse("talk_detail", args=[old.pk]))

        assert response.context["staff_grid_url"] == ""


# ---------------------------------------------------------------------------
# Staff status without membership
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestStaffStatusIsNotVolunteering:
    """Staff status opens the admin site; it does not make anyone a volunteer of an event."""

    @pytest.fixture
    def outsider(self, event: Event) -> CustomUser:
        """Return a user with staff status and a ticket for the event, but staff of another one."""
        user = baker.make(CustomUser, email="outsider@example.com", is_staff=True)
        user.events.add(event)
        user.staff_events.add(Event.objects.create(slug="elsewhere", name="Elsewhere"))
        return user

    @pytest.fixture
    def public_talk(self, event: Event, talk: Talk) -> Talk:
        """Make the shared event public, the case where anyone can open its talks."""
        event.visibility = Event.Visibility.PUBLIC
        event.save()
        return talk

    def test_grid_availability_and_talk_page_leave_the_event_out(
        self,
        client: Client,
        outsider: CustomUser,
        moderator: CustomUser,
        public_talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """No roster, no availability, no staff names, and no Q&A moderation either."""
        put(moderator, public_talk)
        client.force_login(outsider)

        grid = client.get(reverse("staffing_grid"), {"event": public_talk.event_id})
        availability = client.get(reverse("staffing_availability"), {"event": public_talk.event_id})
        page = client.get(reverse("talk_detail", args=[public_talk.pk]))

        assert grid.context["grid_items"] == []
        assert public_talk.event not in grid.context["events"]
        assert availability.status_code == HTTPStatus.NOT_FOUND
        assert page.context["user_can_moderate"] is False
        assert page.context["staff_roles"] == []
        assert b"mod@example.com" not in page.content

    def test_admin_cannot_assign_them_until_they_are_event_staff(
        self,
        client: Client,
        admin_user: CustomUser,
        outsider: CustomUser,
        public_talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """A superuser is told that the person is not staff for the event, until they are."""
        client.force_login(admin_user)

        refused = _assign(client, public_talk, chair_role, outsider)
        outsider.staff_events.add(public_talk.event)
        _assign(client, public_talk, chair_role, outsider)

        assert "is not staff for this event" in refused.context["staffing_error"]
        assert _holders(public_talk, chair_role) == [outsider.pk]


# ---------------------------------------------------------------------------
# Phone layout
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestPhoneLayout:
    """The grid renders the day twice: an agenda for phones and the grid of rooms and stations."""

    def test_both_renderings_without_clashing_ids(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_talk: TalkFactory,
        make_shift: ShiftFactory,
        timekeeper_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """A duty appears in both renderings, and no element id is used twice."""
        put(moderator, make_talk("First talk"), source=Assignment.Source.AUTO)
        make_talk("Second talk", offset=30)
        put(moderator, make_shift(offset=120))

        for user in (moderator, admin_user):
            client.force_login(user)
            body = client.get(reverse("staffing_grid")).content.decode()

            assert body.count("First talk") >= 2  # noqa: PLR2004
            assert 'class="schedule-agenda"' in body
            assert 'class="schedule-grid-wrap' in body
            assert _duplicate_ids(body) == []

    def test_grid_can_be_asked_for_on_a_phone(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
    ) -> None:
        """The switch sets the layout for every width, and the day links keep the choice."""
        client.force_login(moderator)

        default = client.get(reverse("staffing_grid"))
        grid = client.get(reverse("staffing_grid"), {"view": "grid"})

        assert 'data-view=""' in default.content.decode()
        assert 'data-view="grid"' in grid.content.decode()
        assert "view=grid" in grid.content.decode()

    def test_agenda_buttons_say_what_they_do(
        self,
        client: Client,
        admin_user: CustomUser,
        talk: Talk,
    ) -> None:
        """
        In the agenda a button shows its label.

        In the grid the label is for screen readers.
        """
        client.force_login(admin_user)

        body = client.get(reverse("staffing_grid")).content.decode()

        assert re.search(r'<span class="">\s*Assign\s*</span>', body)
        assert re.search(r'<span class="sr-only">\s*Assign\s*</span>', body)


@pytest.mark.django_db
def test_place_preference_rows_are_one_per_place(
    moderator: CustomUser, room: Room, station: Station
) -> None:
    """A room and a station can each have a level, and setting one twice updates it."""
    profile = preferences.get_or_create_profile(moderator, room.event)

    preferences.set_place_level(profile, "room", room.pk, Level.FAVORITE)
    preferences.set_place_level(profile, "room", room.pk, Level.IF_NEEDED)
    preferences.set_place_level(profile, "station", station.pk, Level.NEVER)

    levels = preferences.place_levels([profile.pk])
    assert levels == {
        (profile.pk, ("room", room.pk)): Level.IF_NEEDED,
        (profile.pk, ("station", station.pk)): Level.NEVER,
    }
    assert PlacePreference.objects.count() == 2  # noqa: PLR2004


@pytest.mark.django_db
def test_assign_without_htmx_flashes_the_outcome(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    other_room: Room,
    make_talk: TalkFactory,
    chair_role: StaffRole,
    put: Callable[..., Assignment],
) -> None:
    """A plain form post shows a refusal and a warning after the redirect, on the same day."""
    put(moderator, make_talk("Earlier", room=other_room))
    parallel = make_talk("Parallel", minutes=10)
    adjacent = make_talk("Next door", offset=30)
    client.force_login(admin_user)

    refused = client.post(_assign_url(parallel, chair_role), {"user_id": moderator.pk}, follow=True)
    warned = client.post(_assign_url(adjacent, chair_role), {"user_id": moderator.pk}, follow=True)

    assert b"is already on duty at the same time" in refused.content
    assert b"minutes or less to change places" in warned.content


@pytest.mark.django_db
def test_admin_is_told_when_someone_could_not_do_a_duty_before(
    admin_user: CustomUser,
    moderator: CustomUser,
    make_talk: TalkFactory,
    chair_role: StaffRole,
    put: Callable[..., Assignment],
) -> None:
    """Putting back someone who gave the spot up works, with a warning."""
    # Tomorrow: nobody can give up a duty that is over, and the 10:00 talk ends at 10:30.
    talk = make_talk("Tomorrow", offset=24 * 60)
    services.give_up(moderator, put(moderator, talk), "")

    outcome = services.assign(admin_user, Duty(talk), chair_role, 0, moderator)

    assert outcome.warning == "mod@example.com could not do this before."


@pytest.mark.django_db
def test_emails_are_masked_for_volunteers_but_not_for_admins(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    talk: Talk,
    put: Callable[..., Assignment],
) -> None:
    """Someone with no name shows as a masked address to colleagues, in full to administrators."""
    nameless = baker.make(CustomUser, email="nameless.person@example.com")
    nameless.events.add(talk.event)
    nameless.staff_events.add(talk.event)
    put(nameless, talk)

    client.force_login(moderator)
    as_volunteer = client.get(reverse("staffing_grid")).content
    on_talk_page = client.get(reverse("talk_detail", args=[talk.pk])).content
    client.force_login(admin_user)
    as_admin = client.get(reverse("staffing_grid")).content

    assert b"nameless.person@example.com" not in as_volunteer
    assert b"nameless.person@example.com" not in on_talk_page
    assert b"nameless.person@example.com" in as_admin


@pytest.mark.parametrize(
    ("minutes", "shown"),
    [(0, "0 min"), (45, "45 min"), (60, "1 h"), (180, "3 h"), (405, "6 h 45 min")],
)
def test_durations_read_as_hours_and_minutes(minutes: int, shown: str) -> None:
    """A load of 405 minutes reads as "6 h 45 min"."""
    assert duration(minutes) == shown


def _soon(make_talk: TalkFactory, title: str, room: Room | None = None) -> Talk:
    """Return a talk starting in 20 minutes, inside the default take window."""
    talk = make_talk(title) if room is None else make_talk(title, room=room)
    talk.start_time = timezone.now() + timedelta(minutes=20)
    talk.end_time = talk.start_time + talk.duration
    talk.save()
    return talk


@pytest.mark.django_db
class TestOpenNowOffersOnlyWhatOneCanTake:
    """Each spot in "Open now" can really be taken by the volunteer it is shown to."""

    def test_a_hidden_talk_is_not_shown(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        declare: Declare,
    ) -> None:
        """A hidden talk is embargoed or cancelled; volunteers do not see it anywhere."""
        hidden = _soon(make_talk, "Hidden")
        Talk.objects.filter(pk=hidden.pk).update(hide=True)
        declare(moderator, hidden)

        assert services.open_now(moderator, hidden.event_id) == []

    def test_a_role_marked_never_is_left_out_unless_asked_for(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
        declare: Declare,
    ) -> None:
        """Never chairing means no chair spots offered, unless they asked to chair this one."""
        talk = _soon(make_talk, "Soon")
        profile = declare(moderator, talk)
        preferences.set_role_level(profile, chair_role, Level.NEVER)

        before = {spot.role.name for spot in services.open_now(moderator, talk.event_id)}
        preferences.add_ask(profile, Duty(talk), chair_role)
        after = {spot.role.name for spot in services.open_now(moderator, talk.event_id)}

        assert (before, after) == ({"Timekeeper"}, {"Timekeeper", "Session Chair"})

    def test_a_role_that_cannot_be_combined_is_left_out(
        self,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Chairing already, a volunteer is not offered a role that rules out a second one."""
        talk = _soon(make_talk, "Soon")
        declare(moderator, talk)
        put(moderator, talk, chair_role)
        StaffRole.objects.filter(pk=timekeeper_role.pk).update(combinable=False)

        assert services.open_now(moderator, talk.event_id) == []

    def test_open_now_costs_the_same_for_many_duties(
        self,
        client: Client,
        moderator: CustomUser,
        room: Room,
        other_room: Room,
        make_talk: TalkFactory,
        make_shift: ShiftFactory,
        timekeeper_role: StaffRole,
        declare: Declare,
    ) -> None:
        """No query repeats per duty or per card, however many are on the grid or starting soon."""
        talks = [_soon(make_talk, f"Soon {n}", room if n % 2 else other_room) for n in range(6)]
        declare(moderator, *talks)
        client.force_login(moderator)

        with assert_no_n_plus_one():
            client.get(reverse("staffing_grid"))
            response = client.get(reverse("staffing_mine"))

        assert len(response.context["open_now"]) > 1


@pytest.mark.django_db
class TestSlotButtons:
    """The grid offers a volunteer only actions that can succeed."""

    def test_no_ask_or_take_on_a_role_one_holds(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Two chair slots, one of them theirs: the other is not offered to them."""
        chair_role.default_slots = 2
        chair_role.save()
        soon = _soon(make_talk, "Soon")
        later = make_talk("Later", offset=24 * 60)
        put(moderator, soon)
        put(moderator, later)
        client.force_login(moderator)

        content = "".join(
            client.get(
                reverse("staffing_grid"), {"date": t.start_time.date().isoformat()}
            ).content.decode()
            for t in (soon, later)
        )

        assert reverse("staffing_take", args=["talk", soon.pk, chair_role.pk, 1]) not in content
        assert reverse("staffing_ask", args=["talk", later.pk, chair_role.pk]) not in content

    def test_an_ask_stays_visible_inside_the_take_window(
        self,
        client: Client,
        moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """Shortly before the start, the slot offers "Take it" and still shows the ask."""
        talk = _soon(make_talk, "Soon")
        services.ask(moderator, Duty(talk), chair_role)
        client.force_login(moderator)

        content = client.get(
            reverse("staffing_grid"),
            {"date": talk.start_time.date().isoformat()},
        ).content.decode()

        assert "You asked · #1" in content
        assert reverse("staffing_take_back", args=["talk", talk.pk, chair_role.pk]) in content
        assert reverse("staffing_take", args=["talk", talk.pk, chair_role.pk, 0]) in content

    def test_a_free_time_flag_reads_as_such(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """The only flag left means the free time no longer covers the duty, and says so."""
        assignment = put(moderator, talk)
        Assignment.objects.filter(pk=assignment.pk).update(flag=Assignment.Flag.AVAILABILITY)
        client.force_login(moderator)

        content = client.get(reverse("staffing_grid")).content.decode()

        assert "outside free time" in content
        assert "can't make it</span>" not in content


@pytest.mark.django_db
class TestGivenUpNotes:
    """A note that someone gave a spot up lives only as long as that very slot stays open."""

    def test_filling_the_slot_ends_the_note_even_with_another_slot_open(
        self,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_shift: ShiftFactory,
        badge_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Two badge checkers: Alice gives up slot 0, Bob takes slot 0; slot 1 is still open."""
        shift = make_shift(offset=24 * 60, slots=2)
        services.give_up(moderator, put(moderator, shift, badge_role, slot_index=0), "Ill")

        services.assign(admin_user, Duty(shift), badge_role, 0, other_moderator)

        assert not GivenUp.objects.exists()

    def test_a_filled_then_cleared_slot_does_not_bring_it_back(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_talk: TalkFactory,
        chair_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Bob filled the spot and was cleared later: the slot is open, but Alice's note is gone."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        services.give_up(moderator, put(moderator, talk), "Ill")
        services.assign(admin_user, Duty(talk), chair_role, 0, other_moderator)
        services.assign(admin_user, Duty(talk), chair_role, 0, None)
        client.force_login(admin_user)

        content = client.get(
            reverse("staffing_grid"),
            {"date": talk.start_time.date().isoformat()},
        ).content.decode()

        assert "Given up by" not in content

    def test_only_its_own_slot_shows_the_note(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        make_shift: ShiftFactory,
        badge_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """A note left from before about slot 1 does not show while slot 1 is filled."""
        shift = make_shift(offset=24 * 60, slots=2)
        GivenUp.objects.create(user=moderator, shift=shift, role=badge_role, slot_index=1)
        put(other_moderator, shift, badge_role, slot_index=1)
        client.force_login(admin_user)

        content = client.get(
            reverse("staffing_grid"),
            {"date": shift.start.date().isoformat()},
        ).content.decode()

        assert "Given up by" not in content


@pytest.mark.django_db
def test_clearing_a_flagged_spot_records_no_decline(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    talk: Talk,
    chair_role: StaffRole,
    put: Callable[..., Assignment],
) -> None:
    """A free-time flag is no refusal: the volunteer may give the time back and be planned again."""
    assignment = put(moderator, talk)
    Assignment.objects.filter(pk=assignment.pk).update(flag=Assignment.Flag.AVAILABILITY)
    client.force_login(admin_user)

    _assign(client, talk, chair_role, None)

    assert _holders(talk, chair_role) == []
    assert not Wish.objects.exists()
