"""
Emails that tell volunteers which duties they have, and what changed.

Nobody at a conference reloads the staffing page to see whether they still have the same talk. So
each volunteer's ``DutyNotice`` keeps what they were last told, and whatever differs from it now is
news to them. They hear about it right away when an organizer applies a plan. Every other change (a
spot filled by hand, a talk moved by the schedule import) is found by the cron job that also sends
the reminders, once nothing has changed for a while.

What volunteers do themselves is not news to them: see ``acknowledge``.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.tasks import task
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from events.models import Event
from talks.models import FAR_FUTURE
from utils.email_utils import email_for_log

from .access import volunteers_of
from .duties import HeldDuty, held_duties, with_duty
from .mail import send_to_volunteer
from .models import Assignment, DutyNotice, StaffingSettings


if TYPE_CHECKING:
    from collections.abc import Iterable

    from users.models import CustomUser

    from .duties import Duty


logger = structlog.get_logger(__name__)

type Outcome = Literal["sent", "waiting", "failed"]
# What is known about each duty, by "talk:12" or "shift:3", as stored in a ``DutyNotice``.
type Snapshot = dict[str, dict[str, Any]]

# How long the duties of a volunteer have to stay the same before the cron job writes to them. An
# organizer filling the grid by hand often changes their mind a minute later.
SETTLE = timedelta(minutes=10)
# A change to something that starts this soon cannot wait for that.
SOON = timedelta(hours=1)
# When an email still counts as being sent after this long, the process sending it is gone.
GIVE_UP = timedelta(minutes=10)


@dataclass(frozen=True)
class Line:
    """One duty as an email names it, read back from a snapshot."""

    title: str
    place: str
    start: datetime
    end: datetime
    roles: str


@dataclass(frozen=True)
class Changes:
    """What is news to one volunteer: new duties, changed ones (now, before), and lost ones."""

    new: list[Line] = field(default_factory=list)
    changed: list[tuple[Line, Line]] = field(default_factory=list)
    gone: list[Line] = field(default_factory=list)
    # Every duty they have now, changed or not.
    everything: list[Line] = field(default_factory=list)
    # Whether they knew of no duties before, so there is nothing that could have changed.
    first: bool = False

    def __bool__(self) -> bool:
        """Return whether there is anything to tell."""
        return bool(self.new or self.changed or self.gone)

    def is_urgent(self, now: datetime) -> bool:
        """Return whether any of it is about something that starts soon."""
        lines = [*self.new, *self.gone, *(line for pair in self.changed for line in pair)]
        return any(line.start <= now + SOON for line in lines)


# --------------------------------------------------------------------------------------------------
# What a volunteer has, and what they know
# --------------------------------------------------------------------------------------------------
def _reference(duty: Duty) -> str:
    """Return the name of a duty inside a snapshot."""
    return f"{duty.kind}:{duty.pk}"


def _facts(held: HeldDuty) -> dict[str, Any]:
    """Return what to remember about one duty, as plain JSON."""
    duty = held.duty
    kind, place_id = duty.place
    return {
        "title": duty.title,
        "place": duty.place_name,
        "place_id": f"{kind}:{place_id}",
        "start": duty.start.isoformat(),
        "end": duty.end.isoformat(),
        "roles": held.role_names,
        "role_ids": sorted(assignment.role_id for assignment in held.assignments),
    }


def _snapshot(held: Iterable[HeldDuty]) -> Snapshot:
    """Return the facts about each duty, in the given order."""
    return {_reference(item.duty): _facts(item) for item in held}


def _line(facts: dict[str, Any]) -> Line:
    """Return stored facts as an email shows them."""
    return Line(
        facts["title"],
        facts["place"],
        datetime.fromisoformat(facts["start"]),
        datetime.fromisoformat(facts["end"]),
        facts["roles"],
    )


def _is_same(before: dict[str, Any], now: dict[str, Any]) -> bool:
    """
    Return whether a duty is still the same for the person who does it.

    By time, place and role. A corrected title or a renamed room is not worth an email.
    """
    return all(before[key] == now[key] for key in ("place_id", "start", "end", "role_ids"))


def _changes(told: Snapshot, current: Snapshot, now: datetime) -> Changes:
    """
    Return what a volunteer who knows *told* does not know about *current*.

    A duty they knew that has ended is not in *current* any more, and that is not news.
    """
    gone = [_line(facts) for reference, facts in told.items() if reference not in current]
    return Changes(
        new=[_line(facts) for reference, facts in current.items() if reference not in told],
        changed=[
            (_line(facts), _line(told[reference]))
            for reference, facts in current.items()
            if reference in told and not _is_same(told[reference], facts)
        ],
        gone=[line for line in gone if line.end > now],
        everything=[_line(facts) for facts in current.values()],
        first=not told,
    )


def _current(event: Event, now: datetime, user: CustomUser | None = None) -> dict[int, Snapshot]:
    """
    Return the duties of each volunteer of *event* that have not ended, by user id.

    Without hidden talks, which volunteers cannot see, and without talks that have no time yet.
    """
    talks = Q(talk__event=event, talk__hide=False, talk__end_time__gt=now)
    shifts = Q(shift__station__event=event, shift__end__gt=now)
    found = Assignment.objects.filter((talks & ~Q(talk__start_time=FAR_FUTURE)) | shifts)
    if user is not None:
        found = found.filter(user=user)
    by_user: dict[int, list[Assignment]] = {}
    for assignment in with_duty(found):
        by_user.setdefault(assignment.user_id, []).append(assignment)
    return {user_id: _snapshot(held_duties(mine)) for user_id, mine in by_user.items()}


def _locked_notice(event_id: int, user: CustomUser) -> DutyNotice:
    """
    Return the notice of *user*, locked until the surrounding transaction ends.

    A new row points at the event, so PostgreSQL waits for the event's row before it stores one.
    Every change to who is assigned locks that row first (``services.lock_staffing``), so it has to
    come first here too: otherwise this and a volunteer giving up a spot could wait for each other.
    """
    notices = DutyNotice.objects.filter(event_id=event_id, user=user)
    if not notices.exists():
        Event.objects.select_for_update().filter(pk=event_id).first()
        DutyNotice.objects.get_or_create(event_id=event_id, user=user)
    return notices.select_for_update().get()


def acknowledge(user: CustomUser, duty: Duty) -> None:
    """
    Note that *user* knows where they stand in *duty*, because they just changed it themselves.

    Call it after the change, inside its transaction. Other news they have not read yet stays news.
    """
    mine = Assignment.objects.filter(user=user, **duty.filter())  # type: ignore[misc]
    facts = _snapshot(held_duties(with_duty(mine.exclude(talk__hide=True))))
    notice = _locked_notice(duty.event_id, user)
    # An email may be on its way at this very moment. What it says about this duty is outdated.
    for known in (notice.told, notice.sending):
        if known is not None:
            known.pop(_reference(duty), None)
            known.update(facts)
    notice.save(update_fields=["told", "sending"])


# --------------------------------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------------------------------
def _is_due(
    notice: DutyNotice,
    current: Snapshot,
    changes: Changes,
    now: datetime,
    settle: timedelta,
) -> bool:
    """Return whether *changes* go out now, or first have to stay as they are for *settle*."""
    if not settle or changes.is_urgent(now):
        return True
    return (
        notice.pending == current
        and notice.pending_since is not None
        and notice.pending_since <= now - settle
    )


def _preview(
    notice: DutyNotice,
    current: Snapshot,
    changes: Changes,
    now: datetime,
    settle: timedelta,
) -> Outcome:
    """Return what a real run would do with these changes, for a dry run."""
    return "sent" if _is_due(notice, current, changes, now, settle) else "waiting"


def _claim(
    event: Event,
    user: CustomUser,
    now: datetime,
    settle: timedelta,
    claimed_at: datetime,
) -> Changes | None:
    """
    Return what to email *user* now, and note that it is being sent.

    None when it has to wait, or when someone else was faster and nothing is left to tell. What the
    person has is read again under the lock, and nobody else sends to them until ``_finish``. So a
    plan being applied while the cron job runs cannot send the same news twice, or old news after
    new.
    """
    with transaction.atomic():
        notice = _locked_notice(event.pk, user)
        if notice.sending_since is not None and notice.sending_since > claimed_at - GIVE_UP:
            return None
        current = _current(event, now, user).get(user.pk, {})
        changes = _changes(notice.told, current, now)
        if not changes:
            return None
        if not _is_due(notice, current, changes, now, settle):
            if notice.pending != current:
                notice.pending, notice.pending_since = current, now
                notice.save(update_fields=["pending", "pending_since"])
            return None
        notice.pending = notice.pending_since = None
        notice.sending, notice.sending_since = current, claimed_at
        notice.save()
    return changes


def _finish(event: Event, user: CustomUser, claimed_at: datetime, *, sent: bool) -> None:
    """
    End the claim made at *claimed_at*.

    Only an email that was *sent* counts as told.
    """
    with transaction.atomic():
        notice = _locked_notice(event.pk, user)
        if notice.sending_since != claimed_at:
            return
        if sent:
            notice.told, notice.sent_at = notice.sending or {}, claimed_at
        notice.sending = notice.sending_since = None
        notice.save()


def _tell(
    event: Event,
    user: CustomUser,
    now: datetime,
    settle: timedelta,
    base_url: str,
) -> Outcome:
    """
    Email *user* what changed, unless it has to wait.

    Whatever goes wrong is logged and tried again in the next run. It must not keep the volunteers
    after this one from their email.
    """
    # Not *now*: that is when the run began, and a slow mail server can make it a long one.
    claimed_at = timezone.now()
    try:
        changes = _claim(event, user, now, settle, claimed_at)
        if changes is None:
            return "waiting"
        sent = False
        try:
            _send(event, user, changes, base_url)
            sent = True
        finally:
            _finish(event, user, claimed_at, sent=sent)
    except Exception:
        logger.exception("staffing_notice_send_failed", email=email_for_log(user.email))
        return "failed"
    return "sent"


def _send(event: Event, user: CustomUser, changes: Changes, base_url: str) -> None:
    """Send the email itself."""
    base_url = settings.SITE_URL or base_url.rstrip("/")
    context = {
        "event": event,
        "changes": changes,
        "url": f"{base_url}{reverse('staffing_mine')}?event={event.pk}" if base_url else "",
    }

    def subject() -> str:
        text = (
            _("[%(event)s] Your duties") if changes.first else _("[%(event)s] Your duties changed")
        )
        return text % {"event": event.name}

    send_to_volunteer(user, "duty_changes", context, subject)


def is_on(event: Event) -> bool:
    """Return whether volunteers of *event* are emailed about their duties."""
    return event.is_active and StaffingSettings.for_event(event).notify_changes


def send_changes(
    event: Event,
    *,
    settle: timedelta = timedelta(0),
    base_url: str = "",
    now: datetime | None = None,
    dry_run: bool = False,
) -> Counter[Outcome]:
    """
    Email every volunteer of *event* whose duties are not what they were last told.

    With *settle*, a change waits until the person's duties stayed the same that long, unless it is
    about something that starts soon. *base_url* is where links lead when ``SITE_URL`` is not set.
    With *dry_run* nothing is sent or stored. Returns how many were sent, wait, and failed.
    """
    outcomes: Counter[Outcome] = Counter()
    if not is_on(event):
        return outcomes
    now = now or timezone.now()
    current = _current(event, now)
    notices = {notice.user_id: notice for notice in DutyNotice.objects.filter(event=event)}
    for user in volunteers_of(event.pk):
        notice = notices.get(user.pk) or DutyNotice(event=event, user=user)
        mine = current.get(user.pk, {})
        changes = _changes(notice.told, mine, now)
        if not changes and notice.pending_since is not None and not dry_run:
            # A change was undone while it waited. Made again later, it has to wait anew.
            DutyNotice.objects.filter(pk=notice.pk).update(pending=None, pending_since=None)
        if not user.email or not changes:
            continue
        if dry_run:
            outcomes[_preview(notice, mine, changes, now, settle)] += 1
        else:
            outcomes[_tell(event, user, now, settle, base_url)] += 1
    return outcomes


def send_settled_changes(
    *,
    event_slug: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> Counter[Outcome]:
    """
    Email the changes that have settled, across all active events.

    For the cron job.
    """
    events = Event.objects.filter(is_active=True)
    if event_slug is not None:
        events = events.filter(slug=event_slug)
    outcomes: Counter[Outcome] = Counter()
    for event in events:
        outcomes += send_changes(event, settle=SETTLE, dry_run=dry_run, now=now)
    return outcomes


@task
def send_changes_task(event_id: int, base_url: str) -> None:
    """Send the news of one event in the background, so applying a plan does not wait for it."""
    send_changes(Event.objects.get(pk=event_id), base_url=base_url)
