"""Tests for the iCalendar (.ics) downloads of one talk and of the talks a user is going to."""

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from icalendar import Calendar
from model_bakery import baker

from events.models import Event
from talks.models import FAR_FUTURE, Room, Speaker, Talk
from talks.models_rating import SavedTalk
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from django.test.client import Client


@pytest.fixture
def public_event() -> Event:
    """Return a public event."""
    return Event.objects.create(
        name="PyCon DE 2026",
        slug="pycon-de-2026",
        year=2026,
        visibility=Event.Visibility.PUBLIC,
    )


@pytest.fixture
def hidden_event() -> Event:
    """Return a ticket-gated hidden event."""
    return Event.objects.create(
        name="Private Conf 2026",
        slug="private-conf-2026",
        year=2026,
        visibility=Event.Visibility.HIDDEN,
    )


@pytest.mark.django_db
class TestTalkIcalDownload:
    """Single-talk .ics download respects access control and emits valid RFC 5545 output."""

    def test_downloads_valid_ics_for_public_scheduled_talk(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """A public scheduled talk downloads as a valid .ics with room, speakers, and UTC times."""
        room = Room.objects.create(event=public_event, name="Track A")
        speaker = Speaker.objects.create(name="Grace Hopper", pretalx_id="GRACE1")
        start = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
        talk = baker.make(
            Talk,
            event=public_event,
            room=room,
            title="Compilers in Practice",
            abstract="How compilers actually work.",
            track="Python Core",
            start_time=start,
            duration=timedelta(minutes=45),
        )
        talk.speakers.add(speaker)

        response = client.get(reverse("talk_ical", kwargs={"pk": talk.pk}))

        assert response.status_code == HTTPStatus.OK
        assert response["Content-Type"] == "text/calendar; charset=utf-8"
        assert f'filename="talk-{talk.pk}.ics"' in response["Content-Disposition"]

        cal = Calendar.from_ical(response.content)
        events = list(cal.walk("VEVENT"))
        assert len(events) == 1
        vevent = events[0]
        assert str(vevent["SUMMARY"]) == "Compilers in Practice"
        assert str(vevent["LOCATION"]) == "Track A"
        assert vevent.decoded("DTSTART") == start
        assert vevent.decoded("DTEND") == start + timedelta(minutes=45)
        assert "Grace Hopper" in str(vevent["DESCRIPTION"])
        assert "How compilers actually work." in str(vevent["DESCRIPTION"])

    def test_unscheduled_talk_returns_404(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """An unscheduled talk has no real time slot and cannot be exported."""
        talk = baker.make(Talk, event=public_event, start_time=FAR_FUTURE)

        response = client.get(reverse("talk_ical", kwargs={"pk": talk.pk}))
        assert response.status_code == HTTPStatus.NOT_FOUND

        # Detail page omits the calendar button for an unscheduled talk.
        detail_html = client.get(reverse("talk_detail", kwargs={"pk": talk.pk})).content.decode()
        assert "Add to Calendar (.ics)" not in detail_html

    def test_hidden_event_enforces_access_control(
        self,
        client: Client,
        hidden_event: Event,
    ) -> None:
        """Anonymous gets login redirect, outsider gets 404, member gets the .ics file."""
        start = datetime(2026, 4, 15, 11, 0, tzinfo=UTC)
        talk = baker.make(Talk, event=hidden_event, title="Secret Talk", start_time=start)
        url = reverse("talk_ical", kwargs={"pk": talk.pk})

        anon = client.get(url)
        assert anon.status_code == HTTPStatus.FOUND
        assert "/accounts/login/" in anon["Location"]

        outsider = baker.make(CustomUser, email="outsider@example.com")
        client.force_login(outsider)
        assert client.get(url).status_code == HTTPStatus.NOT_FOUND

        member = baker.make(CustomUser, email="member@example.com")
        member.events.add(hidden_event)
        client.force_login(member)
        assert client.get(url).status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestSavedTalksIcalDownload:
    """The .ics holds only the scheduled, accessible talks the viewer is going to."""

    def test_exports_only_scheduled_talks_the_user_is_going_to(
        self,
        client: Client,
        public_event: Event,
        hidden_event: Event,
    ) -> None:
        """Bookmarks, unscheduled and other people's talks stay out; ?event= narrows further."""
        user = baker.make(CustomUser, email="saver@example.com")
        user.events.add(public_event, hidden_event)
        other_user = baker.make(CustomUser, email="other@example.com")
        other_user.events.add(public_event)

        start = datetime(2026, 4, 16, 9, 0, tzinfo=UTC)
        going_pub = baker.make(Talk, event=public_event, title="Going Public", start_time=start)
        going_hid = baker.make(
            Talk, event=hidden_event, title="Going Hidden", start_time=start + timedelta(hours=1)
        )
        unscheduled = baker.make(
            Talk, event=public_event, title="Unscheduled", start_time=FAR_FUTURE
        )
        others_talk = baker.make(
            Talk, event=public_event, title="Other User Talk", start_time=start + timedelta(hours=2)
        )

        SavedTalk.objects.create(user=user, talk=going_pub, going=True)
        SavedTalk.objects.create(user=user, talk=going_hid, going=True)
        SavedTalk.objects.create(user=user, talk=unscheduled, going=True)
        SavedTalk.objects.create(user=other_user, talk=others_talk, going=True)
        # Only bookmarked, perhaps for the recording, by the user and by someone who is going.
        SavedTalk.objects.create(user=user, talk=others_talk)

        client.force_login(user)

        # The full export has the talks of every event.
        resp = client.get(reverse("saved_talks_ical"))
        assert resp.status_code == HTTPStatus.OK
        assert resp["Cache-Control"] == "private, no-cache"
        summaries = [str(e["SUMMARY"]) for e in Calendar.from_ical(resp.content).walk("VEVENT")]
        assert summaries == ["Going Public", "Going Hidden"]

        # Filtered by event it has only that event's talk.
        filtered = client.get(reverse("saved_talks_ical"), {"event": public_event.pk})
        filtered_summaries = [
            str(e["SUMMARY"]) for e in Calendar.from_ical(filtered.content).walk("VEVENT")
        ]
        assert filtered_summaries == ["Going Public"]

    def test_saved_talks_ical_no_n_plus_one(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """Exporting many talks with rooms and speakers stays O(1) in SQL queries."""
        user = baker.make(CustomUser, email="ical-perf@example.com")
        start = datetime(2026, 4, 16, 9, 0, tzinfo=UTC)
        for idx in range(5):
            room = Room.objects.create(event=public_event, name=f"Room {idx}")
            speaker = Speaker.objects.create(name=f"Speaker {idx}", pretalx_id=f"SPK{idx}")
            talk = baker.make(
                Talk,
                event=public_event,
                room=room,
                title=f"Saved Talk {idx}",
                start_time=start + timedelta(hours=idx),
            )
            talk.speakers.add(speaker)
            SavedTalk.objects.create(user=user, talk=talk, going=True)

        client.force_login(user)
        with assert_no_n_plus_one():
            response = client.get(reverse("saved_talks_ical"))
        assert response.status_code == HTTPStatus.OK
