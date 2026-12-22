"""
Unit tests for specific methods of the talks app models.

These tests focus on the _enrich_video_link, video_provider, and video_link validation methods of
the Talk model.
"""

from datetime import UTC, datetime, timedelta

import pytest
from django import forms
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.models import FAR_FUTURE, Room, Streaming, Talk, prefetch_streamings
from talks.types import VideoProvider
from users.models import CustomUser


@pytest.mark.django_db
class TestRoomResolveForEvent:
    """Room.resolve_for_event matches by (event, pretalx_id) then (event, name), read-only."""

    def test_matches_by_pretalx_id(self) -> None:
        """The stable id wins even when the stored name differs from the query name."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        room = Room.objects.create(event=event, pretalx_id=4993, name="Old Name")
        found = Room.resolve_for_event(event=event, pretalx_id=4993, name="New Name")
        assert found == room

    def test_falls_back_to_name_when_no_id(self) -> None:
        """A legacy row with no pretalx_id is still found by (event, name)."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        room = Room.objects.create(event=event, name="Main Hall")
        found = Room.resolve_for_event(event=event, pretalx_id=None, name="Main Hall")
        assert found == room

    def test_id_miss_falls_back_to_name(self) -> None:
        """When the id doesn't match any row, fall back to the name lookup."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        room = Room.objects.create(event=event, name="Main Hall")
        found = Room.resolve_for_event(event=event, pretalx_id=777, name="Main Hall")
        assert found == room

    def test_scoped_to_event(self) -> None:
        """A room in another event is never returned."""
        event_a = Event.objects.create(slug="a", name="A", year=2099)
        event_b = Event.objects.create(slug="b", name="B", year=2099)
        Room.objects.create(event=event_a, pretalx_id=1, name="Hall A")
        assert Room.resolve_for_event(event=event_b, pretalx_id=1, name="Hall A") is None

    def test_returns_none_on_miss(self) -> None:
        """No id match and no name match yields None, with no row created."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        assert Room.resolve_for_event(event=event, pretalx_id=9, name="Nope") is None
        assert Room.objects.count() == 0


@pytest.mark.django_db
class TestRoomEventScopedConstraints:
    """Room names/pretalx_ids are unique per event, not globally."""

    def test_same_name_allowed_in_different_events(self) -> None:
        """The same room name can exist under two different events."""
        e1 = Event.objects.create(slug="e1", name="E1", year=2025)
        e2 = Event.objects.create(slug="e2", name="E2", year=2026)
        Room.objects.create(event=e1, name="Main Hall")
        Room.objects.create(event=e2, name="Main Hall")
        events = set(Room.objects.filter(name="Main Hall").values_list("event_id", flat=True))
        assert events == {e1.id, e2.id}

    def test_duplicate_name_within_event_rejected(self) -> None:
        """Two rooms with the same name in one event violate the unique constraint."""
        event = Event.objects.create(slug="e", name="E", year=2025)
        Room.objects.create(event=event, name="Main Hall")
        with pytest.raises(IntegrityError), transaction.atomic():
            Room.objects.create(event=event, name="Main Hall")

    def test_duplicate_pretalx_id_within_event_rejected(self) -> None:
        """Two rooms sharing a non-null pretalx_id in one event are rejected."""
        event = Event.objects.create(slug="e", name="E", year=2025)
        Room.objects.create(event=event, name="A", pretalx_id=10)
        with pytest.raises(IntegrityError), transaction.atomic():
            Room.objects.create(event=event, name="B", pretalx_id=10)

    def test_multiple_null_pretalx_id_allowed_in_event(self) -> None:
        """The partial constraint lets several legacy rooms keep a NULL pretalx_id."""
        event = Event.objects.create(slug="e", name="E", year=2025)
        Room.objects.create(event=event, name="A", pretalx_id=None)
        Room.objects.create(event=event, name="B", pretalx_id=None)
        null_id_names = set(
            Room.objects.filter(event=event, pretalx_id__isnull=True).values_list(
                "name", flat=True
            ),
        )
        assert null_id_names == {"A", "B"}

    def test_same_pretalx_id_allowed_across_events(self) -> None:
        """A Pretalx id is only unique within its event."""
        e1 = Event.objects.create(slug="e1", name="E1", year=2025)
        e2 = Event.objects.create(slug="e2", name="E2", year=2026)
        Room.objects.create(event=e1, name="A", pretalx_id=10)
        Room.objects.create(event=e2, name="A", pretalx_id=10)
        events = set(Room.objects.filter(pretalx_id=10).values_list("event_id", flat=True))
        assert events == {e1.id, e2.id}


@pytest.mark.django_db
class TestTalkModel:
    """Test cases for specific Talk model methods."""

    @pytest.mark.parametrize(
        ("initial_link", "expected_link"),
        [
            (
                "https://youtube.com/watch?v=test",
                "https://youtube.com/watch?v=test&enablejsapi=1",
            ),
            ("https://youtube.com/watch", "https://youtube.com/watch?enablejsapi=1"),
            ("https://vimeo.com/test", "https://vimeo.com/test"),
            ("", ""),
        ],
    )
    def test_enrich_video_link(self, initial_link: str, expected_link: str) -> None:
        """Test the _enrich_video_link method ensures correct query parameters for YouTube."""
        start_time = datetime.now(tz=UTC) + timedelta(days=1)
        talk = baker.prepare(
            Talk,
            event=baker.make(Event),
            video_link=initial_link,
            start_time=start_time,
        )

        with override_settings(SHOW_UPCOMING_TALKS_LINKS=True):
            talk.save()
            assert talk.video_link == expected_link

    @pytest.mark.parametrize(
        ("video_link", "expected_provider"),
        [
            # Full YouTube URLs and short youtu.be links both return "Youtube"
            # so the template only needs one string comparison.
            ("https://youtube.com/watch?v=test", VideoProvider.Youtube.name),
            ("https://youtu.be/test", VideoProvider.Youtube.name),
            ("https://vimeo.com/test", VideoProvider.Vimeo.name),
            ("https://player.vimeo.com/video/1", VideoProvider.Vimeo.name),
            ("", ""),
        ],
    )
    def test_video_provider(self, video_link: str, expected_provider: str) -> None:
        """
        Return the canonical provider name regardless of YouTube URL format.

        No ``videos_unlocked`` and no ``SHOW_UPCOMING_TALKS_LINKS`` override: who hosts a recording
        does not depend on who is asking or on when the talk is scheduled. Needing both to read this
        was the sign it was routed through the viewer gate.
        """
        talk = baker.prepare(Talk, event=baker.make(Event), video_link=video_link)
        talk.save()

        assert talk.video_provider == expected_provider

    @pytest.mark.parametrize(
        "video_link",
        ["https://evil.example/youtube.com", "https://evil.example/vimeo.com/1"],
    )
    def test_video_provider_reads_the_host_not_the_path(self, video_link: str) -> None:
        """A link that only names a provider in its path gets no provider controls."""
        talk = baker.prepare(Talk, event=baker.make(Event), video_link=video_link)

        assert talk.video_provider == ""
        assert talk._enrich_video_link() == video_link

    def test_video_provider_ignores_the_viewer_gate(self) -> None:
        """
        The provider is the same whether or not this viewer may watch.

        ``video_provider`` is a cached_property. While it went through ``get_video_link`` a read
        before the view called ``allow_videos_for`` cached "" for good, so the player rendered
        without its provider-specific controls.
        """
        talk = baker.prepare(
            Talk,
            event=baker.make(Event),
            video_link="https://youtu.be/abcdefghijk",
        )
        talk.save()
        assert talk.videos_unlocked is False

        assert talk.video_provider == VideoProvider.Youtube.name

    @pytest.mark.django_db
    def test_video_provider_falls_back_to_the_streaming(self) -> None:
        """A talk with no link of its own reports the provider of its covering streaming."""
        room = baker.make(Room)
        start = timezone.now()
        talk = baker.make(
            Talk,
            event=baker.make(Event),
            room=room,
            video_link="",
            start_time=start,
            duration=timedelta(minutes=30),
        )
        baker.make(
            Streaming,
            room=room,
            start_time=start - timedelta(minutes=5),
            end_time=start + timedelta(hours=1),
            video_link="https://vimeo.com/12345",
        )

        assert talk.video_provider == VideoProvider.Vimeo.name

    @pytest.mark.parametrize(
        ("video_link", "expected_validation_error"),
        [
            ("http://invalid-video-link.com", True),
            ("https://vimeo.com/testvideo", False),
            ("https://youtube.com/testvideo", False),  # Valid YouTube link
            ("", False),  # Empty link should not raise a validation error
        ],
    )
    def test_video_link_validation(
        self,
        video_link: str,
        *,
        expected_validation_error: bool,
    ) -> None:
        """Reject video links from unknown providers; accept known providers and empty strings."""
        talk = baker.prepare(Talk, event=baker.make(Event), video_link=video_link)
        if expected_validation_error:
            with pytest.raises(ValidationError, match=r"URL must be from a valid video provider\."):
                talk.full_clean()
        else:
            # full_clean() must succeed without raising.
            talk.full_clean()


@pytest.mark.django_db
class TestTalkPartialSaveKeepsDerivedFields:
    """A save naming only some fields still persists the columns derived from them."""

    def test_rescheduling_persists_the_new_end_time(self) -> None:
        """
        Moving a talk updates end_time even when only start_time is in update_fields.

        This is how the Pretalx importer writes a reschedule (``update_talk`` saves just the fields
        that differ), so without this the database kept the old finish time: the detail page printed
        it, and both the "Happening Now" / "Completed" filters and the room overlap check key on
        end_time.
        """
        talk = baker.make(
            Talk,
            event=baker.make(Event),
            start_time=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
        )

        talk.start_time = datetime(2026, 6, 1, 11, 0, tzinfo=UTC)
        talk.save(update_fields=["start_time", "updated_at"])
        talk.refresh_from_db()

        assert talk.end_time == datetime(2026, 6, 1, 11, 30, tzinfo=UTC)

    def test_changing_duration_persists_the_new_end_time(self) -> None:
        """A duration change moves end_time too, on the same partial-save path."""
        talk = baker.make(
            Talk,
            event=baker.make(Event),
            start_time=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
        )

        talk.duration = timedelta(minutes=90)
        talk.save(update_fields=["duration", "updated_at"])
        talk.refresh_from_db()

        assert talk.end_time == datetime(2026, 6, 1, 11, 30, tzinfo=UTC)

    def test_unrelated_partial_save_leaves_end_time_correct(self) -> None:
        """Saving an unrelated field neither breaks end_time nor needs to change it."""
        talk = baker.make(
            Talk,
            event=baker.make(Event),
            title="Before",
            start_time=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
        )

        talk.title = "After"
        talk.save(update_fields=["title", "updated_at"])
        talk.refresh_from_db()

        assert talk.title == "After"
        assert talk.end_time == datetime(2026, 6, 1, 10, 30, tzinfo=UTC)

    def test_partial_save_on_a_stale_copy_keeps_newer_derived_columns(self) -> None:
        """
        A partial save writes back only the derived columns it recomputed, not every one it holds.

        A view may save one field on a talk it loaded moments earlier. If an admin pasted a
        recording link in between, writing all derived columns from that copy would put the old,
        empty link back.
        """
        talk = baker.make(
            Talk,
            event=baker.make(Event),
            title="Before",
            start_time=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
            video_link="",
        )
        stale = Talk.objects.get(pk=talk.pk)
        Talk.objects.filter(pk=talk.pk).update(video_link="https://vimeo.com/123")

        stale.title = "After"
        stale.save(update_fields=["title", "updated_at"])
        talk.refresh_from_db()

        assert talk.title == "After"
        assert talk.video_link == "https://vimeo.com/123"

    def test_empty_update_fields_still_skips_the_write(self) -> None:
        """An empty update_fields keeps Django's documented "do nothing" behaviour."""
        talk = baker.make(
            Talk,
            event=baker.make(Event),
            title="Unchanged",
            start_time=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
        )

        talk.title = "Never written"
        talk.save(update_fields=[])
        talk.refresh_from_db()

        assert talk.title == "Unchanged"


@pytest.mark.django_db
class TestStreamingVideoLinkValidation:
    """The streaming link is held to the same provider allowlist as the talk's own link."""

    @pytest.mark.parametrize(
        ("video_link", "expected_validation_error"),
        [
            ("http://invalid-video-link.com/embed", True),
            ("https://evil.example\\.youtube.com/embed", True),
            ("https://player.vimeo.com/video/12345", False),
            ("https://www.youtube.com/embed/abc", False),
        ],
    )
    def test_streaming_video_link_validation(
        self,
        video_link: str,
        *,
        expected_validation_error: bool,
    ) -> None:
        """
        Reject a streaming link from an unknown provider.

        ``Talk.get_video_link`` falls back to the covering streaming's link, and the result goes
        straight into the detail page's iframe src, so this field is one of the two ways a URL
        reaches that iframe. Validating only ``Talk.video_link`` left the other one open.
        """
        now = timezone.now()
        streaming = baker.prepare(
            Streaming,
            room=baker.make(Room),
            start_time=now,
            end_time=now + timedelta(hours=1),
            video_link=video_link,
        )
        if expected_validation_error:
            with pytest.raises(ValidationError, match=r"URL must be from a valid video provider\."):
                streaming.full_clean()
        else:
            # full_clean() must succeed without raising.
            streaming.full_clean()


@pytest.mark.django_db
class TestTalkRoomConflict:
    """Test has_room_conflict() and clean() prevent overlapping talks in the same room."""

    def test_no_conflict_empty_room(self) -> None:
        """No conflict when no talks exist in the room."""
        room = baker.make(Room)
        now = timezone.now()
        assert not Talk.has_room_conflict(room, now, timedelta(minutes=30))

    def test_no_conflict_sequential_talks(self) -> None:
        """Back-to-back talks do not conflict."""
        room = baker.make(Room)
        now = timezone.now()
        baker.make(Talk, room=room, start_time=now, duration=timedelta(minutes=30))
        assert not Talk.has_room_conflict(
            room,
            now + timedelta(minutes=30),
            timedelta(minutes=30),
        )

    def test_conflict_overlapping_talks(self) -> None:
        """A talk that starts before another ends is a conflict."""
        room = baker.make(Room)
        now = timezone.now()
        baker.make(Talk, room=room, start_time=now, duration=timedelta(minutes=45))
        assert Talk.has_room_conflict(
            room,
            now + timedelta(minutes=30),
            timedelta(minutes=30),
        )

    def test_no_conflict_different_rooms(self) -> None:
        """Overlapping times in different rooms are fine."""
        room_a = baker.make(Room, name="A")
        room_b = baker.make(Room, name="B")
        now = timezone.now()
        baker.make(Talk, room=room_a, start_time=now, duration=timedelta(minutes=45))
        assert not Talk.has_room_conflict(
            room_b,
            now,
            timedelta(minutes=45),
        )

    def test_exclude_pk_allows_self_update(self) -> None:
        """Updating an existing talk should not conflict with itself."""
        room = baker.make(Room)
        now = timezone.now()
        talk = baker.make(Talk, room=room, start_time=now, duration=timedelta(minutes=30))
        assert not Talk.has_room_conflict(
            room,
            now,
            timedelta(minutes=30),
            exclude_pk=talk.pk,
        )

    def test_returns_false_for_zero_duration(self) -> None:
        """Return False when duration is zero (falsy)."""
        room = baker.make(Room)
        now = timezone.now()
        assert not Talk.has_room_conflict(room, now, timedelta())

    def test_clean_skips_when_room_is_none(self) -> None:
        """Talk.clean() exits early without error when room is None."""
        talk = baker.prepare(Talk, room=None, duration=timedelta(minutes=30))
        talk.clean()  # Should not raise

    def test_clean_skips_when_duration_is_zero(self) -> None:
        """Talk.clean() exits early without error when duration is zero."""
        room = baker.make(Room)
        talk = baker.prepare(Talk, room=room, duration=timedelta())
        talk.clean()  # Should not raise

    def test_clearing_the_start_time_removes_the_slot(self) -> None:
        """An empty start time in a form means "no slot yet", even with others in the same room."""
        event = baker.make(Event)
        room = baker.make(Room, event=event)
        duration = timedelta(minutes=30)
        baker.make(Talk, event=event, room=room, start_time=FAR_FUTURE, duration=duration)
        talk = baker.make(
            Talk, event=event, room=room, start_time=timezone.now(), duration=duration
        )
        form_class = forms.modelform_factory(Talk, fields=["start_time", "duration", "room"])

        form = form_class(
            {"start_time": "", "duration": "00:30:00", "room": room.pk}, instance=talk
        )
        assert form.is_valid(), form.errors
        form.save()

        talk.refresh_from_db()
        assert talk.start_time == FAR_FUTURE
        assert talk.end_time == FAR_FUTURE + duration

    def test_save_without_a_start_time_removes_the_slot(self) -> None:
        """Code that saves without validating gets the same treatment as the admin form."""
        talk = baker.make(Talk, start_time=timezone.now())
        talk.start_time = None  # type: ignore[assignment]
        talk.save()
        talk.refresh_from_db()
        assert not talk.is_scheduled

    def test_clean_raises_on_overlap(self) -> None:
        """Talk.clean() raises ValidationError when overlapping another talk."""
        room = baker.make(Room)
        now = timezone.now()
        baker.make(Talk, room=room, start_time=now, duration=timedelta(minutes=45))
        overlapping = baker.prepare(
            Talk,
            room=room,
            start_time=now + timedelta(minutes=30),
            duration=timedelta(minutes=30),
        )
        with pytest.raises(ValidationError, match="overlaps"):
            overlapping.clean()

    def test_clean_passes_for_non_overlapping(self) -> None:
        """Talk.clean() passes for non-overlapping talks."""
        room = baker.make(Room)
        now = timezone.now()
        baker.make(Talk, room=room, start_time=now, duration=timedelta(minutes=30))
        sequential = baker.prepare(
            Talk,
            room=room,
            start_time=now + timedelta(minutes=30),
            duration=timedelta(minutes=30),
        )
        sequential.clean()  # Should not raise

    def test_clean_passes_for_self_update(self) -> None:
        """Updating a saved talk should not conflict with itself."""
        event = baker.make(Event)
        room = baker.make(Room, event=event)
        now = timezone.now()
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
        )
        talk.clean()  # Should not raise

    def test_clean_rejects_room_from_different_event(self) -> None:
        """A room belonging to a different event than the talk is rejected."""
        event_a = Event.objects.create(slug="a", name="A", year=2099)
        event_b = Event.objects.create(slug="b", name="B", year=2099)
        room_b = Room.objects.create(name="Hall", event=event_b)
        talk = baker.make(
            Talk,
            event=event_a,
            room=room_b,
            start_time=timezone.now(),
            duration=timedelta(minutes=30),
        )
        with pytest.raises(ValidationError, match="different event"):
            talk.clean()

    def test_clean_allows_room_from_same_event(self) -> None:
        """A room in the talk's own event passes the coherence check."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        room = Room.objects.create(name="Hall", event=event)
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=timezone.now(),
            duration=timedelta(minutes=30),
        )
        talk.clean()  # Should not raise


@pytest.mark.django_db
class TestPretalxCodeIsValidatedInForms:
    """
    A second talk with the same Pretalx code in one event is a form error, not a 500.

    The admin form leaves out ``pretalx_code`` (it is not editable), and Django then skips every
    constraint that names it, so only ``clean()`` can catch a duplicate before the database does.
    """

    _LINK = "https://pretalx.com/evt/talk/ABC123/"

    @staticmethod
    def _form(data: dict[str, str], instance: Talk) -> forms.ModelForm[Talk]:
        form_class = forms.modelform_factory(Talk, fields=["pretalx_link"])
        return form_class(data, instance=instance)

    def test_a_duplicate_link_in_the_same_event_is_a_form_error(self) -> None:
        """The case is ignored, like the database constraint and every lookup ignore it."""
        event = baker.make(Event)
        baker.make(Talk, event=event, pretalx_link=self._LINK)
        other = baker.make(Talk, event=event)

        form = self._form({"pretalx_link": self._LINK.lower()}, other)

        assert not form.is_valid()
        assert "pretalx_link" in form.errors

    def test_the_same_code_in_another_event_is_allowed(self) -> None:
        """Each conference has its own Pretalx event, and codes only clash inside one."""
        baker.make(Talk, event=baker.make(Event), pretalx_link=self._LINK)
        other = baker.make(Talk, event=baker.make(Event))

        assert self._form({"pretalx_link": self._LINK}, other).is_valid()

    def test_a_talk_keeps_its_own_link(self) -> None:
        """Saving a talk unchanged must not count the talk itself as the duplicate."""
        talk = baker.make(Talk, event=baker.make(Event), pretalx_link=self._LINK)

        assert self._form({"pretalx_link": self._LINK}, talk).is_valid()


@pytest.mark.django_db
class TestAccessibleTo:
    """Tests for ``Talk.objects.accessible_to(user)``."""

    def test_superuser_sees_everything(self) -> None:
        """Superusers bypass the event filter entirely, regardless of event membership."""
        event_a = baker.make(Event, slug="a")
        event_b = baker.make(Event, slug="b")
        talk_a = baker.make(Talk, event=event_a)
        talk_b = baker.make(Talk, event=event_b)

        su = baker.make(CustomUser, email="root@example.com", is_superuser=True)

        assert set(Talk.objects.accessible_to(su)) == {talk_a, talk_b}

    def test_regular_user_sees_only_their_events(self) -> None:
        """A regular user sees only talks for the events they have access to."""
        event_a = baker.make(Event, slug="a")
        event_b = baker.make(Event, slug="b")
        talk_a = baker.make(Talk, event=event_a)
        baker.make(Talk, event=event_b)  # not accessible

        user = baker.make(CustomUser, email="u@example.com")
        user.events.add(event_a)

        assert set(Talk.objects.accessible_to(user)) == {talk_a}

    def test_user_without_any_events_sees_nothing(self) -> None:
        """A user with no event memberships sees no talks (every talk belongs to an event)."""
        event_a = baker.make(Event, slug="a")
        baker.make(Talk, event=event_a)  # not accessible

        user = baker.make(CustomUser, email="newcomer@example.com")

        assert list(Talk.objects.accessible_to(user)) == []


@pytest.mark.django_db
class TestPrefetchStreamings:
    """Tests for the ``prefetch_streamings`` helper that batch-loads streamings."""

    def _make_talks(self, count: int, room: Room) -> list[Talk]:
        now = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        return [
            baker.make(
                Talk,
                room=room,
                start_time=now + timedelta(minutes=30 * i),
                duration=timedelta(minutes=30),
                video_link="",
            )
            for i in range(count)
        ]

    def test_empty_list_is_noop(self) -> None:
        """Passing an empty list never touches the database."""
        with CaptureQueriesContext(connection) as ctx:
            prefetch_streamings([])
        assert len(ctx.captured_queries) == 0

    def test_matches_streaming_in_window(self) -> None:
        """A streaming covering the talk slot is cached on the talk."""
        room = baker.make(Room, name="Hall")
        now = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            video_link="",
        )
        streaming = baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(minutes=5),
            end_time=now + timedelta(minutes=60),
        )

        # Re-fetch so no per-instance cache lingers from baker creation.
        talk = Talk.objects.get(pk=talk.pk)
        prefetch_streamings([talk])

        with CaptureQueriesContext(connection) as ctx:
            assert talk.streaming == streaming
            # Compatibility alias hits the same cache.
            assert talk.get_streaming() == streaming
        assert len(ctx.captured_queries) == 0

    def test_queryset_with_streamings_helper(self) -> None:
        """``Talk.objects.with_streamings()`` evaluates and prefetches in one call."""
        room = baker.make(Room, name="Hall")
        now = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        for i in range(3):
            baker.make(
                Talk,
                room=room,
                start_time=now + timedelta(minutes=30 * i),
                duration=timedelta(minutes=30),
                video_link="",
            )

        with CaptureQueriesContext(connection) as ctx:
            talks = Talk.objects.select_related("room").with_streamings()
            for t in talks:
                t.get_video_link()

        # One SELECT for talks, one for streamings, never per-row.
        max_expected_queries = 2
        assert len(ctx.captured_queries) <= max_expected_queries
        assert isinstance(talks, list)

    def test_no_match_caches_none(self) -> None:
        """Talks with no covering streaming get ``None`` cached, still skipping queries."""
        room = baker.make(Room, name="Hall")
        now = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            video_link="",
        )
        # Streaming that ends before the talk starts, so it must not match.
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
        )

        talk = Talk.objects.get(pk=talk.pk)
        prefetch_streamings([talk])

        with CaptureQueriesContext(connection) as ctx:
            assert talk.get_streaming() is None
        assert len(ctx.captured_queries) == 0

    def test_avoids_n_plus_one(self) -> None:
        """A batch prefetch issues one streaming query regardless of talk count."""
        room = baker.make(Room, name="Hall")
        talks = self._make_talks(5, room)

        # Re-fetch all talks to drop any cached attributes from baker.
        talks = list(Talk.objects.filter(pk__in=[t.pk for t in talks]).select_related("room"))

        with CaptureQueriesContext(connection) as ctx:
            prefetch_streamings(talks)
            for t in talks:
                t.get_video_link()  # would normally trigger one streaming query per talk
        # One streaming SELECT, nothing else.
        assert len(ctx.captured_queries) == 1

    def test_room_without_streamings_still_caches_none(self) -> None:
        """Talks in rooms without any streaming are cached as ``None`` (no later query)."""
        room = baker.make(Room, name="Quiet Room")
        now = timezone.now()
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            video_link="",
        )
        talk = Talk.objects.get(pk=talk.pk)
        prefetch_streamings([talk])
        with CaptureQueriesContext(connection) as ctx:
            assert talk.get_streaming() is None
        assert len(ctx.captured_queries) == 0
