"""Tests for the post-detect email digest helper."""

from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from inline_snapshot import snapshot

from events.models import Event
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.digest import maybe_send_digest
from talks.management.commands._pretalx.pending import record_pending_change
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import PendingPretalxChange
from users.models import CustomUser


if TYPE_CHECKING:
    from pytest_django import Settings


pytestmark = pytest.mark.django_db


def _ctx(event: Event | None = None) -> ImportContext:
    """Return a minimal context for digest tests."""

    def _noop(*_args: object, **_kwargs: object) -> None:
        """Silent log function."""
        # Empty body on purpose. Without this comment, docformatter and ruff-format disagree about
        # the blank lines around a docstring-only body and rewrite the file back and forth forever.

    return ImportContext(verbosity=VerbosityLevel.NORMAL, log_fn=_noop, event_obj=event)


def _make_pending(event: Event, code: str, title: str) -> PendingPretalxChange:
    """Create a pending CREATE row with a payload title for the digest body."""
    return PendingPretalxChange.objects.create(
        event=event,
        pretalx_code=code,
        kind=PendingPretalxChange.Kind.CREATE,
        pretalx_payload={"title": title},
    )


class TestDigest:
    """``maybe_send_digest`` only sends when there is something to report."""

    def test_empty_list_sends_nothing(self) -> None:
        """An empty changes list short-circuits without ever calling send_mail."""
        sent = maybe_send_digest([], _ctx())
        assert sent is False
        assert mail.outbox == []

    @override_settings(
        PRETALX_DIGEST_RECIPIENTS=["ops@example.com"],
        DEFAULT_FROM_EMAIL="bot@example.com",
    )
    def test_sends_summary_when_changes_present(self) -> None:
        """A single email goes out with each change's summary line in the body."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        changes = [
            _make_pending(event, "AAA", "First New Talk"),
            _make_pending(event, "BBB", "Second New Talk"),
        ]

        sent = maybe_send_digest(changes, _ctx(event=event))

        assert sent is True
        assert len(mail.outbox) == 1
        msg = mail.outbox[0]
        assert msg.to == ["ops@example.com"]
        assert msg.subject == snapshot(
            "[PyConDE/PyData] 2 new Pretalx change(s) detected for evt",
        )
        assert msg.body.splitlines() == snapshot(
            [
                "Hi,",
                "",
                "2 new Pretalx change(s) detected, 2 pending in total need review:",
                "",
                "  - [NEW] NEW talk 'First New Talk' (AAA)",
                "  - [NEW] NEW talk 'Second New Talk' (BBB)",
                "",
                "Review them at: /admin/talks/pendingpretalxchange/",
                "",
                "- The Pretalx importer",
            ],
        )

    @override_settings(PRETALX_DIGEST_RECIPIENTS=[])
    def test_no_recipients_skips_send(self) -> None:
        """No recipients configured means no email is sent (no crash either)."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        changes = [_make_pending(event, "AAA", "T")]

        sent = maybe_send_digest(changes, _ctx(event=event))

        assert sent is False
        assert mail.outbox == []

    @override_settings(
        PRETALX_DIGEST_RECIPIENTS=None,
        ADMINS=["Ops <ops-fallback@example.com>"],
        DEFAULT_FROM_EMAIL="bot@example.com",
    )
    def test_falls_back_to_admins_when_setting_unset(self) -> None:
        """Without an explicit recipient list, Django's ADMINS are used."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        changes = [_make_pending(event, "AAA", "T")]

        maybe_send_digest(changes, _ctx(event=event))

        assert mail.outbox[0].to == ["Ops <ops-fallback@example.com>"]


class TestDigestOnlyForNewChanges:
    """A digest only goes out when the run found something not emailed before."""

    @pytest.fixture(autouse=True)
    def _recipients(self, settings: Settings) -> None:
        """Configure one recipient so every test here can actually send."""
        settings.PRETALX_DIGEST_RECIPIENTS = ["ops@example.com"]
        settings.DEFAULT_FROM_EMAIL = "bot@example.com"

    def test_send_marks_rows_as_notified(self) -> None:
        """After a successful send every listed row carries ``notified_at``, also in the DB."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        change = _make_pending(event, "AAA", "T")

        maybe_send_digest([change], _ctx(event=event))

        assert change.notified_at is not None
        change.refresh_from_db()
        assert change.notified_at is not None

    def test_already_notified_queue_sends_nothing(self) -> None:
        """Re-running with the same open rows (the cron case) sends no second email."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        changes = [_make_pending(event, "AAA", "T"), _make_pending(event, "BBB", "U")]
        maybe_send_digest(changes, _ctx(event=event))

        reloaded = list(PendingPretalxChange.objects.filter(pk__in=[c.pk for c in changes]))
        sent = maybe_send_digest(reloaded, _ctx(event=event))

        assert sent is False
        assert len(mail.outbox) == 1

    def test_new_row_sends_whole_queue_and_marks_the_new_one(self) -> None:
        """A new row sends a digest that lists the old rows too, with only the new one marked."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        old = _make_pending(event, "AAA", "Old Talk")
        maybe_send_digest([old], _ctx(event=event))
        new = _make_pending(event, "BBB", "New Talk")

        sent = maybe_send_digest([old, new], _ctx(event=event))

        assert sent is True
        msg = mail.outbox[1]
        assert "1 new Pretalx change(s) detected" in msg.subject
        assert "[NEW] NEW talk 'New Talk'" in msg.body
        assert "  - NEW talk 'Old Talk'" in msg.body

    def test_failed_send_leaves_rows_unmarked(self) -> None:
        """A mail backend error keeps the rows new, so the next run retries the digest."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        change = _make_pending(event, "AAA", "T")

        ctx = _ctx(event=event)
        with (
            patch(
                "talks.management.commands._pretalx.digest.send_mail",
                side_effect=OSError("smtp down"),
            ),
            pytest.raises(OSError, match="smtp down"),
        ):
            maybe_send_digest([change], ctx)

        change.refresh_from_db()
        assert change.notified_at is None

    def test_row_detected_again_during_send_stays_unmarked(self) -> None:
        """A row another run refreshed meanwhile may hold a diff this email did not show."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        change = _make_pending(event, "AAA", "T")
        later = change.last_detected_at + timedelta(seconds=5)

        def other_run_detects_again(**_kwargs: object) -> int:
            PendingPretalxChange.objects.filter(pk=change.pk).update(last_detected_at=later)
            return 1

        with patch(
            "talks.management.commands._pretalx.digest.send_mail",
            side_effect=other_run_detects_again,
        ):
            maybe_send_digest([change], _ctx(event=event))

        change.refresh_from_db()
        assert change.notified_at is None

    def test_no_recipients_leaves_rows_unmarked(self, settings: Settings) -> None:
        """Without recipients nothing was sent, so nothing may be marked as sent."""
        settings.PRETALX_DIGEST_RECIPIENTS = []
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        change = _make_pending(event, "AAA", "T")

        maybe_send_digest([change], _ctx(event=event))

        change.refresh_from_db()
        assert change.notified_at is None


class TestRedetectionResetsNotified:
    """``record_pending_change`` decides whether an emailed row counts as new again."""

    @staticmethod
    def _record(event: Event, title_new: str, biography: str = "") -> PendingPretalxChange:
        """Record an UPDATE whose title diff ends in *title_new*."""
        change, _ = record_pending_change(
            event=event,
            pretalx_code="AAA",
            kind=PendingPretalxChange.Kind.UPDATE,
            talk=None,
            field_diffs={"title": {"old": "Old", "new": title_new}},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"title": title_new, "biography": biography},
        )
        return change

    def test_same_diff_keeps_notified(self) -> None:
        """Seeing the same diff again must not make the row new again."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        change = self._record(event, "New")
        PendingPretalxChange.objects.filter(pk=change.pk).update(notified_at=timezone.now())

        again = self._record(event, "New")

        again.refresh_from_db()
        assert again.notified_at is not None

    def test_changed_diff_is_a_new_row_and_emailed_again(self) -> None:
        """
        A different diff is new information.

        The old row keeps what an admin may be reading.
        """
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        change = self._record(event, "New")
        PendingPretalxChange.objects.filter(pk=change.pk).update(notified_at=timezone.now())

        again = self._record(event, "Newer")

        change.refresh_from_db()
        assert change.is_dismissed
        assert change.field_diffs["title"]["new"] == "New"
        assert again.pk != change.pk
        assert again.notified_at is None

    def test_a_change_in_the_payload_alone_is_a_new_row_but_no_new_email(self) -> None:
        """Applying writes the payload, so it is not swapped, but the summary line is the same."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        change = self._record(event, "New")
        PendingPretalxChange.objects.filter(pk=change.pk).update(notified_at=timezone.now())

        again = self._record(event, "New", biography="Longer")

        assert again.pk != change.pk
        assert again.notified_at is not None

    def test_admin_dismissed_update_reopens_only_when_diff_changes(self) -> None:
        """An admin-dismissed UPDATE stays closed for the same diff, but reopens on a new diff."""
        event = Event.objects.create(slug="evt", name="Evt", year=2099)
        admin = CustomUser.objects.create_user(email="admin@example.com")
        change = self._record(event, "New")
        change.mark_dismissed(user=admin)

        same = self._record(event, "New")
        assert same.pk == change.pk
        assert same.is_dismissed

        newer = self._record(event, "Newer")
        assert newer.pk != change.pk
        assert newer.is_pending
        assert newer.notified_at is None
