"""Management command for filling the live streams from Google Sheets."""

import io
from datetime import datetime
from typing import TYPE_CHECKING, Any

import httpx2
import pandas as pd
import structlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction

from events.models import Event
from talks.models import Room, Streaming


if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = structlog.get_logger(__name__)

COL_ROOM = "Room"
COL_START_TIME = "Start Time"
COL_END_TIME = "End Time"
COL_EMBED_LINK = "Embed Link"
COL_VIMEO_RESTREAM = "Vimeo / Restream"

# Accepted spellings of a time that was typed as text. Listed one by one, because a parser that
# guesses reads 03.04. as March 4th. A date with slashes is ambiguous and is left out on purpose.
TEXT_TIME_FORMATS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y %H:%M:%S",
)


def parse_time(value: Any) -> datetime | None:
    """Return the naive local time in a sheet cell, or None when it is empty or not readable."""
    if pd.isna(value):
        return None
    if isinstance(value, datetime):  # pandas' Timestamp is one too
        return value
    text = str(value).strip()
    for time_format in TEXT_TIME_FORMATS:
        try:
            return datetime.strptime(text, time_format)  # noqa: DTZ007  # localized by the caller
        except ValueError:
            continue
    return None


class Command(BaseCommand):
    """Fetch streamings from Google Sheets and save them to the database."""

    help = "Import streamings from Google Sheets"

    def add_arguments(self, parser: CommandParser) -> None:
        """Add command line arguments."""
        parser.add_argument(
            "--livestreams-sheet-id",
            type=str,
            default=settings.LIVESTREAMS_SHEET_ID,
            help="Google Sheets ID for the livestreams sheet",
        )
        parser.add_argument(
            "--livestreams-worksheet-name",
            type=str,
            default=settings.LIVESTREAMS_WORKSHEET_NAME,
            help="Name of the worksheet in the Google Sheets",
        )
        parser.add_argument(
            "--event-slug",
            type=str,
            default=getattr(settings, "DEFAULT_EVENT", ""),
            help="Scope rooms and replaced streamings to this event (default: DEFAULT_EVENT). "
            "Required when the same room name exists in more than one event.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Perform a dry run without making database changes",
        )
        parser.add_argument(
            "--allow-empty",
            action="store_true",
            help="Allow a sheet with no usable rows to delete every existing streaming session",
        )

    def fetch_spreadsheet_data(self, sheet_id: str, worksheet_name: str) -> pd.DataFrame:
        """Fetch and process data from Google Sheets."""
        try:
            url = f"https://docs.google.com/spreadsheet/ccc?key={sheet_id}&output=xlsx"
            self.stdout.write("Fetching data from Google Sheets...")

            response = httpx2.get(url, timeout=30, follow_redirects=True)
            response.raise_for_status()
            data = io.BytesIO(response.content)
            s_df = pd.read_excel(data, sheet_name=worksheet_name)
            s_df = self._clean_streams_dataframe(s_df)
        except Exception as exc:
            self.stderr.write(self.style.ERROR(f"Error fetching spreadsheet data: {exc}"))
            raise
        else:
            return s_df

    def _clean_streams_dataframe(self, s_df: pd.DataFrame) -> pd.DataFrame:
        """
        Keep only Vimeo rows with an embed link, a named room, and a usable start/end time.

        A blank or malformed time cell becomes ``NaT`` (see ``parse_time``) rather than aborting the
        whole (atomic) import on one bad spreadsheet row, and the DST arguments
        keep a wall-clock time in the spring-forward gap / fall-back hour from raising. Rows that
        end up with a missing start or end are then dropped: ``Streaming`` has NOT NULL datetime
        columns and a ``CHECK(start < end)`` constraint, so a ``NaT`` would raise IntegrityError.

        The room name is normalized to a stripped string here rather than at each use. pandas reads
        an empty cell as ``NaN``, a float, so every later ``room_name.strip()`` raised
        ``AttributeError`` and took the whole import down over one blank cell in a spreadsheet
        humans edit during the conference.
        """
        # Humans edit this column: "Vimeo ", "vimeo" and "Vimeo" all mean the same thing.
        is_vimeo = s_df[COL_VIMEO_RESTREAM].astype(str).str.strip().str.casefold() == "vimeo"
        s_df = s_df[is_vimeo & (s_df[COL_EMBED_LINK].notna())]
        s_df = s_df[[COL_ROOM, COL_START_TIME, COL_END_TIME, COL_EMBED_LINK]]

        for col in (COL_START_TIME, COL_END_TIME):
            s_df[col] = pd.to_datetime(s_df[col].map(parse_time)).dt.tz_localize(
                "Europe/Berlin",
                nonexistent="shift_forward",
                ambiguous="NaT",
            )

        before = len(s_df)
        s_df = s_df.dropna(subset=[COL_START_TIME, COL_END_TIME])
        self._report_skipped(before - len(s_df), "a missing/invalid time")

        s_df[COL_ROOM] = s_df[COL_ROOM].fillna("").astype(str).str.strip()
        before = len(s_df)
        s_df = s_df[s_df[COL_ROOM] != ""]
        self._report_skipped(before - len(s_df), "no room name")

        return s_df

    def _report_skipped(self, dropped: int, reason: str) -> None:
        """Warn about rows dropped from the sheet, staying quiet when none were."""
        if dropped:
            self.stdout.write(self.style.WARNING(f"Skipped {dropped} row(s) with {reason}."))

    def get_room(self, room_name: str, event: Event | None = None) -> Room | None:
        """
        Get a room by name, scoped to *event* when given.

        Rooms are event-scoped, so the same name can exist in several events. With an event, the
        lookup is unambiguous; without one it falls back to a global match (first by ordering) for
        backward compatibility when no event is configured.

        An empty name matches nothing rather than matching a room whose own name is empty.
        """
        room_name = str(room_name).strip()
        if not room_name:
            return None
        qs = Room.objects.filter(name=room_name)
        if event is not None:
            qs = qs.filter(event=event)
        return qs.first()

    def _import_streams(
        self,
        s_df: pd.DataFrame,
        event: Event | None = None,
        *,
        allow_empty: bool = False,
    ) -> None:
        """
        Replace existing streams with the ones in the DataFrame, scoped to *event*.

        Refuses to replace existing streams with nothing unless *allow_empty* is set. A sheet that
        yields no usable rows (an emptied tab, a renamed column value, room names that all miss) is
        far more likely a mistake than an intent to remove every livestream mid-conference, and it
        is not a parse error, so the transaction alone would not have stopped it.
        """
        # Only wipe the target event's streamings (or all of them when no event is set),
        # so importing one event's sheet can't clear another event's livestreams.
        existing = (
            Streaming.objects.all()
            if event is None
            else Streaming.objects.filter(room__event=event)
        )
        streams_to_create, skipped_count = self._build_streams(s_df, event)
        if not streams_to_create and not allow_empty and existing.exists():
            msg = (
                "The sheet has no usable livestream rows, so the import would delete every "
                "existing streaming session and create none. Nothing was changed. Pass "
                "--allow-empty to clear them on purpose."
            )
            raise CommandError(msg)

        self._keep_transcriptions(streams_to_create, existing)
        deleted_count = existing.delete()[0]
        self.stdout.write(
            self.style.WARNING(f"Deleted {deleted_count} existing streaming sessions"),
        )

        if streams_to_create:
            Streaming.objects.bulk_create(streams_to_create, batch_size=100)
            for stream in streams_to_create:
                self.stdout.write(self.style.SUCCESS(f"Created {stream}"))

        self.stdout.write(
            self.style.SUCCESS(
                f"Successfully imported {len(streams_to_create)} streaming sessions "
                f"(skipped: {skipped_count}).",
            ),
        )

    def _keep_transcriptions(
        self, new_streams: list[Streaming], existing: QuerySet[Streaming]
    ) -> None:
        """
        Copy the transcription links of the *existing* sessions onto the ones replacing them.

        The sheet has no such column; the links are added in the admin, and every rerun erased them.
        A new session continues the old one of its room that it overlaps most, so a corrected start
        or end time keeps the link. A link that no session takes over is printed, not just dropped.
        """
        old_streams = list(existing.exclude(transcription_url="").select_related("room"))
        kept: set[int] = set()
        for new in new_streams:
            overlaps = [
                (min(old.end_time, new.end_time) - max(old.start_time, new.start_time), old)
                for old in old_streams
                if old.room_id == new.room_id
                and old.start_time < new.end_time
                and new.start_time < old.end_time
            ]
            if overlaps:
                _, old = max(overlaps, key=lambda pair: pair[0])
                new.transcription_url = old.transcription_url
                kept.add(old.pk)
        for old in old_streams:
            if old.pk not in kept:
                self.stdout.write(
                    self.style.WARNING(
                        f"No session replaces '{old}', so its transcription link is dropped: "
                        f"{old.transcription_url}"
                    ),
                )

    def _build_streams(
        self, s_df: pd.DataFrame, event: Event | None
    ) -> tuple[list[Streaming], int]:
        """Return the unsaved streams for the usable rows, and how many rows were skipped."""
        streams_to_create: list[Streaming] = []
        skipped_count = 0

        for _, row in s_df.iterrows():
            room = self.get_room(row[COL_ROOM], event)
            if not room:
                self.stdout.write(
                    self.style.WARNING(
                        f"Room '{row[COL_ROOM]}' not found. Skipping this row.",
                    ),
                )
                skipped_count += 1
                continue
            stream = Streaming(
                room=room,
                start_time=row[COL_START_TIME],
                end_time=row[COL_END_TIME],
                video_link=str(row[COL_EMBED_LINK]).strip(),
            )
            if problem := self._row_problem(stream):
                self.stdout.write(
                    self.style.WARNING(f"Room '{room.name}': {problem}. Skipping this row."),
                )
                skipped_count += 1
                continue
            streams_to_create.append(stream)

        return streams_to_create, skipped_count

    @staticmethod
    def _row_problem(stream: Streaming) -> str:
        """
        Return why *stream* cannot be stored, or "" when it can.

        The database refuses a wrong time order and a link that is too long as well, but there one
        bad row stops the whole import.
        """
        if stream.end_time <= stream.start_time:
            return f"the end time {stream.end_time} is not after the start {stream.start_time}"
        try:
            stream.clean_fields(exclude={"room", "start_time", "end_time"})
        except ValidationError as exc:
            return f"Invalid livestream URL '{stream.video_link}': {' '.join(exc.messages)}"
        return ""

    def _report_dry_run(self, s_df: pd.DataFrame, event: Event | None = None) -> None:
        """
        Print what would be imported without touching the database.

        Builds the streams the way the real import does, so a row with an unknown room or a rejected
        video link is reported as skipped here too, not as one that would be imported.
        """
        streams, skipped_count = self._build_streams(s_df, event)
        for stream in streams:
            self.stdout.write(
                f"Would process: Room={stream.room.name}, "
                f"Start={stream.start_time}, End={stream.end_time}",
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Dry run completed. Would process {len(streams)} streaming sessions "
                f"(would skip: {skipped_count}).",
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:  # noqa: ARG002
        """
        Fetch the livestream sheet from Google, then replace the event's streamings with it.

        The fetch happens outside the transaction: it is a 30-second-timeout HTTP download plus an
        Excel parse, and holding a transaction open across it pinned one against a database that is
        also serving the site. Nothing is written before the sheet is parsed, so there is nothing
        for the transaction to protect until then. The import itself keeps it, and needs it: it
        deletes the event's existing streamings before writing the new ones, so a failure halfway
        through must not leave the event with no livestreams.
        """
        sheet_id = options["livestreams_sheet_id"]
        worksheet_name = options["livestreams_worksheet_name"]
        dry_run = options.get("dry_run", False)

        # No slug -> intentional global (unscoped) import. A slug that doesn't resolve is an
        # operator error (e.g. a typo): abort rather than silently widening the destructive
        # delete from one event to every event's streamings.
        event_slug = (options.get("event_slug") or "").strip()
        event = None
        if event_slug:
            event = Event.objects.filter(slug=event_slug).first()
            if event is None:
                msg = (
                    f"Event '{event_slug}' not found. Pass an existing --event-slug, "
                    "or omit it (and unset DEFAULT_EVENT) for an unscoped global import."
                )
                raise CommandError(msg)

        try:
            if dry_run:
                self.stdout.write(self.style.NOTICE("DRY RUN: No database changes will be made"))

            s_df = self.fetch_spreadsheet_data(sheet_id, worksheet_name)
            self.stdout.write(f"Found {len(s_df)} potential streaming sessions")

            if dry_run:
                self._report_dry_run(s_df, event)
            else:
                with transaction.atomic():
                    self._import_streams(s_df, event, allow_empty=options.get("allow_empty", False))
        except Exception as exc:
            self.stderr.write(self.style.ERROR(f"Command failed: {exc!s}"))
            logger.exception("Error importing streaming sessions")
            raise
