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
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from events.models import Event
from utils.email_utils import email_for_log

from .access import volunteers_of
from .duties import HeldDuty, held_duties, with_duty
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


def _due_duties(event: Event, now: datetime, cutoff: datetime) -> list[tuple[CustomUser, HeldDuty]]:
    """Return each due duty once per person, however many roles they have in it."""
    by_user: dict[int, list[Assignment]] = {}
    for assignment in _due_assignments(event, now, cutoff):
        by_user.setdefault(assignment.user_id, []).append(assignment)
    return [
        (cast("CustomUser", mine[0].user), held)
        for mine in by_user.values()
        for held in held_duties(mine)
    ]


def _send_one_reminder(user: CustomUser, held: HeldDuty) -> None:
    """Render and deliver one reminder for *held*, all its roles, in the volunteer's language."""
    duty = held.duty
    lang = getattr(user, "preferred_language", "") or ""
    ctx_manager = translation.override(lang) if lang else nullcontext()
    with ctx_manager:
        local_start = timezone.localtime(duty.start)
        local_end = timezone.localtime(duty.end)
        context = {
            "event": duty.event,
            "duty": duty,
            "role_names": held.role_names,
            "roles": [assignment.role for assignment in held.assignments],
            "user": user,
            "local_start": local_start,
            "local_end": local_end,
        }
        subject = _("[%(event)s] Reminder: %(role)s at %(place)s (%(time)s)") % {
            "event": duty.event.name,
            "role": held.role_names,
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


def _claim_and_send(user: CustomUser, held: HeldDuty, moment: datetime) -> Outcome:
    """
    Send *user* the reminder for one duty, unless another run or a swap got there first.

    The claim is atomic and comes before sending, so overlapping cron ticks cannot double-send. It
    names the person and each role too: a swap accepted while the run is going clears the field for
    the new holder, who then gets their own reminder on the next tick.
    """
    theirs = Assignment.objects.filter(user_id=user.pk)
    # All roles of the duty in one go: claimed one by one, two runs could each get some of them, and
    # the person would get two emails about one duty.
    with transaction.atomic():
        free = theirs.filter(
            pk__in=[assignment.pk for assignment in held.assignments],
            reminder_sent_at__isnull=True,
        )
        ids = set(free.select_for_update().order_by("pk").values_list("pk", flat=True))
        theirs.filter(pk__in=ids).update(reminder_sent_at=moment)
    claimed = tuple(assignment for assignment in held.assignments if assignment.pk in ids)
    if not claimed:
        return "skipped"
    try:
        _send_one_reminder(user, HeldDuty(held.duty, claimed))
    except Exception:
        theirs.filter(pk__in=[a.pk for a in claimed]).update(reminder_sent_at=None)
        logger.exception(
            "staffing_reminder_send_failed",
            assignment_ids=[a.pk for a in claimed],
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
    Send pre-duty reminder emails for all due duties across active events, one per person and duty.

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
        for user, held in _due_duties(event, moment, cutoff):
            if user.pk not in volunteer_ids:
                outcomes["skipped"] += 1
            elif dry_run:
                outcomes["sent"] += 1
            else:
                outcomes[_claim_and_send(user, held, moment)] += 1
    return ReminderSummary(
        checked=outcomes.total(),
        sent=outcomes["sent"],
        skipped=outcomes["skipped"],
        failed=outcomes["failed"],
    )
