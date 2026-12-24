"""Tests for the ``allocate_staff`` management command."""

from datetime import timedelta
from io import StringIO
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from staffing.models import AllocationRun, Assignment


if TYPE_CHECKING:
    from collections.abc import Iterator

    from events.models import Event
    from staffing.tests.conftest import Declare
    from talks.models import Talk
    from users.models import CustomUser


@pytest.fixture(autouse=True)
def _plan_from_yesterday() -> Iterator[None]:
    """Make the allocation treat every test talk as still to come."""
    earlier = timezone.now() - timedelta(days=1)
    with mock.patch("staffing.allocation._now", return_value=earlier):
        yield


@pytest.mark.django_db
class TestAllocateStaff:
    """The command plans one event, as a preview by default."""

    def test_preview_by_default(
        self,
        event: Event,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """Without --apply the plan is stored and nothing is assigned."""
        declare(moderator, talk)
        out = StringIO()

        call_command("allocate_staff", "--event", event.slug, "--effort", "quick", stdout=out)

        run = AllocationRun.objects.get()
        assert (run.status, run.effort, run.mode) == ("preview", 10, "full")
        assert not Assignment.objects.exists()
        text = out.getvalue()
        assert "Fills 1 of 1 open spots with 1 volunteers." in text
        assert "Stored as a preview. Nothing is assigned yet." in text

    def test_apply(
        self,
        event: Event,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """With --apply the plan is assigned at once, with nobody recorded as its author."""
        declare(moderator, talk)
        out = StringIO()

        call_command(
            "allocate_staff",
            "--event",
            event.slug,
            "--mode",
            "fill_gaps",
            "--apply",
            stdout=out,
        )

        assignment = Assignment.objects.get()
        assert (assignment.user, assignment.source, assignment.created_by) == (
            moderator,
            "auto",
            None,
        )
        assert AllocationRun.objects.get().status == "applied"
        assert "The plan is applied." in out.getvalue()

    def test_a_change_during_the_search_is_an_error_not_a_traceback(
        self,
        event: Event,
        moderator: CustomUser,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """Someone edited the schedule meanwhile: say so, apply nothing, and exit with an error."""
        declare(moderator, talk)

        with (
            mock.patch("staffing.allocation.is_stale", return_value=True),
            pytest.raises(CommandError, match="was not applied"),
        ):
            call_command("allocate_staff", "--event", event.slug, "--apply")

        assert not Assignment.objects.exists()

    def test_unknown_event(self) -> None:
        """A slug that matches no event is an error, not an empty run."""
        with pytest.raises(CommandError, match="No event with the slug 'nope'"):
            call_command("allocate_staff", "--event", "nope")

        assert not AllocationRun.objects.exists()

    def test_failure_is_reported(self, event: Event) -> None:
        """A failed search ends the command with the error."""
        with (
            mock.patch("staffing.allocation.solver.solve", side_effect=RuntimeError("boom")),
            pytest.raises(CommandError, match="RuntimeError: boom"),
        ):
            call_command("allocate_staff", "--event", event.slug)

    def test_refused_while_a_run_is_being_computed(
        self, event: Event, admin_user: CustomUser
    ) -> None:
        """The command and the allocation page share the limit of one search at a time."""
        running = AllocationRun.objects.create(event=event, created_by=admin_user)

        with pytest.raises(CommandError, match=f"Run {running.pk} for {event.slug} is still"):
            call_command("allocate_staff", "--event", event.slug)

        assert list(AllocationRun.objects.all()) == [running]
