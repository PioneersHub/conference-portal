"""Tests for the revocable signed volunteer duty iCalendar (.ics) feed."""

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from icalendar import Calendar
from model_bakery import baker

from events.models import Event
from staffing.models import Assignment, Shift, StaffRole, Station, VolunteerCalendarToken
from staffing.views_ical import sign_calendar_token
from talks.models import Room, Speaker, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test.client import Client


@pytest.fixture
def staffed_event() -> Event:
    """Return an active event with its default talk role and a shift role."""
    return Event.objects.create(
        name="PyCon DE 2026",
        slug="pycon-staff-ical",
        year=2026,
        visibility=Event.Visibility.PUBLIC,
    )


@pytest.fixture
def volunteer(staffed_event: Event) -> CustomUser:
    """Return a volunteer assigned to staffed_event."""
    user = baker.make(CustomUser, email="vol@example.com", display_name="Val Volunteer")
    user.staff_events.add(staffed_event)
    return user


@pytest.mark.django_db
class TestVolunteerCalendarFeed:
    """Signed feed serves assigned talk and shift duties, and supports rotation and revocation."""

    def test_create_fetch_rotate_and_revoke_flow(
        self,
        client: Client,
        staffed_event: Event,
        volunteer: CustomUser,
    ) -> None:
        """Full lifecycle: create link, fetch anonymously, rotate invalidates old, revoke stops."""
        talk_role = StaffRole.objects.get(event=staffed_event)
        shift_role = StaffRole.objects.create(
            event=staffed_event,
            name="Reception",
            scope=StaffRole.Scope.SHIFTS,
        )
        room = Room.objects.create(event=staffed_event, name="Hall 1")
        station = Station.objects.create(event=staffed_event, name="Front Desk")

        start = datetime(2026, 4, 15, 9, 0, tzinfo=UTC)
        talk = baker.make(
            Talk,
            event=staffed_event,
            room=room,
            title="Keynote",
            start_time=start,
            duration=timedelta(minutes=45),
        )
        shift = Shift.objects.create(
            station=station,
            start=start + timedelta(hours=2),
            end=start + timedelta(hours=4),
        )

        Assignment.objects.create(talk=talk, role=talk_role, user=volunteer)
        Assignment.objects.create(shift=shift, role=shift_role, user=volunteer)

        # Another volunteer's duty must not appear in our feed.
        other = baker.make(CustomUser, email="other-vol@example.com")
        other.staff_events.add(staffed_event)
        other_talk = baker.make(
            Talk,
            event=staffed_event,
            room=room,
            title="Other Duty",
            start_time=start + timedelta(hours=5),
        )
        Assignment.objects.create(talk=other_talk, role=talk_role, user=other)

        client.force_login(volunteer)

        # Create the token via POST.
        resp = client.post(reverse("staffing_calendar_rotate"))
        assert resp.status_code == HTTPStatus.FOUND
        token_row = VolunteerCalendarToken.objects.get(user=volunteer)
        first_signed = sign_calendar_token(token_row)
        first_url = reverse("staffing_calendar_feed", kwargs={"signed_token": first_signed})

        # The volunteer's own page shows the signed URL.
        assert first_url in client.get(reverse("staffing_mine")).content.decode()

        # Calendar apps poll without cookies: log out and fetch anonymously.
        client.logout()
        feed = client.get(first_url)
        assert feed.status_code == HTTPStatus.OK
        assert feed["Content-Type"] == "text/calendar; charset=utf-8"
        assert feed["Cache-Control"] == "private, no-cache"

        cal = Calendar.from_ical(feed.content)
        events = list(cal.walk("VEVENT"))
        summaries = [str(e["SUMMARY"]) for e in events]
        assert summaries == [f"{talk_role.name}: Keynote", "Reception: Front Desk"]
        locations = [str(e["LOCATION"]) for e in events]
        assert locations == ["Hall 1", "Front Desk"]

        # Rotating invalidates the old link immediately and issues a working new one.
        client.force_login(volunteer)
        client.post(reverse("staffing_calendar_rotate"))
        token_row.refresh_from_db()
        second_signed = sign_calendar_token(token_row)
        second_url = reverse("staffing_calendar_feed", kwargs={"signed_token": second_signed})
        assert second_url != first_url

        client.logout()
        assert client.get(first_url).status_code == HTTPStatus.NOT_FOUND
        assert client.get(second_url).status_code == HTTPStatus.OK

        # Revoking deletes the token and invalidates the current link.
        client.force_login(volunteer)
        client.post(reverse("staffing_calendar_revoke"))
        assert not VolunteerCalendarToken.objects.filter(user=volunteer).exists()

        client.logout()
        assert client.get(second_url).status_code == HTTPStatus.NOT_FOUND

    def test_deactivated_user_and_removed_staff_membership_stop_serving_duties(
        self,
        client: Client,
        staffed_event: Event,
        volunteer: CustomUser,
    ) -> None:
        """Losing staff_events drops that event's duties; deactivation makes the feed 404."""
        role = StaffRole.objects.get(event=staffed_event)
        talk = baker.make(
            Talk,
            event=staffed_event,
            title="Morning Talk",
            start_time=datetime(2026, 4, 15, 9, 0, tzinfo=UTC),
        )
        Assignment.objects.create(talk=talk, role=role, user=volunteer)
        token_row = VolunteerCalendarToken.objects.create(user=volunteer)
        url = reverse(
            "staffing_calendar_feed",
            kwargs={"signed_token": sign_calendar_token(token_row)},
        )

        # Removing event staff membership drops the duty on the next poll.
        volunteer.staff_events.remove(staffed_event)
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK
        assert list(Calendar.from_ical(resp.content).walk("VEVENT")) == []

        # Deactivating the account returns 404.
        volunteer.is_active = False
        volunteer.save(update_fields=["is_active"])
        assert client.get(url).status_code == HTTPStatus.NOT_FOUND

    def test_non_volunteer_cannot_rotate_or_revoke(
        self,
        client: Client,
    ) -> None:
        """An attendee who is not a volunteer gets 403 on rotate and revoke."""
        attendee = baker.make(CustomUser, email="plain@example.com")
        client.force_login(attendee)
        assert client.post(reverse("staffing_calendar_rotate")).status_code == HTTPStatus.FORBIDDEN
        assert client.post(reverse("staffing_calendar_revoke")).status_code == HTTPStatus.FORBIDDEN

    def test_the_feed_query_count_does_not_grow_with_the_talks(
        self,
        client: Client,
        staffed_event: Event,
        volunteer: CustomUser,
    ) -> None:
        """Speaker names of every talk come from one prefetch, not a query per talk."""
        role = StaffRole.objects.get(event=staffed_event)
        room = Room.objects.create(event=staffed_event, name="Hall Q")
        start = datetime(2026, 4, 15, 9, 0, tzinfo=UTC)
        client.force_login(volunteer)
        client.post(reverse("staffing_calendar_rotate"))
        token = VolunteerCalendarToken.objects.get(user=volunteer)
        url = reverse("staffing_calendar_feed", kwargs={"signed_token": sign_calendar_token(token)})
        client.logout()

        def add_talk(number: int) -> None:
            talk = baker.make(
                Talk,
                event=staffed_event,
                room=room,
                title=f"Talk {number}",
                start_time=start + timedelta(hours=number),
                duration=timedelta(minutes=30),
            )
            talk.speakers.add(baker.make(Speaker, name=f"Speaker {number}"))
            Assignment.objects.create(talk=talk, role=role, user=volunteer)

        add_talk(0)
        with CaptureQueriesContext(connection) as one:
            client.get(url)
        for number in range(1, 4):
            add_talk(number)
        with CaptureQueriesContext(connection) as four:
            assert b"Speaker 3" in client.get(url).content

        assert len(four) == len(one)
