"""
The talk list's poll answers 204 while nothing it shows has changed, and renders otherwise.

Each test loads the list, reads the fingerprint the page carries, changes one thing the list shows,
and polls with the old fingerprint. A change that does not reach the fingerprint would leave a
reader looking at a stale list until they reload, so every source of change gets its own test.
"""

import re
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
import time_machine
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.models import ROOM_CAPACITY_STATUS_TTL, TIMING_MARGIN, Room, Speaker, Streaming, Talk
from talks.models_rating import Rating, SavedTalk
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test.client import Client

_FINGERPRINT = re.compile(r'name="fp"\s+value="([0-9a-f]+)"')
_HTMX = {"HX-Request": "true"}


@pytest.fixture
def event() -> Event:
    """Return a public event, so an anonymous reader sees its list too."""
    return Event.objects.create(name="Event", slug="event", year=2099, visibility="public")


@pytest.fixture
def room(event: Event) -> Room:
    """Return a room of the event."""
    return Room.objects.create(name="Hall", event=event)


@pytest.fixture
def talk(event: Event, room: Room) -> Talk:
    """Return a talk an hour from now, so its badge says upcoming."""
    start = timezone.now() + timedelta(hours=1)
    return baker.make(Talk, title="A talk", event=event, room=room, start_time=start)


@pytest.fixture
def member(event: Event) -> CustomUser:
    """Return a reader with access to the event."""
    user = baker.make(CustomUser, email="member@example.com")
    user.events.add(event)
    return user


def _fingerprint(client: Client, event: Event) -> str:
    """Load the list as a reader would and return the fingerprint it carries."""
    response = client.get(reverse("talk_list"), {"event": event.pk})
    match = _FINGERPRINT.search(response.content.decode())
    assert match, "the list does not carry a fingerprint"
    return match[1]


def _poll(client: Client, event: Event, fingerprint: str) -> int:
    """Poll the list the way the page's timer does, and return the status code."""
    response = client.get(
        reverse("talk_list"), {"event": event.pk, "fp": fingerprint}, headers=_HTMX
    )
    return response.status_code


@pytest.mark.django_db
class TestAnUnchangedListIsNotRendered:
    """A poll whose list has not changed gets 204 and nothing else."""

    def test_a_poll_with_the_current_fingerprint_gets_no_content(
        self, client: Client, member: CustomUser, event: Event, talk: Talk
    ) -> None:
        """The poll right after the page load finds nothing new."""
        client.force_login(member)

        assert _poll(client, event, _fingerprint(client, event)) == HTTPStatus.NO_CONTENT

    def test_an_anonymous_reader_gets_the_same_saving(
        self, client: Client, event: Event, talk: Talk
    ) -> None:
        """Without an account the list still skips an unchanged render."""
        assert _poll(client, event, _fingerprint(client, event)) == HTTPStatus.NO_CONTENT

    def test_a_full_page_load_ignores_the_fingerprint(
        self, client: Client, member: CustomUser, event: Event, talk: Talk
    ) -> None:
        """Only an htmx fragment request may get the empty answer; a browser needs a page."""
        client.force_login(member)
        fingerprint = _fingerprint(client, event)

        response = client.get(reverse("talk_list"), {"event": event.pk, "fp": fingerprint})

        assert response.status_code == HTTPStatus.OK

    def test_an_unknown_fingerprint_renders(
        self, client: Client, member: CustomUser, event: Event, talk: Talk
    ) -> None:
        """A fingerprint from an older page, or a made-up one, gets the list."""
        client.force_login(member)

        assert _poll(client, event, "0" * 32) == HTTPStatus.OK


@pytest.mark.django_db
class TestEveryChangeTheListShowsRendersIt:
    """Each kind of change the list shows makes the old fingerprint stale."""

    @pytest.fixture(autouse=True)
    def _logged_in(self, client: Client, member: CustomUser) -> None:
        """Poll as a member, who sees the recordings and the bookmark stars."""
        client.force_login(member)

    def test_an_edited_talk(self, client: Client, event: Event, talk: Talk) -> None:
        """A talk changed in the admin or by the Pretalx import."""
        fingerprint = _fingerprint(client, event)
        talk.title = "A better title"
        talk.save()

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_new_talk(self, client: Client, event: Event, room: Room, talk: Talk) -> None:
        """A talk added to the event."""
        fingerprint = _fingerprint(client, event)
        baker.make(Talk, event=event, room=room, start_time=talk.start_time + timedelta(hours=2))

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_removed_talk(self, client: Client, event: Event, room: Room, talk: Talk) -> None:
        """A talk deleted: the last-change time alone would not show it."""
        other = baker.make(Talk, event=event, room=room, start_time=talk.start_time + timedelta(1))
        fingerprint = _fingerprint(client, event)
        other.delete()

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_talk_that_has_started(self, client: Client, event: Event, talk: Talk) -> None:
        """
        The live badge: nothing in the database changes, only the clock.

        The badge turns live a few minutes before the start (``TIMING_MARGIN``), so that is when the
        list has to change too, not at the start itself.
        """
        fingerprint = _fingerprint(client, event)

        with time_machine.travel(talk.start_time - TIMING_MARGIN + timedelta(seconds=30)):
            assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_talk_that_has_ended(self, client: Client, event: Event, talk: Talk) -> None:
        """The badge turns to completed a few minutes after the end, again by TIMING_MARGIN."""
        assert talk.end_time is not None
        with time_machine.travel(talk.end_time):
            fingerprint = _fingerprint(client, event)

        with time_machine.travel(talk.end_time + TIMING_MARGIN + timedelta(seconds=30)):
            assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_renamed_speaker(self, client: Client, event: Event, talk: Talk) -> None:
        """The Pretalx import renames a speaker with an upsert that never saves the talk."""
        speaker = baker.make(Speaker, name="Old Name")
        talk.speakers.add(speaker)
        fingerprint = _fingerprint(client, event)
        Speaker.objects.filter(pk=speaker.pk).update(name="New Name")

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_speaker_added_to_a_talk(self, client: Client, event: Event, talk: Talk) -> None:
        """A change to the speaker links alone, as the import's M2M update makes it."""
        fingerprint = _fingerprint(client, event)
        talk.speakers.add(baker.make(Speaker))

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_renamed_room(self, client: Client, event: Event, room: Room, talk: Talk) -> None:
        """The import renames a room in place, leaving the talk row as it was."""
        fingerprint = _fingerprint(client, event)
        Room.objects.filter(pk=room.pk).update(name="Renamed Hall")

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_new_rating(self, client: Client, event: Event, talk: Talk) -> None:
        """The rating summary on the card."""
        fingerprint = _fingerprint(client, event)
        baker.make(Rating, talk=talk, score=5)

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_new_recording_for_the_room(
        self, client: Client, event: Event, room: Room, talk: Talk
    ) -> None:
        """A room recording is what gives a talk its video link."""
        fingerprint = _fingerprint(client, event)
        Streaming.objects.create(
            room=room,
            start_time=talk.start_time,
            end_time=talk.start_time + timedelta(hours=8),
            video_link="https://vimeo.com/123",
        )

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_change_to_the_event(self, client: Client, event: Event, talk: Talk) -> None:
        """Visibility decides whether recordings show, so the event's settings count too."""
        fingerprint = _fingerprint(client, event)
        event.visibility = Event.Visibility.SCHEDULE_ONLY
        event.save()

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_talk_the_reader_saved(
        self, client: Client, member: CustomUser, event: Event, talk: Talk
    ) -> None:
        """Saved in another tab: this tab's bookmark star has to follow."""
        fingerprint = _fingerprint(client, event)
        SavedTalk.objects.create(user=member, talk=talk)

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_talk_the_reader_is_going_to(
        self, client: Client, member: CustomUser, event: Event, talk: Talk
    ) -> None:
        """Marked in another tab: the bookmark was there already, only the mark is new."""
        saved = SavedTalk.objects.create(user=member, talk=talk)
        fingerprint = _fingerprint(client, event)
        saved.going = True
        saved.save()

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_a_clash_with_a_talk_of_another_event(
        self, client: Client, member: CustomUser, event: Event, talk: Talk
    ) -> None:
        """The banner names a talk the list does not show, so a new title there counts too."""
        elsewhere = Event.objects.create(
            name="Elsewhere", slug="elsewhere", visibility=Event.Visibility.PUBLIC
        )
        other = baker.make(
            Talk, event=elsewhere, start_time=talk.start_time, duration=timedelta(minutes=30)
        )
        for each in (talk, other):
            SavedTalk.objects.create(user=member, talk=each, going=True)
        fingerprint = _fingerprint(client, event)
        other.title = "Renamed elsewhere"
        other.save()

        assert _poll(client, event, fingerprint) == HTTPStatus.OK

    def test_another_filter(self, client: Client, event: Event, room: Room, talk: Talk) -> None:
        """Another filter is another list, whatever the fingerprint says."""
        fingerprint = _fingerprint(client, event)

        response = client.get(
            reverse("talk_list"),
            {"event": event.pk, "room": room.pk, "fp": fingerprint},
            headers=_HTMX,
        )

        assert response.status_code == HTTPStatus.OK

    def test_room_capacity_change_and_ttl_expiry_bust_fingerprint(
        self,
        client: Client,
        event: Event,
        room: Room,
        talk: Talk,
    ) -> None:
        """Marking a room full and letting the flag expire both invalidate the 204 fingerprint."""
        t0 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
        with time_machine.travel(t0, tick=False):
            fp_open = _fingerprint(client, event)

            room.capacity_status = Room.CapacityStatus.FULL
            room.capacity_status_updated_at = t0
            room.save(update_fields=["capacity_status", "capacity_status_updated_at"])

            assert _poll(client, event, fp_open) == HTTPStatus.OK
            fp_full = _fingerprint(client, event)
            assert fp_full != fp_open

        with time_machine.travel(t0 + ROOM_CAPACITY_STATUS_TTL + timedelta(seconds=1), tick=False):
            assert _poll(client, event, fp_full) == HTTPStatus.OK


@pytest.mark.django_db
def test_two_readers_do_not_share_a_fingerprint(
    client: Client, member: CustomUser, event: Event, talk: Talk
) -> None:
    """A fingerprint names one viewer's list: their saves and their access differ from others'."""
    client.force_login(member)
    mine = _fingerprint(client, event)
    client.logout()

    assert _fingerprint(client, event) != mine
