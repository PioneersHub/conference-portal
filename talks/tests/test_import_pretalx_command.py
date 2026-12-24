"""
Unit tests for the import_pretalx_talks management command.

Tests cover the core logic without making actual API calls.
"""

# ruff: noqa: PLR2004
# mypy: disable-error-code="arg-type"

from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.management.commands._pretalx import pending as pending_mod
from talks.management.commands._pretalx.apply import apply_change
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.mixins import _new_stats
from talks.management.commands._pretalx.pending import record_pending_change
from talks.management.commands._pretalx.pretalx_models import State, Submission
from talks.management.commands._pretalx.rooms import batch_create_rooms
from talks.management.commands._pretalx.speakers import (
    batch_create_or_update_speakers,
    collect_speakers_from_submissions,
)
from talks.management.commands._pretalx.submission import (
    SubmissionData,
    submission_is_announcement,
    submission_is_lightning_talk,
)
from talks.management.commands._pretalx.talks import (
    map_presentation_type,
    update_talk,
)
from talks.management.commands._pretalx.types import LogFn, VerbosityLevel
from talks.management.commands._pretalx.validation import is_valid_submission
from talks.management.commands.import_pretalx_talks import Command
from talks.models import (
    FAR_FUTURE,
    MAX_TALK_TITLE_LENGTH,
    PendingPretalxChange,
    Room,
    Speaker,
    Talk,
)
from talks.tests._pretalx_factory import make_speaker, make_submission


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import respx
    from django.test import Client
    from pytest_django import Settings
    from pytest_mock import MockerFixture


def _noop_log(
    message: str,
    verbosity: VerbosityLevel,
    min_level: VerbosityLevel,
    style: str | None = None,
) -> None:
    """Silent log function for tests that don't need logging output."""

    # Empty body on purpose. Without this comment, docformatter and ruff-format disagree about the
    # blank lines around a docstring-only body and rewrite the file back and forth forever.


_noop: LogFn = _noop_log


def _ctx(log_fn: LogFn = _noop, **overrides: Any) -> ImportContext:
    """Build an :class:`ImportContext` with sensible test defaults."""
    return ImportContext(verbosity=VerbosityLevel.NORMAL, log_fn=log_fn, **overrides)


# ---------------------- Fixtures ----------------------


@pytest.fixture
def command() -> Command:
    """Create a Command instance with mocked stdout/stderr."""
    cmd = Command()
    cmd.stdout = StringIO()  # type: ignore[assignment]
    cmd.stderr = StringIO()  # type: ignore[assignment]
    return cmd


@pytest.fixture
def mock_submission() -> Submission:
    """Build a real Submission with minimal valid data."""
    return make_submission(
        code="ABC123",
        title="Test Talk Title",
        abstract="Test abstract",
        description="Test description",
        state=State.confirmed,
        duration=45,
        room="Main Hall",
        start=datetime(2024, 6, 15, 10, 0, tzinfo=UTC),
        track="Data Science",
        submission_type="Talk",
        speakers=[
            make_speaker("SPK001", "John Cleese", "Speaker bio", "https://example.com/avatar.jpg"),
            make_speaker("SPK002", "Eric Idle", "Another bio", "https://example.com/avatar2.jpg"),
        ],
    )


@pytest.fixture
def mock_submission_no_speakers(mock_submission: Submission) -> Submission:
    """Build a Submission with no speakers."""
    mock_submission.speakers = []
    return mock_submission


@pytest.fixture
def mock_submission_lightning() -> Submission:
    """Build a lightning-talk Submission (by submission type) with no speakers."""
    return make_submission(
        code="ABC123",
        title="Test Talk Title",
        submission_type="Lightning Talks",
        speakers=[],
    )


# ---------------------- SubmissionData Tests ----------------------


class TestSubmissionData:
    """Tests for the SubmissionData class."""

    def test_basic_data_extraction(self, mock_submission: Submission) -> None:
        """Test that SubmissionData extracts basic fields correctly."""
        data = SubmissionData(
            mock_submission,
            pretalx_event_url="https://pretalx.com/pyconde2024",
        )

        assert data.code == "ABC123"
        assert data.title == "Test Talk Title"
        assert data.abstract == "Test abstract"
        assert data.description == "Test description"
        assert data.room == "Main Hall"
        assert data.track == "Data Science"
        assert data.submission_type == "Talk"
        assert data.pretalx_link == "https://pretalx.com/pyconde2024/talk/ABC123"

    def test_custom_base_url(self, mock_submission: Submission) -> None:
        """Test that custom base URL is properly used."""
        data = SubmissionData(
            mock_submission,
            pretalx_event_url="https://custom.pretalx.com/pyconde2099",
        )

        assert data.pretalx_link == "https://custom.pretalx.com/pyconde2099/talk/ABC123"

    def test_trailing_slash_handling(self, mock_submission: Submission) -> None:
        """Test that trailing slash is handled correctly."""
        data = SubmissionData(
            mock_submission,
            pretalx_event_url="https://pretalx.com/pyconde2099//",
        )

        assert data.pretalx_link == "https://pretalx.com/pyconde2099/talk/ABC123"

    def test_missing_room(self, mock_submission: Submission) -> None:
        """Test handling of submission without room."""
        mock_submission.slots = []
        data = SubmissionData(mock_submission, "pyconde2099")

        assert data.room == ""

    def test_missing_track(self, mock_submission: Submission) -> None:
        """Test handling of submission without track."""
        mock_submission.track = None
        data = SubmissionData(mock_submission, "pyconde2099")

        assert data.track == ""

    def test_title_truncation(self, mock_submission: Submission) -> None:
        """Test that long titles are truncated."""
        mock_submission.title = "A" * (MAX_TALK_TITLE_LENGTH + 50)
        data = SubmissionData(mock_submission, "pyconde2099")

        assert len(data.title) == MAX_TALK_TITLE_LENGTH

    def test_duration_extraction(self, mock_submission: Submission) -> None:
        """Test that duration is extracted as timedelta."""
        data = SubmissionData(mock_submission, "pyconde2099")

        assert data.duration == timedelta(minutes=45)

    def test_missing_duration(self, mock_submission: Submission) -> None:
        """Test handling of submission without duration."""
        mock_submission.duration = None
        data = SubmissionData(mock_submission, "pyconde2099")

        assert data.duration is None

    def test_start_time_extraction(self, mock_submission: Submission) -> None:
        """Test that start time is extracted from slots."""
        data = SubmissionData(mock_submission, "pyconde2099")

        assert data.start_time == datetime(2024, 6, 15, 10, 0, tzinfo=UTC)

    def test_missing_start_time(self) -> None:
        """Test handling of submission without start time."""
        data = SubmissionData(make_submission(start=None), "pyconde2099")

        assert data.start_time == FAR_FUTURE

    def test_empty_title_handling(self) -> None:
        """Test handling of empty title."""
        data = SubmissionData(make_submission(title=""), "pyconde2099")

        assert data.title == ""

    def test_pretalx_room_id_from_nested_room(self) -> None:
        """The stable room id comes from the nested slot.room.id."""
        data = SubmissionData(make_submission(room="Main Hall", room_id=4993), "pyconde2099")

        assert data.pretalx_room_id == 4993

    def test_pretalx_room_id_none_when_no_slot(self, mock_submission: Submission) -> None:
        """No slots means no room id."""
        mock_submission.slots = []
        data = SubmissionData(mock_submission, "pyconde2099")

        assert data.pretalx_room_id is None


# ---------------------- _is_valid_submission Tests ----------------------


@pytest.mark.django_db
class TestIsValidSubmission:
    """Tests for the _is_valid_submission method."""

    def test_valid_submission(self, command: Command, mock_submission: Submission) -> None:
        """Test that valid submission passes validation."""
        ctx = _ctx(log_fn=command._log)
        result = is_valid_submission(mock_submission, ctx)

        assert result is True

    def test_missing_title(self, command: Command) -> None:
        """Test that submission without title fails validation."""
        ctx = _ctx(log_fn=command._log)
        result = is_valid_submission(make_submission(title=""), ctx)

        assert result is False

    @patch("talks.management.commands._pretalx.validation.settings")
    def test_missing_speakers_regular_talk(
        self,
        mock_settings: Mock,
        command: Command,
        mock_submission_no_speakers: Submission,
    ) -> None:
        """Test that submission without speakers follows IMPORT_TALKS_WITHOUT_SPEAKERS setting."""
        mock_settings.IMPORT_TALKS_WITHOUT_SPEAKERS = False
        ctx = _ctx(log_fn=command._log)

        result = is_valid_submission(
            mock_submission_no_speakers,
            ctx,
        )

        assert result is False

    def test_lightning_talk_without_speakers(
        self,
        command: Command,
        mock_submission_lightning: Submission,
    ) -> None:
        """Test that Lightning Talks are allowed without speakers."""
        ctx = _ctx(log_fn=command._log)
        result = is_valid_submission(
            mock_submission_lightning,
            ctx,
        )

        assert result is True


# ---------------------- _map_presentation_type Tests ----------------------


@pytest.mark.django_db
class TestMapPresentationType:
    """Tests for the _map_presentation_type method."""

    @pytest.mark.parametrize(
        ("input_type", "expected"),
        [
            ("Talk", Talk.PresentationType.TALK),
            ("Talk (long)", Talk.PresentationType.TALK),
            ("Tutorial", Talk.PresentationType.TUTORIAL),
            ("Keynote", Talk.PresentationType.KEYNOTE),
            ("Lightning Talks", Talk.PresentationType.LIGHTNING),
            ("Panel", Talk.PresentationType.PANEL),
            ("Kids Workshop", Talk.PresentationType.KIDS),
            ("Plenary Session [Organizers]", Talk.PresentationType.PLENARY),
        ],
    )
    def test_known_type_mapping(
        self,
        input_type: str,
        expected: str,
    ) -> None:
        """Test mapping of known presentation types."""
        result = map_presentation_type(
            input_type,
            "ABC123",
            _ctx(),
        )

        assert result == expected

    def test_unknown_type_defaults_to_talk(self) -> None:
        """Test that unknown types default to Talk."""
        result = map_presentation_type(
            "Unknown Type",
            "ABC123",
            _ctx(),
        )

        assert result == Talk.PresentationType.TALK

    def test_empty_type_defaults_to_talk(self) -> None:
        """Test that empty/None types default to Talk."""
        ctx = _ctx()
        result = map_presentation_type("", "ABC123", ctx)
        assert result == Talk.PresentationType.TALK

        result = map_presentation_type(None, "ABC123", ctx)
        assert result == Talk.PresentationType.TALK


# ---------------------- batch_create_rooms Tests ----------------------


@pytest.mark.django_db
class TestBatchCreateRooms:
    """Tests for the batch_create_rooms function."""

    def test_creates_new_rooms(self, mock_submission: Submission) -> None:
        """Test that new rooms are created via bulk_create."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        mock_submission.state = State.confirmed
        submissions = [mock_submission]
        ctx = _ctx(event_obj=event)

        batch_create_rooms(submissions, ctx)

        assert Room.objects.filter(name="Main Hall", event=event).exists()

    def test_skips_existing_rooms(self, mock_submission: Submission) -> None:
        """Test that existing rooms are not recreated."""
        # Create existing room in the same event
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        Room.objects.create(name="Main Hall", event=event, description="Original description")

        mock_submission.state = State.confirmed
        submissions = [mock_submission]
        ctx = _ctx(event_obj=event, pretalx_event_url="https://pretalx.com/pyconde2099")

        batch_create_rooms(submissions, ctx)

        # Should still be only one room
        assert Room.objects.filter(name="Main Hall").count() == 1
        # Description should not change
        assert Room.objects.get(name="Main Hall").description == "Original description"

    def test_skips_non_confirmed_submissions(
        self,
        mock_submission: Submission,
    ) -> None:
        """Test that submissions not in confirmed/accepted state are skipped."""
        mock_submission.state = State.submitted
        submissions = [mock_submission]
        ctx = _ctx()

        batch_create_rooms(submissions, ctx)

        assert not Room.objects.filter(name="Main Hall").exists()

    def test_handles_multiple_unique_rooms(self, mock_submission: Submission) -> None:
        """Test creating multiple unique rooms from submissions."""
        # First submission
        mock_submission.state = State.confirmed

        # Second submission with different room
        submission2 = make_submission(
            code="DEF456",
            title="Another Talk",
            abstract="",
            description="",
            duration=30,
            room="Workshop Room",
            room_id=5001,  # distinct id so it does not collide with the first room
            start=datetime(2024, 6, 15, 14, 0, tzinfo=UTC),
            track=None,  # No track
            submission_type="Talk",
            speakers=mock_submission.speakers,
        )

        submissions = [mock_submission, submission2]
        ctx = _ctx(event_obj=Event.objects.create(slug="evt", name="Evt", year=2099))

        batch_create_rooms(submissions, ctx)

        assert Room.objects.count() == 2
        assert Room.objects.filter(name="Main Hall").exists()
        assert Room.objects.filter(name="Workshop Room").exists()


# ---------------------- batch_create_or_update_speakers Tests ----------------------


@pytest.mark.django_db
class TestBatchCreateOrUpdateSpeakers:
    """Tests for the batch_create_or_update_speakers function."""

    def test_creates_new_speakers(self, mock_submission: Submission) -> None:
        """Test that new speakers are bulk created."""
        mock_submission.state = State.confirmed
        submissions = [mock_submission]
        ctx = _ctx()

        batch_create_or_update_speakers(submissions, ctx)

        assert Speaker.objects.filter(pretalx_id="SPK001").exists()
        assert Speaker.objects.filter(pretalx_id="SPK002").exists()
        assert Speaker.objects.count() == 2

    def test_updates_existing_speakers(self, mock_submission: Submission) -> None:
        """Test that existing speakers are bulk updated."""
        # Create existing speaker with old data
        event = Event.objects.create(slug="evt", name="Evt")
        Speaker.objects.create(
            name="Old Name",
            biography="Old bio",
            avatar="",
            pretalx_id="SPK001",
            event=event,
        )

        mock_submission.state = State.confirmed
        submissions = [mock_submission]
        ctx = _ctx(event_obj=event, no_update=False)

        batch_create_or_update_speakers(submissions, ctx)

        speaker = Speaker.objects.get(pretalx_id="SPK001")
        assert speaker.name == "John Cleese"
        assert speaker.biography == "Speaker bio"

    def test_skips_update_with_no_update_flag(
        self,
        mock_submission: Submission,
    ) -> None:
        """Test that existing speakers are not updated when no_update is True."""
        # Create existing speaker
        event = Event.objects.create(slug="evt", name="Evt")
        Speaker.objects.create(
            name="Old Name",
            biography="Old bio",
            avatar="",
            pretalx_id="SPK001",
            event=event,
        )

        mock_submission.state = State.confirmed
        submissions = [mock_submission]
        ctx = _ctx(event_obj=event, no_update=True)

        batch_create_or_update_speakers(submissions, ctx)

        speaker = Speaker.objects.get(pretalx_id="SPK001")
        assert speaker.name == "Old Name"  # Should not be updated

    def test_deduplicates_speakers_across_submissions(
        self,
        mock_submission: Submission,
    ) -> None:
        """Test that the same speaker appearing in multiple submissions is only created once."""
        mock_submission.state = State.confirmed

        # Second submission with same speaker
        submission2 = make_submission(
            code="DEF456",
            room="Room B",
            start=datetime(2024, 6, 15, 14, 0, tzinfo=UTC),
            speakers=[mock_submission.speakers[0]],  # Same speaker
        )

        submissions = [mock_submission, submission2]
        ctx = _ctx()

        batch_create_or_update_speakers(submissions, ctx)

        # SPK001 should only be created once
        assert Speaker.objects.filter(pretalx_id="SPK001").count() == 1

    def test_returns_changed_visual_ids_for_avatar_change(
        self,
        mock_submission: Submission,
    ) -> None:
        """Speakers whose avatar URL changed are reported back so talk images can re-render."""
        Speaker.objects.create(
            name="John Cleese",
            biography="Speaker bio",
            avatar="https://example.com/old-avatar.jpg",
            pretalx_id="SPK001",
        )
        # SPK002 is brand new, and new speakers are not "visually changed".
        mock_submission.state = State.confirmed
        mock_submission.speakers[0].avatar_url = "https://example.com/NEW-avatar.jpg"

        changed = batch_create_or_update_speakers([mock_submission], _ctx())

        assert changed == {"SPK001"}

    def test_returns_empty_set_with_no_update(self, mock_submission: Submission) -> None:
        """With --no-update existing rows are untouched, so nothing visual changed."""
        Speaker.objects.create(
            name="Old",
            biography="",
            avatar="https://example.com/old.jpg",
            pretalx_id="SPK001",
        )
        mock_submission.state = State.confirmed
        mock_submission.speakers[0].avatar_url = "https://example.com/new.jpg"

        changed = batch_create_or_update_speakers([mock_submission], _ctx(no_update=True))

        assert changed == set()


# ---------------------- collect_speakers_from_submissions Tests ----------------------


class TestCollectSpeakersFromSubmissions:
    """Tests for the collect_speakers_from_submissions function."""

    def test_collects_speakers_from_valid_submissions(
        self,
        mock_submission: Submission,
    ) -> None:
        """Test that speakers are collected from confirmed/accepted submissions."""
        mock_submission.state = State.confirmed
        submissions = [mock_submission]

        result = collect_speakers_from_submissions(submissions)

        assert len(result) == 2
        assert "SPK001" in result
        assert "SPK002" in result

    def test_skips_invalid_states(self, mock_submission: Submission) -> None:
        """Test that speakers from non-confirmed submissions are skipped."""
        mock_submission.state = State.submitted
        submissions = [mock_submission]

        result = collect_speakers_from_submissions(submissions)

        assert len(result) == 0

    def test_deduplicates_speakers(self, mock_submission: Submission) -> None:
        """Test that duplicate speakers are deduplicated."""
        mock_submission.state = State.confirmed

        # Create second submission with overlapping speakers
        submission2 = make_submission(
            code="DEF456",
            speakers=[mock_submission.speakers[0]],  # Same speaker
        )

        submissions = [mock_submission, submission2]

        result = collect_speakers_from_submissions(submissions)

        assert len(result) == 2  # Only 2 unique speakers


# ---------------------- Helper Method Tests ----------------------


class TestHelperMethods:
    """Tests for helper functions."""

    def test_submission_is_lightning_talk_with_type(self) -> None:
        """A submission whose type is a lightning-talk term is detected."""
        sub = make_submission(submission_type="Lightning Talks", track="PyData")

        assert submission_is_lightning_talk(sub) is True

    def test_submission_is_lightning_talk_with_track(self) -> None:
        """A submission whose track name is a lightning-talk term is detected."""
        sub = make_submission(submission_type="Talk", track="Lightning")

        assert submission_is_lightning_talk(sub) is True

    def test_submission_is_not_lightning_talk(
        self,
        mock_submission: Submission,
    ) -> None:
        """Test that regular talks are not detected as lightning talks."""
        result = submission_is_lightning_talk(mock_submission)

        assert result is False

    def test_submission_is_announcement(
        self,
        mock_submission: Submission,
    ) -> None:
        """Test announcement detection."""
        mock_submission.title = "Opening Session"

        result = submission_is_announcement(mock_submission)

        assert result is True

    def test_submission_is_not_announcement(
        self,
        mock_submission: Submission,
    ) -> None:
        """Test that regular talks are not detected as announcements."""
        result = submission_is_announcement(mock_submission)

        assert result is False


# ---------------------- VerbosityLevel Tests ----------------------


class TestVerbosityLevel:
    """Tests for VerbosityLevel enum."""

    def test_verbosity_values(self) -> None:
        """Test that verbosity levels have expected values."""
        assert VerbosityLevel.MINIMAL.value == 0
        assert VerbosityLevel.NORMAL.value == 1
        assert VerbosityLevel.DETAILED.value == 2
        assert VerbosityLevel.DEBUG.value == 3
        assert VerbosityLevel.TRACE.value == 4


# ---------------------- _log Tests ----------------------


class TestLogMethod:
    """Tests for the _log method."""

    def test_log_at_normal_verbosity(self, command: Command) -> None:
        """Test that messages at normal verbosity are logged."""
        command._log("Test message", VerbosityLevel.NORMAL, VerbosityLevel.NORMAL)

        assert "Test message" in command.stdout.getvalue()

    def test_log_skipped_when_below_threshold(self, command: Command) -> None:
        """Test that messages below threshold are not logged."""
        command._log("Test message", VerbosityLevel.NORMAL, VerbosityLevel.DETAILED)

        assert "Test message" not in command.stdout.getvalue()

    def test_log_with_error_style(self, command: Command) -> None:
        """Test that error style logs to stderr."""
        command._log("Error message", VerbosityLevel.NORMAL, VerbosityLevel.NORMAL, style="ERROR")

        assert "Error message" in command.stderr.getvalue()


# ---------------------- Integration-like Tests (with DB) ----------------------


@pytest.mark.django_db
class TestProcessSingleSubmission:
    """Tests for _process_single_submission method."""

    @patch("talks.management.commands._pretalx.mixins.create_talk")
    @patch("talks.management.commands._pretalx.mixins.add_speakers_to_talk")
    def test_creates_new_talk(
        self,
        mock_add_speakers: Mock,
        mock_create_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """Test that new talks are created."""
        mock_submission.state = State.confirmed

        # Create required room and speakers
        room = Room.objects.create(name="Main Hall", event=baker.make(Event))
        Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        # Mock create_talk to return a Talk
        talk = baker.make(Talk, title="Test Talk", room=room)
        mock_create_talk.return_value = talk

        ctx = _ctx(
            log_fn=command._log,
            skip_images=True,
            pretalx_event_url="https://pretalx.com/pyconde2099",
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "created"
        mock_create_talk.assert_called_once()

    def test_dry_run_does_not_create(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """Test that dry_run mode does not actually create talks but returns 'created'."""
        mock_submission.state = State.confirmed
        Room.objects.create(name="Main Hall", event=baker.make(Event))

        ctx = _ctx(
            log_fn=command._log,
            dry_run=True,
            skip_images=True,
            pretalx_event_url="https://pretalx.com",
        )

        result = command._process_single_submission(mock_submission, ctx)

        # Returns "created" to indicate what would happen, but no DB changes
        assert result == "created"
        assert Talk.objects.count() == 0

    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_updates_existing_talk_and_regenerates_image(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """Test that existing talks are updated and images are regenerated."""
        mock_submission.state = State.confirmed

        event = baker.make(Event)
        room = Room.objects.create(name="Main Hall", event=event)
        Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        pretalx_url = "https://pretalx.com/pyconde2099"
        existing_talk = baker.make(
            Talk,
            title="Old Title",
            room=room,
            event=event,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )

        ctx = _ctx(
            log_fn=command._log,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "updated"
        mock_update_talk.assert_called_once_with(
            existing_talk,
            mock_update_talk.call_args[0][1],  # SubmissionData
            mock_submission.speakers,
            ctx,
        )

    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_update_generates_image_when_not_skipped(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """Test that image generation runs on update when skip_images is False."""
        mock_submission.state = State.confirmed

        event = baker.make(Event)
        room = Room.objects.create(name="Main Hall", event=event)
        Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        pretalx_url = "https://pretalx.com/pyconde2099"
        existing_talk = baker.make(
            Talk,
            title="Old Title",
            room=room,
            event=event,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )

        command._image_generator = Mock()

        ctx = _ctx(
            log_fn=command._log,
            skip_images=False,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "updated"
        command._image_generator.generate.assert_called_once_with(existing_talk, ctx)

    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_update_skips_image_when_skip_images_set(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """Test that image generation is skipped on update when skip_images is True."""
        mock_submission.state = State.confirmed

        event = baker.make(Event)
        room = Room.objects.create(name="Main Hall", event=event)
        Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        pretalx_url = "https://pretalx.com/pyconde2099"
        baker.make(
            Talk,
            title="Old Title",
            room=room,
            event=event,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )

        command._image_generator = Mock()

        ctx = _ctx(
            log_fn=command._log,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "updated"
        command._image_generator.generate.assert_not_called()

    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_unchanged_talk_does_not_regenerate_image(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """When update_talk reports no changes, the result is 'unchanged' and no image is built."""
        mock_update_talk.return_value = False
        mock_submission.state = State.confirmed

        event = baker.make(Event)
        room = Room.objects.create(name="Main Hall", event=event)
        Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        pretalx_url = "https://pretalx.com/pyconde2099"
        baker.make(
            Talk,
            title="Old Title",
            room=room,
            event=event,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )

        command._image_generator = Mock()

        ctx = _ctx(
            log_fn=command._log,
            skip_images=False,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "unchanged"
        command._image_generator.generate.assert_not_called()

    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_regenerates_when_attached_speaker_visually_changed(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """An avatar/name change on a still-attached speaker triggers image regen."""
        mock_update_talk.return_value = False
        mock_submission.state = State.confirmed
        event = baker.make(Event)
        Room.objects.create(name="Main Hall", event=event)
        speaker = Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        pretalx_url = "https://pretalx.com/pyconde2099"
        existing_talk = baker.make(
            Talk,
            event=event,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )
        existing_talk.speakers.add(speaker)
        command._image_generator = Mock()
        # Simulate what _process_submissions populates.
        command._speakers_with_visual_change = frozenset({"SPK001"})

        ctx = _ctx(
            log_fn=command._log,
            skip_images=False,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        command._process_single_submission(mock_submission, ctx)

        command._image_generator.generate.assert_called_once_with(existing_talk, ctx)

    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_force_images_regenerates_unchanged_talk(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """--force-images regenerates the image even when nothing changed."""
        mock_update_talk.return_value = False
        mock_submission.state = State.confirmed

        event = baker.make(Event)
        room = Room.objects.create(name="Main Hall", event=event)
        Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        pretalx_url = "https://pretalx.com/pyconde2099"
        existing_talk = baker.make(
            Talk,
            title="Old Title",
            room=room,
            event=event,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )
        command._image_generator = Mock()

        ctx = _ctx(
            log_fn=command._log,
            skip_images=False,
            force_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        # Status still reflects the data diff: nothing changed.
        assert result == "unchanged"
        command._image_generator.generate.assert_called_once_with(existing_talk, ctx)

    @pytest.mark.parametrize("data_changed", [True, False])
    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_locked_image_is_never_replaced(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
        data_changed: bool,  # noqa: FBT001
    ) -> None:
        """A locked image survives a data change and even --force-images."""
        mock_update_talk.return_value = data_changed
        mock_submission.state = State.confirmed
        event = baker.make(Event)
        pretalx_url = "https://pretalx.com/pyconde2099"
        baker.make(
            Talk,
            event=event,
            image_locked=True,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )
        command._image_generator = Mock()
        ctx = _ctx(
            log_fn=command._log,
            skip_images=False,
            force_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        command._process_single_submission(mock_submission, ctx)

        command._image_generator.generate.assert_not_called()

    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_skip_images_overrides_force_images(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """--skip-images wins over --force-images when both are set."""
        mock_update_talk.return_value = False
        mock_submission.state = State.confirmed
        event = baker.make(Event)
        Room.objects.create(name="Main Hall", event=event)
        Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        pretalx_url = "https://pretalx.com/pyconde2099"
        baker.make(
            Talk,
            event=event,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )
        command._image_generator = Mock()

        ctx = _ctx(
            log_fn=command._log,
            skip_images=True,
            force_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        command._process_single_submission(mock_submission, ctx)

        command._image_generator.generate.assert_not_called()

    @patch("talks.management.commands._pretalx.mixins.update_talk")
    def test_regenerates_when_template_newer_than_image(
        self,
        mock_update_talk: Mock,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """A template touched after the existing image triggers image regen."""
        mock_update_talk.return_value = False
        mock_submission.state = State.confirmed
        event = baker.make(Event)
        Room.objects.create(name="Main Hall", event=event)
        Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")

        pretalx_url = "https://pretalx.com/pyconde2099"
        baker.make(
            Talk,
            event=event,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
        )
        command._image_generator = Mock()
        # Talk has no saved image (falsy) -> image_is_older_than returns True for any threshold.
        # Pretend the template was touched at epoch 1.0.
        command._template_mtime = 1.0

        ctx = _ctx(
            log_fn=command._log,
            skip_images=False,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        command._process_single_submission(mock_submission, ctx)

        command._image_generator.generate.assert_called_once()


# ---------------------- detect-only Tests ----------------------


@pytest.mark.django_db
class TestDetectOnlyMode:
    """``--detect-only`` records changes as PendingPretalxChange rows without touching Talks."""

    def test_detect_create_writes_pending_row(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """A new submission produces a CREATE pending row and leaves the Talk table alone."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        mock_submission.state = State.confirmed
        pretalx_url = "https://pretalx.com/evt"

        ctx = _ctx(
            log_fn=command._log,
            detect_only=True,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "detected"
        assert Talk.objects.count() == 0
        change = PendingPretalxChange.objects.get()
        assert change.kind == PendingPretalxChange.Kind.CREATE
        assert change.pretalx_code == mock_submission.code
        assert change.talk is None
        # Speakers should land in the diff so reviewers can see them.
        assert {s["code"] for s in change.speaker_diffs["added"]} == {"SPK001", "SPK002"}

    def test_detect_update_writes_pending_row_without_touching_talk(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """A diff against an existing Talk produces an UPDATE pending row, no DB writes to Talk."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        mock_submission.state = State.confirmed
        pretalx_url = "https://pretalx.com/evt"
        existing_talk = baker.make(
            Talk,
            title="Old Title",
            abstract="Old abstract",
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
            event=event,
        )
        original_updated_at = existing_talk.updated_at

        ctx = _ctx(
            log_fn=command._log,
            detect_only=True,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "detected"
        existing_talk.refresh_from_db()
        # Talk row untouched.
        assert existing_talk.title == "Old Title"
        assert existing_talk.updated_at == original_updated_at

        change = PendingPretalxChange.objects.get()
        assert change.kind == PendingPretalxChange.Kind.UPDATE
        assert change.talk == existing_talk
        assert "title" in change.field_diffs
        assert change.field_diffs["title"]["new"] == "Test Talk Title"

    @pytest.mark.parametrize(
        ("state", "talk_exists"),
        [(State.confirmed, False), (State.confirmed, True), (State.withdrawn, True)],
        ids=["create", "update", "delete"],
    )
    def test_dry_run_with_detect_only_records_nothing(
        self,
        command: Command,
        mock_submission: Submission,
        state: State,
        *,
        talk_exists: bool,
    ) -> None:
        """``--dry-run`` writes nothing, also when it is combined with ``--detect-only``."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        mock_submission.state = state
        pretalx_url = "https://pretalx.com/evt"
        if talk_exists:
            baker.make(
                Talk,
                title="Old Title",
                pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
                event=event,
            )

        ctx = _ctx(
            log_fn=command._log,
            detect_only=True,
            dry_run=True,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )
        # The class-level default list is shared; a full run resets it the same way.
        command._detected_changes = []

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "detected"
        assert not PendingPretalxChange.objects.exists()
        assert command._detected_changes == []

    def test_detect_does_not_create_rooms(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """Detect-only must not touch the Room table while building the field diff."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        mock_submission.state = State.confirmed
        pretalx_url = "https://pretalx.com/evt"
        # Existing talk has no room; the submission references "Main Hall", which is not
        # yet in the DB. Resolving it for the diff must not write a Room row.
        baker.make(
            Talk,
            title="Old Title",
            room=None,
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
            event=event,
        )
        assert Room.objects.count() == 0

        ctx = _ctx(
            log_fn=command._log,
            detect_only=True,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "detected"
        assert Room.objects.count() == 0
        # The room change is still recorded in the diff for the reviewer.
        change = PendingPretalxChange.objects.get()
        assert "room" in change.field_diffs
        assert change.field_diffs["room"]["new"] == "Main Hall"

    @pytest.mark.parametrize(
        ("mode", "should_prefetch"),
        [
            ({"detect_only": True}, False),
            ({"dry_run": True}, False),
            ({"no_avatars": True}, False),
            ({}, True),
        ],
    )
    def test_avatars_are_only_prefetched_when_an_image_will_be_drawn(
        self,
        command: Command,
        mock_submission: Submission,
        mocker: MockerFixture,
        mode: dict[str, bool],
        *,
        should_prefetch: bool,
    ) -> None:
        """
        Detect-only and dry-run skip the avatar warm-up, like they skip the bulk upserts.

        Neither mode ever reaches the image generator, so prefetching downloads one avatar per
        speaker and writes them all to disk for an image that is never drawn. The admin's "Check
        Pretalx now" button runs detect-only synchronously inside a web request, so that is a burst
        of outbound HTTP on a page load.
        """
        prefetch = mocker.patch(
            "talks.management.commands._pretalx.mixins.prefetch_avatars_for_submissions",
        )
        event = Event.objects.create(slug="evt-avatars", name="Evt", year=2099)
        ctx = _ctx(
            log_fn=command._log,
            skip_images=True,
            pretalx_event_url="https://pretalx.com/evt",
            event_obj=event,
            **mode,
        )

        command._prefetch_avatars([mock_submission], ctx)

        assert prefetch.called is should_prefetch

    def test_detect_no_changes_yields_unchanged(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """When the local Talk already matches Pretalx, no pending row is written."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        mock_submission.state = State.confirmed
        pretalx_url = "https://pretalx.com/evt"
        room = Room.objects.create(name="Main Hall", event=event)
        speaker1 = Speaker.objects.create(
            name="John Cleese",
            pretalx_id="SPK001",
            event=event,
            biography="Speaker bio",
            avatar="https://example.com/avatar.jpg",
        )
        speaker2 = Speaker.objects.create(
            name="Eric Idle",
            pretalx_id="SPK002",
            event=event,
            biography="Another bio",
            avatar="https://example.com/avatar2.jpg",
        )

        # Build a Talk that matches the mock_submission exactly.
        talk = Talk.objects.create(
            presentation_type="Talk",
            title=mock_submission.title,
            abstract=mock_submission.abstract,
            description=mock_submission.description,
            start_time=mock_submission.start,
            duration=timedelta(minutes=mock_submission.duration),
            room=room,
            track="Data Science",
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
            event=event,
        )
        talk.speakers.add(speaker1, speaker2)

        ctx = _ctx(
            log_fn=command._log,
            detect_only=True,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "unchanged"
        assert PendingPretalxChange.objects.count() == 0

    def test_detect_pure_room_rename_is_recorded(self, command: Command) -> None:
        """A room renamed on Pretalx (same id, new name) is recorded without writing."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        pretalx_url = "https://pretalx.com/evt"
        # The submission references room id 4993, now renamed to "New Hall".
        mock_submission = make_submission(room="New Hall", room_id=4993)
        # The local room carries that id but the OLD name; every other field matches.
        room = Room.objects.create(event=event, name="Old Hall", pretalx_id=4993)
        speaker1 = Speaker.objects.create(name="John Cleese", pretalx_id="SPK001")
        speaker2 = Speaker.objects.create(name="Eric Idle", pretalx_id="SPK002")
        talk = Talk.objects.create(
            presentation_type="Talk",
            title=mock_submission.title,
            abstract=mock_submission.abstract,
            description=mock_submission.description,
            start_time=mock_submission.start,
            duration=timedelta(minutes=mock_submission.duration),
            room=room,
            track="Data Science",
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
            event=event,
        )
        talk.speakers.add(speaker1, speaker2)

        ctx = _ctx(
            log_fn=command._log,
            detect_only=True,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "detected"
        # Detect-only never renames the room.
        room.refresh_from_db()
        assert room.name == "Old Hall"
        change = PendingPretalxChange.objects.get()
        assert change.kind == PendingPretalxChange.Kind.UPDATE
        room_diff = change.field_diffs["room"]
        assert room_diff["old"] == "Old Hall"
        assert room_diff["new"] == "New Hall"
        assert room_diff["new_pretalx_id"] == 4993

    def test_detect_cancelled_writes_delete_pending(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """A submission whose state is no longer confirmed/accepted produces a DELETE row."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        mock_submission.state = State.rejected
        pretalx_url = "https://pretalx.com/evt"
        existing_talk = baker.make(
            Talk,
            title="Doomed Talk",
            pretalx_link=f"{pretalx_url}/talk/{mock_submission.code}",
            event=event,
        )

        ctx = _ctx(
            log_fn=command._log,
            detect_only=True,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "detected"
        assert Talk.objects.filter(pk=existing_talk.pk).exists()  # not deleted
        change = PendingPretalxChange.objects.get()
        assert change.kind == PendingPretalxChange.Kind.DELETE
        assert change.talk == existing_talk

    def test_detect_idempotent_reupserts_open_row(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """Re-running detect for an unchanged-detection submission reuses the same row."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        mock_submission.state = State.confirmed
        pretalx_url = "https://pretalx.com/evt"

        ctx = _ctx(
            log_fn=command._log,
            detect_only=True,
            skip_images=True,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )

        command._process_single_submission(mock_submission, ctx)
        command._process_single_submission(mock_submission, ctx)

        assert PendingPretalxChange.objects.count() == 1


@pytest.mark.django_db
class TestMatchBySubmissionCode:
    """Existing talks are found by Pretalx code within the event, not by the full link."""

    OLD_URL = "http://pretalx.example.org/evt"
    NEW_URL = "https://pretalx.com/evt"

    def test_changed_url_updates_the_talk_and_its_link(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """A new Pretalx URL updates the existing talk instead of creating a second one."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        talk = baker.make(
            Talk,
            title=mock_submission.title,
            event=event,
            pretalx_link=f"{self.OLD_URL}/talk/{mock_submission.code}",
        )
        ctx = _ctx(skip_images=True, pretalx_event_url=self.NEW_URL, event_obj=event)

        result = command._process_single_submission(mock_submission, ctx)

        assert result == "updated"
        assert Talk.objects.count() == 1
        talk.refresh_from_db()
        assert talk.pretalx_link == f"{self.NEW_URL}/talk/{mock_submission.code}"

    def test_detect_only_records_the_link_change_as_update(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """In detect-only mode the URL change is a reviewable UPDATE, never a CREATE."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        old_link = f"{self.OLD_URL}/talk/{mock_submission.code}"
        talk = baker.make(Talk, event=event, pretalx_link=old_link)
        ctx = _ctx(
            detect_only=True,
            skip_images=True,
            pretalx_event_url=self.NEW_URL,
            event_obj=event,
        )

        command._process_single_submission(mock_submission, ctx)

        change = PendingPretalxChange.objects.get()
        assert change.kind == PendingPretalxChange.Kind.UPDATE
        assert change.talk == talk
        assert change.field_diffs["pretalx_link"] == {
            "old": old_link,
            "new": f"{self.NEW_URL}/talk/{mock_submission.code}",
        }

    def test_same_code_in_another_event_is_not_matched(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """The code is only unique within an event, so another event's talk stays untouched."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        other_event = Event.objects.create(slug="other", name="Other", year=2098)
        other_talk = baker.make(
            Talk,
            title="Other Event Talk",
            event=other_event,
            pretalx_link=f"https://pretalx.com/other/talk/{mock_submission.code}",
        )
        ctx = _ctx(
            detect_only=True,
            skip_images=True,
            pretalx_event_url=self.NEW_URL,
            event_obj=event,
        )

        command._process_single_submission(mock_submission, ctx)

        change = PendingPretalxChange.objects.get()
        assert change.kind == PendingPretalxChange.Kind.CREATE
        other_talk.refresh_from_db()
        assert other_talk.title == "Other Event Talk"

    def test_code_is_matched_as_a_whole_path_segment(
        self,
        command: Command,
        mock_submission: Submission,
    ) -> None:
        """A talk whose code merely ends with the submission code is a different talk."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        baker.make(
            Talk,
            event=event,
            pretalx_link=f"{self.NEW_URL}/talk/X{mock_submission.code}",
        )
        ctx = _ctx(
            detect_only=True,
            skip_images=True,
            pretalx_event_url=self.NEW_URL,
            event_obj=event,
        )

        command._process_single_submission(mock_submission, ctx)

        assert PendingPretalxChange.objects.get().kind == PendingPretalxChange.Kind.CREATE


@pytest.mark.django_db
class TestRecordPendingChangeRace:
    """``record_pending_change`` survives a concurrent insert of the same open row."""

    def test_recovers_from_concurrent_insert(self) -> None:
        """An IntegrityError on create falls back to the row the other run made, and keeps it."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        # The row a concurrent detect run committed between our lookup and our insert.
        concurrent = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="ABC123",
            kind=PendingPretalxChange.Kind.CREATE,
            field_diffs={},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"title": "stale"},
        )

        # First lookup misses (we haven't seen the row yet); create hits the partial
        # unique constraint; the recovery lookup finds the concurrent row.
        with patch.object(pending_mod, "_find_open_change", side_effect=[None, concurrent]):
            change, created = record_pending_change(
                event=event,
                pretalx_code="ABC123",
                kind=PendingPretalxChange.Kind.CREATE,
                talk=None,
                field_diffs={},
                speaker_diffs={"added": [], "removed": []},
                pretalx_payload={"title": "stale"},
            )

        assert created is False
        assert change.pk == concurrent.pk
        assert change.is_pending

    def test_replaces_a_concurrent_row_that_says_something_else(self) -> None:
        """The other run saw an older state of the submission: its row is closed, not rewritten."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        concurrent = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="ABC123",
            kind=PendingPretalxChange.Kind.CREATE,
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"title": "stale"},
        )

        with patch.object(pending_mod, "_find_open_change", side_effect=[None, concurrent]):
            change, created = record_pending_change(
                event=event,
                pretalx_code="ABC123",
                kind=PendingPretalxChange.Kind.CREATE,
                talk=None,
                field_diffs={},
                speaker_diffs={"added": [], "removed": []},
                pretalx_payload={"title": "fresh"},
            )

        assert created is True
        assert change.pretalx_payload == {"title": "fresh"}
        concurrent.refresh_from_db()
        assert concurrent.is_dismissed
        assert concurrent.pretalx_payload == {"title": "stale"}

    def test_propagates_when_no_conflicting_row(self) -> None:
        """A genuine IntegrityError with no open row to recover propagates."""
        event = Event.objects.create(slug="evt2", name="Evt2", year=2099)
        with (
            patch.object(pending_mod, "_find_open_change", side_effect=[None, None]),
            patch.object(
                PendingPretalxChange.objects,
                "create",
                side_effect=IntegrityError("boom"),
            ),
            pytest.raises(IntegrityError),
        ):
            record_pending_change(
                event=event,
                pretalx_code="ZZZ",
                kind=PendingPretalxChange.Kind.CREATE,
                talk=None,
                field_diffs={},
                speaker_diffs={"added": [], "removed": []},
                pretalx_payload={},
            )


# ---------------------- Command._fetch_submissions Tests ----------------------


class TestCommandFetchSubmissions:
    """Command._fetch_submissions logs a fetch error and raises it as a CommandError."""

    _TARGET = "talks.management.commands.import_pretalx_talks.fetch_submissions"

    def test_raises_and_logs_on_failure(
        self,
        command: Command,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An exhausted-retry failure (reraised by fetch_submissions) is logged and raised."""

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            msg = "network down"
            raise RuntimeError(msg)

        monkeypatch.setattr(self._TARGET, _boom)
        entries: list[tuple[str, str | None]] = []
        ctx = _ctx(log_fn=lambda m, _v, _ml, s=None: entries.append((m, s)))

        with pytest.raises(CommandError, match="network down"):
            command._fetch_submissions(Mock(), "evt", ctx)

        assert any("Failed to fetch talks:" in m and s == "ERROR" for m, s in entries)

    def test_returns_list_and_logs_count_on_success(
        self,
        command: Command,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A successful fetch is returned and the count is logged."""
        subs = [make_submission(code="A"), make_submission(code="B")]
        monkeypatch.setattr(self._TARGET, lambda *_a, **_k: subs)
        entries: list[tuple[str, str | None]] = []
        ctx = _ctx(log_fn=lambda m, _v, _ml, s=None: entries.append((m, s)))

        result = command._fetch_submissions(Mock(), "evt", ctx)

        assert result == subs
        assert any("Fetched 2 talks" in m for m, _ in entries)


@pytest.mark.django_db
class TestUpdateTalkReschedule:
    """``update_talk`` writes the derived end_time when Pretalx moves a talk."""

    def test_reschedule_persists_the_new_end_time(self, command: Command) -> None:
        """
        A moved slot updates end_time, not just start_time.

        ``update_talk`` saves with ``update_fields`` naming only the fields that differ, and
        ``end_time`` is derived rather than diffed, so it was assigned to the instance and then
        dropped by the partial write. The stale value drives the detail page's finish time, the
        "Happening Now" / "Completed" filters, and the room overlap check.

        Everywhere else in this file ``update_talk`` is mocked, which is why this went unnoticed.
        """
        event = Event.objects.create(slug="moved-evt", name="Moved Evt", year=2099)
        pretalx_url = "https://pretalx.com/moved-evt"
        submission = make_submission(
            code="MOVED1",
            title="Moved talk",
            state=State.confirmed,
            duration=30,
            room="Main Hall",
            start=datetime(2026, 6, 1, 11, 0, tzinfo=UTC),
            submission_type="Talk",
            speakers=[],
        )
        talk = baker.make(
            Talk,
            title="Moved talk",
            event=event,
            start_time=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
            pretalx_link=f"{pretalx_url}/talk/{submission.code}",
        )
        talk.refresh_from_db()
        assert talk.end_time == datetime(2026, 6, 1, 10, 30, tzinfo=UTC)

        ctx = _ctx(
            log_fn=command._log,
            pretalx_event_url=pretalx_url,
            event_obj=event,
        )
        changed = update_talk(talk, SubmissionData(submission, pretalx_url), [], ctx)

        talk.refresh_from_db()
        assert changed is True
        assert talk.start_time == datetime(2026, 6, 1, 11, 0, tzinfo=UTC)
        assert talk.end_time == datetime(2026, 6, 1, 11, 30, tzinfo=UTC)


@pytest.mark.django_db
class TestOneSavepointPerSubmission:
    """A submission that fails halfway leaves nothing behind and does not stop the run."""

    def test_failure_after_create_rolls_back_that_talk(
        self,
        command: Command,
        mock_submission: Submission,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A talk whose speakers fail to link is rolled back, not left without speakers."""
        event = Event.objects.create(slug="atomic", name="Atomic", year=2099)
        ctx = _ctx(event_obj=event, pretalx_event_url="https://pretalx.com/atomic")

        def _fail(*_args: Any, **_kwargs: Any) -> None:
            msg = "speaker sync failed"
            raise RuntimeError(msg)

        monkeypatch.setattr("talks.management.commands._pretalx.mixins.add_speakers_to_talk", _fail)
        stats = _new_stats(1)

        command._process_one_with_stats(mock_submission, ctx, stats)

        assert stats["failed"] == 1
        assert not Talk.objects.filter(event=event).exists()


@pytest.mark.django_db
class TestCardFailureKeepsTheTalk:
    """The social card is drawn after the talk is saved, so it can fail on its own."""

    URL = "https://pretalx.com/cards"

    def _run(self, command: Command, submission: Submission, event: Event) -> dict[Any, int]:
        command._image_generator = Mock()
        command._image_generator.generate.side_effect = FileNotFoundError("no template")
        ctx = _ctx(
            log_fn=command._log, no_avatars=True, event_obj=event, pretalx_event_url=self.URL
        )
        return dict(command._process_submissions([submission], ctx))

    def test_a_new_talk_is_kept(self, command: Command, mock_submission: Submission) -> None:
        """A missing template costs the card, not the talk and its speakers."""
        event = Event.objects.create(slug="cards", name="Cards", year=2099)

        stats = self._run(command, mock_submission, event)

        assert Talk.objects.get(event=event).speakers.count() == 2
        assert (stats["created"], stats["failed"], stats["cards_failed"]) == (1, 0, 1)
        assert "0 failed, 1 cards failed" in command.stdout.getvalue()  # type: ignore[attr-defined]

    def test_an_update_is_kept(self, command: Command, mock_submission: Submission) -> None:
        """An existing talk gets its new title although its card could not be redrawn."""
        event = Event.objects.create(slug="cards", name="Cards", year=2099)
        talk = baker.make(
            Talk, event=event, title="Old", pretalx_link=f"{self.URL}/talk/{mock_submission.code}"
        )

        stats = self._run(command, mock_submission, event)

        talk.refresh_from_db()
        assert talk.title == mock_submission.title
        assert (stats["updated"], stats["failed"], stats["cards_failed"]) == (1, 0, 1)

    def test_the_run_still_exits_with_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Cron only sees the exit status, so a missing card is reported there too."""
        monkeypatch.setattr(
            "talks.management.commands.import_pretalx_talks.fetch_submissions",
            lambda *_a, **_k: [make_submission(code="CARD01")],
        )

        with pytest.raises(CommandError, match=r"^1 social cards could not be generated\.$"):
            call_command(
                "import_pretalx_talks",
                "--event-slug=no-template-evt",
                "--event-name=No Template",
                "--api-token=tok",
                "--no-avatars",
                stdout=StringIO(),
                stderr=StringIO(),
            )
        assert Talk.objects.filter(event__slug="no-template-evt").exists()


@pytest.mark.django_db
class TestOutdatedCardsAreCleared:
    """A card never outlives the title, speakers or photo it shows, whatever the run does next."""

    URL = "https://pretalx.com/evt"

    def _talk_with_card(self, submission: Submission, event: Event, **fields: Any) -> Talk:
        """Build a local talk that shows an old name for the submission's first speaker."""
        talk: Talk = baker.make(
            Talk, event=event, pretalx_link=f"{self.URL}/talk/{submission.code}", **fields
        )
        talk.image = f"talk_images/evt/talk_{talk.pk}.webp"
        talk.save(update_fields=["image"])
        return talk

    def _run(self, command: Command, submission: Submission, event: Event, **flags: Any) -> None:
        ctx = _ctx(
            log_fn=command._log,
            no_avatars=True,
            event_obj=event,
            pretalx_event_url=self.URL,
            **flags,
        )
        command._process_submissions([submission], ctx)

    @pytest.mark.parametrize("flags", [{"skip_images": True}, {"skip_images": False}])
    def test_a_renamed_speaker_clears_all_their_cards(
        self, command: Command, mock_submission: Submission, flags: dict[str, bool]
    ) -> None:
        """
        Also that of a talk this run does not draw.

        Another event keeps its card and profile.
        """
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        past = Event.objects.create(slug="past", name="Past", year=2098)
        by_hand = baker.make(Talk, event=event)
        cards = [
            self._talk_with_card(mock_submission, event, title=mock_submission.title),
            by_hand,
            self._talk_with_card(mock_submission, past),
        ]
        by_hand.image = f"talk_images/evt/talk_{by_hand.pk}.webp"
        by_hand.save(update_fields=["image"])
        for talk in cards:
            profile, _created = Speaker.objects.get_or_create(
                event=talk.event, pretalx_id="SPK001", defaults={"name": "Old Name"}
            )
            talk.speakers.add(profile)
        command._image_generator = Mock()
        command._image_generator.generate.side_effect = RuntimeError("no font")

        self._run(command, mock_submission, event, **flags)

        for talk in cards:
            talk.refresh_from_db()
        assert [bool(talk.image) for talk in cards] == [False, False, True]
        assert Speaker.objects.get(event=past).name == "Old Name"

    def test_a_new_title_clears_the_card_with_skip_images(
        self, command: Command, mock_submission: Submission
    ) -> None:
        """The next run with images finds no card and draws one."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        talk = self._talk_with_card(mock_submission, event, title="Old title")

        self._run(command, mock_submission, event, skip_images=True)

        talk.refresh_from_db()
        assert not talk.image

    def test_a_change_the_card_does_not_show_keeps_it(
        self, command: Command, mock_submission: Submission
    ) -> None:
        """A new abstract alone leaves the card in place."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        talk = self._talk_with_card(mock_submission, event)
        self._run(command, mock_submission, event, skip_images=True)
        talk.refresh_from_db()
        talk.image = f"talk_images/evt/talk_{talk.pk}.webp"
        talk.save(update_fields=["image"])
        mock_submission.abstract = "A new abstract"

        self._run(command, mock_submission, event, skip_images=True)

        talk.refresh_from_db()
        assert talk.abstract == "A new abstract"
        assert talk.image


@pytest.mark.django_db
class TestWithdrawnTalks:
    """A withdrawn submission deletes its talk, but only when the run may change talks."""

    URL = "https://pretalx.com/evt"

    def _process(self, command: Command, **flags: Any) -> dict[Any, int]:
        """Process a withdrawn submission without speakers, whose talk is still here."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        baker.make(Talk, event=event, pretalx_link=f"{self.URL}/talk/GONE01")
        ctx = _ctx(
            log_fn=command._log,
            skip_images=True,
            event_obj=event,
            pretalx_event_url=self.URL,
            **flags,
        )
        submission = make_submission(code="GONE01", state=State.withdrawn, speakers=[])
        return dict(command._process_submissions([submission], ctx))

    def test_deleted_even_when_it_would_not_pass_the_import_checks(
        self, command: Command, settings: Settings
    ) -> None:
        """A withdrawn talk without speakers used to be skipped as invalid and stayed online."""
        settings.IMPORT_TALKS_WITHOUT_SPEAKERS = False

        stats = self._process(command)

        assert (stats["deleted"], stats["skipped"]) == (1, 0)
        assert not Talk.objects.exists()

    @pytest.mark.parametrize(
        ("name", "kept"), [("talk_1.webp", False), ("custom_banner.png", True)]
    )
    @pytest.mark.parametrize("applied", [False, True])
    def test_the_card_file_goes_with_the_talk(
        self,
        command: Command,
        settings: Settings,
        tmp_path: Path,
        django_capture_on_commit_callbacks: Callable[..., Any],
        *,
        name: str,
        kept: bool,
        applied: bool,
    ) -> None:
        """Deleted by an import or by applying a DELETE; an uploaded image is left on disk."""
        settings.MEDIA_ROOT = tmp_path
        (tmp_path / name).write_bytes(b"card")
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        talk = baker.make(Talk, event=event, image=name, pretalx_link=f"{self.URL}/talk/GONE01")
        submission = make_submission(code="GONE01", state=State.withdrawn)

        with django_capture_on_commit_callbacks(execute=True):
            if applied:
                change = PendingPretalxChange.objects.create(
                    event=event, talk=talk, kind=PendingPretalxChange.Kind.DELETE
                )
                apply_change(change)
            else:
                ctx = _ctx(skip_images=True, event_obj=event, pretalx_event_url=self.URL)
                command._process_single_submission(submission, ctx)

        assert not Talk.objects.exists()
        assert (tmp_path / name).exists() is kept

    @pytest.mark.parametrize("flags", [{}, {"detect_only": True}])
    def test_no_update_keeps_the_talk(
        self, command: Command, settings: Settings, flags: dict[str, bool]
    ) -> None:
        """--no-update leaves existing talks alone, so it neither deletes nor proposes to."""
        settings.IMPORT_TALKS_WITHOUT_SPEAKERS = True

        stats = self._process(command, no_update=True, **flags)

        assert (stats["deleted"], stats["skipped"]) == (0, 1)
        assert Talk.objects.exists()
        assert not PendingPretalxChange.objects.exists()


@pytest.mark.django_db
class TestFirstRunOfAnEvent:
    """The event row of a first run is only written for real, and gets its name in the end."""

    def _run(self, *flags: str) -> None:
        call_command(
            "import_pretalx_talks",
            "--event-slug=first-evt",
            "--api-token=tok",
            "--skip-images",
            "--no-use-cache",
            *flags,
            stdout=StringIO(),
            stderr=StringIO(),
        )

    def test_dry_run_creates_nothing(self, httpx2_mock: respx.Router) -> None:
        """The whole simulation runs without an event row and leaves none."""
        submission = make_submission(code="NEW001").model_dump(mode="json")
        httpx2_mock.get(host="pretalx.com", path="/api/events/first-evt/submissions/").respond(
            json={"count": 1, "next": None, "results": [submission]}
        )

        self._run("--dry-run")

        assert not Event.objects.filter(slug="first-evt").exists()
        assert not Talk.objects.exists()

    def test_the_name_is_fetched_again_after_a_failed_first_run(
        self, httpx2_mock: respx.Router
    ) -> None:
        """The slug stood in for the name, and the second run used to take it for a real one."""
        name = httpx2_mock.get(host="pretalx.com", path="/api/events/first-evt/")
        name.respond(401)
        with pytest.raises(CommandError):
            self._run()
        assert Event.objects.get(slug="first-evt").name == "first-evt"
        name.respond(json={"name": {"en": "First Conference"}, "slug": "first-evt"})
        httpx2_mock.get(host="pretalx.com", path="/api/events/first-evt/submissions/").respond(
            json={"count": 0, "next": None, "results": []}
        )

        self._run()

        assert Event.objects.get(slug="first-evt").name == "First Conference"


@pytest.mark.django_db
class TestCommandFailureStatus:
    """A failed run raises CommandError, so cron sees a non-zero exit and the admin an error."""

    _FETCH = "talks.management.commands.import_pretalx_talks.fetch_submissions"

    def _run(self) -> None:
        call_command(
            "import_pretalx_talks",
            "--event-slug=fail-evt",
            "--event-name=Fail",
            "--api-token=tok",
            "--skip-images",
            stdout=StringIO(),
            stderr=StringIO(),
        )

    def test_failed_fetch_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A fetch that gives up after its retries is a failed run, not a quiet success."""

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            msg = "401 Unauthorized"
            raise RuntimeError(msg)

        monkeypatch.setattr(self._FETCH, _boom)

        with pytest.raises(CommandError, match="Failed to fetch talks"):
            self._run()

    def test_failed_submission_raises_after_the_summary(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One failed talk fails the run, but the other talks are still imported first."""

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            msg = "speaker sync failed"
            raise RuntimeError(msg)

        monkeypatch.setattr(self._FETCH, lambda *_a, **_k: [make_submission(code="BAD01")])
        monkeypatch.setattr("talks.management.commands._pretalx.mixins.add_speakers_to_talk", _boom)
        out = StringIO()

        with pytest.raises(CommandError, match=r"1 of 1 submissions failed"):
            call_command(
                "import_pretalx_talks",
                "--event-slug=fail-evt",
                "--event-name=Fail",
                "--api-token=tok",
                "--skip-images",
                stdout=out,
                stderr=StringIO(),
            )

        assert "1 failed" in out.getvalue()

    def test_unexpected_error_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An error outside the per-submission loop is reported as a failed run."""

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            msg = "bad payload"
            raise ValueError(msg)

        monkeypatch.setattr(self._FETCH, lambda *_a, **_k: [make_submission(code="A")])
        monkeypatch.setattr(
            "talks.management.commands.import_pretalx_talks.Command._process_submissions", _boom
        )

        with pytest.raises(CommandError, match="bad payload"):
            self._run()

    def test_missing_event_slug_raises(self, settings: Settings) -> None:
        """With no slug from any source the run did nothing, which must not look like success."""
        settings.DEFAULT_EVENT = ""

        with pytest.raises(CommandError, match="No event slug"):
            call_command(
                "import_pretalx_talks",
                "--event-slug=",
                "--api-token=tok",
                stdout=StringIO(),
                stderr=StringIO(),
            )

    def test_bad_pretalx_url_raises(self) -> None:
        """A URL with no event path is a clear error, not a traceback from inside the split."""
        with pytest.raises(CommandError, match="Not a Pretalx event URL"):
            call_command(
                "import_pretalx_talks",
                "--event-slug=evt",
                "--pretalx-event-url=pretalx.com",
                "--api-token=tok",
                stdout=StringIO(),
                stderr=StringIO(),
            )


@pytest.mark.django_db
class TestObsoletePendingChangesAreClosed:
    """An open pending row is dismissed once a run finds the local talk matches Pretalx."""

    PRETALX_URL = "https://pretalx.com/evt"

    def _event(self) -> Event:
        return Event.objects.create(slug="evt", name="Evt", year=2099)

    def _matching_talk(self, event: Event, submission: Submission) -> Talk:
        """Build a local talk identical to *submission*, as a past import would have left it."""
        assert submission.start is not None
        assert submission.duration is not None
        talk = Talk.objects.create(
            presentation_type="Talk",
            title=submission.title,
            abstract=submission.abstract,
            description=submission.description,
            start_time=submission.start,
            duration=timedelta(minutes=submission.duration),
            room=Room.objects.create(name="Main Hall", event=event),
            track="Data Science",
            pretalx_link=f"{self.PRETALX_URL}/talk/{submission.code}",
            event=event,
        )
        talk.speakers.add(
            Speaker.objects.create(
                name="John Cleese",
                pretalx_id="SPK001",
                event=event,
                biography="Speaker bio",
                avatar="https://example.com/avatar.jpg",
            ),
            Speaker.objects.create(
                name="Eric Idle",
                pretalx_id="SPK002",
                event=event,
                biography="Another bio",
                avatar="https://example.com/avatar2.jpg",
            ),
        )
        return talk

    def _open_change(
        self, event: Event, code: str, kind: str, talk: Talk | None = None
    ) -> PendingPretalxChange:
        return PendingPretalxChange.objects.create(
            event=event,
            pretalx_code=code,
            kind=kind,
            talk=talk,
            field_diffs={},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={},
        )

    def _ctx(self, command: Command, event: Event, **overrides: Any) -> ImportContext:
        return _ctx(
            log_fn=command._log,
            skip_images=True,
            pretalx_event_url=self.PRETALX_URL,
            event_obj=event,
            **overrides,
        )

    def test_reconfirmed_talk_closes_its_stale_delete(
        self, command: Command, mock_submission: Submission
    ) -> None:
        """A DELETE recorded while the talk was withdrawn closes when it is confirmed again."""
        event = self._event()
        talk = self._matching_talk(event, mock_submission)
        change = self._open_change(
            event, mock_submission.code, PendingPretalxChange.Kind.DELETE, talk
        )

        result = command._process_single_submission(
            mock_submission, self._ctx(command, event, detect_only=True)
        )

        assert result == "unchanged"
        change.refresh_from_db()
        assert change.is_dismissed
        assert change.dismissed_by is None
        assert Talk.objects.filter(pk=talk.pk).exists()

    def test_direct_import_closes_the_create_it_made_obsolete(
        self, command: Command, mock_submission: Submission
    ) -> None:
        """A direct import that creates the talk closes the open CREATE for it."""
        event = self._event()
        change = self._open_change(event, mock_submission.code, PendingPretalxChange.Kind.CREATE)

        result = command._process_single_submission(mock_submission, self._ctx(command, event))

        assert result == "created"
        change.refresh_from_db()
        assert change.is_dismissed

    def test_cancelled_submission_without_talk_closes_its_create(
        self, command: Command, mock_submission: Submission
    ) -> None:
        """A CREATE for a submission that was then withdrawn has nothing left to create."""
        event = self._event()
        mock_submission.state = State.withdrawn
        change = self._open_change(event, mock_submission.code, PendingPretalxChange.Kind.CREATE)

        command._process_single_submission(
            mock_submission, self._ctx(command, event, detect_only=True)
        )

        change.refresh_from_db()
        assert change.is_dismissed

    @pytest.mark.parametrize("flag", ["dry_run", "no_update"])
    def test_run_that_leaves_the_talk_alone_keeps_the_row(
        self, command: Command, mock_submission: Submission, flag: str
    ) -> None:
        """A dry run or --no-update did not sync the talk, so the open row stays."""
        event = self._event()
        baker.make(Talk, title="Old", event=event, pretalx_link=f"{self.PRETALX_URL}/talk/ABC123")
        change = self._open_change(event, mock_submission.code, PendingPretalxChange.Kind.UPDATE)

        command._process_single_submission(
            mock_submission, self._ctx(command, event, **{flag: True})
        )

        change.refresh_from_db()
        assert change.is_pending

    def test_the_same_detection_keeps_the_row_and_another_one_replaces_it(
        self, command: Command, mock_submission: Submission
    ) -> None:
        """An admin page may still show the row, so it never gets other content."""
        event = self._event()
        baker.make(Talk, title="Old", event=event, pretalx_link=f"{self.PRETALX_URL}/talk/ABC123")
        change = self._open_change(event, mock_submission.code, PendingPretalxChange.Kind.UPDATE)

        result = command._process_single_submission(
            mock_submission, self._ctx(command, event, detect_only=True)
        )

        assert result == "detected"
        change.refresh_from_db()
        assert change.is_dismissed, "it had other content"
        assert change.dismissed_by is None
        fresh = PendingPretalxChange.objects.get(dismissed_at=None)

        command._process_single_submission(
            mock_submission, self._ctx(command, event, detect_only=True)
        )

        assert PendingPretalxChange.objects.get(dismissed_at=None) == fresh


@pytest.mark.django_db
def test_a_hidden_talk_stays_hidden_when_it_is_confirmed_again(
    client: Client, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """``hide`` exists only in our row, so an import must not delete and recreate that row."""
    settings.PRETALX_API_TOKEN = "dummy"
    event = Event.objects.create(slug="evt", name="Evt", visibility=Event.Visibility.PUBLIC)

    def _sync(state: str, *flags: str) -> None:
        submission = make_submission(code="ABC123", title="Embargoed", state=state)
        module = "talks.management.commands.import_pretalx_talks"
        monkeypatch.setattr(f"{module}.fetch_submissions", lambda *_args, **_kwargs: [submission])
        call_command("import_pretalx_talks", "--event-slug=evt", "--skip-images", *flags)

    _sync("confirmed", "--no-avatars")
    _sync("withdrawn", "--detect-only")
    assert PendingPretalxChange.objects.get().is_pending
    Talk.objects.update(hide=True)
    _sync("withdrawn", "--detect-only")
    assert not PendingPretalxChange.objects.filter(dismissed_at=None).exists()
    _sync("withdrawn")
    _sync("confirmed", "--no-avatars")

    assert Talk.objects.get().hide
    page = client.get(reverse("talk_list"), {"event": event.pk})
    assert "Embargoed" not in page.content.decode()
