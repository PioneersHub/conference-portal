"""Tests for the emails that tell volunteers which duties they have and what changed."""

from datetime import timedelta
from io import StringIO
from smtplib import SMTPRecipientsRefused
from typing import TYPE_CHECKING

import pytest
import structlog
from django.core import mail
from django.core.management import call_command
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from staffing import allocation, notices, services, swaps
from staffing.duties import Duty
from staffing.models import AllocationRun, Assignment, DutyNotice, StaffingSettings, SwapOffer
from staffing.reminders import send_due_reminders
from talks.models import FAR_FUTURE
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from django.test import Client
    from pytest_django import DjangoAssertNumQueries, Settings
    from pytest_mock import MockerFixture

    from events.models import Event
    from staffing.models import StaffRole
    from staffing.tests._helpers import ShiftFactory, TalkFactory
    from staffing.tests.conftest import Declare
    from talks.models import Room, Talk


pytestmark = pytest.mark.django_db


@pytest.fixture
def now() -> datetime:
    """Return the present moment, passed on so a slow test cannot cross a limit."""
    return timezone.now()


@pytest.fixture
def later(make_talk: TalkFactory, now: datetime) -> Talk:
    """Return a talk tomorrow, far enough away that no change to it is urgent."""
    talk = make_talk("Fast parsers")
    talk.start_time = now + timedelta(days=1)
    talk.save()
    return talk


@pytest.fixture
def other(make_talk: TalkFactory, now: datetime, other_room: Room) -> Talk:
    """Return a second talk tomorrow, later and in another room."""
    talk = make_talk("Slow parsers", room=other_room)
    talk.start_time = now + timedelta(days=1, hours=2)
    talk.save()
    return talk


def _told(event: Event) -> None:
    """Send the pending news and empty the outbox, so a test starts from a volunteer who knows."""
    notices.send_changes(event)
    mail.outbox.clear()


class TestWhatIsSent:
    """One email per person, with what is new, what changed, and what is gone."""

    def test_the_first_email_lists_every_duty_once(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        timekeeper_role: StaffRole,
        put: Callable[..., Assignment],
    ) -> None:
        """Both roles are on one line, and nothing is called a change."""
        put(moderator, later)
        put(moderator, later, timekeeper_role)

        outcomes = notices.send_changes(event, base_url="https://site.example/")

        assert outcomes == {"sent": 1}
        (message,) = mail.outbox
        assert message.to == [moderator.email]
        assert message.subject == "[Staffing] Your duties"
        assert message.body.count("Session Chair, Timekeeper: Fast parsers") == 1
        assert "changed" not in message.body
        assert "All your duties now" not in message.body
        assert "https://site.example/staffing/" in message.body
        assert isinstance(message, mail.EmailMultiAlternatives)
        html = str(message.alternatives[0][0])
        assert "Fast parsers" in html
        assert 'href="https://site.example/staffing/' in html

    def test_nothing_is_sent_twice(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """A second run has nothing to add."""
        put(moderator, later)
        _told(event)

        assert notices.send_changes(event) == {}
        assert mail.outbox == []

    def test_new_changed_and_gone_are_told_apart(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        other: Talk,
        make_talk: TalkFactory,
        other_room: Room,
        put: Callable[..., Assignment],
        now: datetime,
    ) -> None:
        """A changed duty also says how it was before, and the full list comes last."""
        put(moderator, later)
        lost = put(moderator, other)
        _told(event)
        lost.delete()
        later.room = other_room
        later.save()
        added = make_talk("Third talk")
        added.start_time = now + timedelta(days=2)
        added.save()
        put(moderator, added)

        notices.send_changes(event)

        (message,) = mail.outbox
        assert message.subject == "[Staffing] Your duties changed"
        new, rest = message.body.split("Changed\n")
        changed, rest = rest.split("No longer yours\n")
        gone, everything = rest.split("All your duties now\n")
        assert "Third talk" in new
        assert changed.index("Side Room") < changed.index("Before:") < changed.index("Main Hall")
        assert "Slow parsers" in gone
        assert "Third talk" in everything
        assert "Slow parsers" not in everything
        # Without a request or SITE_URL there is no address to link to.
        assert "http" not in message.body

    def test_losing_the_only_duty_says_that_none_are_left(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """An empty list would leave the reader guessing."""
        spot = put(moderator, later)
        _told(event)
        spot.delete()

        notices.send_changes(event)

        (message,) = mail.outbox
        assert "You have no duties right now." in message.body
        assert "Can't make one of them?" not in message.body
        assert isinstance(message, mail.EmailMultiAlternatives)
        assert "make one of them?" not in str(message.alternatives[0][0])

    def test_a_corrected_title_is_not_news(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """Only the time, the place and the roles matter to who does the duty."""
        put(moderator, later)
        _told(event)
        later.title = "Faster parsers"
        later.save()

        assert notices.send_changes(event) == {}

    def test_a_duty_that_ended_is_not_reported_as_lost(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        now: datetime,
    ) -> None:
        """Otherwise everyone would get an email after each of their talks."""
        put(moderator, later)
        _told(event)

        assert notices.send_changes(event, now=now + timedelta(days=3)) == {}

    def test_a_shift_and_the_reader_s_language(
        self,
        event: Event,
        moderator: CustomUser,
        make_shift: ShiftFactory,
        put: Callable[..., Assignment],
        now: datetime,
        settings: Settings,
    ) -> None:
        """A shift is named by its station once, and ``SITE_URL`` wins over the given address."""
        settings.SITE_URL = "https://real.example"
        moderator.preferred_language = "de"
        moderator.save()
        shift = make_shift()
        shift.start, shift.end = now + timedelta(days=1), now + timedelta(days=1, hours=3)
        shift.save()
        put(moderator, shift)

        notices.send_changes(event, base_url="http://10.0.0.1/")

        body = mail.outbox[0].body
        assert body.count("Reception") == 1
        assert "https://real.example/staffing/" in body


class TestWhoIsTold:
    """Only people who can act on it, about duties they may see."""

    def test_hidden_and_unscheduled_talks_are_left_out(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        other: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """A volunteer cannot open a hidden talk, and a talk without a time is no duty yet."""
        put(moderator, later)
        put(moderator, other)
        later.hide = True
        later.save()
        other.start_time = FAR_FUTURE
        other.save()

        assert notices.send_changes(event) == {}

    @pytest.mark.parametrize("reason", ["inactive", "no email", "not staff", "off", "past event"])
    def test_nobody_is_emailed_when(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        reason: str,
    ) -> None:
        """Each of these alone is enough to stay silent."""
        put(moderator, later)
        match reason:
            case "inactive":
                moderator.is_active = False
                moderator.save()
            case "no email":
                CustomUser.objects.filter(pk=moderator.pk).update(email="")
            case "not staff":
                moderator.staff_events.clear()
            case "off":
                StaffingSettings.objects.create(event=event, notify_changes=False)
            case _:
                event.is_active = False
                event.save()

        assert notices.send_changes(event) == {}
        assert mail.outbox == []


class TestSettling:
    """The cron job waits until an organizer has stopped changing someone's duties."""

    def test_a_change_waits_and_then_goes_out_once(
        self,
        moderator: CustomUser,
        later: Talk,
        other: Talk,
        put: Callable[..., Assignment],
        now: datetime,
    ) -> None:
        """A second change starts the wait again, and both go out in one email."""
        put(moderator, later)
        assert notices.send_settled_changes(now=now) == {"waiting": 1}
        put(moderator, other)

        almost = now + timedelta(minutes=11)
        assert notices.send_settled_changes(now=almost) == {"waiting": 1}
        assert notices.send_settled_changes(now=almost + timedelta(minutes=5)) == {"waiting": 1}
        assert mail.outbox == []
        assert notices.send_settled_changes(now=almost + timedelta(minutes=10)) == {"sent": 1}
        assert "Fast parsers" in mail.outbox[0].body
        assert "Slow parsers" in mail.outbox[0].body

    def test_a_change_that_is_undone_is_never_mentioned(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        now: datetime,
    ) -> None:
        """Assigned by mistake and removed again within the wait."""
        spot = put(moderator, later)
        notices.send_settled_changes(now=now)
        spot.delete()

        assert notices.send_settled_changes(now=now + timedelta(minutes=30)) == {}
        assert mail.outbox == []

    def test_a_change_made_again_waits_anew(
        self,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        now: datetime,
    ) -> None:
        """The wait of the first time, undone since, does not count for the second."""
        spot = put(moderator, later)
        notices.send_settled_changes(now=now)
        spot.delete()
        notices.send_settled_changes(now=now + timedelta(minutes=5))
        put(moderator, later)

        again = now + timedelta(minutes=30)
        assert notices.send_settled_changes(now=again) == {"waiting": 1}
        assert notices.send_settled_changes(now=again + notices.SETTLE) == {"sent": 1}

    def test_a_duty_that_starts_soon_does_not_wait(
        self,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        now: datetime,
    ) -> None:
        """Ten minutes is too long when the talk begins in half an hour."""
        later.start_time = now + timedelta(minutes=30)
        later.save()
        put(moderator, later)

        assert notices.send_settled_changes(now=now) == {"sent": 1}

    def test_the_command_reports_and_can_only_look(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        now: datetime,
    ) -> None:
        """``--dry-run`` stores nothing, not even the start of the wait."""
        put(moderator, later)
        out = StringIO()

        call_command("send_staffing_reminders", "--dry-run", "--event", event.slug, stdout=out)
        assert not DutyNotice.objects.exists()
        call_command("send_staffing_reminders", stdout=out)
        DutyNotice.objects.update(pending_since=now - timedelta(minutes=15))
        call_command("send_staffing_reminders", "--dry-run", stdout=out)
        call_command("send_staffing_reminders", stdout=out)

        lines = [line for line in out.getvalue().splitlines() if "changed duties" in line]
        assert lines == [
            "Would send 0 notice(s) of changed duties (1 waiting, failed 0).",
            "Sent 0 notice(s) of changed duties (1 waiting, failed 0).",
            "Would send 1 notice(s) of changed duties (0 waiting, failed 0).",
            "Sent 1 notice(s) of changed duties (0 waiting, failed 0).",
        ]
        assert len(mail.outbox) == 1

    def test_a_failed_email_is_tried_again(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        mocker: MockerFixture,
    ) -> None:
        """What the volunteer knows goes back to what it was before the attempt."""
        put(moderator, later)
        broken = mocker.patch("staffing.mail.send_mail", side_effect=OSError("SMTP down"))
        assert notices.send_changes(event) == {"failed": 1}
        mocker.stop(broken)

        assert DutyNotice.objects.get().told == {}
        assert notices.send_changes(event) == {"sent": 1}


class TestWhenSendingGoesWrong:
    """No email is lost, and one volunteer's trouble stays with that volunteer."""

    def test_an_address_in_the_error_does_not_reach_the_logs(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        mocker: MockerFixture,
    ) -> None:
        """The mail server quotes the address it refuses, and the log keeps the traceback."""
        put(moderator, later)
        refused = SMTPRecipientsRefused({moderator.email: (550, b"no such user")})
        mocker.patch("staffing.mail.send_mail", side_effect=refused)
        processors = [structlog.processors.format_exc_info]

        with structlog.testing.capture_logs(processors=processors) as logs:
            assert notices.send_changes(event) == {"failed": 1}

        (entry,) = logs
        assert "DeliveryError: SMTPRecipientsRefused" in entry["exception"]
        assert moderator.email not in str(entry)

    def test_the_others_still_get_theirs(
        self,
        event: Event,
        moderator: CustomUser,
        other_moderator: CustomUser,
        later: Talk,
        other: Talk,
        put: Callable[..., Assignment],
        mocker: MockerFixture,
    ) -> None:
        """Whatever fails, and wherever, it is counted and the run goes on."""
        put(moderator, later)
        put(other_moderator, other)
        real = notices._locked_notice

        def _broken_for_one(event_id: int, user: CustomUser) -> DutyNotice:
            if user == moderator:
                msg = "gone"
                raise CustomUser.DoesNotExist(msg)
            return real(event_id, user)

        mocker.patch("staffing.notices._locked_notice", side_effect=_broken_for_one)

        assert notices.send_changes(event) == {"failed": 1, "sent": 1}
        assert [message.to for message in mail.outbox] == [[other_moderator.email]]

    def test_an_email_lost_in_a_restart_is_sent_later(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        mocker: MockerFixture,
    ) -> None:
        """
        While it may still be on its way nobody else sends it.

        After that, the next run does.
        """
        put(moderator, later)
        # What a killed process leaves behind: the claim, and nothing after it.
        finish = mocker.patch("staffing.notices._finish")
        killed = mocker.patch("staffing.mail.send_mail", side_effect=SystemExit)
        with pytest.raises(SystemExit):
            notices.send_changes(event)
        mocker.stop(finish)
        mocker.stop(killed)

        assert notices.send_changes(event) == {"waiting": 1}
        assert mail.outbox == []

        DutyNotice.objects.update(sending_since=timezone.now() - notices.GIVE_UP)
        assert notices.send_changes(event) == {"sent": 1}
        assert notices.send_changes(event) == {}

    @pytest.mark.parametrize("arrives", [True, False])
    def test_giving_up_while_the_email_is_on_its_way(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        other: Talk,
        put: Callable[..., Assignment],
        mocker: MockerFixture,
        *,
        arrives: bool,
    ) -> None:
        """They did it themselves, so no later email says that the duty is gone."""
        spot = put(moderator, later)
        _told(event)
        put(moderator, other)

        def _slow(*_args: object, **_kwargs: object) -> None:
            services.give_up(moderator, spot, "Ill")
            if not arrives:
                msg = "SMTP down"
                raise OSError(msg)

        slow = mocker.patch("staffing.mail.send_mail", side_effect=_slow)
        notices.send_changes(event)
        mocker.stop(slow)
        notices.send_changes(event)

        assert "Fast parsers" not in "".join(str(message.body) for message in mail.outbox)
        assert len(mail.outbox) == (0 if arrives else 1)

    def test_reminders_go_out_even_when_the_changes_cannot_be_read(
        self,
        moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
        now: datetime,
        mocker: MockerFixture,
    ) -> None:
        """A reminder is worthless in the next run, and cron still learns about the error."""
        later.start_time = now + timedelta(minutes=5)
        later.save()
        put(moderator, later)
        mocker.patch("staffing.notices.send_changes", side_effect=RuntimeError("broken"))

        with pytest.raises(RuntimeError, match="broken"):
            call_command("send_staffing_reminders", stdout=StringIO())

        (message,) = mail.outbox
        assert "Reminder" in message.subject

    def test_the_event_is_locked_before_a_new_notice_is_stored(
        self, event: Event, moderator: CustomUser
    ) -> None:
        """PostgreSQL would otherwise let this and a volunteer giving up a spot block each other."""
        with transaction.atomic(), CaptureQueriesContext(connection) as queries:
            notices._locked_notice(event.pk, moderator)

        sql = [query["sql"] for query in queries]
        lock = next(i for i, text in enumerate(sql) if 'FROM "events_event"' in text)
        insert = next(i for i, text in enumerate(sql) if text.startswith("INSERT"))
        assert lock < insert


class TestOwnChanges:
    """People are not emailed about what they just did themselves."""

    def test_giving_up_is_not_reported_but_other_news_is(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        other: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """The other duty was never announced, so it still is news."""
        spot = put(moderator, later)
        _told(event)
        put(moderator, other)
        services.give_up(moderator, spot, "Ill")

        notices.send_changes(event)

        (message,) = mail.outbox
        assert "Slow parsers" in message.body
        assert "Fast parsers" not in message.body

    def test_taking_a_spot_is_not_reported(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        chair_role: StaffRole,
        now: datetime,
    ) -> None:
        """They pressed the button a moment ago."""
        later.start_time = now + timedelta(minutes=10)
        later.save()

        services.take(moderator, Duty(later), chair_role, 0)

        assert Assignment.objects.get().user == moderator
        assert notices.send_changes(event) == {}

    def test_a_swap_is_told_only_to_the_one_who_offered_it(
        self,
        event: Event,
        moderator: CustomUser,
        other_moderator: CustomUser,
        later: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """They have been waiting to hear that someone took it."""
        spot = put(moderator, later)
        _told(event)
        swaps.offer_swap(moderator, spot)
        swaps.accept_swap(other_moderator, SwapOffer.objects.get())

        notices.send_changes(event)

        (message,) = mail.outbox
        assert message.to == [moderator.email]
        assert "No longer yours" in message.body


class TestApplyingAPlan:
    """Applying a plan is when most duties appear, so everyone hears about it at once."""

    def _preview(self, event: Event, admin: CustomUser) -> AllocationRun:
        """Return a computed plan, ready to be applied."""
        run = allocation.start_run(event, admin, "full", allocation.EFFORTS["quick"])
        run.refresh_from_db()
        assert run.status == AllocationRun.Status.PREVIEW
        return run

    @pytest.fixture
    def _quick(self, settings: Settings) -> None:
        settings.STAFFING_SOLVER_WORKERS = 1

    @pytest.mark.usefixtures("_quick")
    @pytest.mark.parametrize("enabled", [True, False])
    def test_from_the_page(
        self,
        client: Client,
        event: Event,
        admin_user: CustomUser,
        moderator: CustomUser,
        later: Talk,
        declare: Declare,
        enabled: bool,  # noqa: FBT001
    ) -> None:
        """The preview says that emails go out, the link leads to this site, and off means off."""
        StaffingSettings.objects.create(event=event, notify_changes=enabled)
        declare(moderator, later)
        run = self._preview(event, admin_user)
        client.force_login(admin_user)

        preview = client.get(reverse("staffing_allocation_detail", args=[run.pk]))
        applied = client.post(reverse("staffing_allocation_apply", args=[run.pk]), follow=True)

        assert Assignment.objects.filter(user=moderator).exists()
        assert ("gets an email" in preview.content.decode()) == enabled
        assert ("gets an email" in applied.content.decode()) == enabled
        assert [message.to for message in mail.outbox] == [[moderator.email]] * enabled
        if enabled:
            assert "http://testserver/staffing/" in mail.outbox[0].body

    @pytest.mark.usefixtures("_quick")
    def test_from_the_command_line(
        self,
        event: Event,
        moderator: CustomUser,
        later: Talk,
        declare: Declare,
    ) -> None:
        """The command sends before it ends, since no thread would outlive it."""
        declare(moderator, later)
        out = StringIO()

        call_command(
            "allocate_staff", "--event", event.slug, "--effort", "quick", "--apply", stdout=out
        )

        assert "Emailed 1 volunteers, 0 failed." in out.getvalue()
        assert len(mail.outbox) == 1


def test_a_run_costs_the_same_for_more_volunteers_without_news(
    event: Event,
    moderator: CustomUser,
    later: Talk,
    put: Callable[..., Assignment],
    django_assert_max_num_queries: DjangoAssertNumQueries,
) -> None:
    """The cron job runs every few minutes, mostly with nothing to say."""
    put(moderator, later)
    for index in range(1, 6):
        person = baker.make(CustomUser, email=f"more{index}@example.com")
        person.staff_events.add(event)
        put(person, later, slot_index=index)
    _told(event)

    with django_assert_max_num_queries(4):
        assert notices.send_changes(event) == {}


def test_the_notice_comes_before_the_reminder(
    event: Event,
    moderator: CustomUser,
    later: Talk,
    put: Callable[..., Assignment],
    now: datetime,
) -> None:
    """Someone assigned at the last minute reads first that they have the duty at all."""
    later.start_time = now + timedelta(minutes=20)
    later.save()
    put(moderator, later)

    call_command("send_staffing_reminders", stdout=StringIO())

    assert ["Reminder" in message.subject for message in mail.outbox] == [False, True]
    assert send_due_reminders().sent == 0
