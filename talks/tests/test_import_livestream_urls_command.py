"""Unit tests for the import_livestream_urls management command."""

# ruff: noqa: DTZ001 PLR2004

from datetime import datetime
from io import StringIO
from typing import Any
from unittest.mock import MagicMock, patch

import httpx2
import pandas as pd
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from model_bakery import baker

from events.models import Event
from talks.management.commands.import_livestream_urls import Command
from talks.models import Room, Streaming


@pytest.fixture
def command() -> Command:
    """Create a Command instance with mocked stdout/stderr."""
    cmd = Command()
    cmd.stdout = StringIO()  # type: ignore[assignment]
    cmd.stderr = StringIO()  # type: ignore[assignment]
    return cmd


@pytest.fixture
def sample_dataframe() -> pd.DataFrame:
    """Create a sample DataFrame matching spreadsheet format."""
    return pd.DataFrame(
        {
            "Room": ["Titanium", "Helium", "Nonexistent"],
            "Start Time": pd.to_datetime(
                ["2025-06-01 09:00", "2025-06-01 10:00", "2025-06-01 11:00"],
            ).tz_localize("Europe/Berlin"),
            "End Time": pd.to_datetime(
                ["2025-06-01 12:00", "2025-06-01 13:00", "2025-06-01 14:00"],
            ).tz_localize("Europe/Berlin"),
            "Embed Link": [
                "https://youtube.com/live1",
                "https://youtube.com/live2",
                "https://youtube.com/live3",
            ],
            "Vimeo / Restream": ["Vimeo", "Vimeo", "Vimeo"],
        },
    )


def _import_sheet(*flags: str) -> str:
    """Run the command on the mocked sheet and return its output."""
    stdout = StringIO()
    call_command(
        "import_livestream_urls",
        "--livestreams-sheet-id=test-id",
        "--livestreams-worksheet-name=Sheet1",
        *flags,
        stdout=stdout,
    )
    return stdout.getvalue()


# ---------------------------------------------------------------------------
# get_room
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestGetRoom:
    """Verify get_room resolves room names, handles whitespace, and returns None for unknowns."""

    def test_existing_room(self, command: Command) -> None:
        """Return the Room object when a room with a matching name exists."""
        room = baker.make(Room, name="Titanium")
        result = command.get_room("Titanium")
        assert result == room

    def test_room_with_whitespace(self, command: Command) -> None:
        """Strip leading and trailing whitespace before looking up the room."""
        baker.make(Room, name="Titanium")
        result = command.get_room("  Titanium  ")
        assert result is not None
        assert result.name == "Titanium"

    def test_nonexistent_room(self, command: Command) -> None:
        """Return None when no room matches the given name."""
        result = command.get_room("FakeRoom")
        assert result is None

    def test_scoped_to_event(self, command: Command) -> None:
        """With an event, a same-named room is resolved within that event only."""
        event_a = Event.objects.create(slug="a", name="A", year=2025)
        event_b = Event.objects.create(slug="b", name="B", year=2026)
        room_a = Room.objects.create(name="Titanium", event=event_a)
        Room.objects.create(name="Titanium", event=event_b)
        assert command.get_room("Titanium", event_a) == room_a


# ---------------------------------------------------------------------------
# fetch_spreadsheet_data
# ---------------------------------------------------------------------------
class TestFetchSpreadsheetData:
    """Verify fetch_spreadsheet_data reads, filters, and normalizes spreadsheet data."""

    @patch("pandas.read_excel")
    @patch("httpx2.get")
    def test_success(self, mock_get: MagicMock, mock_read: MagicMock, command: Command) -> None:
        """Parse the spreadsheet and return a DataFrame with expected columns."""
        mock_response = MagicMock(spec=httpx2.Response)
        mock_response.content = b"fake"
        mock_get.return_value = mock_response
        raw_df = pd.DataFrame(
            {
                "Room": ["Titanium"],
                "Start Time": [datetime(2025, 6, 1, 9, 0)],
                "End Time": [datetime(2025, 6, 1, 12, 0)],
                "Embed Link": ["https://youtube.com/live"],
                "Vimeo / Restream": ["Vimeo"],
            },
        )
        mock_read.return_value = raw_df
        result = command.fetch_spreadsheet_data("sheet-id", "Sheet1")
        assert len(result) == 1
        assert "Room" in result.columns

    @patch("pandas.read_excel")
    @patch("httpx2.get")
    def test_filters_non_vimeo(
        self,
        mock_get: MagicMock,
        mock_read: MagicMock,
        command: Command,
    ) -> None:
        """Exclude rows where the streaming platform is not Vimeo."""
        mock_response = MagicMock(spec=httpx2.Response)
        mock_response.content = b"fake"
        mock_get.return_value = mock_response
        raw_df = pd.DataFrame(
            {
                "Room": ["Titanium", "Helium"],
                "Start Time": [datetime(2025, 6, 1, 9, 0), datetime(2025, 6, 1, 10, 0)],
                "End Time": [datetime(2025, 6, 1, 12, 0), datetime(2025, 6, 1, 13, 0)],
                "Embed Link": ["https://youtube.com/live1", "https://youtube.com/live2"],
                "Vimeo / Restream": ["Vimeo", "Restream"],
            },
        )
        mock_read.return_value = raw_df
        result = command.fetch_spreadsheet_data("sheet-id", "Sheet1")
        assert len(result) == 1

    @patch("pandas.read_excel")
    @patch("httpx2.get")
    def test_vimeo_match_ignores_case_and_spaces(
        self,
        mock_get: MagicMock,
        mock_read: MagicMock,
        command: Command,
    ) -> None:
        """A hand-typed "vimeo" or "Vimeo " still counts as a Vimeo row."""
        mock_response = MagicMock(spec=httpx2.Response)
        mock_response.content = b"fake"
        mock_get.return_value = mock_response
        mock_read.return_value = pd.DataFrame(
            {
                "Room": ["Titanium", "Helium", "Neon"],
                "Start Time": [datetime(2025, 6, 1, 9, 0)] * 3,
                "End Time": [datetime(2025, 6, 1, 12, 0)] * 3,
                "Embed Link": ["https://v/1", "https://v/2", "https://v/3"],
                "Vimeo / Restream": ["vimeo", "Vimeo ", "Restream"],
            },
        )
        result = command.fetch_spreadsheet_data("sheet-id", "Sheet1")
        assert list(result["Room"]) == ["Titanium", "Helium"]

    @patch("httpx2.get")
    def test_raises_on_error(self, mock_get: MagicMock, command: Command) -> None:
        """Propagate exceptions from the underlying HTTP request."""
        mock_get.side_effect = httpx2.HTTPError("Network error")
        with pytest.raises(httpx2.HTTPError, match="Network error"):
            command.fetch_spreadsheet_data("sheet-id", "Sheet1")


# ---------------------------------------------------------------------------
# handle
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestHandleCommand:
    """End-to-end tests for handle(), verifying import, dry-run, and clearing logic."""

    @pytest.fixture(autouse=True)
    def _no_default_event(self, settings: Any) -> None:
        """Disable DEFAULT_EVENT so the command doesn't look for a non-existent event."""
        settings.DEFAULT_EVENT = ""

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_import_creates_streamings(
        self,
        mock_fetch: MagicMock,
        sample_dataframe: pd.DataFrame,
    ) -> None:
        """Create Streaming objects for matched rooms and skip unrecognized room names."""
        baker.make(Room, name="Titanium")
        baker.make(Room, name="Helium")
        mock_fetch.return_value = sample_dataframe

        stdout = StringIO()
        call_command(
            "import_livestream_urls",
            "--livestreams-sheet-id=test-id",
            "--livestreams-worksheet-name=Sheet1",
            stdout=stdout,
        )
        output = stdout.getvalue()
        # 2 rooms found, 1 skipped (Nonexistent)
        assert Streaming.objects.count() == 2
        assert "skipped: 1" in output

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_dry_run_no_db_changes(
        self,
        mock_fetch: MagicMock,
        sample_dataframe: pd.DataFrame,
    ) -> None:
        """Leave the database unchanged when --dry-run is passed."""
        baker.make(Room, name="Titanium")
        baker.make(Room, name="Helium")
        mock_fetch.return_value = sample_dataframe

        stdout = StringIO()
        call_command(
            "import_livestream_urls",
            "--livestreams-sheet-id=test-id",
            "--livestreams-worksheet-name=Sheet1",
            "--dry-run",
            stdout=stdout,
        )
        assert Streaming.objects.count() == 0
        output = stdout.getvalue()
        assert "DRY RUN" in output

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_dry_run_skips_a_rejected_video_link_like_the_import(
        self,
        mock_fetch: MagicMock,
        sample_dataframe: pd.DataFrame,
    ) -> None:
        """A link the import would refuse is reported as skipped, not as one it would process."""
        baker.make(Room, name="Titanium")
        baker.make(Room, name="Helium")
        sample_dataframe.loc[1, "Embed Link"] = "https://evil.example/stream"
        mock_fetch.return_value = sample_dataframe

        stdout = StringIO()
        call_command(
            "import_livestream_urls",
            "--livestreams-sheet-id=test-id",
            "--livestreams-worksheet-name=Sheet1",
            "--dry-run",
            stdout=stdout,
        )
        output = stdout.getvalue()
        assert "Invalid livestream URL 'https://evil.example/stream'" in output
        assert "Would process: Room=Helium" not in output
        assert "Would process 1 streaming sessions (would skip: 2)" in output

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_clears_existing_streamings(
        self,
        mock_fetch: MagicMock,
        sample_dataframe: pd.DataFrame,
    ) -> None:
        """Delete pre-existing streaming sessions before importing new ones."""
        room = baker.make(Room, name="Titanium")
        baker.make(Room, name="Helium")
        baker.make(
            Streaming,
            room=room,
            start_time=sample_dataframe["Start Time"].iloc[0],
            end_time=sample_dataframe["End Time"].iloc[0],
            video_link="https://old.link",
        )
        mock_fetch.return_value = sample_dataframe

        _import_sheet()

        assert set(Streaming.objects.values_list("video_link", flat=True)) == {
            "https://youtube.com/live1",
            "https://youtube.com/live2",
        }

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_event_slug_limits_rooms_and_deletes(
        self, mock_fetch: MagicMock, sample_dataframe: pd.DataFrame
    ) -> None:
        """Only the given event's streamings are replaced, on that event's room of the name."""
        target = Event.objects.create(slug="target", name="Target", year=2025)
        other = Event.objects.create(slug="other", name="Other", year=2024)
        for event in (other, target):
            baker.make(
                Streaming,
                room=Room.objects.create(name="Titanium", event=event),
                start_time=sample_dataframe["Start Time"].iloc[0],
                end_time=sample_dataframe["End Time"].iloc[0],
                video_link="https://old.link",
            )
        mock_fetch.return_value = sample_dataframe

        _import_sheet("--event-slug=target")

        assert set(Streaming.objects.values_list("room__event__slug", "video_link")) == {
            ("other", "https://old.link"),
            ("target", "https://youtube.com/live1"),
        }

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_transcription_links_survive_a_rerun(
        self, mock_fetch: MagicMock, sample_dataframe: pd.DataFrame
    ) -> None:
        """They are added in the admin, and the sheet knows nothing about them."""
        room = baker.make(Room, name="Titanium")
        baker.make(Room, name="Helium")
        start, end = sample_dataframe["Start Time"].iloc[0], sample_dataframe["End Time"].iloc[0]
        day = pd.Timedelta(days=1)
        for offset, url in ((0 * day, "https://text.example/1"), (day, "https://text.example/2")):
            baker.make(
                Streaming,
                room=room,
                # Half an hour off: a corrected time in the sheet must not lose the link.
                start_time=start + offset - pd.Timedelta(minutes=30),
                end_time=end + offset,
                video_link="https://old.link",
                transcription_url=url,
            )
        mock_fetch.return_value = sample_dataframe

        output = _import_sheet()

        assert dict(Streaming.objects.values_list("room__name", "transcription_url")) == {
            "Titanium": "https://text.example/1",
            "Helium": "",
        }
        assert "transcription link is dropped: https://text.example/2" in output
        assert "https://text.example/1" not in output

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_one_unusable_row_does_not_stop_the_import(
        self, mock_fetch: MagicMock, sample_dataframe: pd.DataFrame
    ) -> None:
        """A row the database would refuse is skipped and named; the others are imported."""
        for name in ("Titanium", "Helium", "Nonexistent"):
            baker.make(Room, name=name)
        sample_dataframe.loc[1, "End Time"] = sample_dataframe["Start Time"].iloc[1]
        sample_dataframe.loc[2, "Embed Link"] = "https://vimeo.com/" + "1" * 200
        mock_fetch.return_value = sample_dataframe

        output = _import_sheet()

        assert Streaming.objects.get().room.name == "Titanium"
        assert "Room 'Helium': the end time" in output
        assert "Room 'Nonexistent': Invalid livestream URL" in output
        assert "at most 200 characters" in output
        assert "skipped: 2" in output

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_empty_sheet_keeps_existing_streams(
        self,
        mock_fetch: MagicMock,
        sample_dataframe: pd.DataFrame,
    ) -> None:
        """A sheet with no usable rows aborts instead of deleting every livestream."""
        room = baker.make(Room, name="Titanium")
        baker.make(
            Streaming,
            room=room,
            start_time=sample_dataframe["Start Time"].iloc[0],
            end_time=sample_dataframe["End Time"].iloc[0],
            video_link="https://old.link",
        )
        mock_fetch.return_value = sample_dataframe.iloc[0:0]

        with pytest.raises(CommandError, match="no usable livestream rows"):
            call_command(
                "import_livestream_urls",
                "--livestreams-sheet-id=test-id",
                "--livestreams-worksheet-name=Sheet1",
                stdout=StringIO(),
                stderr=StringIO(),
            )

        assert Streaming.objects.count() == 1

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_allow_empty_clears_on_purpose(
        self,
        mock_fetch: MagicMock,
        sample_dataframe: pd.DataFrame,
    ) -> None:
        """With --allow-empty, an empty sheet clears the streams as asked."""
        room = baker.make(Room, name="Titanium")
        baker.make(
            Streaming,
            room=room,
            start_time=sample_dataframe["Start Time"].iloc[0],
            end_time=sample_dataframe["End Time"].iloc[0],
            video_link="https://old.link",
        )
        mock_fetch.return_value = sample_dataframe.iloc[0:0]

        call_command(
            "import_livestream_urls",
            "--livestreams-sheet-id=test-id",
            "--livestreams-worksheet-name=Sheet1",
            "--allow-empty",
            stdout=StringIO(),
        )

        assert Streaming.objects.count() == 0

    def test_unknown_event_slug_aborts_without_deleting(
        self,
        sample_dataframe: pd.DataFrame,
    ) -> None:
        """A configured-but-unknown --event-slug aborts instead of wiping all streamings."""
        room = baker.make(Room, name="Titanium")
        baker.make(
            Streaming,
            room=room,
            start_time=sample_dataframe["Start Time"].iloc[0],
            end_time=sample_dataframe["End Time"].iloc[0],
            video_link="https://old.link",
        )
        with pytest.raises(CommandError, match="not found"):
            call_command(
                "import_livestream_urls",
                "--event-slug=does-not-exist",
                "--livestreams-sheet-id=x",
                "--livestreams-worksheet-name=y",
            )
        # The destructive delete must not have run.
        assert Streaming.objects.count() == 1

    @patch.object(Command, "fetch_spreadsheet_data")
    def test_command_failure_raises(self, mock_fetch: MagicMock) -> None:
        """Propagate errors from fetch_spreadsheet_data up to the caller."""
        mock_fetch.side_effect = RuntimeError("Sheet not found")
        with pytest.raises(RuntimeError, match="Sheet not found"):
            call_command(
                "import_livestream_urls",
                "--livestreams-sheet-id=bad",
                "--livestreams-worksheet-name=bad",
            )
