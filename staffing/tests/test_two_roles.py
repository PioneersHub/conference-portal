"""
Someone with two roles in one duty has one place to be, and reads about it once.

The list of their duties, the check-in board, the reminder and the calendar feed all show one entry
with both roles.
"""

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from icalendar import Calendar
from model_bakery import baker

from staffing import preferences
from staffing.allocation import build_problem
from staffing.duties import Duty
from staffing.models import (
    AllocationRun,
    Ask,
    Assignment,
    GivenUp,
    SwapOffer,
    VolunteerCalendarToken,
    Wish,
)
from staffing.reminders import send_due_reminders
from staffing.swaps import accept_swap
from staffing.views_ical import sign_calendar_token
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test import Client

    from events.models import Event
    from staffing.models import StaffRole, VolunteerProfile
    from staffing.tests._helpers import TalkFactory
    from talks.models import Talk


Roles = tuple[Assignment, Assignment]
ROLES = "Session Chair, Timekeeper"


@pytest.fixture
def soon(make_talk: TalkFactory) -> Talk:
    """Return a talk that starts in 20 minutes."""
    talk = make_talk("Two hats")
    talk.start_time = timezone.now() + timedelta(minutes=20)
    talk.save()
    return talk


@pytest.fixture
def both(
    put: Callable[..., Assignment],
    moderator: CustomUser,
    soon: Talk,
    chair_role: StaffRole,
    timekeeper_role: StaffRole,
) -> Roles:
    """Give the volunteer both roles of the talk, and return the two assignments."""
    # The later role goes in first, so an order by id would show them the wrong way round.
    timekeeper = put(moderator, soon, timekeeper_role)
    return put(moderator, soon, chair_role), timekeeper


@pytest.mark.django_db
class TestMyDuties:
    """One entry in the list, whose forms ask which of the roles they are about."""

    def test_one_entry_names_both_roles(
        self,
        client: Client,
        moderator: CustomUser,
        both: Roles,
    ) -> None:
        """The roles are in the grid's order, and both forms have a checkbox for each of them."""
        client.force_login(moderator)

        response = client.get(reverse("staffing_mine"))

        (entry,) = response.context["my_duties"]
        assert entry.held.role_names == ROLES
        content = response.content.decode()
        forms = ("swap", "give up")
        for assignment in both:
            box = f'<input type="checkbox" name="spot" value="{assignment.pk}" checked>'
            assert content.count(box) == len(forms)

    @pytest.mark.parametrize(
        ("picked", "left"),
        [((0, 1), []), ((1,), ["Session Chair"]), ((), ["Session Chair", "Timekeeper"])],
    )
    def test_give_up_only_the_checked_roles(
        self,
        client: Client,
        moderator: CustomUser,
        both: Roles,
        picked: tuple[int, ...],
        left: list[str],
    ) -> None:
        """With no box checked nothing is given up, and the page says why."""
        client.force_login(moderator)

        response = client.post(
            reverse("staffing_give_up", args=[both[0].pk]),
            {"pick": "1", "spot": [str(both[i].pk) for i in picked], "reason": "Ill"},
            follow=True,
        )

        names = Assignment.objects.order_by("role__order").values_list("role__name", flat=True)
        assert list(names) == left
        assert GivenUp.objects.filter(reason="Ill").count() == len(picked)
        refused = "Choose at least one of your roles." in response.content.decode()
        assert refused == (not picked)

    @pytest.mark.parametrize("swapped", [False, True])
    def test_giving_one_role_away_does_not_decline_the_duty(
        self,
        client: Client,
        event: Event,
        moderator: CustomUser,
        other_moderator: CustomUser,
        both: Roles,
        declare: Callable[..., VolunteerProfile],
        soon: Talk,
        *,
        swapped: bool,
    ) -> None:
        """The next plan may keep them in the role they kept, but not put them in the other one."""
        chair, timekeeper = both
        profile = declare(moderator, soon)
        preferences.add_ask(profile, Duty(soon), timekeeper.role)

        if swapped:
            offer = SwapOffer.objects.create(assignment=timekeeper, offered_by=moderator)
            assert not accept_swap(other_moderator, offer).error
        else:
            client.force_login(moderator)
            client.post(
                reverse("staffing_give_up", args=[chair.pk]),
                {"pick": "1", "spot": [str(timekeeper.pk)]},
            )

        assert Assignment.objects.get(user=moderator) == chair
        assert not Wish.objects.filter(kind=Wish.Kind.DECLINED).exists()
        assert not Ask.objects.exists()
        problem = build_problem(event, AllocationRun.Mode.FULL)
        (candidate,) = (c for c in problem.candidates if c.volunteer_id == moderator.pk)
        assert candidate.given_up == {timekeeper.role_id}

    def test_a_forged_spot_of_someone_else_is_ignored(
        self,
        client: Client,
        moderator: CustomUser,
        other_moderator: CustomUser,
        both: Roles,
        put: Callable[..., Assignment],
        soon: Talk,
    ) -> None:
        """Only the viewer's own roles in that duty can be picked."""
        theirs = put(other_moderator, soon, slot_index=1)
        client.force_login(moderator)

        client.post(
            reverse("staffing_give_up", args=[both[0].pk]),
            {"pick": "1", "spot": [str(theirs.pk)]},
        )

        assert Assignment.objects.count() == len([*both, theirs])

    def test_offer_both_roles_for_swap(
        self,
        client: Client,
        moderator: CustomUser,
        both: Roles,
    ) -> None:
        """Each role gets its own offer, so one person or two can take them."""
        client.force_login(moderator)

        client.post(
            reverse("staffing_swap_offer", args=[both[0].pk]),
            {"pick": "1", "spot": [str(spot.pk) for spot in both], "note": "Train"},
        )

        assert set(SwapOffer.objects.values_list("assignment", "note")) == {
            (spot.pk, "Train") for spot in both
        }
        (entry,) = client.get(reverse("staffing_mine")).context["my_duties"]
        assert [assignment for assignment, _offer in entry.offered] == list(both)
        assert entry.not_offered == []


@pytest.mark.django_db
class TestCheckIn:
    """A person walks in once, so one click checks them in for everything they do there."""

    def test_one_line_and_one_click(
        self,
        client: Client,
        admin_user: CustomUser,
        both: Roles,
        soon: Talk,
    ) -> None:
        """The board counts one person, and the click covers both roles, on and off."""
        client.force_login(admin_user)
        url = reverse("staffing_checkin_toggle", args=[both[1].pk])

        board = client.get(reverse("staffing_checkin"), {"event": soon.event_id})
        client.post(url, {"checked": "1"})
        checked = Assignment.objects.filter(checked_in_by=admin_user).count()
        client.post(url, {"checked": "0"})

        assert (board.context["people_count"], board.context["waiting_count"]) == (1, 1)
        assert board.content.decode().count(ROLES) == 1
        assert checked == len(both)
        assert not Assignment.objects.filter(checked_in_at__isnull=False).exists()

    def test_a_click_on_the_old_name_does_not_check_in_the_new_holder(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        both: Roles,
    ) -> None:
        """The board refreshes every 30 seconds, so a swap can come before the click."""
        spot = both[0]
        client.force_login(admin_user)
        page = client.get(reverse("staffing_checkin")).content.decode()
        assert f'name="holder" value="{moderator.pk}"' in page
        Assignment.objects.filter(pk=spot.pk).update(user=other_moderator)
        url = reverse("staffing_checkin_toggle", args=[spot.pk])

        client.post(url, {"checked": "1", "holder": str(moderator.pk)})
        spot.refresh_from_db()
        assert spot.checked_in_at is None

        client.post(url, {"checked": "1", "holder": str(other_moderator.pk)})
        spot.refresh_from_db()
        assert spot.checked_in_at is not None

    def test_a_role_added_after_the_check_in_waits(
        self,
        client: Client,
        admin_user: CustomUser,
        both: Roles,
        soon: Talk,
    ) -> None:
        """Checking in again covers the new role and keeps the time of the first."""
        earlier = timezone.now() - timedelta(minutes=5)
        Assignment.objects.filter(pk=both[0].pk).update(checked_in_at=earlier)
        client.force_login(admin_user)

        board = client.get(reverse("staffing_checkin"), {"event": soon.event_id})
        client.post(reverse("staffing_checkin_toggle", args=[both[0].pk]), {"checked": "1"})

        assert board.context["waiting_count"] == 1
        times = dict(Assignment.objects.values_list("pk", "checked_in_at"))
        assert times[both[0].pk] == earlier
        assert times[both[1].pk] is not None

    def test_the_board_costs_the_same_for_more_people(
        self,
        client: Client,
        admin_user: CustomUser,
        both: Roles,
        soon: Talk,
        event: Event,
        put: Callable[..., Assignment],
        chair_role: StaffRole,
        timekeeper_role: StaffRole,
    ) -> None:
        """Grouping the roles by person must not load each role or person on its own."""
        client.force_login(admin_user)
        url = reverse("staffing_checkin")
        client.get(url, {"event": soon.event_id})
        with CaptureQueriesContext(connection) as before:
            client.get(url, {"event": soon.event_id})
        for index in range(1, 4):
            person = baker.make(CustomUser, email=f"more{index}@example.com")
            person.staff_events.add(event)
            put(person, soon, chair_role, slot_index=index)
            put(person, soon, timekeeper_role, slot_index=index)

        with CaptureQueriesContext(connection) as after:
            board = client.get(url, {"event": soon.event_id})

        assert board.context["people_count"] == 4  # noqa: PLR2004
        assert len(after) == len(before)


@pytest.mark.django_db
def test_one_reminder_names_both_roles(both: Roles) -> None:
    """Two emails about one talk read like a mistake."""
    summary = send_due_reminders()

    assert (summary.checked, summary.sent) == (1, 1)
    (message,) = mail.outbox
    assert ROLES in message.subject
    assert Assignment.objects.filter(reminder_sent_at__isnull=False).count() == len(both)


@pytest.mark.django_db
def test_one_calendar_entry_names_both_roles(
    client: Client,
    moderator: CustomUser,
    both: Roles,
) -> None:
    """A calendar would show two entries side by side at the same time."""
    token = sign_calendar_token(VolunteerCalendarToken.objects.create(user=moderator))

    response = client.get(reverse("staffing_calendar_feed", args=[token]))

    (entry,) = Calendar.from_ical(response.content).walk("VEVENT")
    for assignment in both:
        assert assignment.role.name in str(entry["SUMMARY"])


@pytest.mark.django_db
def test_the_calendar_entry_stays_the_same_when_a_role_goes(
    client: Client, moderator: CustomUser, both: Roles
) -> None:
    """Calendars match entries by UID, and would keep the old one next to a new one."""
    record = baker.make(VolunteerCalendarToken, user=moderator)
    feed = reverse("staffing_calendar_feed", args=[sign_calendar_token(record)])

    def _names() -> list[str]:
        entries = Calendar.from_ical(client.get(feed).content).walk("VEVENT")
        return [str(entry["UID"]) for entry in entries]

    before = _names()
    both[0].delete()

    assert len(before) == 1
    assert _names() == before
