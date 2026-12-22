"""Tests for the organizer on-site check-in board (next 60 minutes)."""

from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing.models import Assignment, Shift, ShiftRoleSlots, StaffRole, Station, SwapOffer
from staffing.swaps import accept_swap
from talks.models import Room, Talk
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test.client import Client

    from staffing.tests._helpers import TalkFactory


@pytest.mark.django_db
class TestOnSiteCheckInBoard:
    """Organizers see live/upcoming duties within 60 minutes and toggle volunteer check-in."""

    def test_board_filters_to_next_60_minutes_and_counts_slots(self, client: Client) -> None:
        """Running and within-60-min duties appear; ended and far-future ones stay off the board."""
        event = Event.objects.create(name="Live Conf", slug="live-conf-checkin", year=2099)
        talk_role = StaffRole.objects.get(event=event)
        shift_role = StaffRole.objects.create(
            event=event,
            name="Reception",
            scope=StaffRole.Scope.SHIFTS,
        )
        room = Room.objects.create(event=event, name="Main Hall")
        station = Station.objects.create(event=event, name="Desk 1")

        now = timezone.now()
        live_talk = baker.make(
            Talk,
            event=event,
            room=room,
            title="Live Keynote",
            start_time=now - timedelta(minutes=10),
            duration=timedelta(minutes=45),
        )
        soon_shift = Shift.objects.create(
            station=station,
            start=now + timedelta(minutes=25),
            end=now + timedelta(minutes=85),
        )
        ShiftRoleSlots.objects.create(shift=soon_shift, role=shift_role, slots=1)

        # Should NOT appear on the default 60-minute board.
        baker.make(
            Talk,
            event=event,
            room=room,
            title="Ended Talk",
            start_time=now - timedelta(hours=2),
            duration=timedelta(minutes=30),
        )
        baker.make(
            Talk,
            event=event,
            room=room,
            title="Later Talk",
            start_time=now + timedelta(hours=3),
            duration=timedelta(minutes=30),
        )

        admin = baker.make(CustomUser, email="org@example.com", is_superuser=True)
        admin.staff_events.add(event)
        vol = baker.make(CustomUser, email="vol-ci@example.com", display_name="Valerie")
        vol.staff_events.add(event)
        assignment = Assignment.objects.create(talk=live_talk, role=talk_role, user=vol)

        client.force_login(admin)
        resp = client.get(f"{reverse('staffing_checkin')}?event={event.pk}")
        assert resp.status_code == HTTPStatus.OK
        html = resp.content.decode()
        assert "Live Keynote" in html
        assert "Desk 1" in html
        assert "Ended Talk" not in html
        assert "Later Talk" not in html
        assert resp.context["total_slots"] == 2  # noqa: PLR2004
        assert resp.context["waiting_count"] == 1
        assert resp.context["open_count"] == 1
        assert resp.context["checked_in_count"] == 0

        # Toggle check-in on via HTMX.
        htmx_resp = client.post(
            reverse("staffing_checkin_toggle", kwargs={"assignment_id": assignment.pk}),
            {"minutes": "60", "checked": "1"},
            headers={"HX-Request": "true"},
        )
        assert htmx_resp.status_code == HTTPStatus.OK
        assignment.refresh_from_db()
        assert assignment.checked_in_at is not None
        assert assignment.checked_in_by_id == admin.pk
        assert htmx_resp.context["checked_in_count"] == 1
        assert htmx_resp.context["waiting_count"] == 0

        # Toggle check-in back off via plain POST.
        plain_resp = client.post(
            reverse("staffing_checkin_toggle", kwargs={"assignment_id": assignment.pk}),
            {"minutes": "60", "checked": "0"},
        )
        assert plain_resp.status_code == HTTPStatus.FOUND
        refreshed = Assignment.objects.get(pk=assignment.pk)
        assert refreshed.checked_in_at is None
        assert refreshed.checked_in_by_id is None

    def test_a_repeated_check_in_keeps_the_volunteer_checked_in(self, client: Client) -> None:
        """Two organizers (or a double click) checking in one person must not undo each other."""
        event = Event.objects.create(name="Twice Conf", slug="twice-conf-ci", year=2099)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Room T")
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=timezone.now() + timedelta(minutes=10),
            duration=timedelta(minutes=30),
        )
        first = baker.make(CustomUser, email="first-org@example.com", is_superuser=True)
        second = baker.make(CustomUser, email="second-org@example.com", is_superuser=True)
        vol = baker.make(CustomUser, email="vol-twice@example.com")
        vol.staff_events.add(event)
        assignment = Assignment.objects.create(talk=talk, role=role, user=vol)
        url = reverse("staffing_checkin_toggle", kwargs={"assignment_id": assignment.pk})

        client.force_login(first)
        client.post(url, {"minutes": "60", "checked": "1"})
        checked_at = Assignment.objects.get(pk=assignment.pk).checked_in_at
        client.force_login(second)
        client.post(url, {"minutes": "60", "checked": "1"})

        refreshed = Assignment.objects.get(pk=assignment.pk)
        assert refreshed.checked_in_at == checked_at
        assert refreshed.checked_in_by_id == first.pk

    def test_a_post_without_the_wanted_state_is_refused(self, client: Client) -> None:
        """A request that does not say which state it wants changes nothing."""
        event = Event.objects.create(name="Bare Conf", slug="bare-conf-ci", year=2099)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Room B")
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=timezone.now() + timedelta(minutes=10),
            duration=timedelta(minutes=30),
        )
        admin = baker.make(CustomUser, email="bare-org@example.com", is_superuser=True)
        vol = baker.make(CustomUser, email="vol-bare@example.com")
        vol.staff_events.add(event)
        assignment = Assignment.objects.create(talk=talk, role=role, user=vol)

        client.force_login(admin)
        resp = client.post(
            reverse("staffing_checkin_toggle", kwargs={"assignment_id": assignment.pk}),
            {"minutes": "60"},
        )

        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert Assignment.objects.get(pk=assignment.pk).checked_in_at is None

    def test_access_restricted_to_staffing_admins_only(self, client: Client) -> None:
        """Regular volunteers and attendees get 403 on both board and toggle endpoints."""
        event = Event.objects.create(name="Guard Conf", slug="guard-conf-ci", year=2099)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Room 1")
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=timezone.now() + timedelta(minutes=15),
        )
        vol = baker.make(CustomUser, email="vol-only@example.com")
        vol.staff_events.add(event)
        assignment = Assignment.objects.create(talk=talk, role=role, user=vol)

        client.force_login(vol)
        assert client.get(reverse("staffing_checkin")).status_code == HTTPStatus.FORBIDDEN
        assert (
            client.post(
                reverse("staffing_checkin_toggle", kwargs={"assignment_id": assignment.pk}),
            ).status_code
            == HTTPStatus.FORBIDDEN
        )

    def test_someone_beyond_the_slot_count_can_be_checked_in(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """A person left over after the slot count was lowered is listed, not only counted."""
        talk = make_talk()
        talk.start_time = timezone.now() + timedelta(minutes=10)
        talk.save()
        extra = put(moderator, talk, slot_index=1)

        client.force_login(admin_user)
        resp = client.get(f"{reverse('staffing_checkin')}?event={talk.event_id}")

        assert resp.context["waiting_count"] == 1
        toggle = reverse("staffing_checkin_toggle", kwargs={"assignment_id": extra.pk})
        assert toggle in resp.content.decode()

    def test_swap_clears_checkin_status(self) -> None:
        """Transferring an already checked-in assignment via swap resets check-in fields."""
        event = Event.objects.create(name="Swap CI", slug="swap-ci", year=2099)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Hall S")
        now = timezone.now()
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=now + timedelta(minutes=20),
            duration=timedelta(minutes=30),
        )
        admin = baker.make(CustomUser, email="admin-ci@example.com", is_superuser=True)
        alice = baker.make(CustomUser, email="alice-ci@example.com")
        bob = baker.make(CustomUser, email="bob-ci@example.com")
        alice.staff_events.add(event)
        bob.staff_events.add(event)

        assignment = Assignment.objects.create(
            talk=talk,
            role=role,
            user=alice,
            checked_in_at=now,
            checked_in_by=admin,
        )
        offer = SwapOffer.objects.create(assignment=assignment, offered_by=alice)
        assert accept_swap(bob, offer).error is None

        assignment.refresh_from_db()
        assert assignment.user_id == bob.pk
        assert assignment.checked_in_at is None
        assert assignment.checked_in_by_id is None

    def test_active_tab_and_lookahead_pill_use_styled_aria_current_page(
        self,
        client: Client,
    ) -> None:
        """Both staffing page tabs and check-in lookahead pills use aria-current="page"."""
        event = Event.objects.create(name="Pill Conf", slug="pill-conf", year=2099)
        admin = baker.make(CustomUser, email="pill-admin@example.com", is_superuser=True)
        client.force_login(admin)
        response = client.get(reverse("staffing_checkin"), {"event": event.pk, "minutes": "30"})
        assert response.status_code == HTTPStatus.OK
        html = response.content.decode()
        assert f"?event={event.pk}&amp;minutes=30" in html
        assert 'aria-current="page"' in html
        assert 'aria-current="date"' not in html

        css = (settings.BASE_DIR / "assets" / "css" / "input.css").read_text(encoding="utf-8")
        assert '.day-pill[aria-current="page"]' in css
        assert 'hx-trigger="every 30s, poll-now"' in html
        assert "data-poll-when-visible" in html

    def test_checkin_board_no_n_plus_one(self, client: Client) -> None:
        """Check-in board stays O(1) in SQL queries as duties and assignments grow."""
        event = Event.objects.create(name="Perf CI", slug="perf-ci", year=2099)
        role = StaffRole.objects.get(event=event)
        admin = baker.make(CustomUser, email="perf-admin@example.com", is_superuser=True)
        now = timezone.now()
        for idx in range(5):
            room = Room.objects.create(event=event, name=f"Hall {idx}")
            talk = baker.make(
                Talk,
                event=event,
                room=room,
                title=f"Live Talk {idx}",
                start_time=now + timedelta(minutes=10 + idx),
                duration=timedelta(minutes=30),
            )
            vol = baker.make(CustomUser, email=f"vol-ci-{idx}@example.com")
            vol.staff_events.add(event)
            Assignment.objects.create(talk=talk, role=role, user=vol)

        client.force_login(admin)
        with assert_no_n_plus_one():
            response = client.get(reverse("staffing_checkin"), {"event": event.pk})
        assert response.status_code == HTTPStatus.OK
