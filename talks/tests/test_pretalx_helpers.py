"""
Unit tests for small, easily-reachable helpers in ``talks.management.commands._pretalx``.

These cover the argument plumbing, single-record helpers, and warning paths that don't need a live
Pretalx API or mocked HTTP layer. The bigger integration flows still live in
``test_import_pretalx_command.py`` and ``test_import_pretalx_integration.py``.
"""

# ruff: noqa: PLR2004

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.core.management import CommandError
from model_bakery import baker

from events.models import Event
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.events import (
    get_or_create_event,
    maybe_update_event_name,
    resolve_event_slug,
    resolve_pretalx_url,
    split_pretalx_url,
)
from talks.management.commands._pretalx.pending import _room_rename_diff
from talks.management.commands._pretalx.pretalx_models import (
    State,
    Submission,
    SubmissionSpeaker,
)
from talks.management.commands._pretalx.rooms import (
    batch_create_rooms,
    get_or_create_room,
    resolve_or_create_room,
)
from talks.management.commands._pretalx.speakers import (
    batch_create_or_update_speakers,
    get_or_create_speaker,
    maybe_update_speaker,
)
from talks.management.commands._pretalx.submission import SubmissionData
from talks.management.commands._pretalx.talks import (
    add_speakers_to_talk,
    create_talk,
    update_talk,
    update_talk_speakers,
)
from talks.management.commands._pretalx.types import LogFn, VerbosityLevel
from talks.management.commands._pretalx.validation import is_valid_submission
from talks.models import (
    MAX_IMAGE_URL_LENGTH,
    MAX_SPEAKER_NAME_LENGTH,
    MAX_TALK_TITLE_LENGTH,
    Room,
    Speaker,
    Talk,
)
from talks.tests._pretalx_factory import DEFAULT_START, make_speaker, make_submission
from users.models import CustomUser


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _capture_log() -> tuple[LogFn, list[tuple[str, str | None]]]:
    """Return a log function plus the list it appends to."""
    entries: list[tuple[str, str | None]] = []

    def log_fn(
        message: str,
        verbosity: VerbosityLevel,
        min_level: VerbosityLevel,
        style: str | None = None,
    ) -> None:
        entries.append((message, style))

    return log_fn, entries


def _noop_log(
    message: str,
    verbosity: VerbosityLevel,
    min_level: VerbosityLevel,
    style: str | None = None,
) -> None:
    """Silent log function for tests that don't need logging output."""


def _ctx(
    log_fn: LogFn | None = None,
    **overrides: Any,
) -> ImportContext:
    fn: LogFn = log_fn if log_fn is not None else _noop_log
    return ImportContext(verbosity=VerbosityLevel.TRACE, log_fn=fn, **overrides)


def _mock_submission_speaker(
    code: str = "SPK-1",
    name: str = "Ada Lovelace",
    biography: str = "",
    avatar_url: str = "",
) -> SubmissionSpeaker:
    """Build a real ``SubmissionSpeaker`` (name kept for test readability)."""
    return make_speaker(code=code, name=name, biography=biography, avatar_url=avatar_url)


def _mock_submission(
    *,
    code: str = "SUB-1",
    title: str = "A Talk",
    submission_type: str | None = "Talk",
    track: str | None = "PyData",
    room: str = "Main Hall",
    duration: int | None = 30,
    start: datetime | None = None,
    state: State = State.confirmed,
    speakers: list[SubmissionSpeaker] | None = None,
    image: str = "",
) -> Submission:
    """Build a real ``Submission`` from API-shaped data (name kept for test readability)."""
    return make_submission(
        code=code,
        title=title,
        submission_type=submission_type,
        track=track,
        room=room,
        duration=duration,
        start=start or DEFAULT_START,
        state=state,
        speakers=speakers,
        image=image or None,
    )


# ---------------------------------------------------------------------------
# ImportContext
# ---------------------------------------------------------------------------
class TestImportContext:
    """ImportContext is a frozen dataclass with an ``evolve`` helper."""

    def test_frozen(self) -> None:
        """Direct attribute assignment is blocked on the frozen dataclass."""
        ctx = _ctx()
        with pytest.raises(FrozenInstanceError):
            ctx.dry_run = True  # type: ignore[misc]

    def test_evolve_returns_updated_copy(self) -> None:
        """``evolve`` produces a new instance with the requested field overridden."""
        ctx = _ctx(dry_run=False)
        evolved = ctx.evolve(dry_run=True)
        assert ctx.dry_run is False
        assert evolved.dry_run is True
        assert evolved.log_fn is ctx.log_fn

    def test_from_options_maps_defaults(self) -> None:
        """``from_options`` uses sensible defaults for missing keys."""
        log_fn, _ = _capture_log()
        ctx = ImportContext.from_options(
            {"verbosity": 1},
            log_fn=log_fn,
        )
        assert ctx.verbosity == VerbosityLevel.NORMAL
        assert ctx.dry_run is False
        assert ctx.no_update is False
        assert ctx.image_format == "webp"
        assert ctx.max_retries == 3

    def test_from_options_reads_flags(self) -> None:
        """All CLI flags are threaded through to the ImportContext."""
        log_fn, _ = _capture_log()
        ctx = ImportContext.from_options(
            {
                "verbosity": 2,
                "dry_run": True,
                "no_update": True,
                "skip_images": True,
                "no_avatars": True,
                "use_cache": True,
                "image_format": "jpeg",
                "max_retries": 5,
                "pretalx_event_url": "https://pretalx.com/slug",
                "event_slug": "slug",
                "event_name": "Test",
            },
            log_fn=log_fn,
        )
        assert ctx.verbosity == VerbosityLevel.DETAILED
        assert ctx.dry_run is True
        assert ctx.no_update is True
        assert ctx.skip_images is True
        assert ctx.no_avatars is True
        assert ctx.image_format == "jpeg"
        assert ctx.max_retries == 5
        assert ctx.pretalx_event_url == "https://pretalx.com/slug"
        assert ctx.event_slug == "slug"
        assert ctx.event_name == "Test"
        assert ctx.use_cache is True


# ---------------------------------------------------------------------------
# events.py
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestEventHelpers:
    """Helpers that translate CLI args + API data into Django Event rows."""

    def test_resolve_event_slug_from_cli_flag(self) -> None:
        """An explicit --event-slug wins over the Pretalx URL."""
        assert resolve_event_slug(_ctx(event_slug="pyconde-2099")) == "pyconde-2099"

    def test_resolve_event_slug_derives_from_url(self) -> None:
        """Falling back to the last URL segment and logging a warning."""
        log_fn, entries = _capture_log()
        ctx = _ctx(log_fn=log_fn, pretalx_event_url="https://pretalx.com/pyconde-2099/")
        assert resolve_event_slug(ctx) == "pyconde-2099"
        # A warning is emitted so the operator notices the fallback.
        assert any(style == "WARNING" for _, style in entries)

    def test_resolve_event_slug_missing_both_returns_none(self) -> None:
        """With neither slug nor URL, return None and log an error."""
        log_fn, entries = _capture_log()
        ctx = _ctx(log_fn=log_fn)
        assert resolve_event_slug(ctx) is None
        assert any(style == "ERROR" for _, style in entries)

    def test_get_or_create_event_creates_when_missing(self) -> None:
        """New slugs create Events using the CLI-provided name and URL."""
        ctx = _ctx(event_name="PyConDE 2099", pretalx_event_url="https://pretalx.com/pyconde-2099")
        event, created = get_or_create_event("pyconde-2099", ctx)
        assert created is True
        assert event.name == "PyConDE 2099"
        assert event.pretalx_url == "https://pretalx.com/pyconde-2099"

    def test_get_or_create_event_returns_existing(self) -> None:
        """Existing slugs are returned as-is with ``created=False``."""
        Event.objects.create(slug="existing", name="Existing", year=2099)
        event, created = get_or_create_event("existing", _ctx())
        assert created is False
        assert event.slug == "existing"

    def test_resolve_pretalx_url_precedence(self) -> None:
        """CLI URL > event.pretalx_url > default pretalx.com."""
        event = Event(slug="s", name="s", year=2099, pretalx_url="https://ev.example/s")
        assert resolve_pretalx_url("https://cli/s", event, "s") == "https://cli/s"
        assert resolve_pretalx_url("", event, "s") == "https://ev.example/s"
        event.pretalx_url = ""
        assert resolve_pretalx_url("", event, "s") == "https://pretalx.com/s"

    def test_split_pretalx_url(self) -> None:
        """Trailing slashes and path segments are split consistently."""
        assert split_pretalx_url("https://pretalx.com/pyconde/") == (
            "https://pretalx.com",
            "pyconde",
        )

    @pytest.mark.parametrize("url", ["pyconde", "https://pretalx.com/", "/pyconde", ""])
    def test_split_pretalx_url_rejects_a_url_without_event(self, url: str) -> None:
        """A URL without a host and an event path fails the command cleanly."""
        with pytest.raises(CommandError, match="Not a Pretalx event URL"):
            split_pretalx_url(url)

    def test_maybe_update_event_name_updates_when_created(self) -> None:
        """A freshly-created Event with a generic slug adopts the API event name."""
        event = Event.objects.create(slug="pyconde-2099", name="pyconde-2099", year=2099)
        client = MagicMock()
        api_event = MagicMock()
        api_event.name.en = "PyConDE / PyData 2099"
        client.event.return_value = api_event

        name = maybe_update_event_name(client, "pyconde-2099", event, _ctx(), created=True)
        event.refresh_from_db()
        assert name == "PyConDE / PyData 2099"
        assert event.name == "PyConDE / PyData 2099"

    def test_maybe_update_event_name_no_change_when_existing(self) -> None:
        """Already-existing Events keep their stored name even with an API response."""
        event = Event.objects.create(slug="pyconde-2099", name="Human Name", year=2099)
        client = MagicMock()
        api_event = MagicMock()
        api_event.name.en = "Some Other Name"
        client.event.return_value = api_event

        maybe_update_event_name(client, "pyconde-2099", event, _ctx(), created=False)
        event.refresh_from_db()
        assert event.name == "Human Name"
        # Not even fetched: a failed request here would abort an import over an unused name.
        client.event.assert_not_called()

    def test_maybe_update_event_name_handles_unparsable_event(self) -> None:
        """When the API event fails to parse (client returns None), the name resolves to ''."""
        event = Event.objects.create(slug="pyconde-2099", name="pyconde-2099", year=2099)
        client = MagicMock()
        client.event.return_value = None

        name = maybe_update_event_name(client, "pyconde-2099", event, _ctx(), created=True)

        assert name == ""
        event.refresh_from_db()
        assert event.name == "pyconde-2099"  # left unchanged, no crash


# ---------------------------------------------------------------------------
# The get_or_create_room single helper from rooms.py
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestGetOrCreateRoom:
    """Single-room helper used when processing a submission."""

    def test_empty_name_returns_none(self) -> None:
        """No room name means no room object is returned."""
        assert get_or_create_room("", _ctx()) is None

    def test_returns_existing(self) -> None:
        """Existing rooms are reused rather than duplicated."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        existing = Room.objects.create(name="Main Hall", event=event)
        result = get_or_create_room("Main Hall", _ctx(event_obj=event))
        assert result == existing
        assert Room.objects.count() == 1

    def test_creates_new(self) -> None:
        """Unknown names are persisted as new Rooms scoped to the event."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        result = get_or_create_room("New Room", _ctx(event_obj=event))
        assert result is not None
        assert Room.objects.filter(name="New Room", event=event).exists()

    def test_dry_run_returns_unsaved(self) -> None:
        """Dry-run returns an unsaved Room so callers can still reference it."""
        result = get_or_create_room("Dry Room", _ctx(dry_run=True))
        assert result is not None
        assert result.pk is None
        assert not Room.objects.filter(name="Dry Room").exists()

    def test_detect_only_returns_unsaved(self) -> None:
        """Detect-only must not write a Room: building a diff stays read-only."""
        result = get_or_create_room("Detect Room", _ctx(detect_only=True))
        assert result is not None
        assert result.pk is None
        assert not Room.objects.filter(name="Detect Room").exists()

    def test_creates_scoped_to_event_with_id(self) -> None:
        """A brand-new room is created under the context event with its Pretalx id."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        room = get_or_create_room("Hall", _ctx(event_obj=event), pretalx_id=4993)
        assert room is not None
        assert room.event == event
        assert room.pretalx_id == 4993

    def test_matches_by_id_renames_in_place(self) -> None:
        """A room renamed on Pretalx keeps the same row; only its name changes."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        original = Room.objects.create(event=event, name="Old Name", pretalx_id=4993)
        result = get_or_create_room("New Name", _ctx(event_obj=event), pretalx_id=4993)
        assert result is not None
        assert result.pk == original.pk  # same row, not a duplicate
        original.refresh_from_db()
        assert original.name == "New Name"
        assert Room.objects.filter(event=event).count() == 1

    def test_lazy_stamps_pretalx_id_on_legacy_room(self) -> None:
        """A legacy room matched by name gets its pretalx_id stamped on first sync."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        legacy = Room.objects.create(event=event, name="Hall", pretalx_id=None)
        get_or_create_room("Hall", _ctx(event_obj=event), pretalx_id=4993)
        legacy.refresh_from_db()
        assert legacy.pretalx_id == 4993

    def test_id_match_takes_precedence_over_name(self) -> None:
        """An id match wins over a name match, so a name-fallback stamp can't collide."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        by_id = Room.objects.create(event=event, name="Other", pretalx_id=4993)
        # A different room shares the incoming name but the id points elsewhere.
        Room.objects.create(event=event, name="Legacy", pretalx_id=None)
        result = get_or_create_room("Other", _ctx(event_obj=event), pretalx_id=4993)
        assert result is not None
        assert result.pk == by_id.pk

    def test_detect_only_does_not_rename_or_stamp(self) -> None:
        """Detect-only resolves the room but never renames or stamps it."""
        event = Event.objects.create(slug="e", name="E", year=2099)
        room = Room.objects.create(event=event, name="Old Name", pretalx_id=4993)
        result = get_or_create_room(
            "New Name",
            _ctx(detect_only=True, event_obj=event),
            pretalx_id=4993,
        )
        # Returned the existing row, but neither memory nor DB was mutated.
        assert result is not None
        assert result.pk == room.pk
        room.refresh_from_db()
        assert room.name == "Old Name"


@pytest.mark.django_db
class TestRoomNamesThatMoved:
    """Rooms follow their Pretalx id when names are swapped, reused or doubled on Pretalx."""

    def _submissions(self, *rooms: tuple[int, str]) -> list[Submission]:
        return [
            make_submission(code=f"ROOM{room_id:02}", room=name, room_id=room_id)
            for room_id, name in rooms
        ]

    @staticmethod
    def _names(event: Event) -> dict[int | None, str]:
        return dict(Room.objects.filter(event=event).values_list("pretalx_id", "name"))

    def _event(self) -> Event:
        return Event.objects.create(slug="e", name="E", year=2099)

    def test_swapped_names_are_swapped_here_too(self) -> None:
        """The batch step settles both rooms, and each keeps its own row."""
        event = self._event()
        first = Room.objects.create(event=event, name="Hall", pretalx_id=1)
        second = Room.objects.create(event=event, name="Lounge", pretalx_id=2)

        batch_create_rooms(self._submissions((1, "Lounge"), (2, "Hall")), _ctx(event_obj=event))

        first.refresh_from_db()
        second.refresh_from_db()
        assert (first.name, second.name) == ("Lounge", "Hall")

    def test_a_swap_is_applied_one_room_at_a_time(self) -> None:
        """Approved in the admin, the renames come one by one and still end up right."""
        event = self._event()
        first = Room.objects.create(event=event, name="Hall", pretalx_id=1)
        Room.objects.create(event=event, name="Lounge", pretalx_id=2)

        resolved = resolve_or_create_room("Lounge", event=event, pretalx_id=1)
        assert resolved == first
        resolve_or_create_room("Hall", event=event, pretalx_id=2)

        assert self._names(event) == {1: "Lounge", 2: "Hall"}

    def test_a_name_reused_by_a_new_room_makes_a_new_row(self) -> None:
        """A row with another Pretalx id is never matched by name."""
        event = self._event()
        old = Room.objects.create(event=event, name="Hall", pretalx_id=1)

        room = get_or_create_room("Hall", _ctx(event_obj=event), pretalx_id=2)

        assert room is not None
        assert room != old
        assert self._names(event) == {1: f"Hall (room {old.pk})", 2: "Hall"}

    def test_detect_only_does_not_match_the_other_room_either(self) -> None:
        """The reviewer sees a new room, and nothing is written."""
        event = self._event()
        Room.objects.create(event=event, name="Hall", pretalx_id=1)

        room = get_or_create_room("Hall", _ctx(detect_only=True, event_obj=event), pretalx_id=2)

        assert room is not None
        assert room.pk is None
        assert self._names(event) == {1: "Hall"}

    def test_two_pretalx_rooms_of_one_name_settle(self) -> None:
        """The second run changes nothing, and detect-only reports no rename for either."""
        event = self._event()
        ctx = _ctx(event_obj=event)
        submissions = self._submissions((1, "Hall"), (2, "Hall"))
        batch_create_rooms(submissions, ctx)
        names = self._names(event)
        assert set(names) == {1, 2}

        batch_create_rooms(submissions, ctx)

        assert self._names(event) == names
        for submission in submissions:
            data = SubmissionData(submission, "https://pretalx.com/e")
            talk = Talk(room=Room.objects.get(event=event, pretalx_id=data.pretalx_room_id))
            assert _room_rename_diff(talk, data) is None

    def test_no_update_leaves_the_rooms_alone(self) -> None:
        """--no-update promises not to change existing rows."""
        event = self._event()
        Room.objects.create(event=event, name="Hall", pretalx_id=1)

        batch_create_rooms(self._submissions((1, "Lounge")), _ctx(event_obj=event, no_update=True))

        assert self._names(event) == {1: "Hall"}


# ---------------------------------------------------------------------------
# speakers.py single/internal helpers
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSpeakerHelpers:
    """Single-speaker helper and internal partition/diff logic."""

    def test_get_or_create_speaker_creates_new(self) -> None:
        """Unknown codes create a persisted Speaker."""
        sp = _mock_submission_speaker(
            code="X1",
            name="Grace Hopper",
            biography="...",
            avatar_url="",
        )
        speaker = get_or_create_speaker(sp, _ctx())
        assert speaker.pretalx_id == "X1"
        assert Speaker.objects.filter(pretalx_id="X1").exists()

    def test_get_or_create_speaker_updates_existing(self) -> None:
        """Existing speakers get fields refreshed when they differ."""
        Speaker.objects.create(
            name="Old Name",
            biography="old bio",
            avatar="",
            pretalx_id="X1",
        )
        sp = _mock_submission_speaker(code="X1", name="New Name", biography="new bio")
        get_or_create_speaker(sp, _ctx())
        refreshed = Speaker.objects.get(pretalx_id="X1")
        assert refreshed.name == "New Name"
        assert refreshed.biography == "new bio"

    def test_dry_run_returns_unsaved_speaker(self) -> None:
        """Dry-run returns an unsaved instance without hitting the DB."""
        sp = _mock_submission_speaker(code="NEW", name="Dry Spk")
        speaker = get_or_create_speaker(sp, _ctx(dry_run=True))
        assert speaker.pk is None
        assert not Speaker.objects.filter(pretalx_id="NEW").exists()

    def test_maybe_update_speaker_no_update_flag(self) -> None:
        """--no-update preserves existing speaker data."""
        existing = Speaker.objects.create(
            name="Keep",
            biography="keep",
            avatar="",
            pretalx_id="K1",
        )
        maybe_update_speaker(
            existing,
            _mock_submission_speaker(code="K1", name="Ignored"),
            _ctx(no_update=True),
        )
        existing.refresh_from_db()
        assert existing.name == "Keep"

    def test_maybe_update_speaker_dry_run(self) -> None:
        """Dry-run short-circuits before any DB write."""
        existing = Speaker.objects.create(
            name="Keep",
            biography="keep",
            avatar="",
            pretalx_id="K1",
        )
        maybe_update_speaker(
            existing,
            _mock_submission_speaker(code="K1", name="Different"),
            _ctx(dry_run=True),
        )
        existing.refresh_from_db()
        assert existing.name == "Keep"

    def test_maybe_update_speaker_keeps_a_linked_account(self) -> None:
        """
        An account an admin linked while the import ran survives the speaker's update.

        The speaker row in hand was read before the link was saved, so a full save would write its
        stale ``user`` back.
        """
        existing = Speaker.objects.create(name="Old", biography="", avatar="", pretalx_id="L1")
        account = baker.make(CustomUser)
        Speaker.objects.filter(pk=existing.pk).update(user=account)

        maybe_update_speaker(
            existing,
            _mock_submission_speaker(code="L1", name="New"),
            _ctx(),
        )

        refreshed = Speaker.objects.get(pk=existing.pk)
        assert refreshed.name == "New"
        assert refreshed.user == account

    def test_maybe_update_speaker_noop_when_unchanged(self) -> None:
        """Unchanged speakers never get a spurious UPDATE."""
        existing = Speaker.objects.create(
            name="Same",
            biography="same",
            avatar="https://avatar",
            pretalx_id="S1",
        )
        log_fn, entries = _capture_log()
        maybe_update_speaker(
            existing,
            _mock_submission_speaker(
                code="S1",
                name="Same",
                biography="same",
                avatar_url="https://avatar",
            ),
            _ctx(log_fn=log_fn),
        )
        assert not any("Updated speaker" in m for m, _ in entries)

    def test_batch_create_or_update_speakers_empty_submissions(self) -> None:
        """No submissions means no DB work and no log output."""
        log_fn, entries = _capture_log()
        batch_create_or_update_speakers([], _ctx(log_fn=log_fn))
        assert entries == []
        assert Speaker.objects.count() == 0

    def test_batch_create_or_update_speakers_upserts_changes(self) -> None:
        """Default (no --no-update) path overwrites existing speakers with submission data."""
        event = baker.make(Event)
        Speaker.objects.create(name="Old", biography="old bio", pretalx_id="SPK-1", event=event)
        batch_create_or_update_speakers([_mock_submission()], _ctx(event_obj=event))
        refreshed = Speaker.objects.get(pretalx_id="SPK-1")
        # The default mocked submission's first speaker overrides the existing row.
        assert refreshed.name != "Old"

    def test_batch_upsert_keeps_long_avatars_and_drops_oversized_ones(self) -> None:
        """
        A 300-character signed avatar URL is stored; one past the column is dropped, not cut.

        On PostgreSQL either used to raise DataError inside the one bulk upsert, which runs before
        the per-talk savepoints and so aborted the whole import. SQLite never enforced the length.
        """
        long_url = "https://cdn.example.com/a.png?sig=" + "x" * 266
        too_long = "https://cdn.example.com/a.png?sig=" + "x" * MAX_IMAGE_URL_LENGTH
        long_name = "N" * (MAX_SPEAKER_NAME_LENGTH + 20)
        submission = make_submission(
            speakers=[
                make_speaker(code="LONG", name=long_name, avatar_url=long_url),
                make_speaker(code="HUGE", avatar_url=too_long),
            ],
        )

        changed = batch_create_or_update_speakers([submission], _ctx())

        assert Speaker.objects.get(pretalx_id="LONG").avatar == long_url
        assert Speaker.objects.get(pretalx_id="LONG").name == long_name[:MAX_SPEAKER_NAME_LENGTH]
        assert Speaker.objects.get(pretalx_id="HUGE").avatar == ""
        # A re-run sees the stored values as unchanged, so no card is regenerated for nothing.
        assert batch_create_or_update_speakers([submission], _ctx()) == set()
        assert changed == set()

    def test_submission_data_drops_an_oversized_image_url(self) -> None:
        """The talk image follows the same rule as the avatar."""
        too_long = "https://cdn.example.com/i.png?sig=" + "x" * MAX_IMAGE_URL_LENGTH
        submission = make_submission(image=too_long)

        assert SubmissionData(submission, "https://pretalx.com/evt").image_url == ""

    def test_batch_create_or_update_speakers_no_update_skips_changes(self) -> None:
        """--no-update creates new speakers but leaves existing rows untouched."""
        event = baker.make(Event)
        Speaker.objects.create(name="Keep", biography="keep bio", pretalx_id="SPK-1", event=event)
        batch_create_or_update_speakers([_mock_submission()], _ctx(event_obj=event, no_update=True))
        refreshed = Speaker.objects.get(pretalx_id="SPK-1")
        assert refreshed.name == "Keep"
        assert refreshed.biography == "keep bio"


# ---------------------------------------------------------------------------
# The create_talk, update_talk, add_speakers_to_talk and update_talk_speakers helpers
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestCreateAndUpdateTalk:
    """Higher-level helpers that actually write Talk rows."""

    def _data(self, **kwargs: Any) -> SubmissionData:
        sub = _mock_submission(**kwargs)
        return SubmissionData(sub, "https://pretalx.com/pyconde-2099")

    def test_create_talk_persists_all_fields(self) -> None:
        """create_talk writes a row tied to the context's event, with every mapped field set."""
        event = Event.objects.create(slug="x", name="X", year=2099)
        ctx = _ctx(event_obj=event, pretalx_event_url="https://pretalx.com/x")
        data = self._data(code="AA1", title="Create Test", room="Alpha")
        talk = create_talk(data, ctx)
        assert talk.pk is not None
        assert talk.event == event
        assert talk.title == "Create Test"
        assert talk.room is not None
        assert talk.room.name == "Alpha"

    def test_update_talk_syncs_fields_and_event(self) -> None:
        """update_talk overwrites fields and moves the Talk to the new context event."""
        old_event = Event.objects.create(slug="old", name="O", year=2098)
        new_event = Event.objects.create(slug="new", name="N", year=2099)
        room = Room.objects.create(name="OldRoom", event=old_event)
        talk = baker.make(
            Talk,
            title="Old",
            event=old_event,
            room=room,
            duration=timedelta(minutes=30),
        )
        data = self._data(code="AA2", title="New Title", room="NewRoom", duration=60)
        ctx = _ctx(event_obj=new_event, pretalx_event_url="https://pretalx.com/new")

        changed = update_talk(talk, data, [], ctx)

        assert changed is True
        talk.refresh_from_db()
        assert talk.title == "New Title"
        assert talk.event == new_event
        assert talk.room is not None
        assert talk.room.name == "NewRoom"

    def test_update_talk_returns_false_when_already_in_sync(self) -> None:
        """A re-run of the import on a Talk that matches Pretalx is a no-op."""
        event = Event.objects.create(slug="sync", name="Sync", year=2099)
        Room.objects.get_or_create(name="Main Hall", event=event)
        pretalx_url = "https://pretalx.com/sync"
        sub = _mock_submission(code="UNCHANGED")
        data = SubmissionData(sub, pretalx_url)

        # Create the Talk through the same code path so all defaults line up.
        ctx = _ctx(event_obj=event, pretalx_event_url=pretalx_url)
        talk = create_talk(data, ctx)
        pre_updated_at = talk.updated_at

        changed = update_talk(talk, data, [], ctx)

        assert changed is False
        talk.refresh_from_db()
        # ``updated_at`` only bumps when ``save()`` is actually called.
        assert talk.updated_at == pre_updated_at

    @pytest.mark.parametrize(
        ("submission_type", "stored_track"),
        [("Talk", "No track"), ("Lightning Talks", "Lightning Talks")],
    )
    def test_update_talk_without_track_is_a_no_op(
        self, submission_type: str, stored_track: str
    ) -> None:
        """
        A submission with no track stays in sync after the first import.

        ``save()`` stores a default track, so comparing that default with the empty Pretalx track
        reported a change, rewrote the talk and rebuilt its card on every run.
        """
        event = Event.objects.create(slug="no-track", name="No Track", year=2099)
        pretalx_url = "https://pretalx.com/no-track"
        data = SubmissionData(
            _mock_submission(code="NO-TRACK", track=None, submission_type=submission_type),
            pretalx_url,
        )
        ctx = _ctx(event_obj=event, pretalx_event_url=pretalx_url)
        talk = create_talk(data, ctx)
        assert talk.track == stored_track

        assert update_talk(talk, data, [], ctx) is False

    def test_update_talk_returns_true_when_speakers_change(self) -> None:
        """A speaker swap counts as a change even if every Talk field already matches."""
        event = Event.objects.create(slug="spk", name="Spk", year=2099)
        pretalx_url = "https://pretalx.com/spk"
        sub = _mock_submission(code="AA3")
        data = SubmissionData(sub, pretalx_url)
        ctx = _ctx(event_obj=event, pretalx_event_url=pretalx_url)
        talk = create_talk(data, ctx)

        new_speaker = _mock_submission_speaker(code="NEW", name="New Person")
        changed = update_talk(talk, data, [new_speaker], ctx)

        assert changed is True
        assert "NEW" in set(talk.speakers.values_list("pretalx_id", flat=True))

    def test_add_speakers_to_talk_creates_and_links(self) -> None:
        """Speakers listed on the submission are added to the Talk's m2m set."""
        event = Event.objects.create(slug="x2", name="X2", year=2099)
        talk = baker.make(Talk, event=event)
        speakers = [
            _mock_submission_speaker(code="S1", name="Alice"),
            _mock_submission_speaker(code="S2", name="Bob"),
        ]
        add_speakers_to_talk(talk, speakers, _ctx())  # type: ignore[arg-type]
        assert set(talk.speakers.values_list("pretalx_id", flat=True)) == {"S1", "S2"}

    def test_add_speakers_empty_list_is_noop(self) -> None:
        """An empty speaker list does not log a success line."""
        talk = baker.make(Talk)
        log_fn, entries = _capture_log()
        add_speakers_to_talk(talk, [], _ctx(log_fn=log_fn))
        assert entries == []
        assert talk.speakers.count() == 0

    def test_update_talk_speakers_dry_run_is_noop(self) -> None:
        """Dry-run does not mutate the speaker set."""
        talk = baker.make(Talk)
        sp = Speaker.objects.create(name="Keep", biography="", avatar="", pretalx_id="K")
        talk.speakers.add(sp)
        update_talk_speakers(
            talk,
            [_mock_submission_speaker(code="NEW", name="Drop In")],
            _ctx(dry_run=True),
        )
        assert list(talk.speakers.values_list("pretalx_id", flat=True)) == ["K"]

    def test_update_talk_speakers_no_update_is_noop(self) -> None:
        """--no-update is honored for speaker sync."""
        talk = baker.make(Talk)
        sp = Speaker.objects.create(name="Keep", biography="", avatar="", pretalx_id="K")
        talk.speakers.add(sp)
        update_talk_speakers(
            talk,
            [_mock_submission_speaker(code="NEW", name="Drop In")],
            _ctx(no_update=True),
        )
        assert list(talk.speakers.values_list("pretalx_id", flat=True)) == ["K"]

    def test_update_talk_persists_image_url(self) -> None:
        """When the submission has an image, it overwrites ``external_image_url``."""
        event = Event.objects.create(slug="img", name="IMG", year=2099)
        talk = baker.make(Talk, event=event, external_image_url="https://old/img.jpg")
        data = self._data(image="https://pretalx/new.jpg")
        update_talk(talk, data, [], _ctx(event_obj=event))
        talk.refresh_from_db()
        assert talk.external_image_url == "https://pretalx/new.jpg"

    def test_submission_data_empty_type_returns_empty_string(self) -> None:
        """Missing ``submission_type.en`` extracts cleanly as an empty string."""
        sub = _mock_submission()
        sub.submission_type = None
        data = SubmissionData(sub, "https://pretalx.com/x")
        assert data.submission_type == ""

    def test_update_talk_speakers_adds_and_removes(self) -> None:
        """
        The new set replaces the old: additions happen, stale speakers are unlinked.

        A profile of another event makes way for the one of this event.
        """
        talk = baker.make(Talk)
        keeper = Speaker.objects.create(name="Keep", pretalx_id="K", event=talk.event)
        stale = Speaker.objects.create(name="Stale", pretalx_id="S", event=talk.event)
        foreign = Speaker.objects.create(name="Old", pretalx_id="F", event=baker.make(Event))
        talk.speakers.add(keeper, stale, foreign)
        update_talk_speakers(
            talk,
            [
                _mock_submission_speaker(code="K", name="Keep"),
                _mock_submission_speaker(code="N", name="Newcomer"),
                _mock_submission_speaker(code="F", name="New"),
            ],
            _ctx(event_obj=talk.event),
        )
        speakers = talk.speakers.values_list("pretalx_id", "name", "event_id")
        assert set(speakers) == {
            ("K", "Keep", talk.event_id),
            ("N", "Newcomer", talk.event_id),
            ("F", "New", talk.event_id),
        }
        foreign.refresh_from_db()
        assert foreign.name == "Old"


# ---------------------------------------------------------------------------
# Long title and missing room warnings from validation.py
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestValidation:
    """Extra warning paths in ``is_valid_submission``."""

    def test_long_title_is_accepted_with_warning(self) -> None:
        """Long titles are valid but produce a WARNING log entry."""
        log_fn, entries = _capture_log()
        submission = _mock_submission(title="x" * (MAX_TALK_TITLE_LENGTH + 1))
        assert is_valid_submission(submission, _ctx(log_fn=log_fn)) is True
        assert any("too long" in m.lower() for m, _ in entries)

    def test_missing_room_warning_at_trace(self) -> None:
        """Rooms default to None with a TRACE warning, but the submission is still valid."""
        log_fn, entries = _capture_log()
        submission = _mock_submission(room="")
        submission.slots = []
        assert is_valid_submission(submission, _ctx(log_fn=log_fn)) is True
        assert any("no room" in m.lower() for m, _ in entries)
