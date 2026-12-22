"""
Pre-duty reminder emails for assigned volunteers.

Intended to run every few minutes from host cron via ``manage.py send_staffing_reminders``. Each
assignment is claimed atomically by setting ``reminder_sent_at`` before sending, so overlapping cron
runs never double-email a volunteer; if delivery raises, the timestamp is cleared for retry.
"""

from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, cast

import structlog
from django.conf import settings
from django.core.mail import send_mail
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from events.models import Event
from utils.email_utils import email_for_log

from .access import volunteers_of
from .duties import Duty, duty_of, with_duty
from .models import Assignment, StaffingSettings


if TYPE_CHECKING:
    from users.models import CustomUser


logger = structlog.get_logger(__name__)

type Outcome = Literal["sent", "skipped", "failed"]


@dataclass
class ReminderSummary:
    """Counts produced by one run of ``send_due_reminders``."""

    checked: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0


def _due_assignments(event: Event, now: datetime, cutoff: datetime) -> list[Assignment]:
    """Return active-user assignments for *event* starting in ``(now, cutoff]`` not reminded yet."""
    return list(
        with_duty(
            Assignment.objects.filter(
                reminder_sent_at__isnull=True,
                user__is_active=True,
            )
            .exclude(user__email="")
            .filter(
                Q(
                    talk__event=event,
                    talk__hide=False,
                    talk__start_time__gt=now,
                    talk__start_time__lte=cutoff,
                )
                | Q(
                    shift__station__event=event,
                    shift__start__gt=now,
                    shift__start__lte=cutoff,
                ),
            )
            .select_related("user"),
        ),
    )


def _send_one_reminder(assignment: Assignment, duty: Duty) -> None:
    """Render and deliver the reminder email for *assignment* in the volunteer's language."""
    user = cast("CustomUser", assignment.user)
    lang = getattr(user, "preferred_language", "") or ""
    ctx_manager = translation.override(lang) if lang else nullcontext()
    with ctx_manager:
        local_start = timezone.localtime(duty.start)
        local_end = timezone.localtime(duty.end)
        context = {
            "event": duty.event,
            "duty": duty,
            "role": assignment.role,
            "user": user,
            "local_start": local_start,
            "local_end": local_end,
        }
        subject = _("[%(event)s] Reminder: %(role)s at %(place)s (%(time)s)") % {
            "event": duty.event.name,
            "role": assignment.role.name,
            "place": duty.place_name,
            "time": local_start.strftime("%H:%M"),
        }
        body = render_to_string("staffing/email/duty_reminder.txt", context)
        html_body = render_to_string("staffing/email/duty_reminder.html", context)
        send_mail(
            subject,
            body,
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            html_message=html_body,
        )


def _claim_and_send(assignment: Assignment, moment: datetime) -> Outcome:
    """
    Send the reminder for *assignment*, unless another run or a swap got there first.

    The claim is atomic and comes before sending, so overlapping cron ticks cannot double-send. It
    names the person too: a swap accepted while the run is going clears the field for the new
    holder, who then gets their own reminder on the next tick.
    """
    user = cast("CustomUser", assignment.user)
    held = Assignment.objects.filter(pk=assignment.pk, user_id=user.pk)
    if not held.filter(reminder_sent_at__isnull=True).update(reminder_sent_at=moment):
        return "skipped"
    try:
        _send_one_reminder(assignment, duty_of(assignment))
    except Exception:
        held.update(reminder_sent_at=None)
        logger.exception(
            "staffing_reminder_send_failed",
            assignment_id=assignment.pk,
            email=email_for_log(user.email),
        )
        return "failed"
    return "sent"


def send_due_reminders(
    *,
    now: datetime | None = None,
    event_slug: str | None = None,
    dry_run: bool = False,
) -> ReminderSummary:
    """
    Send pre-duty reminder emails for all due assignments across active events.

    Returns counts of checked, sent, skipped, and failed reminders.
    """
    moment = now or timezone.now()
    outcomes: Counter[Outcome] = Counter()
    events = Event.objects.filter(is_active=True)
    if event_slug is not None:
        events = events.filter(slug=event_slug)

    for event in events:
        window = StaffingSettings.for_event(event).reminder_minutes_before
        if window <= 0:
            continue
        cutoff = moment + timedelta(minutes=window)
        # Who may still volunteer, asked once per event rather than once per reminder.
        volunteer_ids = {volunteer.pk for volunteer in volunteers_of(event.pk)}
        for assignment in _due_assignments(event, moment, cutoff):
            if assignment.user_id not in volunteer_ids:
                outcomes["skipped"] += 1
            elif dry_run:
                outcomes["sent"] += 1
            else:
                outcomes[_claim_and_send(assignment, moment)] += 1
    return ReminderSummary(
        checked=outcomes.total(),
        sent=outcomes["sent"],
        skipped=outcomes["skipped"],
        failed=outcomes["failed"],
    )
