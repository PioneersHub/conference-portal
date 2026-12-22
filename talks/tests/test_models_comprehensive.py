"""Comprehensive tests for talks.models covering all uncovered branches."""

# ruff: noqa: PLR2004

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.models import (
    EMPTY_TRACK_NAME,
    FAR_FUTURE,
    LIGHTNING_TRACK_NAME,
    Room,
    Speaker,
    Streaming,
    Talk,
    _talk_image_upload_path,
)


if TYPE_CHECKING:
    from pathlib import Path


YOUTUBE_ID = "Z7Xlj2eG8sc"


# ---------------------------------------------------------------------------
# Room
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestRoom:
    """Tests for the Room model."""

    def test_str(self) -> None:
        """Use the room name as the string representation."""
        room = baker.make(Room, name="Main Hall")
        assert str(room) == "Main Hall"


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestStreaming:
    """Tests for the Streaming model."""

    def test_str(self) -> None:
        """Include room name in the string representation."""
        room = baker.make(Room, name="Room A")
        streaming = baker.make(
            Streaming,
            room=room,
            start_time=datetime(2025, 6, 1, 9, 0, tzinfo=UTC),
            end_time=datetime(2025, 6, 1, 17, 0, tzinfo=UTC),
            video_link="https://youtube.com/live",
        )
        result = str(streaming)
        assert "Room A" in result
        assert "Streaming for" in result

    def test_clean_no_overlap(self) -> None:
        """Allow non-overlapping streamings and self-validation on the same room."""
        room = baker.make(Room)
        streaming = baker.make(
            Streaming,
            room=room,
            start_time=datetime(2025, 6, 1, 9, 0, tzinfo=UTC),
            end_time=datetime(2025, 6, 1, 12, 0, tzinfo=UTC),
            video_link="https://youtube.com/live",
        )
        # Non-overlapping streaming should be fine
        s2 = baker.prepare(
            Streaming,
            room=room,
            start_time=datetime(2025, 6, 1, 13, 0, tzinfo=UTC),
            end_time=datetime(2025, 6, 1, 15, 0, tzinfo=UTC),
            video_link="https://youtube.com/live2",
        )
        s2.clean()  # Should not raise

        # Self-validation should pass (updating existing)
        streaming.clean()  # Should not raise

    def test_clean_overlap_raises(self) -> None:
        """Raise ValidationError when a new streaming overlaps an existing one."""
        room = baker.make(Room)
        baker.make(
            Streaming,
            room=room,
            start_time=datetime(2025, 6, 1, 9, 0, tzinfo=UTC),
            end_time=datetime(2025, 6, 1, 12, 0, tzinfo=UTC),
            video_link="https://youtube.com/live",
        )
        s2 = baker.prepare(
            Streaming,
            room=room,
            start_time=datetime(2025, 6, 1, 11, 0, tzinfo=UTC),
            end_time=datetime(2025, 6, 1, 15, 0, tzinfo=UTC),
            video_link="https://youtube.com/live2",
        )
        with pytest.raises(ValidationError, match="overlaps"):
            s2.clean()

    def test_full_clean_without_room_reports_the_field(self) -> None:
        """An empty room is a field error, not a RelatedObjectDoesNotExist from clean()."""
        streaming = Streaming(
            start_time=datetime(2025, 6, 1, 9, 0, tzinfo=UTC),
            end_time=datetime(2025, 6, 1, 12, 0, tzinfo=UTC),
            video_link="https://youtube.com/live",
        )

        with pytest.raises(ValidationError) as exc_info:
            streaming.full_clean()

        assert "room" in exc_info.value.message_dict

    def test_full_clean_rejects_an_end_before_the_start(self) -> None:
        """The start-before-end constraint already reaches forms through full_clean()."""
        streaming = Streaming(
            room=baker.make(Room),
            start_time=datetime(2025, 6, 1, 12, 0, tzinfo=UTC),
            end_time=datetime(2025, 6, 1, 9, 0, tzinfo=UTC),
            video_link="https://youtube.com/live",
        )

        with pytest.raises(ValidationError):
            streaming.full_clean()

    def test_is_active_true(self) -> None:
        """Return True when the current time falls within the streaming window."""
        room = baker.make(Room)
        now = timezone.now()
        streaming = baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            video_link="https://youtube.com/live",
        )
        assert streaming.is_active() is True

    def test_is_active_false(self) -> None:
        """Return False when the streaming window has already ended."""
        room = baker.make(Room)
        streaming = baker.make(
            Streaming,
            room=room,
            start_time=timezone.now() - timedelta(hours=3),
            end_time=timezone.now() - timedelta(hours=1),
            video_link="https://youtube.com/live",
        )
        assert streaming.is_active() is False


# ---------------------------------------------------------------------------
# Speaker
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSpeaker:
    """Tests for the Speaker model."""

    def test_str(self) -> None:
        """Use the speaker name as the string representation."""
        speaker = baker.make(Speaker, name="Jane Doe")
        assert str(speaker) == "Jane Doe"


# ---------------------------------------------------------------------------
# Talk
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestTalkComprehensive:
    """Comprehensive tests for the Talk model."""

    def test_str(self) -> None:
        """Include the title and speaker names in the string representation."""
        talk = baker.make(Talk, title="My Talk")
        speaker = baker.make(Speaker, name="Alice")
        talk.speakers.add(speaker)
        assert str(talk) == "My Talk by Alice"

    def test_save_sets_default_duration(self) -> None:
        """Auto-set a default 45-minute duration for keynotes when saved with zero."""
        talk = baker.make(
            Talk,
            presentation_type=Talk.PresentationType.KEYNOTE,
            duration=timedelta(),
        )
        assert talk.duration == timedelta(minutes=45)

    def test_save_sets_lightning_track(self) -> None:
        """Auto-set the track to 'Lightning Talks' for lightning presentations."""
        talk = baker.make(
            Talk,
            presentation_type=Talk.PresentationType.LIGHTNING,
            track="",
        )
        assert talk.track == LIGHTNING_TRACK_NAME

    def test_default_duration_returns_type_default_without_db(self) -> None:
        """Return the configured default duration for the presentation type, no save needed."""
        talk = Talk(presentation_type=Talk.PresentationType.KEYNOTE)
        assert talk.default_duration() == timedelta(minutes=45)

    def test_default_duration_unknown_type_is_zero(self) -> None:
        """Return a zero duration for presentation types without a configured default."""
        talk = Talk(presentation_type=Talk.PresentationType.OPEN)
        assert talk.default_duration() == timedelta()

    def test_default_track_lightning(self) -> None:
        """Return the lightning track name for lightning talks."""
        talk = Talk(presentation_type=Talk.PresentationType.LIGHTNING)
        assert talk.default_track() == LIGHTNING_TRACK_NAME

    def test_default_track_other(self) -> None:
        """Return the empty-track fallback for non-lightning talks."""
        talk = Talk(presentation_type=Talk.PresentationType.TALK)
        assert talk.default_track() == EMPTY_TRACK_NAME

    def test_apply_derived_defaults_fills_blank_fields(self) -> None:
        """Populate duration and track in place without persisting the instance."""
        talk = Talk(
            presentation_type=Talk.PresentationType.KEYNOTE,
            duration=timedelta(),
            track="",
        )
        talk.apply_derived_defaults()
        assert talk.duration == timedelta(minutes=45)
        assert talk.track == EMPTY_TRACK_NAME

    def test_apply_derived_defaults_keeps_existing_values(self) -> None:
        """Leave duration and track untouched when already set."""
        talk = Talk(
            presentation_type=Talk.PresentationType.KEYNOTE,
            duration=timedelta(minutes=10),
            track="PyData",
        )
        talk.apply_derived_defaults()
        assert talk.duration == timedelta(minutes=10)
        assert talk.track == "PyData"

    def test_save_sets_default_track(self) -> None:
        """Assign the EMPTY_TRACK_NAME fallback when no track is specified."""
        talk = baker.make(Talk, presentation_type=Talk.PresentationType.TALK, track="")
        assert talk.track == EMPTY_TRACK_NAME

    def test_save_keeps_existing_track(self) -> None:
        """Preserve the existing track name when one is already set."""
        talk = baker.make(Talk, track="PyData")
        assert talk.track == "PyData"

    # --- get_streaming ---
    def test_get_streaming_no_room(self) -> None:
        """Return None when the talk has no room assigned."""
        talk = baker.make(Talk, room=None)
        assert talk.get_streaming() is None

    def test_get_streaming_with_matching_streaming(self) -> None:
        """Return the streaming that covers the talk's start time."""
        room = baker.make(Room)
        now = timezone.now()
        streaming = baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            video_link="https://youtube.com/live",
        )
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
        )
        assert talk.get_streaming() == streaming

    def test_get_streaming_no_matching(self) -> None:
        """Return None when no streaming covers the talk's time slot."""
        room = baker.make(Room)
        tomorrow = timezone.now() + timedelta(days=1)
        baker.make(
            Streaming,
            room=room,
            start_time=timezone.now() - timedelta(hours=5),
            end_time=timezone.now() - timedelta(hours=3),
            video_link="https://youtube.com/live",
        )
        talk = baker.make(Talk, room=room, start_time=tomorrow, duration=timedelta(minutes=30))
        assert talk.get_streaming() is None

    # --- get_video_start_time ---
    def test_get_video_start_time_explicit(self) -> None:
        """Return the explicit video_start_time when set on the talk."""
        talk = baker.make(Talk, video_start_time=120)
        assert talk.get_video_start_time() == 120

    def test_get_video_start_time_from_streaming(self) -> None:
        """Calculate offset from streaming start when no explicit start time is set."""
        room = baker.make(Room)
        now = timezone.now()
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            video_link="https://youtube.com/live",
        )
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            video_start_time=None,
        )
        result = talk.get_video_start_time()
        assert result == pytest.approx(3600, abs=5)

    @pytest.mark.parametrize(
        ("own_link", "expected"),
        [
            ("https://youtube.com/watch?v=own", 0),
            # The stream's link copied to the talk still plays the stream.
            ("https://youtube.com/live", 3600),
        ],
    )
    def test_get_video_start_time_with_a_link_on_the_talk(
        self, own_link: str, expected: int
    ) -> None:
        """The room stream's offset says nothing about the talk's own recording."""
        room = baker.make(Room)
        now = timezone.now()
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            video_link="https://youtube.com/live",
        )
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            video_link=own_link,
            video_start_time=None,
        )
        assert talk.streaming is not None
        assert talk.get_video_start_time() == expected

    def test_get_video_start_time_never_negative(self) -> None:
        """A stream that starts just after the talk gives offset 0, not a negative jump."""
        room = baker.make(Room)
        now = timezone.now()
        baker.make(
            Streaming,
            room=room,
            start_time=now + timedelta(seconds=30),
            end_time=now + timedelta(hours=2),
            video_link="https://youtube.com/live",
        )
        talk = baker.make(
            Talk, room=room, start_time=now, duration=timedelta(minutes=30), video_start_time=None
        )
        assert talk.streaming is not None
        assert talk.get_video_start_time() == 0

    def test_get_video_start_time_no_streaming(self) -> None:
        """Fall back to zero when no streaming exists and no explicit value is set."""
        talk = baker.make(Talk, video_start_time=None, room=None)
        assert talk.get_video_start_time() == 0

    # --- get_video_link ---
    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_get_video_link_own_link(self) -> None:
        """Return the talk's own video link with the YouTube JS API parameter."""
        talk = baker.make(Talk, video_link="https://youtube.com/watch?v=abc")
        talk.videos_unlocked = True
        assert talk.get_video_link() == "https://youtube.com/watch?v=abc&enablejsapi=1"

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=False)
    def test_get_video_link_upcoming_hidden(self) -> None:
        """Return empty when the talk is upcoming and SHOW_UPCOMING_TALKS_LINKS is off."""
        future = timezone.now() + timedelta(days=30)
        talk = baker.make(
            Talk,
            start_time=future,
            duration=timedelta(minutes=30),
            video_link="",
        )
        assert talk.get_video_link() == ""

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_get_video_link_from_streaming(self) -> None:
        """Fall back to the streaming's video link when the talk has no own link."""
        room = baker.make(Room)
        now = timezone.now()
        # Create talk FIRST (before streaming exists) so _enrich_video_link
        # during save() doesn't pick up the streaming's YouTube link.
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            video_link="",
        )
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            video_link="https://youtube.com/live",
        )
        talk.videos_unlocked = True
        assert talk.get_video_link() == "https://youtube.com/live"

    def test_get_video_link_no_room_no_link(self) -> None:
        """Return empty when the talk has no room and no video link."""
        talk = baker.make(
            Talk,
            room=None,
            video_link="",
            start_time=timezone.now() - timedelta(hours=2),
            duration=timedelta(minutes=30),
        )
        assert talk.get_video_link() == ""

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_get_video_link_room_no_streaming(self) -> None:
        """Return empty when the room exists but has no active streaming."""
        room = baker.make(Room)
        talk = baker.make(
            Talk,
            room=room,
            video_link="",
            start_time=timezone.now() - timedelta(hours=2),
            duration=timedelta(minutes=30),
        )
        assert talk.get_video_link() == ""

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    @pytest.mark.parametrize(
        "stored_link",
        [
            f"https://youtu.be/{YOUTUBE_ID}",
            f"https://www.youtube.com/watch?v={YOUTUBE_ID}",
            f"https://www.youtube.com/embed/{YOUTUBE_ID}",
        ],
        ids=["short", "watch", "embed"],
    )
    def test_get_video_link_converts_youtube_to_embed(self, stored_link: str) -> None:
        """
        Hand the template a URL the iframe may load, whatever form was stored.

        Short and watch URLs come back with X-Frame-Options: SAMEORIGIN, so rendering one straight
        into the player leaves an empty box.
        """
        talk = baker.make(Talk, video_link=stored_link, room=None)
        talk.videos_unlocked = True
        assert talk.get_video_link() == (
            f"https://www.youtube.com/embed/{YOUTUBE_ID}?enablejsapi=1"
        )

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_get_video_link_converts_streaming_link_too(self) -> None:
        """A short link on the streaming fallback is converted the same way."""
        room = baker.make(Room)
        now = timezone.now()
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            video_link="",
        )
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            video_link=f"https://youtu.be/{YOUTUBE_ID}",
        )
        talk.videos_unlocked = True
        # enablejsapi=1 too: a streaming link never passes through Talk.save(), and the talk page's
        # YT.Player needs it to bind "Jump to".
        assert talk.get_video_link() == f"https://www.youtube.com/embed/{YOUTUBE_ID}?enablejsapi=1"

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_get_video_link_leaves_the_vimeo_player_alone(self) -> None:
        """A Vimeo player URL is already embeddable and must pass through untouched."""
        talk = baker.make(Talk, video_link="https://player.vimeo.com/video/111", room=None)
        talk.videos_unlocked = True
        assert talk.get_video_link() == "https://player.vimeo.com/video/111"

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_get_video_link_converts_vimeo_to_player(self) -> None:
        """A pasted Vimeo watch page is converted too: it is framed exactly the same way."""
        talk = baker.make(Talk, video_link="https://vimeo.com/123456789", room=None)
        talk.videos_unlocked = True
        assert talk.get_video_link() == "https://player.vimeo.com/video/123456789"

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_video_provider_short_youtube_link(self) -> None:
        """A stored youtu.be link still reports the YouTube provider after conversion."""
        talk = baker.make(Talk, video_link=f"https://youtu.be/{YOUTUBE_ID}", room=None)
        talk.videos_unlocked = True
        assert talk.video_provider == "Youtube"

    # --- video_provider ---
    def test_video_provider_empty(self) -> None:
        """Return an empty string when no video link is set."""
        talk = baker.make(Talk, video_link="", room=None)
        assert talk.video_provider == ""

    # --- speaker_names ---
    def test_speaker_names_zero(self) -> None:
        """Return an empty string when the talk has no speakers."""
        talk = baker.make(Talk)
        assert talk.speaker_names == ""

    def test_speaker_names_one(self) -> None:
        """Return the single speaker name without any separator."""
        talk = baker.make(Talk)
        talk.speakers.add(baker.make(Speaker, name="Alice"))
        assert talk.speaker_names == "Alice"

    def test_speaker_names_two(self) -> None:
        """Join two speaker names with an ampersand."""
        talk = baker.make(Talk)
        talk.speakers.add(baker.make(Speaker, name="Alice"))
        talk.speakers.add(baker.make(Speaker, name="Bob"))
        assert "&" in talk.speaker_names

    def test_speaker_names_three(self) -> None:
        """Join three speaker names with commas and a final ampersand."""
        talk = baker.make(Talk)
        for name in ("Alice", "Bob", "Charlie"):
            talk.speakers.add(baker.make(Speaker, name=name))
        result = talk.speaker_names
        assert "," in result
        assert "&" in result

    def test_speaker_names_four_or_more(self) -> None:
        """Truncate to the first speakers and append 'more' for four or more."""
        talk = baker.make(Talk)
        for name in ("Alice", "Bob", "Charlie", "Diana"):
            talk.speakers.add(baker.make(Speaker, name=name))
        assert "more" in talk.speaker_names

    # --- get_timing ---
    def test_get_timing_past(self) -> None:
        """Return PAST when the talk has already ended."""
        talk = baker.make(
            Talk,
            start_time=timezone.now() - timedelta(hours=3),
            duration=timedelta(minutes=30),
        )
        assert talk.get_timing() == Talk.TalkTiming.PAST

    def test_get_timing_current(self) -> None:
        """Return CURRENT when the talk is happening right now."""
        talk = baker.make(
            Talk,
            start_time=timezone.now() - timedelta(minutes=10),
            duration=timedelta(minutes=30),
        )
        assert talk.get_timing() == Talk.TalkTiming.CURRENT

    def test_get_timing_upcoming(self) -> None:
        """Return UPCOMING when the talk has not started yet."""
        talk = baker.make(
            Talk,
            start_time=timezone.now() + timedelta(hours=3),
            duration=timedelta(minutes=30),
        )
        assert talk.get_timing() == Talk.TalkTiming.UPCOMING

    # --- is_upcoming / is_current ---
    def test_is_upcoming(self) -> None:
        """Return True for is_upcoming and False for is_current on a future talk."""
        talk = baker.make(
            Talk,
            start_time=timezone.now() + timedelta(hours=3),
            duration=timedelta(minutes=30),
        )
        assert talk.is_upcoming() is True
        assert talk.is_current() is False

    def test_is_current(self) -> None:
        """Return True for is_current when the talk started recently."""
        talk = baker.make(
            Talk,
            start_time=timezone.now() - timedelta(minutes=5),
            duration=timedelta(minutes=30),
        )
        assert talk.is_current() is True

    # --- has_active_streaming ---
    def test_has_active_streaming_true(self) -> None:
        """Return True when the room has a currently active streaming session."""
        room = baker.make(Room)
        now = timezone.now()
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            video_link="https://youtube.com/live",
        )
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
        )
        assert talk.has_active_streaming() is True

    def test_has_active_streaming_false(self) -> None:
        """Return False when the talk has no room assigned."""
        talk = baker.make(Talk, room=None)
        assert talk.has_active_streaming() is False

    # --- get_image_url ---
    @override_settings(MEDIA_URL="/media/")
    def test_get_image_url_with_image(self) -> None:
        """Return the uploaded image URL from MEDIA_URL."""
        event = Event.objects.create(
            name="Test",
            slug="test-img",
            year=2025,
            is_active=True,
        )
        talk = baker.make(Talk, image="talk_images/test-img/img.jpg", event=event)
        assert "img.jpg" in talk.get_image_url()

    @override_settings(MEDIA_URL="/media/")
    def test_get_image_url_with_external_url(self) -> None:
        """Prefer the external image URL when no uploaded image is set."""
        talk = baker.make(Talk, external_image_url="https://example.com/img.jpg")
        assert talk.get_image_url() == "https://example.com/img.jpg"

    def test_get_image_url_default(self, tmp_path: Path) -> None:
        """Fall back to the event default image only when that file exists in storage."""
        with override_settings(MEDIA_ROOT=tmp_path, MEDIA_URL="/media/"):
            event = Event.objects.create(
                name="Test",
                slug="test-default",
                year=2025,
                is_active=True,
            )
            talk = baker.make(Talk, image="", external_image_url="", event=event)
            assert talk.get_image_url() == ""

            default_file = tmp_path / "talk_images" / "test-default" / "default.jpg"
            default_file.parent.mkdir(parents=True)
            default_file.write_bytes(b"img")
            result = talk.get_image_url()
            assert result == "/media/talk_images/test-default/default.jpg"

    def test_get_image_url_root_default_fallback(self, tmp_path: Path) -> None:
        """Fall back to root talk_images/default.jpg when an event-specific default is absent."""
        with override_settings(MEDIA_ROOT=tmp_path, MEDIA_URL="/media/"):
            event = Event.objects.create(
                name="Test",
                slug="no-event-default",
                year=2025,
                is_active=True,
            )
            root_default = tmp_path / "talk_images" / "default.jpg"
            root_default.parent.mkdir(parents=True)
            root_default.write_bytes(b"img")
            talk = baker.make(Talk, image="", external_image_url="", event=event)
            assert talk.get_image_url() == "/media/talk_images/default.jpg"

    # --- get_slido_link ---
    def test_get_slido_link_own(self) -> None:
        """Return the talk's own Slido link when set."""
        talk = baker.make(Talk, slido_link="https://slido.com/123")
        assert talk.get_slido_link() == "https://slido.com/123"

    def test_get_slido_link_from_room(self) -> None:
        """Fall back to the room's Slido link when the talk has none."""
        room = baker.make(Room, slido_link="https://slido.com/room")
        talk = baker.make(Talk, room=room, slido_link="")
        assert talk.get_slido_link() == "https://slido.com/room"

    def test_get_slido_link_empty(self) -> None:
        """Return empty when neither the talk nor its room has a Slido link."""
        room = baker.make(Room, slido_link="")
        talk = baker.make(Talk, room=room, slido_link="")
        assert talk.get_slido_link() == ""

    def test_get_slido_link_no_room(self) -> None:
        """Return empty when the talk has no room assigned and no own Slido link."""
        talk = baker.make(Talk, room=None, slido_link="")
        assert talk.get_slido_link() == ""

    # --- get_transcription_url ---
    def test_get_transcription_url_own(self) -> None:
        """Return the talk's own transcription URL when set."""
        talk = baker.make(
            Talk,
            transcription_url="https://example.com/transcription/42",
            start_time=timezone.now() - timedelta(days=1),
        )
        talk.videos_unlocked = True
        assert talk.get_transcription_url() == "https://example.com/transcription/42"

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=False)
    def test_get_transcription_url_upcoming_hidden(self) -> None:
        """An upcoming talk withholds its transcription like its video when the flag is off."""
        future = timezone.now() + timedelta(days=30)
        talk = baker.make(
            Talk,
            start_time=future,
            duration=timedelta(minutes=30),
            transcription_url="https://example.com/transcription/42",
        )
        talk.videos_unlocked = True
        assert talk.get_transcription_url() == ""

    def test_get_transcription_url_own_takes_priority_over_streaming(self) -> None:
        """Return the talk's own URL even when the streaming also has one."""
        room = baker.make(Room)
        now = timezone.now()
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            transcription_url="https://example.com/talk-specific",
        )
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            transcription_url="https://example.com/streaming",
        )
        talk.videos_unlocked = True
        assert talk.get_transcription_url() == "https://example.com/talk-specific"

    def test_get_transcription_url_from_streaming(self) -> None:
        """Fall back to the streaming's transcription URL when the talk has none."""
        room = baker.make(Room)
        now = timezone.now()
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            transcription_url="",
        )
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            transcription_url="https://example.com/streaming",
        )
        talk.videos_unlocked = True
        assert talk.get_transcription_url() == "https://example.com/streaming"

    def test_get_transcription_url_streaming_has_no_url(self) -> None:
        """Return empty when both the talk and streaming have no transcription URL."""
        room = baker.make(Room)
        now = timezone.now()
        talk = baker.make(
            Talk,
            room=room,
            start_time=now,
            duration=timedelta(minutes=30),
            transcription_url="",
        )
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            transcription_url="",
        )
        assert talk.get_transcription_url() == ""

    def test_get_transcription_url_no_room_no_own(self) -> None:
        """Return empty when the talk has no room and no own transcription URL."""
        talk = baker.make(Talk, room=None, transcription_url="")
        assert talk.get_transcription_url() == ""

    def test_get_transcription_url_room_no_streaming(self) -> None:
        """Return empty when the room exists but has no matching streaming."""
        room = baker.make(Room)
        talk = baker.make(
            Talk,
            room=room,
            transcription_url="",
            start_time=timezone.now() - timedelta(hours=2),
            duration=timedelta(minutes=30),
        )
        assert talk.get_transcription_url() == ""


# ---------------------------------------------------------------------------
# _talk_image_upload_path helper
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestTalkImageUploadPath:
    """Uploaded talk images are scoped under the event slug so they don't collide."""

    def test_uses_event_slug_subdir_when_event_set(self) -> None:
        """Talks tied to an event upload into ``talk_images/<slug>/``."""
        event = baker.make(Event, slug="pyconde-2099")
        talk = baker.make(Talk, event=event)
        assert _talk_image_upload_path(talk, "card.png") == "talk_images/pyconde-2099/card.png"

    def test_falls_back_to_root_when_no_event(self) -> None:
        """A talk with no event (e.g. unsaved, mid-creation) uploads into the root."""
        # Talk.event is required in the DB, so use an unsaved instance to exercise the
        # defensive no-event branch of the upload path.
        talk = baker.prepare(Talk, event=None)
        assert _talk_image_upload_path(talk, "card.png") == "talk_images/card.png"


# ---------------------------------------------------------------------------
# pretalx_code property
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestPretalxCode:
    """``pretalx_code`` parses the submission code from the pretalx URL."""

    @pytest.mark.parametrize(
        ("link", "expected"),
        [
            ("https://pretalx.com/pyconde/talk/ABC123", "ABC123"),
            ("https://pretalx.com/pyconde/talk/ABC123/", "ABC123"),
            ("", ""),
            # A bare host with an empty path must not explode.
            ("https://pretalx.com", ""),
            ("https://pretalx.com/", ""),
        ],
    )
    def test_code_parsed_from_link(self, link: str, expected: str) -> None:
        """Parse the code at the end of a talk link, if any, stripping trailing slashes."""
        talk = baker.make(Talk, pretalx_link=link)
        assert talk.pretalx_code == expected


# ---------------------------------------------------------------------------
# The unscheduled sentinel
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestScheduled:
    """``Talk.is_scheduled`` and ``TalkQuerySet.scheduled`` agree about the ``FAR_FUTURE`` slot."""

    def test_the_sentinel_in_a_zone_west_of_utc_is_not_a_slot(self) -> None:
        """In New York the sentinel falls on 31 December 2049, and it is still no real slot."""
        talk = baker.prepare(Talk, start_time=FAR_FUTURE.astimezone(ZoneInfo("America/New_York")))
        assert talk.start_time.year == FAR_FUTURE.year - 1
        assert not talk.is_scheduled

    @pytest.mark.parametrize(
        "start",
        [datetime(2049, 6, 1, tzinfo=UTC), datetime(2050, 6, 1, tzinfo=UTC)],
        ids=["before", "same-year"],
    )
    def test_a_real_slot_is_scheduled(self, start: datetime) -> None:
        """Any other start is a real slot, a later one in the sentinel's year included."""
        talk = baker.prepare(Talk, start_time=start)
        assert talk.is_scheduled

    def test_the_queryset_drops_only_the_sentinel(self) -> None:
        """``scheduled()`` keeps a real slot and leaves out the sentinel."""
        real = baker.make(Talk, start_time=datetime(2050, 6, 1, tzinfo=UTC))
        baker.make(Talk, start_time=FAR_FUTURE)
        assert list(Talk.objects.scheduled()) == [real]
