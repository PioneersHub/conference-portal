"""Unit tests for :func:`apply_change` (apply a PendingPretalxChange to the live DB)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from events.models import Event
from talks.management.commands._pretalx.apply import apply_change
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.pending import (
    close_open_change,
    diff_speakers,
    serialize_field_diffs,
)
from talks.management.commands._pretalx.submission import SubmissionData
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import (
    MAX_IMAGE_URL_LENGTH,
    MAX_SPEAKER_NAME_LENGTH,
    PendingPretalxChange,
    Room,
    Speaker,
    Talk,
)
from talks.tests._pretalx_factory import make_speaker, make_submission


pytestmark = pytest.mark.django_db


def _make_event() -> Event:
    """Return a minimal saved Event for FK targets in these tests."""
    return Event.objects.create(slug="evt", name="Evt", year=2099)


class TestApplyCreate:
    """CREATE rows materialize a full Talk with speakers + room."""

    def test_creates_talk_room_and_speakers(self) -> None:
        """Apply CREATE produces a new Talk, attaches speakers, and reuses/creates a Room."""
        event = _make_event()
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="NEW001",
            kind=PendingPretalxChange.Kind.CREATE,
            pretalx_payload={
                "title": "Brand New Talk",
                "abstract": "abs",
                "description": "desc",
                "start_time": datetime(2026, 4, 29, 10, 0, tzinfo=UTC).isoformat(),
                "duration_seconds": 1800,
                "room": "Main Hall",
                "track": "PyData",
                "submission_type": "Talk",
                "presentation_type": "Talk",
                "image_url": "",
                "pretalx_link": "https://pretalx/talk/NEW001",
                "speakers": [
                    {
                        "code": "S1",
                        "name": "Ada Lovelace",
                        "biography": "",
                        "avatar_url": "",
                    },
                ],
            },
        )

        talk = apply_change(change)

        assert talk is not None
        assert talk.title == "Brand New Talk"
        assert talk.room is not None
        assert talk.room.name == "Main Hall"
        assert talk.duration == timedelta(minutes=30)
        assert {s.pretalx_id for s in talk.speakers.all()} == {"S1"}
        assert Room.objects.filter(name="Main Hall").exists()

        change.refresh_from_db()
        assert change.is_applied

    @pytest.mark.parametrize(
        ("presentation_type", "stored_track"),
        [("Talk", "No track"), ("Lightning", "Lightning Talks")],
    )
    def test_empty_track_gets_the_model_default(
        self, presentation_type: str, stored_track: str
    ) -> None:
        """An empty track gets the same default as a direct import, lightning talks included."""
        change = PendingPretalxChange.objects.create(
            event=_make_event(),
            pretalx_code="NEW002",
            kind=PendingPretalxChange.Kind.CREATE,
            pretalx_payload={
                "title": "No Track Yet",
                "start_time": datetime(2026, 4, 29, 10, 0, tzinfo=UTC).isoformat(),
                "track": "",
                "presentation_type": presentation_type,
                "pretalx_link": "https://pretalx/talk/NEW002",
                "speakers": [],
            },
        )

        talk = apply_change(change)

        assert talk is not None
        assert talk.track == stored_track


class TestApplyUpdate:
    """UPDATE rows only touch fields listed in ``field_diffs``; other fields survive."""

    def test_updates_only_diffed_fields(self) -> None:
        """Local edits to fields *not* in the diff are not overwritten."""
        event = _make_event()
        talk = baker.make(
            Talk,
            title="Old Title",
            abstract="Old abstract",
            description="Manual description (not from Pretalx)",
            event=event,
        )
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="UPD001",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={
                "title": {"old": "Old Title", "new": "New Title"},
                "abstract": {"old": "Old abstract", "new": "New abstract"},
            },
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )

        apply_change(change)

        talk.refresh_from_db()
        assert talk.title == "New Title"
        assert talk.abstract == "New abstract"
        # Description was a manual local edit; not in the diff, so it survives.
        assert talk.description == "Manual description (not from Pretalx)"

    def test_pretalx_link_diff_is_applied(self) -> None:
        """A changed Pretalx URL recorded by detect-only moves the stored link on apply."""
        event = _make_event()
        talk = baker.make(Talk, event=event, pretalx_link="http://old.example/evt/talk/UPD010")
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="UPD010",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={
                "pretalx_link": {
                    "old": "http://old.example/evt/talk/UPD010",
                    "new": "https://new.example/evt/talk/UPD010",
                },
            },
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )

        apply_change(change)

        talk.refresh_from_db()
        assert talk.pretalx_link == "https://new.example/evt/talk/UPD010"

    def test_room_diff_resolves_existing_room(self) -> None:
        """An old-shape room-name diff (no pretalx id) resolves the room within the event."""
        event = _make_event()
        new_room = Room.objects.create(name="Auditorium", event=event)
        talk = baker.make(Talk, event=event, room=None)
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="UPD002",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            # No new_pretalx_id key: a pending row recorded before id-keying.
            field_diffs={"room": {"old": None, "new": "Auditorium"}},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )

        apply_change(change)

        talk.refresh_from_db()
        assert talk.room == new_room

    def test_room_rename_applied_in_place_by_id(self) -> None:
        """A room diff carrying a pretalx id renames the existing room in place."""
        event = _make_event()
        room = Room.objects.create(event=event, name="Old Hall", pretalx_id=4993)
        talk = baker.make(Talk, event=event, room=room)
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="UPD003",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={
                "room": {
                    "old": "Old Hall",
                    "new": "New Hall",
                    "old_pretalx_id": 4993,
                    "new_pretalx_id": 4993,
                },
            },
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )

        apply_change(change)

        room.refresh_from_db()
        assert room.name == "New Hall"  # same row renamed, not duplicated
        talk.refresh_from_db()
        assert talk.room_id == room.pk
        assert Room.objects.filter(event=event).count() == 1

    def test_speaker_added_via_pending_change(self) -> None:
        """Added speakers come from the payload snapshot when not already in the DB."""
        event = _make_event()
        talk = baker.make(Talk, event=event)
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="UPD003",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={},
            speaker_diffs={
                "added": [{"code": "NEW", "name": "Newcomer"}],
                "removed": [],
            },
            pretalx_payload={
                "speakers": [
                    {"code": "NEW", "name": "Newcomer", "biography": "Bio", "avatar_url": ""},
                ],
            },
        )

        apply_change(change)

        assert {s.pretalx_id for s in talk.speakers.all()} == {"NEW"}
        assert Speaker.objects.get(pretalx_id="NEW").biography == "Bio"

    def test_speaker_removed_via_pending_change(self) -> None:
        """Removed speakers get detached but the Speaker row itself is left alone."""
        event = _make_event()
        talk = baker.make(Talk, event=event)
        stale = Speaker.objects.create(name="Stale", pretalx_id="OLD")
        talk.speakers.add(stale)
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="UPD004",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={},
            speaker_diffs={"added": [], "removed": [{"code": "OLD", "name": "Stale"}]},
            pretalx_payload={"speakers": []},
        )

        apply_change(change)

        assert not talk.speakers.filter(pretalx_id="OLD").exists()
        # Speaker row still exists (might be on other talks); only the link was removed.
        assert Speaker.objects.filter(pretalx_id="OLD").exists()


class TestApplyAfterALocalEdit:
    """An UPDATE replaces the value the admin was shown, never one written since."""

    START = datetime(2099, 6, 1, 10, 0, tzinfo=UTC)

    def _detected(self) -> tuple[Talk, PendingPretalxChange]:
        """Return a talk and the pending change a detect run records when every field differs."""
        event = _make_event()
        talk = Talk.objects.create(
            event=event,
            title="Old",
            start_time=self.START,
            duration=timedelta(minutes=30),
            room=Room.objects.create(event=event, name="Hall", pretalx_id=1),
            pretalx_link="https://pretalx.com/evt/talk/EDIT01",
        )
        submission = make_submission(
            code="EDIT01",
            title="New",
            start=self.START + timedelta(hours=1),
            duration=45,
            room="Lounge",
            room_id=2,
            speakers=[],
        )
        ctx = ImportContext(
            verbosity=VerbosityLevel.NORMAL,
            log_fn=lambda *_args, **_kwargs: None,
            detect_only=True,
            event_obj=event,
        )
        data = SubmissionData(submission, "https://pretalx.com/evt")
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="EDIT01",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs=serialize_field_diffs(talk, data, ctx),
        )
        assert {"title", "start_time", "duration", "room"} <= set(change.field_diffs)
        return talk, change

    def test_an_untouched_talk_is_updated(self) -> None:
        """Every recorded old value is recognized again after the trip through JSON."""
        talk, change = self._detected()

        apply_change(change)

        talk.refresh_from_db()
        assert (talk.title, talk.start_time.hour, talk.duration) == (
            "New",
            11,
            timedelta(minutes=45),
        )
        assert talk.room is not None
        assert talk.room.name == "Lounge"

    @pytest.mark.parametrize(
        "edit",
        [
            {"title": "Edited here"},
            {"start_time": datetime(2099, 6, 2, 9, 0, tzinfo=UTC)},
            {"duration": timedelta(minutes=90)},
            {"room": None},
        ],
        ids=lambda edit: next(iter(edit)),
    )
    def test_a_newer_edit_is_not_overwritten(self, edit: dict[str, Any]) -> None:
        """Applying is refused, names the field, and leaves talk and row as they were."""
        talk, change = self._detected()
        Talk.objects.filter(pk=talk.pk).update(**edit)
        field = next(iter(edit))

        with pytest.raises(ValueError, match=f"{field} of this talk changed here"):
            apply_change(change)

        talk.refresh_from_db()
        assert getattr(talk, field) == edit[field]
        change.refresh_from_db()
        assert change.is_pending

    def test_a_value_already_corrected_by_hand_is_fine(self) -> None:
        """An admin who typed in the new value has nothing to lose."""
        talk, change = self._detected()
        Talk.objects.filter(pk=talk.pk).update(title="New")

        apply_change(change)

        change.refresh_from_db()
        assert change.is_applied

    def test_a_room_renamed_by_another_change_is_not_an_edit(self) -> None:
        """Talks of one renamed room each carry the rename, and approving the first applies it."""
        _, change = self._detected()
        Room.objects.filter(pretalx_id=1).update(name="Great Hall")

        apply_change(change)

        change.refresh_from_db()
        assert change.is_applied


class TestApplyDelete:
    """DELETE rows remove the target Talk."""

    def test_deletes_target_talk(self) -> None:
        """Apply DELETE removes the Talk row referenced by the pending change."""
        event = _make_event()
        talk = baker.make(Talk, title="Doomed", event=event)
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="DEL001",
            talk=talk,
            kind=PendingPretalxChange.Kind.DELETE,
        )

        result = apply_change(change)

        assert result is None
        assert not Talk.objects.filter(pk=talk.pk).exists()
        change.refresh_from_db()
        assert change.is_applied

    def test_a_talk_hidden_since_then_is_kept(self) -> None:
        """
        The importer keeps hidden talks, so a row from before the talk was hidden must not win.

        After a delete, the talk would come back visible once Pretalx confirms it again.
        """
        event = _make_event()
        talk = baker.make(Talk, title="Hidden", event=event)
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="DEL003",
            talk=talk,
            kind=PendingPretalxChange.Kind.DELETE,
        )
        Talk.objects.filter(pk=talk.pk).update(hide=True)

        with pytest.raises(ValueError, match="hidden now"):
            apply_change(change)

        assert Talk.objects.filter(pk=talk.pk).exists()
        change.refresh_from_db()
        assert change.is_pending

    def test_delete_with_missing_talk_is_noop(self) -> None:
        """DELETE for an already-removed Talk still marks the change applied."""
        event = _make_event()
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="DEL002",
            kind=PendingPretalxChange.Kind.DELETE,
            talk=None,
        )

        apply_change(change)

        change.refresh_from_db()
        assert change.is_applied


class TestApplyGuards:
    """``apply_change`` refuses to act on a row that is already closed."""

    def test_applying_already_applied_raises(self) -> None:
        """A second apply on the same row is refused (avoids double-mutation)."""
        event = _make_event()
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="X",
            kind=PendingPretalxChange.Kind.DELETE,
        )
        apply_change(change)
        with pytest.raises(ValueError, match="already applied"):
            apply_change(change)

    def test_stale_copy_of_an_applied_row_is_refused(self) -> None:
        """A second admin's copy, loaded before the first apply, must not apply the row again."""
        event = _make_event()
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="X",
            kind=PendingPretalxChange.Kind.CREATE,
            pretalx_payload={"title": "Once", "pretalx_link": "https://p.com/evt/talk/X"},
        )
        stale = PendingPretalxChange.objects.get(pk=change.pk)
        apply_change(change)

        with pytest.raises(ValueError, match="already applied"):
            apply_change(stale)

        assert Talk.objects.filter(event=event).count() == 1


class TestApplyCreateRefusesDuplicates:
    """A CREATE for a talk that already exists is refused instead of making a second copy."""

    def test_existing_talk_with_the_code_blocks_the_create(self) -> None:
        """The pending row stays open and no second talk appears."""
        event = _make_event()
        baker.make(Talk, event=event, pretalx_link="https://pretalx.com/evt/talk/DUP001/")
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="DUP001",
            kind=PendingPretalxChange.Kind.CREATE,
            pretalx_payload={
                "title": "Duplicate",
                "start_time": datetime(2026, 4, 29, 10, 0, tzinfo=UTC).isoformat(),
                "pretalx_link": "https://pretalx.com/evt/talk/DUP001",
                "speakers": [],
            },
        )

        with pytest.raises(ValueError, match="already has a talk"):
            apply_change(change)

        change.refresh_from_db()
        assert change.is_pending
        assert Talk.objects.filter(event=event).count() == 1


class TestSpeakerProfileChanges:
    """Detect-only mode carries speaker renames, biographies and photos through to apply."""

    def _talk_with_speaker(self) -> tuple[Talk, Speaker]:
        talk = baker.make(Talk, event=_make_event())
        speaker = Speaker.objects.create(
            pretalx_id="SPK1",
            name="Old Name",
            biography="Old bio",
            avatar="https://a/old.jpg",
            event=talk.event,
        )
        talk.speakers.add(speaker)
        return talk, speaker

    def test_detect_reports_a_changed_profile(self) -> None:
        """A speaker on both sides with a new name and photo shows up under "updated"."""
        talk, _ = self._talk_with_speaker()
        fresh = make_speaker("SPK1", "New Name", "Old bio", "https://a/new.jpg")

        diffs = diff_speakers(talk, [fresh])

        assert diffs["added"] == diffs["removed"] == []
        assert diffs["updated"] == [
            {
                "code": "SPK1",
                "name": "New Name",
                "fields": {
                    "name": {"old": "Old Name", "new": "New Name"},
                    "avatar": {"old": "https://a/old.jpg", "new": "https://a/new.jpg"},
                },
            },
        ]

    def test_unchanged_profile_reports_nothing(self) -> None:
        """The same profile is not a change, so no pending row is written for it."""
        talk, _ = self._talk_with_speaker()
        same = make_speaker("SPK1", "Old Name", "Old bio", "https://a/old.jpg")

        assert diff_speakers(talk, [same]) == {"added": [], "removed": [], "updated": []}

    def test_a_name_and_photo_too_long_to_store_are_not_a_change(self) -> None:
        """
        Pretalx keeps the long values, the table holds them fitted; that is not a rename.

        Comparing the raw values reported the same speaker as changed on every detect run.
        """
        talk = baker.make(Talk, event=_make_event())
        name = "n" * MAX_SPEAKER_NAME_LENGTH
        talk.speakers.add(Speaker.objects.create(event=talk.event, pretalx_id="SPK1", name=name))
        fresh = make_speaker(
            "SPK1", "n" * (MAX_SPEAKER_NAME_LENGTH + 50), "", "https://a/" + "x" * 3000
        )

        assert diff_speakers(talk, [fresh]) == {"added": [], "removed": [], "updated": []}

    def test_apply_fits_raw_values_from_an_older_payload(self) -> None:
        """A row detected before payloads were fitted still applies, instead of a DataError."""
        talk, speaker = self._talk_with_speaker()
        long_name = "n" * (MAX_SPEAKER_NAME_LENGTH + 50)
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="LONG-SPK",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={},
            speaker_diffs={
                "added": [],
                "removed": [],
                "updated": [{"code": "SPK1", "name": long_name, "fields": {}}],
            },
            pretalx_payload={
                "speakers": [
                    {
                        "code": "SPK1",
                        "name": long_name,
                        "biography": "",
                        "avatar_url": "https://a/" + "x" * (MAX_IMAGE_URL_LENGTH + 1),
                    },
                ],
            },
        )

        apply_change(change)

        speaker.refresh_from_db()
        assert speaker.name == long_name[:MAX_SPEAKER_NAME_LENGTH]
        assert speaker.avatar == ""

    def test_apply_updates_the_profile_and_says_so(self) -> None:
        """Applying the row writes the new profile; the summary names the change."""
        talk, speaker = self._talk_with_speaker()
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="UPD-SPK",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={},
            speaker_diffs={
                "added": [],
                "removed": [],
                "updated": [{"code": "SPK1", "name": "New Name", "fields": {}}],
            },
            pretalx_payload={
                "speakers": [
                    {
                        "code": "SPK1",
                        "name": "New Name",
                        "biography": "New bio",
                        "avatar_url": "https://a/new.jpg",
                    },
                ],
            },
        )
        assert "~1 speaker profile(s)" in change.summarize()

        apply_change(change)

        speaker.refresh_from_db()
        assert (speaker.name, speaker.biography, speaker.avatar) == (
            "New Name",
            "New bio",
            "https://a/new.jpg",
        )

    def test_create_refreshes_an_existing_speaker(self) -> None:
        """A new talk by a known speaker brings their profile up to date, like a direct import."""
        talk, speaker = self._talk_with_speaker()
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="NEW-SPK",
            kind=PendingPretalxChange.Kind.CREATE,
            pretalx_payload={
                "title": "Second talk",
                "start_time": datetime(2026, 4, 29, 10, 0, tzinfo=UTC).isoformat(),
                "pretalx_link": "https://pretalx/talk/NEW-SPK",
                "speakers": [
                    {"code": "SPK1", "name": "New Name", "biography": "", "avatar_url": ""}
                ],
            },
        )

        apply_change(change)

        speaker.refresh_from_db()
        assert speaker.name == "New Name"

    def test_visual_update_clears_unlocked_generated_card(self) -> None:
        """Applying a title change clears a stale unlocked generated card for rebuild."""
        talk, _ = self._talk_with_speaker()
        talk.image = f"talk_images/{talk.event.slug}/talk_{talk.pk}.webp"
        talk.save(update_fields=["image"])
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="VIS1",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={"title": {"old": talk.title, "new": "Renamed Talk"}},
        )

        apply_change(change)

        talk.refresh_from_db()
        assert talk.title == "Renamed Talk"
        assert not talk.image

    def test_a_profile_of_another_event_is_replaced(self) -> None:
        """
        An administrator can pick the wrong one of two profiles; the next import puts it right.

        Detected again after every import, the change would never go away.
        """
        talk, _ = self._talk_with_speaker()
        wrong = Speaker.objects.create(event=_make_event_two(), pretalx_id="SPK1", name="Old Name")
        talk.speakers.set([wrong])
        fresh = make_speaker("SPK1", "Old Name", "Old bio", "")

        diffs = diff_speakers(talk, [fresh])
        assert diffs == {
            "added": [{"code": "SPK1", "name": "Old Name"}],
            "removed": [],
            "updated": [],
        }
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="WRONG1",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            speaker_diffs=diffs,
            pretalx_payload={
                "speakers": [{"code": "SPK1", "name": "Old Name", "biography": "Old bio"}]
            },
        )
        apply_change(change)

        assert [speaker.event for speaker in talk.speakers.all()] == [talk.event]
        assert diff_speakers(talk, [fresh]) == {"added": [], "removed": [], "updated": []}

    def test_a_profile_of_another_event_next_to_the_right_one_goes(self) -> None:
        """The right profile stays, and the change is reported once and not after every import."""
        talk, right = self._talk_with_speaker()
        wrong = Speaker.objects.create(event=_make_event_two(), pretalx_id="SPK1", name="Old Name")
        talk.speakers.add(wrong)
        fresh = make_speaker("SPK1", "Old Name", "Old bio", "https://a/old.jpg")

        diffs = diff_speakers(talk, [fresh])
        assert diffs == {
            "added": [],
            "removed": [{"code": "SPK1", "name": "Old Name"}],
            "updated": [],
        }
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="WRONG2",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            speaker_diffs=diffs,
            pretalx_payload={"speakers": [{"code": "SPK1", "name": "Old Name"}]},
        )
        apply_change(change)

        assert list(talk.speakers.all()) == [right]
        assert diff_speakers(talk, [fresh]) == {"added": [], "removed": [], "updated": []}

    def test_another_event_gets_a_profile_of_its_own(
        self, django_capture_on_commit_callbacks: Any
    ) -> None:
        """Next year's biography must not show on last year's page, above all before it is out."""
        _, last_year = self._talk_with_speaker()
        next_year = _make_event_two()
        change = PendingPretalxChange.objects.create(
            event=next_year,
            pretalx_code="NEXT1",
            kind=PendingPretalxChange.Kind.CREATE,
            pretalx_payload={
                "title": "Keynote",
                "speakers": [{"code": "SPK1", "name": "New Name", "biography": "Secret"}],
            },
        )

        with django_capture_on_commit_callbacks(execute=True):
            apply_change(change)

        last_year.refresh_from_db()
        profile = Speaker.objects.get(event=next_year)
        assert (last_year.name, last_year.biography) == ("Old Name", "Old bio")
        assert (profile.name, profile.biography) == ("New Name", "Secret")
        assert last_year.person is not None
        assert last_year.person == profile.person

    @pytest.mark.parametrize("kind", ["update", "create"])
    def test_a_new_photo_clears_the_cards_of_all_the_speakers_talks(self, kind: str) -> None:
        """Another talk of the speaker must not keep the old photo."""
        talk, _ = self._talk_with_speaker()
        other = baker.make(Talk, event=talk.event)
        other.speakers.add(*talk.speakers.all())
        other.image = f"talk_images/evt/talk_{other.pk}.webp"
        other.save(update_fields=["image"])
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="PHOTO1",
            talk=talk if kind == "update" else None,
            kind=kind,
            speaker_diffs={"updated": [{"code": "SPK1", "name": "Old Name", "fields": {}}]},
            pretalx_payload={
                "title": "T",
                "speakers": [
                    {"code": "SPK1", "name": "Old Name", "avatar_url": "https://a/new.jpg"}
                ],
            },
        )

        apply_change(change)

        other.refresh_from_db()
        assert not other.image

    def test_visual_update_preserves_locked_or_custom_image(self) -> None:
        """Locked images and non-generated custom uploads survive applied title changes."""
        talk, _ = self._talk_with_speaker()
        talk.image = f"talk_images/{talk.event.slug}/talk_{talk.pk}.webp"
        talk.image_locked = True
        talk.save(update_fields=["image", "image_locked"])
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="VIS2",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={"title": {"old": talk.title, "new": "Renamed Again"}},
        )

        apply_change(change)

        talk.refresh_from_db()
        assert talk.image.name == f"talk_images/{talk.event.slug}/talk_{talk.pk}.webp"

    def test_non_visual_update_keeps_generated_card(self) -> None:
        """Changing only abstract does not invalidate the generated social card."""
        talk, _ = self._talk_with_speaker()
        talk.image = f"talk_images/{talk.event.slug}/talk_{talk.pk}.webp"
        talk.save(update_fields=["image"])
        change = PendingPretalxChange.objects.create(
            event=talk.event,
            pretalx_code="ABS001",
            talk=talk,
            kind=PendingPretalxChange.Kind.UPDATE,
            field_diffs={"abstract": {"old": "", "new": "Updated abstract"}},
        )

        apply_change(change)

        talk.refresh_from_db()
        assert talk.image.name == f"talk_images/{talk.event.slug}/talk_{talk.pk}.webp"


def _make_event_two() -> Event:
    """Return a second event, for a change that must not collide with the first one's talks."""
    return Event.objects.create(slug="evt2", name="Evt2", year=2099)


class TestApplyVanished:
    """A VANISHED row is a warning: applying it never deletes or changes the talk."""

    def test_apply_refuses_and_keeps_the_talk(self) -> None:
        """Applying raises, the talk survives, and the row stays open for a dismiss."""
        event = _make_event()
        talk = baker.make(Talk, event=event, pretalx_link="https://pretalx.com/evt/talk/GONE01")
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="GONE01",
            talk=talk,
            kind=PendingPretalxChange.Kind.VANISHED,
        )

        with pytest.raises(ValueError, match="nothing to apply"):
            apply_change(change)

        assert Talk.objects.filter(pk=talk.pk).exists()
        change.refresh_from_db()
        assert change.is_pending


def test_closing_an_obsolete_row_locks_it() -> None:
    """Without the lock, a row an admin applies at that moment ends up dismissed as well."""
    if not connection.features.has_select_for_update:
        pytest.skip("SQLite cannot lock rows")
    event = _make_event()
    change = PendingPretalxChange.objects.create(
        event=event, pretalx_code="LOCK01", kind=PendingPretalxChange.Kind.DELETE
    )

    with CaptureQueriesContext(connection) as queries:
        close_open_change(event, "LOCK01")

    assert any("FOR UPDATE" in query["sql"] for query in queries)
    change.refresh_from_db()
    assert not change.is_pending
