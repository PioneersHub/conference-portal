"""Tests for the staffing admin and the inlines it plugs into the event and talk admins."""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from events.models import Event
from staffing import preferences
from staffing.admin import AssignmentAdmin
from staffing.duties import Duty
from staffing.models import (
    Assignment,
    Shift,
    ShiftRoleSlots,
    StaffRole,
    TalkRoleSlots,
    VolunteerProfile,
)
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test import Client

    from staffing.models import Station
    from staffing.tests._helpers import ShiftFactory
    from talks.models import Talk


@pytest.mark.django_db
class TestRoleInlineOnEvent:
    """An event's roles are edited on the event's admin page."""

    def test_add_page_has_no_role_inline(self, client: Client, admin_user: CustomUser) -> None:
        """A new event gets its chair role on first save, so the add page does not offer roles."""
        client.force_login(admin_user)

        response = client.get(reverse("admin:events_event_add"))

        assert b"staff_roles-TOTAL_FORMS" not in response.content

    def test_change_page_lists_roles(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """The change page shows the event's roles for editing."""
        client.force_login(admin_user)

        response = client.get(reverse("admin:events_event_change", args=[event.pk]))

        assert b"staff_roles-TOTAL_FORMS" in response.content
        assert b"Session Chair" in response.content


@pytest.mark.django_db
class TestSlotsInlineOnTalk:
    """A single talk's slot counts are edited on the talk's admin page."""

    def test_offers_only_roles_of_the_talks_event(
        self,
        client: Client,
        admin_user: CustomUser,
        talk: Talk,
        chair_role: StaffRole,
    ) -> None:
        """The role choices on a talk exclude the roles of every other event."""
        other_event = Event.objects.create(slug="second", name="Second")
        foreign = StaffRole.objects.create(event=other_event, name="Foreign Role")
        TalkRoleSlots.objects.create(talk=talk, role=chair_role, slots=2)
        client.force_login(admin_user)

        response = client.get(reverse("admin:talks_talk_change", args=[talk.pk]))

        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert f'<option value="{chair_role.pk}" selected>Session Chair</option>' in content
        assert foreign.name not in content

    def test_add_page_renders(self, client: Client, admin_user: CustomUser) -> None:
        """Without a talk yet there is no event to scope by, and the page still loads."""
        client.force_login(admin_user)

        response = client.get(reverse("admin:talks_talk_add"))

        assert response.status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestStaffingAdminPages:
    """The role and assignment lists load, and assignments cannot be added by hand."""

    def test_role_list(self, client: Client, admin_user: CustomUser, chair_role: StaffRole) -> None:
        """The role list shows roles across events."""
        client.force_login(admin_user)

        response = client.get(reverse("admin:staffing_staffrole_changelist"))

        assert response.status_code == HTTPStatus.OK
        assert b"Session Chair" in response.content

    def test_assignment_list_and_no_add(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """Assignments are listed, but only the grid, which checks double bookings, makes them."""
        put(moderator, talk)
        client.force_login(admin_user)

        listing = client.get(reverse("admin:staffing_assignment_changelist"))
        add = client.get(reverse("admin:staffing_assignment_add"))

        assert listing.status_code == HTTPStatus.OK
        assert b"mod@example.com" in listing.content
        assert add.status_code == HTTPStatus.FORBIDDEN

    def test_assignment_page_lists_no_accounts_and_ignores_forged_values(
        self,
        client: Client,
        moderator: CustomUser,
        regular_user: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """The right to change assignments shows no other addresses and invents no check-in."""
        assignment = put(moderator, talk)
        staff = CustomUser.objects.create_user(email="desk@example.com", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="change_assignment"))
        client.force_login(staff)
        url = reverse("admin:staffing_assignment_change", args=[assignment.pk])

        page = client.get(url)
        saved = client.post(
            url,
            {
                "locked": "on",
                "checked_in_by": regular_user.pk,
                "checked_in_at_0": "2099-04-14",
                "checked_in_at_1": "09:00:00",
                "reminder_sent_at_0": "2099-04-14",
                "reminder_sent_at_1": "09:00:00",
            },
        )

        assert page.status_code == HTTPStatus.OK
        assert regular_user.email not in page.content.decode()
        assert saved.status_code == HTTPStatus.FOUND
        assignment.refresh_from_db()
        assert assignment.locked
        assert assignment.checked_in_by is None
        assert assignment.checked_in_at is None
        assert assignment.reminder_sent_at is None

    @pytest.mark.parametrize("page", ["change", "changelist"])
    def test_locking_keeps_what_was_stored_meanwhile(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
        monkeypatch: pytest.MonkeyPatch,
        page: str,
    ) -> None:
        """A check-in and a reminder survive, even between reading the row and writing it."""
        assignment = put(moderator, talk)
        client.force_login(admin_user)
        now = timezone.now()
        save_form = AssignmentAdmin.save_form

        def check_in_first(*args: Any, **kwargs: Any) -> Any:
            Assignment.objects.update(
                checked_in_at=now, checked_in_by=admin_user, reminder_sent_at=now
            )
            return save_form(*args, **kwargs)

        monkeypatch.setattr(AssignmentAdmin, "save_form", check_in_first)
        if page == "change":
            url = reverse("admin:staffing_assignment_change", args=[assignment.pk])
            data = {"locked": "on"}
        else:
            url = reverse("admin:staffing_assignment_changelist")
            data = {
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "1",
                "form-0-id": str(assignment.pk),
                "form-0-locked": "on",
                "_save": "Save",
            }
        response = client.post(url, data)

        assert response.status_code == HTTPStatus.FOUND
        assignment.refresh_from_db()
        assert assignment.locked
        assert (assignment.checked_in_at, assignment.checked_in_by) == (now, admin_user)
        assert assignment.reminder_sent_at == now


@pytest.mark.django_db
def test_volunteer_profile_admin_pages(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    talk: Talk,
) -> None:
    """The profile list and a profile with a request both load."""
    preferences.note_declined(moderator, Duty(talk))
    profile = VolunteerProfile.objects.get(user=moderator)
    client.force_login(admin_user)

    listing = client.get(reverse("admin:staffing_volunteerprofile_changelist"))
    detail = client.get(reverse("admin:staffing_volunteerprofile_change", args=[profile.pk]))

    assert listing.status_code == HTTPStatus.OK
    assert b"mod@example.com" in listing.content
    assert detail.status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestShiftGenerator:
    """A station's page creates a day of shifts in one go."""

    def test_station_page_links_to_the_generator(
        self,
        client: Client,
        admin_user: CustomUser,
        station: Station,
    ) -> None:
        """The link appears once the station exists; the add page explains why it is missing."""
        client.force_login(admin_user)

        change = client.get(reverse("admin:staffing_station_change", args=[station.pk]))
        add = client.get(reverse("admin:staffing_station_add"))

        assert (
            reverse("admin:staffing_station_generate", args=[station.pk]).encode() in change.content
        )
        assert b"Save the station first" in add.content

    def test_generates_blocks_with_their_people(
        self,
        client: Client,
        admin_user: CustomUser,
        station: Station,
        badge_role: StaffRole,
    ) -> None:
        """08:00 to 18:00 in three-hour blocks is four shifts, the last one shorter."""
        questions = StaffRole.objects.create(
            event=station.event,
            name="Questions",
            scope=StaffRole.Scope.SHIFTS,
        )
        client.force_login(admin_user)
        url = reverse("admin:staffing_station_generate", args=[station.pk])

        page = client.get(url)
        response = client.post(
            url,
            {
                "date": "2099-05-04",
                "start": "08:00",
                "end": "18:00",
                "block_minutes": "180",
                f"role_{badge_role.pk}": "2",
                f"role_{questions.pk}": "0",
            },
            follow=True,
        )

        assert b"People as Badge check" in page.content
        assert b"4 shifts created." in response.content
        lengths = [
            (s.end - s.start).total_seconds() / 3600 for s in Shift.objects.order_by("start")
        ]
        assert lengths == [3, 3, 3, 1]
        assert set(ShiftRoleSlots.objects.values_list("role__name", "slots")) == {
            ("Badge check", 2)
        }

    def test_a_second_submit_does_not_create_the_shifts_again(
        self,
        client: Client,
        admin_user: CustomUser,
        station: Station,
        badge_role: StaffRole,
    ) -> None:
        """A double-clicked submit creates only the missing shifts and says the rest existed."""
        client.force_login(admin_user)
        url = reverse("admin:staffing_station_generate", args=[station.pk])
        data = {
            "date": "2099-05-04",
            "start": "08:00",
            "end": "12:00",
            "block_minutes": "120",
            f"role_{badge_role.pk}": "1",
        }

        client.post(url, data)
        second = client.post(url, {**data, "end": "14:00"}, follow=True)

        starts = Shift.objects.filter(station=station).values_list("start__hour", flat=True)
        assert sorted(starts) == [8, 10, 12]
        assert ShiftRoleSlots.objects.count() == len(starts)
        assert b"1 shifts created." in second.content
        assert b"2 shifts already existed and were left as they are." in second.content

    def test_refuses_a_bad_form(
        self,
        client: Client,
        admin_user: CustomUser,
        station: Station,
        badge_role: StaffRole,
    ) -> None:
        """An end before the start, or nobody needed in any role, creates nothing."""
        client.force_login(admin_user)
        url = reverse("admin:staffing_station_generate", args=[station.pk])
        base = {"date": "2099-05-04", "block_minutes": "60", f"role_{badge_role.pk}": "1"}

        backwards = client.post(url, {**base, "start": "12:00", "end": "10:00"})
        nobody = client.post(
            url, {**base, "start": "08:00", "end": "10:00", f"role_{badge_role.pk}": "0"}
        )

        assert b"The end must be after the start." in backwards.content
        assert b"needs at least one person" in nobody.content
        assert not Shift.objects.exists()

    def test_event_without_shift_roles_is_told_how_to_add_one(
        self,
        client: Client,
        admin_user: CustomUser,
        station: Station,
    ) -> None:
        """Without a shift role there is nothing to staff, and the page says what to do."""
        client.force_login(admin_user)

        page = client.get(reverse("admin:staffing_station_generate", args=[station.pk]))

        assert b"This event has no shift roles yet." in page.content

    def test_staff_without_permission_is_sent_back(
        self,
        client: Client,
        moderator: CustomUser,
        station: Station,
    ) -> None:
        """Staff status opens the admin, but not this page without the right to change stations."""
        client.force_login(moderator)

        response = client.get(reverse("admin:staffing_station_generate", args=[station.pk]))

        assert response.status_code == HTTPStatus.FOUND
        assert not Shift.objects.exists()

    def test_shift_page_offers_only_shift_roles_of_its_event(
        self,
        client: Client,
        admin_user: CustomUser,
        make_shift: ShiftFactory,
        badge_role: StaffRole,
    ) -> None:
        """Talk roles and other events' roles are not offered for a shift."""
        shift = make_shift()
        other = Event.objects.create(slug="other", name="Other")
        StaffRole.objects.create(event=other, name="Foreign desk", scope=StaffRole.Scope.SHIFTS)
        client.force_login(admin_user)

        page = client.get(reverse("admin:staffing_shift_change", args=[shift.pk]))
        add = client.get(reverse("admin:staffing_shift_add"))

        content = page.content.decode()
        assert f'<option value="{badge_role.pk}" selected>Badge check</option>' in content
        assert "Foreign desk" not in content
        assert "Session Chair" not in content
        assert add.status_code == HTTPStatus.OK


@pytest.mark.django_db
def test_generator_needs_the_right_to_add_shifts(
    client: Client,
    station: Station,
) -> None:
    """Being allowed to edit stations is not enough to create shifts."""
    editor = CustomUser.objects.create_user(email="editor@example.com", is_staff=True)
    editor.user_permissions.add(Permission.objects.get(codename="change_station"))
    client.force_login(editor)
    url = reverse("admin:staffing_station_generate", args=[station.pk])

    refused = client.get(url)
    editor.user_permissions.add(Permission.objects.get(codename="add_shift"))
    allowed = client.get(url)

    assert refused.status_code == HTTPStatus.FOUND
    assert allowed.status_code == HTTPStatus.OK
