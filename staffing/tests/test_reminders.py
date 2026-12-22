"""Tests for pre-duty volunteer reminder emails and the send_staffing_reminders command."""

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing.models import (
    Assignment,
    Shift,
    StaffingSettings,
    StaffRole,
    Station,
    SwapOffer,
)
from staffing.reminders import send_due_reminders
from staffing.swaps import accept_swap
from talks.models import Room, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture

    from staffing.tests._helpers import TalkFactory


@pytest.mark.django_db
class TestStaffingReminders:
    """Due duties are emailed once; out-of-window, disabled, or revoked ones are skipped."""

    def test_sends_due_talk_and_shift_reminders_once(self) -> None:
        """Due talk and shift duties are emailed once; a second run is a no-op."""
        event = Event.objects.create(name="PyCon Reminders", slug="pycon-rem", year=2099)
        talk_role = StaffRole.objects.get(event=event)
        shift_role = StaffRole.objects.create(
            event=event,
            name="Badge Desk",
            scope=StaffRole.Scope.SHIFTS,
        )
        room = Room.objects.create(event=event, name="Hall 1")
        station = Station.objects.create(event=event, name="Lobby")

        now = timezone.now()
        due_talk = baker.make(
            Talk,
            event=event,
            room=room,
            title="Starting Soon",
            start_time=now + timedelta(minutes=20),
            duration=timedelta(minutes=30),
        )
        far_talk = baker.make(
            Talk,
            event=event,
            room=room,
            title="Much Later",
            start_time=now + timedelta(hours=3),
            duration=timedelta(minutes=30),
        )
        past_talk = baker.make(
            Talk,
            event=event,
            room=room,
            title="Already Started",
            start_time=now - timedelta(minutes=5),
            duration=timedelta(minutes=30),
        )
        due_shift = Shift.objects.create(
            station=station,
            start=now + timedelta(minutes=15),
            end=now + timedelta(hours=1),
        )

        alice = baker.make(CustomUser, email="alice-rem@example.com", display_name="Alice")
        alice.staff_events.add(event)
        bob = baker.make(CustomUser, email="bob-rem@example.com", display_name="Bob")
        bob.staff_events.add(event)

        a_talk = Assignment.objects.create(talk=due_talk, role=talk_role, user=alice)
        Assignment.objects.create(talk=far_talk, role=talk_role, user=alice)
        Assignment.objects.create(talk=past_talk, role=talk_role, user=alice)
        a_shift = Assignment.objects.create(shift=due_shift, role=shift_role, user=bob)

        summary = send_due_reminders(now=now)
        assert summary.sent == 2  # noqa: PLR2004
        assert summary.failed == 0
        assert len(mail.outbox) == 2  # noqa: PLR2004
        recipients = {msg.to[0] for msg in mail.outbox}
        assert recipients == {"alice-rem@example.com", "bob-rem@example.com"}

        a_talk.refresh_from_db()
        a_shift.refresh_from_db()
        assert a_talk.reminder_sent_at == now
        assert a_shift.reminder_sent_at == now

        # Second run does not double-send.
        second = send_due_reminders(now=now)
        assert second.sent == 0
        assert len(mail.outbox) == 2  # noqa: PLR2004

    def test_skips_disabled_event_and_revoked_or_inactive_volunteers(self) -> None:
        """Events with reminder_minutes_before=0, inactive users, and non-staff are skipped."""
        event = Event.objects.create(name="Off Conf", slug="off-conf", year=2099)
        StaffingSettings.objects.create(event=event, reminder_minutes_before=0)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Room 1")
        now = timezone.now()
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=now + timedelta(minutes=10),
        )
        alice = baker.make(CustomUser, email="disabled@example.com")
        alice.staff_events.add(event)
        Assignment.objects.create(talk=talk, role=role, user=alice)

        assert send_due_reminders(now=now).sent == 0

        # Re-enable reminders, but remove Alice from event staff -> skipped.
        StaffingSettings.objects.filter(event=event).update(reminder_minutes_before=30)
        alice.staff_events.remove(event)
        res = send_due_reminders(now=now)
        assert res.sent == 0
        assert res.skipped == 1

    def test_swap_resets_reminder_sent_at_for_new_holder(self) -> None:
        """When an already-reminded assignment is swapped, the new volunteer gets a reminder."""
        event = Event.objects.create(name="Swap Rem", slug="swap-rem", year=2099)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Hall X")
        now = timezone.now()
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=now + timedelta(minutes=25),
            duration=timedelta(minutes=30),
        )
        alice = baker.make(CustomUser, email="alice-sr@example.com")
        bob = baker.make(CustomUser, email="bob-sr@example.com")
        alice.staff_events.add(event)
        bob.staff_events.add(event)

        assignment = Assignment.objects.create(
            talk=talk,
            role=role,
            user=alice,
            reminder_sent_at=now - timedelta(minutes=2),
        )
        offer = SwapOffer.objects.create(assignment=assignment, offered_by=alice)
        outcome = accept_swap(bob, offer)
        assert outcome.error is None

        assignment.refresh_from_db()
        assert assignment.user_id == bob.pk
        assert assignment.reminder_sent_at is None

        summary = send_due_reminders(now=now)
        assert summary.sent == 1
        assert mail.outbox[0].to == ["bob-sr@example.com"]

    @pytest.mark.parametrize("delivery_fails", [False, True])
    def test_a_swap_while_reminders_go_out_reaches_the_new_holder(
        self,
        mocker: MockerFixture,
        make_talk: TalkFactory,
        moderator: CustomUser,
        other_moderator: CustomUser,
        put: Callable[..., Assignment],
        *,
        delivery_fails: bool,
    ) -> None:
        """
        A duty swapped after the run read it is left for the next run, which mails the new holder.

        The run used to claim it by row alone, so the previous holder got the email and the new one
        never did. The swap here happens while the first email is on its way.
        """
        now = timezone.now()
        first, second = make_talk("First"), make_talk("Second")
        Talk.objects.filter(pk=first.pk).update(start_time=now + timedelta(minutes=10))
        Talk.objects.filter(pk=second.pk).update(start_time=now + timedelta(minutes=20))
        put(moderator, first)
        swapped = put(moderator, second)

        def _swap_meanwhile(*_args: object) -> None:
            Assignment.objects.filter(pk=swapped.pk).update(user=other_moderator)
            if delivery_fails:
                raise OSError

        mocker.patch("staffing.reminders._send_one_reminder", side_effect=_swap_meanwhile)
        summary = send_due_reminders(now=now)

        assert (summary.sent + summary.failed, summary.skipped) == (1, 1)
        swapped.refresh_from_db()
        assert swapped.reminder_sent_at is None

    def test_a_failed_email_leaves_the_new_holders_reminder_alone(
        self,
        mocker: MockerFixture,
        make_talk: TalkFactory,
        moderator: CustomUser,
        other_moderator: CustomUser,
        put: Callable[..., Assignment],
    ) -> None:
        """
        The duty is swapped while its own email is on its way, and that email then fails.

        Another run has reminded the new holder by then. Clearing that record would remind them
        twice.
        """
        now = timezone.now()
        talk = make_talk("Talk")
        Talk.objects.filter(pk=talk.pk).update(start_time=now + timedelta(minutes=10))
        duty = put(moderator, talk)

        def _swap_and_fail(*_args: object) -> None:
            Assignment.objects.filter(pk=duty.pk).update(user=other_moderator, reminder_sent_at=now)
            raise OSError

        mocker.patch("staffing.reminders._send_one_reminder", side_effect=_swap_and_fail)
        assert send_due_reminders(now=now).failed == 1

        duty.refresh_from_db()
        assert duty.reminder_sent_at == now

    def test_delivery_error_clears_claim_for_retry(self, mocker: MockerFixture) -> None:
        """A mail backend error resets reminder_sent_at so the next cron tick can retry."""
        event = Event.objects.create(name="Err Conf", slug="err-conf", year=2099)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Room E")
        now = timezone.now()
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=now + timedelta(minutes=15),
        )
        user = baker.make(CustomUser, email="fail-rem@example.com")
        user.staff_events.add(event)
        assignment = Assignment.objects.create(talk=talk, role=role, user=user)

        mocker.patch("staffing.mail.send_mail", side_effect=OSError("SMTP down"))
        summary = send_due_reminders(now=now)
        assert summary.failed == 1
        assert summary.sent == 0
        assignment.refresh_from_db()
        assert assignment.reminder_sent_at is None

    def test_management_command_dry_run_and_unknown_event(self) -> None:
        """CLI --dry-run sends no mail and leaves DB untouched; unknown --event raises."""
        event = Event.objects.create(name="CLI Rem", slug="cli-rem", year=2099)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Room C")
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=timezone.now() + timedelta(minutes=10),
        )
        user = baker.make(CustomUser, email="dry-rem@example.com")
        user.staff_events.add(event)
        assignment = Assignment.objects.create(talk=talk, role=role, user=user)

        call_command("send_staffing_reminders", event=event.slug, dry_run=True)
        assert len(mail.outbox) == 0
        assignment.refresh_from_db()
        assert assignment.reminder_sent_at is None

        call_command("send_staffing_reminders", event=event.slug)
        # The same command also tells volunteers about duties they have not heard of yet.
        assert sum("Reminder" in message.subject for message in mail.outbox) == 1

        with pytest.raises(CommandError, match="No event with the slug"):
            call_command("send_staffing_reminders", event="missing-event")

    def test_the_volunteer_check_costs_no_query_per_reminder(self) -> None:
        """Whether each person may still volunteer is asked once per event, not per assignment."""
        event = Event.objects.create(name="Count Rem", slug="count-rem", year=2099)
        role = StaffRole.objects.get(event=event)
        room = Room.objects.create(event=event, name="Room Q")
        start = timezone.now() + timedelta(minutes=10)

        def add_duty(number: int) -> None:
            talk = baker.make(Talk, event=event, room=room, start_time=start)
            user = baker.make(CustomUser, email=f"count-rem-{number}@example.com")
            user.staff_events.add(event)
            Assignment.objects.create(talk=talk, role=role, user=user)

        add_duty(0)
        with CaptureQueriesContext(connection) as one:
            assert send_due_reminders(event_slug=event.slug, dry_run=True).sent == 1
        for number in range(1, 4):
            add_duty(number)
        with CaptureQueriesContext(connection) as four:
            assert send_due_reminders(event_slug=event.slug, dry_run=True).sent == 4  # noqa: PLR2004

        assert len(four) == len(one)
