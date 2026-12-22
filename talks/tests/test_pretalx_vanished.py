"""Tests for the importer's warning about talks whose submission Pretalx no longer returns."""

from io import StringIO
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from model_bakery import baker

from events.models import Event
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.types import LogFn, VerbosityLevel
from talks.management.commands._pretalx.vanished import find_vanished_talks, listed_codes
from talks.management.commands.import_pretalx_talks import Command
from talks.models import PendingPretalxChange, Talk
from talks.tests._pretalx_factory import make_submission
from users.models import CustomUser


if TYPE_CHECKING:
    import respx
    from pytest_django import Settings


pytestmark = pytest.mark.django_db

URL = "https://pretalx.com/evt"


def _ctx(event: Event, log_fn: LogFn | None = None, **overrides: Any) -> ImportContext:
    """Return a context for *event* that never draws images or downloads avatars."""
    return ImportContext(
        verbosity=VerbosityLevel.NORMAL,
        # A Mock swallows the log lines of tests that only check the database.
        log_fn=log_fn or Mock(),
        skip_images=True,
        no_avatars=True,
        pretalx_event_url=URL,
        event_obj=event,
        **overrides,
    )


def _talk(event: Event, code: str, title: str = "Local Talk") -> Talk:
    """Create a local talk linked to submission *code* on Pretalx."""
    return baker.make(Talk, event=event, title=title, pretalx_link=f"{URL}/talk/{code}")


@pytest.fixture
def event() -> Event:
    """Return the event being imported."""
    return Event.objects.create(slug="evt", name="Evt", year=2099)


@pytest.fixture
def command() -> Command:
    """Return a command whose output goes nowhere."""
    cmd = Command()
    cmd.stdout = StringIO()  # type: ignore[assignment]
    cmd.stderr = StringIO()  # type: ignore[assignment]
    return cmd


class TestFindVanishedTalks:
    """``find_vanished_talks`` only reports talks it can be sure are gone."""

    def test_reports_a_talk_missing_from_the_submissions(self, event: Event) -> None:
        """A local talk whose code Pretalx did not return is reported; present ones are not."""
        _talk(event, "KEEP01")
        gone = _talk(event, "GONE01")

        found = find_vanished_talks({"KEEP01"}, _ctx(event))

        assert found == [gone]

    def test_ignores_talks_without_link_and_other_events(self, event: Event) -> None:
        """Talks added by hand (no link) and talks of another event are never reported."""
        baker.make(Talk, event=event, pretalx_link="")
        other = Event.objects.create(slug="other", name="Other", year=2098)
        _talk(other, "OTHER1")

        assert find_vanished_talks({"KEEP01"}, _ctx(event)) == []

    def test_unparsable_submission_counts_as_present(self, event: Event) -> None:
        """A submission Pretalx returned but the client could not read is not vanished."""
        _talk(event, "BAD001")

        ctx = _ctx(event)

        listed = listed_codes([make_submission(code="KEEP01")], ["bad001"], ctx)

        assert listed is not None
        assert find_vanished_talks(listed, ctx) == []

    @pytest.mark.parametrize(
        ("submission_codes", "unparsable_codes"),
        [
            pytest.param(["KEEP01"], None, id="not-a-live-fetch"),
            pytest.param(["KEEP01"], ["?"], id="skipped-record-without-code"),
            pytest.param([], [], id="empty-response"),
        ],
    )
    def test_reports_nothing_when_the_list_may_be_incomplete(
        self,
        event: Event,
        submission_codes: list[str],
        unparsable_codes: list[str] | None,
    ) -> None:
        """Without a certainly complete list, nothing can be called missing."""
        submissions = [make_submission(code=code) for code in submission_codes]

        assert listed_codes(submissions, unparsable_codes, _ctx(event)) is None


class TestImportFlagsVanishedTalks:
    """A full import records vanished talks for review and never deletes them."""

    @pytest.fixture(autouse=True)
    def _recipients(self, settings: Settings) -> None:
        """Configure one digest recipient so emails can be asserted."""
        settings.PRETALX_DIGEST_RECIPIENTS = ["ops@example.com"]
        settings.DEFAULT_FROM_EMAIL = "bot@example.com"

    def test_direct_import_records_and_emails_once(self, command: Command, event: Event) -> None:
        """The talk stays, a VANISHED row appears, and a second run sends no second email."""
        gone = _talk(event, "GONE01", title="Gone Talk")
        submissions = [make_submission(code="KEEP01")]

        ctx = _ctx(event, log_fn=command._log)
        command._process_submissions(submissions, ctx, unparsable_codes=[])
        command._process_submissions(submissions, ctx, unparsable_codes=[])

        assert Talk.objects.filter(pk=gone.pk).exists()
        change = PendingPretalxChange.objects.get(kind=PendingPretalxChange.Kind.VANISHED)
        assert change.talk == gone
        assert change.pretalx_code == "GONE01"
        assert change.is_pending
        assert len(mail.outbox) == 1
        assert "VANISHED talk 'Gone Talk'" in mail.outbox[0].body
        assert "no longer returned by Pretalx" in command.stdout.getvalue()  # type: ignore[attr-defined]

    def test_detect_only_records_the_row(self, command: Command, event: Event) -> None:
        """Detect-only mode puts the warning in the same review queue."""
        _talk(event, "GONE01")

        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event, detect_only=True),
            unparsable_codes=[],
        )

        assert PendingPretalxChange.objects.filter(
            kind=PendingPretalxChange.Kind.VANISHED,
            pretalx_code="GONE01",
        ).exists()

    def test_dry_run_only_logs(self, command: Command, event: Event) -> None:
        """A dry run writes nothing, not even the pending row."""
        _talk(event, "GONE01")

        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event, log_fn=command._log, dry_run=True),
            unparsable_codes=[],
        )

        assert not PendingPretalxChange.objects.exists()
        assert "no longer returned by Pretalx" in command.stdout.getvalue()  # type: ignore[attr-defined]

    def test_caller_without_full_list_flags_nothing(self, command: Command, event: Event) -> None:
        """The default (no unparsable list) means a possibly partial list: nothing is flagged."""
        _talk(event, "GONE01")

        command._process_submissions([make_submission(code="KEEP01")], _ctx(event))

        assert not PendingPretalxChange.objects.filter(
            kind=PendingPretalxChange.Kind.VANISHED,
        ).exists()

    def test_row_is_closed_when_the_submission_returns(
        self,
        command: Command,
        event: Event,
    ) -> None:
        """Once Pretalx returns the submission again, the open warning is closed as obsolete."""
        _talk(event, "BACK01", title="A Talk")
        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event),
            unparsable_codes=[],
        )
        change = PendingPretalxChange.objects.get(pretalx_code="BACK01")
        assert change.is_pending

        command._process_submissions(
            [make_submission(code="KEEP01"), make_submission(code="BACK01")],
            _ctx(event),
            unparsable_codes=[],
        )

        change.refresh_from_db()
        assert change.is_dismissed

    def test_row_is_closed_when_the_code_returns_in_another_case(
        self,
        command: Command,
        event: Event,
    ) -> None:
        """The row stores the code from the link, so the lookup must ignore the case."""
        _talk(event, "back01", title="A Talk")
        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event),
            unparsable_codes=[],
        )
        change = PendingPretalxChange.objects.get(pretalx_code="back01")

        command._process_submissions(
            [make_submission(code="KEEP01"), make_submission(code="BACK01")],
            _ctx(event),
            unparsable_codes=[],
        )

        change.refresh_from_db()
        assert change.is_dismissed

    def test_link_without_a_pretalx_code_is_not_flagged(
        self,
        command: Command,
        event: Event,
    ) -> None:
        """A link that does not end in a code (edited by hand) gives no code, so nothing to flag."""
        _talk(event, "x" * 40)

        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event, log_fn=command._log),
            unparsable_codes=[],
        )

        assert not PendingPretalxChange.objects.exists()
        assert "no longer returned" not in command.stdout.getvalue()  # type: ignore[attr-defined]

    @pytest.mark.parametrize("admin_deleted", [False, True], ids=["admin_kept", "admin_deleted"])
    def test_admin_dismissed_vanished_row_is_not_reopened_or_emailed_again(
        self,
        command: Command,
        event: Event,
        settings: Settings,
        admin_deleted: bool,  # noqa: FBT001
    ) -> None:
        """
        Dismissing a VANISHED warning keeps subsequent cron runs quiet.

        Also once the admin's account is deleted, which clears ``dismissed_by``: the dismissal was
        still an admin's, not a system close.
        """
        settings.PRETALX_DIGEST_RECIPIENTS = ["admin@example.com"]
        admin = CustomUser.objects.create_user(email="admin@example.com")
        _talk(event, "GONE01", title="Kept Locally")

        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event),
            unparsable_codes=[],
        )
        assert len(mail.outbox) == 1
        row = PendingPretalxChange.objects.get(pretalx_code="GONE01")
        row.mark_dismissed(user=admin)
        if admin_deleted:
            admin.delete()

        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event),
            unparsable_codes=[],
        )

        assert PendingPretalxChange.objects.filter(pretalx_code="GONE01").count() == 1
        assert len(mail.outbox) == 1

    def test_system_closed_vanished_row_reopens_if_talk_vanishes_again(
        self,
        command: Command,
        event: Event,
    ) -> None:
        """A system auto-close (dismissed_by=None) does not suppress a future disappearance."""
        _talk(event, "FLAP01", title="Flapping Talk")
        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event),
            unparsable_codes=[],
        )
        # Talk comes back: system auto-closes with user=None.
        command._process_submissions(
            [make_submission(code="KEEP01"), make_submission(code="FLAP01")],
            _ctx(event),
            unparsable_codes=[],
        )
        # Talk vanishes again: a fresh pending row is created.
        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event),
            unparsable_codes=[],
        )

        assert PendingPretalxChange.objects.filter(
            pretalx_code="FLAP01",
            applied_at__isnull=True,
            dismissed_at__isnull=True,
        ).exists()

    def test_admin_dismissed_vanished_row_alerts_again_after_talk_returned(
        self,
        command: Command,
        event: Event,
        settings: Settings,
    ) -> None:
        """A dismissal stops silencing the warning once a run has seen the talk back in sync."""
        settings.PRETALX_DIGEST_RECIPIENTS = ["admin@example.com"]
        admin = CustomUser.objects.create_user(email="admin@example.com")
        _talk(event, "FLAP02", title="Flapping Talk")
        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event),
            unparsable_codes=[],
        )
        dismissed = PendingPretalxChange.objects.get(pretalx_code="FLAP02")
        dismissed.mark_dismissed(user=admin)
        sent_before = len(mail.outbox)

        # The talk comes back. No open row exists, but the dismissal is marked as resynced.
        command._process_submissions(
            [make_submission(code="KEEP01"), make_submission(code="FLAP02")],
            _ctx(event),
            unparsable_codes=[],
        )
        dismissed.refresh_from_db()
        assert dismissed.resynced_at is not None

        # The talk vanishes again: the same diff is a new event, so it opens a row and emails.
        command._process_submissions(
            [make_submission(code="KEEP01")],
            _ctx(event),
            unparsable_codes=[],
        )

        reopened = PendingPretalxChange.objects.get(
            pretalx_code="FLAP02",
            applied_at__isnull=True,
            dismissed_at__isnull=True,
        )
        assert reopened.pk != dismissed.pk
        assert len(mail.outbox) == sent_before + 1


@pytest.mark.parametrize(
    ("unparsable_codes", "flags", "closed"),
    [
        pytest.param([], {"detect_only": True}, True, id="detect-only"),
        pytest.param([], {}, True, id="direct"),
        pytest.param([], {"dry_run": True}, False, id="dry-run"),
        pytest.param(["new001"], {"detect_only": True}, False, id="unreadable-but-listed"),
        pytest.param(None, {"detect_only": True}, False, id="not-a-live-fetch"),
    ],
)
def test_open_create_is_closed_when_its_submission_is_gone(
    command: Command,
    event: Event,
    unparsable_codes: list[str] | None,
    flags: dict[str, Any],
    *,
    closed: bool,
) -> None:
    """An admin must not be offered a new talk that was deleted on Pretalx meanwhile."""
    change = PendingPretalxChange.objects.create(
        event=event, pretalx_code="NEW001", kind=PendingPretalxChange.Kind.CREATE
    )

    command._process_submissions(
        [make_submission(code="KEEP01")], _ctx(event, **flags), unparsable_codes=unparsable_codes
    )

    change.refresh_from_db()
    assert change.is_dismissed is closed
    assert change.dismissed_by_admin is False


def test_unreadable_submission_fails_the_run_and_keeps_its_talk(
    httpx2_mock: respx.Router, event: Event
) -> None:
    """Pretalx still lists the talk, so it is not vanished, but cron must hear it was not synced."""
    event.pretalx_url = URL
    event.save(update_fields=["pretalx_url"])
    _talk(event, "BAD001")
    httpx2_mock.get(host="pretalx.com", path="/api/events/evt/submissions/").respond(
        json={
            "count": 2,
            "next": None,
            "results": [
                {"code": "KEEP01", "title": "T", "state": "withdrawn", "speakers": []},
                {"code": "BAD001", "title": None, "state": "confirmed"},
            ],
        },
    )
    out, err = StringIO(), StringIO()

    with pytest.raises(CommandError, match="1 of 2 submissions failed"):
        call_command(
            "import_pretalx_talks",
            "--event-slug=evt",
            "--api-token=tok",
            "--skip-images",
            "--no-use-cache",
            stdout=out,
            stderr=err,
        )

    assert "1 failed" in out.getvalue()
    assert "BAD001" in err.getvalue()
    assert Talk.objects.filter(pretalx_code="BAD001").exists()
    assert not PendingPretalxChange.objects.exists()


def test_command_runs_the_check_on_a_live_fetch(httpx2_mock: respx.Router, event: Event) -> None:
    """End to end: the command hands the live list to the check, so a missing talk is flagged."""
    event.pretalx_url = URL
    event.save(update_fields=["pretalx_url"])
    _talk(event, "GONE01")
    httpx2_mock.get(host="pretalx.com", path="/api/events/evt/submissions/").respond(
        json={
            "count": 1,
            "next": None,
            "results": [{"code": "KEEP01", "title": "T", "state": "confirmed", "speakers": []}],
        },
    )

    call_command(
        "import_pretalx_talks",
        "--event-slug=evt",
        "--api-token=tok",
        "--detect-only",
        "--no-use-cache",
        stdout=StringIO(),
        stderr=StringIO(),
    )

    assert PendingPretalxChange.objects.filter(
        kind=PendingPretalxChange.Kind.VANISHED,
        pretalx_code="GONE01",
    ).exists()
