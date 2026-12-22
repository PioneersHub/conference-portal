"""Unit tests for the livestream-import dataframe cleaning step."""

from datetime import datetime
from io import StringIO

import pandas as pd
import pytest

from events.models import Event
from talks.management.commands.import_livestream_urls import (
    COL_EMBED_LINK,
    COL_END_TIME,
    COL_ROOM,
    COL_START_TIME,
    COL_VIMEO_RESTREAM,
    Command,
)
from talks.models import Room


def _command() -> Command:
    """Return a Command instance with captured stdout/stderr."""
    cmd = Command()
    cmd.stdout = StringIO()  # type: ignore[assignment]
    cmd.stderr = StringIO()  # type: ignore[assignment]
    return cmd


def _frame(rows: list[dict[str, object]]) -> pd.DataFrame:
    """Build a raw spreadsheet-shaped frame from row dicts."""
    return pd.DataFrame(
        rows,
        columns=[COL_ROOM, COL_START_TIME, COL_END_TIME, COL_EMBED_LINK, COL_VIMEO_RESTREAM],
    )


def test_drops_rows_with_blank_times() -> None:
    """A row with a blank start or end time is dropped instead of aborting the import."""
    cmd = _command()
    df = _frame(
        [
            {
                COL_ROOM: "Room A",
                COL_START_TIME: "2026-06-12 10:00",
                COL_END_TIME: "2026-06-12 11:00",
                COL_EMBED_LINK: "https://vimeo.com/1",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
            {
                COL_ROOM: "Room B",
                COL_START_TIME: None,  # missing start time
                COL_END_TIME: "2026-06-12 12:00",
                COL_EMBED_LINK: "https://vimeo.com/2",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
        ],
    )

    cleaned = cmd._clean_streams_dataframe(df)

    assert len(cleaned) == 1
    assert cleaned.iloc[0][COL_ROOM] == "Room A"
    assert cleaned[COL_START_TIME].notna().all()
    assert "Skipped 1 row" in cmd.stdout.getvalue()  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        (datetime(2026, 4, 3, 10, 0), "2026-04-03 10:00"),  # noqa: DTZ001
        ("03.04.2026 10:00", "2026-04-03 10:00"),
        (" 3.4.2026 10:00:00 ", "2026-04-03 10:00"),
        ("2026-04-03 10:00", "2026-04-03 10:00"),
        ("2026-04-03T10:00:00", "2026-04-03 10:00"),
        ("04/03/2026 10:00", None),
        ("tomorrow at ten", None),
        (46115, None),
        (None, None),
    ],
)
def test_text_times_are_read_day_first_or_not_at_all(cell: object, expected: str | None) -> None:
    """
    A date typed as text is never guessed: 03.04.

    is April 3rd, and 04/03 is reported.
    """
    cmd = _command()
    # The second row keeps the column mixed, as a sheet with one hand-typed cell is.
    cells = {"Room A": cell, "Room B": datetime(2026, 4, 3, 11, 0)}  # noqa: DTZ001
    df = _frame(
        [
            {
                COL_ROOM: room,
                COL_START_TIME: value,
                COL_END_TIME: "2026-04-30 12:00",
                COL_EMBED_LINK: "https://vimeo.com/1",
                COL_VIMEO_RESTREAM: "Vimeo",
            }
            for room, value in cells.items()
        ],
    )

    cleaned = cmd._clean_streams_dataframe(df).set_index(COL_ROOM)[COL_START_TIME]

    if expected is None:
        assert list(cleaned.index) == ["Room B"]
        assert "missing/invalid time" in cmd.stdout.getvalue()  # type: ignore[union-attr]
    else:
        assert cleaned["Room A"] == pd.Timestamp(expected, tz="Europe/Berlin")


def test_drops_rows_with_a_blank_room() -> None:
    """
    A blank room cell drops its row instead of crashing the import.

    pandas reads an empty cell as NaN, a float, so the room name reached ``str.strip()`` as one and
    took the whole atomic import down with an AttributeError.
    """
    cmd = _command()
    df = _frame(
        [
            {
                COL_ROOM: "Room A",
                COL_START_TIME: "2026-06-12 10:00",
                COL_END_TIME: "2026-06-12 11:00",
                COL_EMBED_LINK: "https://vimeo.com/1",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
            {
                COL_ROOM: None,  # blank room cell
                COL_START_TIME: "2026-06-12 12:00",
                COL_END_TIME: "2026-06-12 13:00",
                COL_EMBED_LINK: "https://vimeo.com/2",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
            {
                COL_ROOM: "   ",  # whitespace-only room cell
                COL_START_TIME: "2026-06-12 14:00",
                COL_END_TIME: "2026-06-12 15:00",
                COL_EMBED_LINK: "https://vimeo.com/3",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
        ],
    )

    cleaned = cmd._clean_streams_dataframe(df)

    assert list(cleaned[COL_ROOM]) == ["Room A"]
    assert "Skipped 2 row(s) with no room name" in cmd.stdout.getvalue()  # type: ignore[union-attr]


def test_strips_surrounding_whitespace_from_the_room() -> None:
    """A room name padded in the spreadsheet still matches the Room row."""
    cmd = _command()
    df = _frame(
        [
            {
                COL_ROOM: "  Room A  ",
                COL_START_TIME: "2026-06-12 10:00",
                COL_END_TIME: "2026-06-12 11:00",
                COL_EMBED_LINK: "https://vimeo.com/1",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
        ],
    )

    cleaned = cmd._clean_streams_dataframe(df)

    assert list(cleaned[COL_ROOM]) == ["Room A"]


def test_keeps_only_vimeo_rows_with_embed_link() -> None:
    """Non-Vimeo rows and rows without an embed link are filtered out."""
    cmd = _command()
    df = _frame(
        [
            {
                COL_ROOM: "Room A",
                COL_START_TIME: "2026-06-12 10:00",
                COL_END_TIME: "2026-06-12 11:00",
                COL_EMBED_LINK: "https://vimeo.com/1",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
            {
                COL_ROOM: "Room B",
                COL_START_TIME: "2026-06-12 10:00",
                COL_END_TIME: "2026-06-12 11:00",
                COL_EMBED_LINK: None,  # no embed link
                COL_VIMEO_RESTREAM: "Vimeo",
            },
            {
                COL_ROOM: "Room C",
                COL_START_TIME: "2026-06-12 10:00",
                COL_END_TIME: "2026-06-12 11:00",
                COL_EMBED_LINK: "https://restream.io/3",
                COL_VIMEO_RESTREAM: "Restream",  # not Vimeo
            },
        ],
    )

    cleaned = cmd._clean_streams_dataframe(df)

    assert list(cleaned[COL_ROOM]) == ["Room A"]


@pytest.mark.django_db
def test_skips_rows_with_invalid_video_link() -> None:
    """Rows whose embed link fails ``validate_video_link`` are skipped with a warning."""
    event = Event.objects.create(slug="live", name="Live", year=2026)
    Room.objects.create(event=event, name="Room A")
    cmd = _command()
    df = _frame(
        [
            {
                COL_ROOM: "Room A",
                COL_START_TIME: "2026-06-12 10:00",
                COL_END_TIME: "2026-06-12 11:00",
                COL_EMBED_LINK: "https://vimeo.com/12345",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
            {
                COL_ROOM: "Room A",
                COL_START_TIME: "2026-06-12 11:00",
                COL_END_TIME: "2026-06-12 12:00",
                COL_EMBED_LINK: "https://evil.example/embed/1",
                COL_VIMEO_RESTREAM: "Vimeo",
            },
        ],
    )
    cleaned = cmd._clean_streams_dataframe(df)

    streams, skipped = cmd._build_streams(cleaned, event)

    assert len(streams) == 1
    assert streams[0].video_link == "https://vimeo.com/12345"
    assert skipped == 1
    output = cmd.stdout.getvalue()  # type: ignore[union-attr]
    assert "Invalid livestream URL" in output
    # The provider list is filled in, not left as a raw "%(providers)s" placeholder.
    assert "%(" not in output
    assert "Allowed providers:" in output
