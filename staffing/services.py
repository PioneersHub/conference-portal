"""
The rules for who may fill which slot of which duty, by hand.

Administrators decide who goes where: they assign anyone (themselves included) and clear slots,
helped by the automatic allocation. A volunteer asks for spots, gives up one they cannot make, which
frees it at once, and shortly before the start takes an open spot themselves.

Views call these and render the outcome. Keeping the rules here means the grid, the talk page and
the automatic allocation all agree on what a valid assignment is.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from events.models import Event
from users.models import CustomUser

from . import notices, preferences
from .access import (
    is_volunteer_for,
    staffable_shifts,
    staffable_talks,
    staffing_events,
)
from .duties import Duty, duty_of, overlapping, sort_duties, with_duty
from .models import (
    Assignment,
    GivenUp,
    Level,
    ShiftRoleSlots,
    StaffingSettings,
    StaffRole,
    TalkRoleSlots,
    VolunteerProfile,
    Wish,
)


if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet

    from .models import Ask


_MAX_LISTED_DUTIES = 3


@dataclass(frozen=True)
class Outcome:
    """What happened to a requested change: refused with an error, or done, maybe with a warning."""

    error: str | None = None
    warning: str | None = None


@dataclass
class RoleSlots:
    """One role of one duty, with who fills each of its slots."""

    role: StaffRole
    # Index-aligned with the slot numbers. ``None`` is an open slot.
    slots: list[Assignment | None]
    # Assignments beyond the current slot count, left over after the count was lowered.
    extra: list[Assignment] = field(default_factory=list)
    # Whether the viewer fills one of the slots. Set by the view, which knows who is looking.
    mine: bool = False
    # The viewer's choice number for their ask for this role here, or None. Set by the view too.
    my_choice: int | None = None
    # Spots in this role that volunteers gave up and that are still open. Set by the view, for
    # administrators.
    given_up: list[GivenUp] = field(default_factory=list)

    def is_open(self, slot_index: int) -> bool:
        """Return whether the slot with this number exists and nobody fills it."""
        return slot_index < len(self.slots) and self.slots[slot_index] is None

    @property
    def first_open(self) -> int | None:
        """Return the number of the first open slot, where the grid offers to ask for the role."""
        return next((index for index, slot in enumerate(self.slots) if slot is None), None)

    @property
    def rows(self) -> list[Assignment | None]:
        """Return every slot, then the people beyond the slot count: all there is to show."""
        return [*self.slots, *self.extra]

    @property
    def open_count(self) -> int:
        """Return how many slots still need someone."""
        return sum(1 for slot in self.slots if slot is None)

    @property
    def names(self) -> list[str]:
        """
        Return the names of the people in this role, in slot order.

        For the talk page, which volunteers read, so an email used as a name is masked.
        """
        return [a.user.label(obfuscate=True) for a in self.rows if a is not None]

    @property
    def flagged(self) -> bool:
        """Return whether someone in this role is no longer free at that time."""
        return any(a is not None and a.flag for a in self.rows)

    def held_by(self, user_id: int) -> bool:
        """Return whether the given user fills one of this role's slots."""
        return any(a is not None and a.user_id == user_id for a in self.rows)


def transition_minutes(event: Event) -> int:
    """
    Return how many minutes a volunteer needs to change places at *event*.

    Two duties in different places with at most this gap between them count as a tight change. The
    same value decides which back-to-back talks in one room form a block on the grid.
    """
    return StaffingSettings.for_event(event).transition_minutes


def take_windows(event_ids: Iterable[int]) -> dict[int, int]:
    """
    Return, per event, how many minutes before a duty starts a volunteer may take an open spot.

    One query for any number of events, because the grid asks for every card it shows.
    """
    ids = set(event_ids)
    found = dict(
        StaffingSettings.objects.filter(event_id__in=ids).values_list(
            "event_id",
            "take_window_minutes",
        ),
    )
    default = int(settings.STAFFING_TAKE_WINDOW_MINUTES)
    return {event_id: found.get(event_id, default) for event_id in ids}


def take_window_minutes(event: Event) -> int:
    """Return how many minutes before a duty starts a volunteer may take an open spot in it."""
    return take_windows([event.pk])[event.pk]


# --------------------------------------------------------------------------------------------------
# Slots
# --------------------------------------------------------------------------------------------------
def slot_count(duty: Duty, role: StaffRole) -> int:
    """
    Return how many people *role* needs in *duty*.

    A talk uses its own number for the role, else the role's default. A shift needs a role only
    where the shift says so.
    """
    if duty.kind == "talk":
        override = TalkRoleSlots.objects.filter(talk_id=duty.pk, role=role)
        count = override.values_list("slots", flat=True).first()
        return role.default_slots if count is None else count
    count = (
        ShiftRoleSlots.objects.filter(shift_id=duty.pk, role=role)
        .values_list("slots", flat=True)
        .first()
    )
    return count or 0


def _role_slots(role: StaffRole, count: int, people: list[Assignment]) -> RoleSlots | None:
    """
    Return one role of one duty with its people sorted into slots, or None when it is unused.

    A person whose slot number is beyond the count is kept as extra, never dropped.
    """
    if not count and not people:
        return None
    slots: list[Assignment | None] = [None] * count
    extra: list[Assignment] = []
    for assignment in people:
        if assignment.slot_index < count:
            slots[assignment.slot_index] = assignment
        else:
            extra.append(assignment)
    return RoleSlots(role=role, slots=slots, extra=extra)


def _counts(duties: list[Duty]) -> dict[tuple[str, int, int], int]:
    """Return the slot counts set on the duties themselves, keyed by (kind, duty id, role id)."""
    counts: dict[tuple[str, int, int], int] = {}
    talk_ids = [d.pk for d in duties if d.kind == "talk"]
    shift_ids = [d.pk for d in duties if d.kind == "shift"]
    for talk_id, role_id, slots in TalkRoleSlots.objects.filter(talk_id__in=talk_ids).values_list(
        "talk_id",
        "role_id",
        "slots",
    ):
        counts["talk", talk_id, role_id] = slots
    for shift_id, role_id, slots in ShiftRoleSlots.objects.filter(
        shift_id__in=shift_ids,
    ).values_list("shift_id", "role_id", "slots"):
        counts["shift", shift_id, role_id] = slots
    return counts


def staffing_for(duties: Iterable[Duty]) -> dict[tuple[str, int], list[RoleSlots]]:
    """
    Return the roles and slots of each duty, keyed by ``Duty.key``, in four queries in total.

    Only active roles of the right scope are listed: talk roles in talks, shift roles in shifts. A
    role that needs nobody in a duty is left out, unless someone is still assigned to it there, so
    that a lowered slot count never hides a person.
    """
    duties = list(duties)
    roles_by_event: dict[tuple[int, str], list[StaffRole]] = defaultdict(list)
    for role in StaffRole.objects.filter(
        event_id__in={d.event_id for d in duties},
        is_active=True,
    ):
        roles_by_event[role.event_id, role.scope].append(role)
    counts = _counts(duties)
    assigned: dict[tuple[str, int, int], list[Assignment]] = defaultdict(list)
    talk_ids = [d.pk for d in duties if d.kind == "talk"]
    shift_ids = [d.pk for d in duties if d.kind == "shift"]
    for assignment in (
        Assignment.objects.filter(talk_id__in=talk_ids)
        | Assignment.objects.filter(
            shift_id__in=shift_ids,
        )
    ).select_related("user"):
        key = ("talk", assignment.talk_id) if assignment.talk_id else ("shift", assignment.shift_id)
        assigned[(*key, assignment.role_id)].append(assignment)  # type: ignore[index]

    result: dict[tuple[str, int], list[RoleSlots]] = {}
    for duty in duties:
        scope = StaffRole.Scope.TALKS if duty.kind == "talk" else StaffRole.Scope.SHIFTS
        rows = []
        for role in roles_by_event[duty.event_id, scope]:
            default = role.default_slots if duty.kind == "talk" else 0
            count = counts.get((duty.kind, duty.pk, role.pk), default)
            row = _role_slots(role, count, assigned.get((duty.kind, duty.pk, role.pk), []))
            if row is not None:
                rows.append(row)
        result[duty.key] = rows
    return result


# --------------------------------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------------------------------
def assignments_of(user: CustomUser, event_id: int | None = None) -> QuerySet[Assignment]:
    """
    Return *user*'s assignments in the events they may still staff, or in one of those events.

    A duty left behind on an event they no longer staff would otherwise block them with a message
    naming something they cannot open.
    """
    events = staffing_events(user)
    if event_id:
        events = events.filter(pk=event_id)
    return with_duty(
        Assignment.objects.filter(user=user, talk__event__in=events)
        | Assignment.objects.filter(user=user, shift__station__event__in=events),
    )


def find_conflicts(user: CustomUser, duty: Duty) -> list[Duty]:
    """
    Return the other duties of *user* that overlap *duty* in time.

    Partial overlap counts.
    """
    found = {
        d.key: d
        for d in (
            duty_of(a) for a in assignments_of(user).filter(overlapping(duty.start, duty.end))
        )
        if d.key != duty.key
    }
    return sort_duties(found.values())


def find_tight_transitions(user: CustomUser, duty: Duty) -> list[Duty]:
    """
    Return the duties of *user* in another place that start or end very close to *duty*.

    These are not conflicts, since the person can do both, but changing places in a few minutes is
    worth a heads-up.
    """
    tolerance = timedelta(minutes=transition_minutes(duty.event))
    # ``overlapping`` has strict bounds, so a duty exactly ``tolerance`` away would be filtered out
    # before the inclusive gap check below, though the solver counts that gap as tight. The extra
    # minute only widens the candidates; the gap check still decides.
    reach = tolerance + timedelta(minutes=1)
    nearby = assignments_of(user).filter(
        overlapping(duty.start - reach, duty.end + reach),
    )
    found = {}
    for other in (duty_of(a) for a in nearby):
        if other.key == duty.key or other.place == duty.place:
            continue
        gap = max(duty.start - other.end, other.start - duty.end)
        if timedelta(0) <= gap <= tolerance:
            found[other.key] = other
    return sort_duties(found.values())


def label_for(viewer: CustomUser, duty: Duty) -> str:
    """
    Name *duty* to *viewer*, without what they cannot see: a hidden talk, or another team's duties.

    Such a duty still counts for the checks, since the person really is busy then. *viewer* is who
    reads the message, not who it is about: an administrator has to know which talk is in the way.
    """
    if not is_volunteer_for(viewer, duty.event):
        return _("a duty at another event")
    if duty.talk is not None and duty.talk.hide and not viewer.is_superuser:
        return _("a duty that is not public")
    return duty.label


def _duty_list(viewer: CustomUser, duties: list[Duty]) -> tuple[str, str]:
    """Return the first few duties as "Title (Room), ..." and a suffix for the rest."""
    parts = [label_for(viewer, duty) for duty in duties[:_MAX_LISTED_DUTIES]]
    suffix = _(" and more") if len(duties) > _MAX_LISTED_DUTIES else ""
    return ", ".join(parts), suffix


def _conflict_error(viewer: CustomUser, user: CustomUser, duty: Duty) -> str | None:
    """Return the message for a time conflict, or None when *user* is free during *duty*."""
    conflicts = find_conflicts(user, duty)
    if not conflicts:
        return None
    duties, suffix = _duty_list(viewer, conflicts)
    return _("%(label)s is already on duty at the same time: %(talks)s%(suffix)s") % {
        "label": user.label(),
        "talks": duties,
        "suffix": suffix,
    }


def _combination_error(user: CustomUser, duty: Duty, role: StaffRole) -> str | None:
    """
    Return the message when *role* cannot be added to what *user* already does in *duty*.

    Holding two roles in one duty is fine when both allow it. It is the usual fallback in a small
    room, where the chair also keeps the time.
    """
    held = (
        Assignment.objects.filter(user=user, **duty.filter())  # type: ignore[misc]
        .exclude(role=role)
        .select_related("role")
    )
    blocking = [a.role.name for a in held if not (a.role.combinable and role.combinable)]
    if not blocking:
        return None
    return _("%(label)s is already %(role)s here, and that cannot be combined.") % {
        "label": user.label(),
        "role": ", ".join(blocking),
    }


def _transition_warning(viewer: CustomUser, user: CustomUser, duty: Duty) -> str | None:
    """Return a warning when *user* now has a tight change of place around *duty*, else None."""
    tight = find_tight_transitions(user, duty)
    if not tight:
        return None
    duties, suffix = _duty_list(viewer, tight)
    return _(
        "%(label)s will have %(minutes)s minutes or less to change places: %(talks)s%(suffix)s",
    ) % {
        "label": user.label(),
        "minutes": transition_minutes(duty.event),
        "talks": duties,
        "suffix": suffix,
    }


def _preference_warnings(user: CustomUser, duty: Duty, role: StaffRole) -> list[str]:
    """
    Return warnings when putting *user* into *duty* goes against what they declared.

    Nothing here blocks the change: an administrator may have a reason to overrule a preference, but
    should see what they are overruling. A volunteer who never declared anything has nothing to go
    against.
    """
    profile = preferences.get_profile(user, duty.event)
    if profile is None:
        return []
    label = user.label()
    known = preferences.declarations([profile], [duty])
    fit = known.fit(profile.pk, duty)
    # An ask covers only the role asked for: asking to chair is no answer about doing the A/V.
    asked = fit.choice(role.pk) is not None
    found = []
    if fit.attending:
        found.append(_("%(label)s planned to be in an audience at this time.") % {"label": label})
    elif fit.kind == Wish.Kind.DECLINED:
        found.append(_("%(label)s could not do this before.") % {"label": label})
    elif not asked and not fit.free:
        found.append(_("%(label)s did not say they are free at this time.") % {"label": label})
    elif not asked and fit.duty_level == Level.NEVER:
        found.append(_("%(label)s does not want this duty.") % {"label": label})
    elif not asked and fit.place_level == Level.NEVER:
        found.append(
            _("%(label)s does not want to be at %(place)s.")
            % {
                "label": label,
                "place": duty.place_name,
            }
        )
    if known.role_level(profile.pk, role.pk) == Level.NEVER and fit.choice(role.pk) is None:
        found.append(
            _("%(label)s does not want to be %(role)s.")
            % {
                "label": label,
                "role": role.name,
            }
        )
    return found


def _warnings(viewer: CustomUser, user: CustomUser, duty: Duty, role: StaffRole) -> str | None:
    """Return every warning about *user* now being in *duty* as one text, or None."""
    found = _preference_warnings(user, duty, role)
    transition = _transition_warning(viewer, user, duty)
    if transition:
        found.append(transition)
    return " ".join(found) or None


# --------------------------------------------------------------------------------------------------
# Changes by an administrator
# --------------------------------------------------------------------------------------------------
def assign_refusal(
    actor: CustomUser, target: CustomUser, duty: Duty, role: StaffRole
) -> str | None:
    """
    Return why *target* cannot be given *role* in *duty*, or None when they can.

    *actor* is who tries it, and reads the answer.
    """
    if not is_volunteer_for(target, duty.event):
        if not target.volunteers_at_any_event:
            # Never offered by the picker, so naming them is a forged request.
            raise PermissionDenied
        # Staff for a different event. The cross-event grid lets an administrator get here with
        # an honest click, so it gets an explanation.
        return _("%(label)s is not staff for this event.") % {"label": target.label()}
    if Assignment.objects.filter(role=role, user=target, **duty.filter()).exists():  # type: ignore[misc]
        return _("%(label)s already holds this role here.") % {"label": target.label()}
    return _conflict_error(actor, target, duty) or _combination_error(target, duty, role)


def clear_given_up(duty: Duty, role_id: int, slot_index: int) -> None:
    """
    Drop the note that a volunteer gave up this slot, now that someone fills it again.

    Without this the note would come back whenever the slot is cleared later, about a spot that was
    filled in between.
    """
    GivenUp.objects.filter(role_id=role_id, slot_index=slot_index, **duty.filter()).delete()  # type: ignore[misc]


def _assign(
    actor: CustomUser,
    duty: Duty,
    role: StaffRole,
    slot_index: int,
    target: CustomUser | None,
) -> Outcome:
    """
    Put *target* into one slot of *role* in *duty*, or clear the slot.

    An administrator may replace whoever is in the slot. They are still stopped by the rules that
    protect the volunteer: no two duties at once, and no combination a role forbids.
    """
    current = (
        Assignment.objects.filter(role=role, slot_index=slot_index, **duty.filter())  # type: ignore[misc]
        .select_related("user", "talk", "shift__station__event")
        .first()
    )
    if target is None:
        if current is not None:
            current.delete()
        return Outcome()
    if current is not None and current.user_id == target.pk:
        return Outcome()
    if current is None and slot_index >= slot_count(duty, role):
        return Outcome(error=_("This slot does not exist any more."))
    error = assign_refusal(actor, target, duty, role)
    if error:
        return Outcome(error=error)
    if current is not None:
        current.delete()
    clear_given_up(duty, role.pk, slot_index)
    Assignment.objects.create(
        role=role,
        slot_index=slot_index,
        user=target,
        source=Assignment.Source.MANUAL,
        created_by=actor,
        **duty.filter(),  # type: ignore[arg-type]
    )
    return Outcome(warning=_warnings(actor, target, duty, role))


def lock_staffing(event_id: int) -> None:
    """
    Hold the staffing lock of an event until the surrounding transaction ends.

    Every change to who is assigned takes this lock first, so two changes to one event never
    interleave. Without it, an assignment could slip in between an automatic plan being checked and
    being written, and put someone in two places at once. The lock is the event's own row. It must
    be called inside a transaction.
    """
    Event.objects.select_for_update().filter(pk=event_id).first()


def lock_users(user_ids: Iterable[int]) -> None:
    """
    Lock the given user rows in ascending primary-key order inside a transaction.

    Called after ``lock_staffing`` so concurrent writes across overlapping events for the same
    volunteer serialize cleanly without deadlocking.
    """
    ids = sorted(set(user_ids))
    if ids:
        list(CustomUser.objects.select_for_update().filter(pk__in=ids).order_by("pk"))


def assign(
    actor: CustomUser,
    duty: Duty,
    role: StaffRole,
    slot_index: int,
    target: CustomUser | None,
) -> Outcome:
    """
    Put *target* into a slot, or clear it, for an administrator.

    See ``_assign``.
    """
    with transaction.atomic():
        lock_staffing(duty.event_id)
        if target is not None:
            lock_users([target.pk])
        return _assign(actor, duty, role, slot_index, target)


# --------------------------------------------------------------------------------------------------
# A volunteer's own duties
# --------------------------------------------------------------------------------------------------
def _over_already() -> str:
    """Return the refusal for a change to a duty that has ended, in the active language."""
    return _("This is over already.")


def give_up(
    user: CustomUser,
    assignment: Assignment,
    reason: str,
    *,
    also: Iterable[Assignment] = (),
) -> Outcome:
    """
    Give up one of *user*'s spots because they cannot make it.

    *also* holds their other roles in the same duty that go with it: someone who chairs a talk and
    keeps its time usually misses both.

    The slot is free at once, so another volunteer can ask for it, or take it shortly before the
    start, without waiting for an administrator. The administrators see who gave it up and why, for
    as long as it stays open. "Declined" is noted, so no automatic run gives the spot back to them.
    """
    spots = {spot.pk: spot for spot in (assignment, *also)}
    if any(spot.user_id != user.pk for spot in spots.values()):
        raise PermissionDenied
    duty = duty_of(assignment)
    if duty.end <= timezone.now():
        return Outcome(error=_over_already())
    done = Outcome(
        warning=_("Your spot is free again. The organizers will see that you gave it up."),
    )
    with transaction.atomic():
        lock_staffing(duty.event_id)
        # Read again under the lock. A double submit sends two requests that both loaded the row
        # before either deleted it, and each recorded its own "given up" line. And an accepted swap
        # keeps the row but changes who holds it: deleting it would take the duty from them.
        current = list(Assignment.objects.filter(pk__in=spots))
        if not current:
            return done
        still_held = [spot for spot in current if spot.user_id == user.pk]
        if not still_held:
            return Outcome(error=_("You no longer hold this spot."))
        for spot in still_held:
            GivenUp.objects.create(
                user=user,
                role_id=spot.role_id,
                slot_index=spot.slot_index,
                reason=reason.strip()[:300],
                **duty.filter(),  # type: ignore[arg-type]
            )
            spot.delete()
        preferences.note_declined(user, duty, [spot.role_id for spot in still_held])
        notices.acknowledge(user, duty)
    return done


def can_take_now(duty: Duty, window: int | None = None) -> bool:
    """
    Return whether volunteers may take an open spot in *duty* themselves right now.

    From the event's take window before the start until the end: a session chair can still help when
    the talk has just begun. A window of 0 turns this off. Pass *window* when it is already known,
    from ``take_windows``, to save a query per duty.
    """
    if window is None:
        window = take_window_minutes(duty.event)
    now = timezone.now()
    return bool(window) and duty.start - timedelta(minutes=window) <= now < duty.end


def take(user: CustomUser, duty: Duty, role: StaffRole, slot_index: int) -> Outcome:
    """
    Let *user* take an open slot of *role* in *duty* themselves, shortly before the start.

    At short notice nobody can wait for an administrator. The rules that protect the volunteer still
    hold: no two duties at once, and no combination a role forbids. The administrators see on the
    grid that the spot was taken this way.
    """
    if not can_take_now(duty):
        return Outcome(error=_("This spot can be taken only shortly before the start. Ask for it."))
    with transaction.atomic():
        lock_staffing(duty.event_id)
        lock_users([user.pk])
        taken = Assignment.objects.filter(role=role, slot_index=slot_index, **duty.filter())  # type: ignore[misc]
        if taken.exists():
            return Outcome(error=_("Someone took this spot a moment ago."))
        if slot_index >= slot_count(duty, role):
            return Outcome(error=_("This slot does not exist any more."))
        error = assign_refusal(user, user, duty, role)
        if error:
            return Outcome(error=error)
        clear_given_up(duty, role.pk, slot_index)
        Assignment.objects.create(
            role=role,
            slot_index=slot_index,
            user=user,
            source=Assignment.Source.TAKEN,
            created_by=user,
            **duty.filter(),  # type: ignore[arg-type]
        )
        preferences.forget_declined(user, duty)
        notices.acknowledge(user, duty)
    return Outcome(warning=_("The spot is yours. The organizers will see that you took it."))


@dataclass(frozen=True)
class OpenSpot:
    """An open slot the viewer could take now, for the "Open now" box above the grid."""

    duty: Duty
    role: StaffRole
    slot_index: int

    @property
    def minutes_to_start(self) -> int:
        """Return the whole minutes until the duty starts, 0 once it has started."""
        return max(0, int((self.duty.start - timezone.now()).total_seconds() // 60))


def open_now(user: CustomUser, event_id: int | None) -> list[OpenSpot]:
    """
    Return the open spots across the event that *user* could take now, the soonest first.

    Only duties the volunteer may see (no hidden talks) inside their event's take window, and only
    spots they could really fill: free then by what they declared, not on duty elsewhere, not in an
    audience, not a role they marked "Never" (unless they asked for it there), not a role they hold
    there already, and not a role that cannot be combined with the one they hold there. A fixed
    number of queries, however many duties are in the window.
    """
    duties = _duties_in_take_window(user, event_id)
    if not duties:
        return []
    profiles = {
        profile.event_id: profile
        for profile in VolunteerProfile.objects.filter(
            user=user, event_id__in={d.event_id for d in duties}
        )
    }
    known = preferences.declarations(profiles.values(), duties)
    staffing = staffing_for(duties)
    elsewhere = [
        duty_of(a)
        for a in with_duty(
            Assignment.objects.filter(user=user).filter(
                overlapping(min(d.start for d in duties), max(d.end for d in duties)),
            ),
        )
    ]
    found = []
    for duty in sort_duties(duties):
        profile = profiles.get(duty.event_id)
        busy = any(o.key != duty.key and o.overlaps(duty.start, duty.end) for o in elsewhere)
        if profile is None or busy:
            continue
        fit = known.fit(profile.pk, duty)
        rows = staffing[duty.key]
        held = [row.role for row in rows if row.held_by(user.pk)]
        found.extend(
            OpenSpot(duty, row.role, row.first_open)
            for row in rows
            if row.first_open is not None
            and _could_take(row.role, held, fit, known.role_level(profile.pk, row.role.pk))
        )
    return found


def _duties_in_take_window(user: CustomUser, event_id: int | None) -> list[Duty]:
    """Return the duties *user* may see that are inside their event's take window right now."""
    events = staffing_events(user)
    if event_id:
        events = events.filter(pk=event_id)
    windows = take_windows(events.values_list("pk", flat=True))
    if not any(windows.values()):
        return []
    now = timezone.now()
    reach = now + timedelta(minutes=max(windows.values()))
    talks = (
        staffable_talks(user)
        .filter(event_id__in=windows, room__isnull=False, start_time__lte=reach, end_time__gt=now)
        .scheduled()
        .select_related("room", "event")
    )
    shifts = (
        staffable_shifts(user)
        .filter(station__event_id__in=windows, start__lte=reach, end__gt=now)
        .select_related("station__event")
    )
    soon = [*(Duty(talk) for talk in talks), *(Duty(shift) for shift in shifts)]
    return [duty for duty in soon if can_take_now(duty, windows[duty.event_id])]


def _could_take(
    role: StaffRole,
    held: list[StaffRole],
    fit: preferences.Fit,
    role_level: int,
) -> bool:
    """
    Return whether a volunteer could take an open slot of *role* in a duty.

    Not a role they hold there already, nor one their declarations rule out, nor one that cannot be
    combined with what they hold there, nor a role they marked "Never" unless they asked for it.
    """
    if role in held or not fit.is_candidate_for(role.pk):
        return False
    if held and (not role.combinable or any(not h.combinable for h in held)):
        return False
    return not (fit.choice(role.pk) is None and role_level == Level.NEVER)


def wish_conflict(user: CustomUser, duty: Duty) -> str | None:
    """
    Return why *user* cannot wish to help in, or attend, *duty*, or None.

    A wish that overlaps one of their own duties cannot be granted without moving that duty, and
    only an administrator moves duties.
    """
    conflicts = find_conflicts(user, duty)
    if not conflicts:
        return None
    duties, suffix = _duty_list(user, conflicts)
    return _(
        "You are on duty at that time: %(talks)s%(suffix)s. Ask an organizer to change it.",
    ) % {"talks": duties, "suffix": suffix}


# --------------------------------------------------------------------------------------------------
# A volunteer's asks and audience plans, from the grid
# --------------------------------------------------------------------------------------------------
def _replaced_warning(viewer: CustomUser, replaced: list[Duty]) -> str | None:
    """Return the note that a wish replaced the volunteer's wishes at the same time, or None."""
    if not replaced:
        return None
    return _("This replaces your wish for something at the same time: %(talks)s") % {
        "talks": ", ".join(label_for(viewer, other) for other in sort_duties(replaced)),
    }


def _ask_refusal(user: CustomUser, duty: Duty, role: StaffRole | None) -> str | None:
    """Return why *user* cannot ask for *duty* (in *role*) or plan to watch it, or None."""
    if duty.end <= timezone.now():
        return _over_already()
    if (
        role is not None
        and Assignment.objects.filter(
            user=user,
            role=role,
            **duty.filter(),  # type: ignore[misc]
        ).exists()
    ):
        return _("You already have this spot.")
    return wish_conflict(user, duty)


def ask(user: CustomUser, duty: Duty, role: StaffRole) -> Outcome:
    """
    Record that *user* asks to fill *role* in *duty*, for an administrator to decide.

    The ask becomes the last of the volunteer's asks that day, and they can move it up. Several
    roles of one duty can be asked for. Asking takes back a plan to sit in an audience at the same
    time, and a "Never" for the duty itself. An ask outside the volunteer's free time still counts,
    since it is their newer and more specific answer, but they are told, in case it was a slip.
    """
    refusal = _ask_refusal(user, duty, role)
    if refusal:
        return Outcome(error=refusal)
    profile = preferences.get_or_create_profile(user, duty.event)
    notes = [_replaced_warning(user, preferences.add_ask(profile, duty, role))]
    given = preferences.ranges_of([profile.pk]).get(profile.pk, [])
    if given and not preferences.covers(given, duty.start, duty.end):
        notes.append(_("This is outside the free time you gave. Your ask still counts."))
    return Outcome(warning=" ".join(note for note in notes if note) or None)


def take_back(user: CustomUser, duty: Duty, role: StaffRole) -> Outcome:
    """
    Take back *user*'s ask for *role* in *duty*.

    The asks after it in its group move up one place, and the level they gave the duty stays.
    """
    profile = preferences.get_profile(user, duty.event)
    if profile is not None:
        preferences.take_back_ask(profile, duty, role)
    return Outcome()


def move(user: CustomUser, ask: Ask, step: int) -> Outcome:
    """Move one of *user*'s asks one place earlier (*step* -1) or later (1) in its group."""
    if ask.profile.user_id != user.pk:
        raise PermissionDenied
    preferences.move_ask(ask.profile, ask.pk, step)
    return Outcome()


def watch(user: CustomUser, duty: Duty) -> Outcome:
    """
    Record that *user* wants to sit in the audience of a talk, so nobody plans them elsewhere then.

    It takes back their asks for anything at the same time, and says which.
    """
    refusal = _ask_refusal(user, duty, None)
    if refusal:
        return Outcome(error=refusal)
    profile = preferences.get_or_create_profile(user, duty.event)
    return Outcome(
        warning=_replaced_warning(user, preferences.set_wish(profile, duty, Wish.Kind.ATTEND)),
    )


def clear_answer(user: CustomUser, duty: Duty) -> Outcome:
    """Take back a plan to watch a talk, or a rating given to one talk or shift."""
    if duty.end <= timezone.now():
        return Outcome(error=_over_already())
    profile = preferences.get_profile(user, duty.event)
    if profile is not None:
        preferences.clear_answer(profile, duty)
    return Outcome()


# --------------------------------------------------------------------------------------------------
# Who could fill a slot
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Candidate:
    """One volunteer in the administrator's picker for a slot."""

    user: CustomUser
    # Minutes already on duty on the duty's day, so the load can be spread by hand.
    minutes_that_day: int
    # A short reason next to the name: what the person said about this duty, place, or role.
    note: str = ""


@dataclass
class CandidateGroup:
    """Volunteers who share a reason to be picked, or not to be."""

    key: str
    label: str
    candidates: list[Candidate] = field(default_factory=list)

    @property
    def selectable(self) -> bool:
        """Return whether people in this group can be put in the slot at all."""
        return self.key != "busy"


def _candidate_key(fit: preferences.Fit, role_level: int, role: StaffRole) -> str:
    """Return the group a volunteer belongs to, from what they declared about the duty."""
    if fit.choice(role.pk) is not None:
        return "want"
    if not fit.is_candidate_for(role.pk) or role_level == Level.NEVER:
        return "unavailable"
    if fit.level == Level.FAVORITE and role_level == Level.FAVORITE:
        return "favorite"
    return "free"


def _candidate_note(fit: preferences.Fit, role_level: int, role: StaffRole) -> str:
    """
    Return what a volunteer said that an administrator would follow or overrule here.

    For someone ruled out it is the reason, so the administrator sees what they would overrule. For
    someone free it is a level other than "Happy to", which tells two free people apart.
    """
    number = fit.place(role.pk)
    if number is not None:
        return _("#%(number)s on their list") % {"number": number}
    reason = ""
    if fit.attending:
        reason = _("in an audience")
    elif fit.kind == Wish.Kind.DECLINED:
        reason = _("could not do it before")
    elif not fit.free:
        reason = _("not free")
    elif fit.duty_level == Level.NEVER:
        reason = _("never this duty")
    elif fit.level == Level.NEVER:
        reason = _("never this place")
    elif role_level == Level.NEVER:
        reason = _("never this role")
    if reason:
        return reason
    liked = {
        Level.FAVORITE: _("likes it here"),
        Level.IF_NEEDED: _("here only if needed"),
    }.get(Level(fit.level), "")
    role_liked = {
        Level.FAVORITE: _("favorite role"),
        Level.IF_NEEDED: _("role only if needed"),
    }.get(Level(role_level), "")
    return ", ".join(part for part in (liked, role_liked) if part)


def _minutes_that_day(user_ids: list[int], duty: Duty) -> tuple[dict[int, int], set[int]]:
    """Return each user's minutes on duty on the duty's day, and who is busy during it."""
    day_start, day_end = preferences.day_bounds(timezone.localtime(duty.start).date())
    same_day = with_duty(
        Assignment.objects.filter(user_id__in=user_ids).filter(overlapping(day_start, day_end)),
    )
    minutes: dict[int, int] = defaultdict(int)
    seen: set[tuple[int, tuple[str, int]]] = set()
    busy: set[int] = set()
    for assignment in same_day:
        other = duty_of(assignment)
        if (assignment.user_id, other.key) not in seen:
            seen.add((assignment.user_id, other.key))
            minutes[assignment.user_id] += other.minutes
        if other.key != duty.key and other.overlaps(duty.start, duty.end):
            busy.add(assignment.user_id)
    return minutes, busy


def slot_candidates(
    volunteers: list[CustomUser],
    duty: Duty,
    role: StaffRole,
) -> list[CandidateGroup]:
    """
    Sort *volunteers* into groups for the slot picker, the most suitable group first.

    Shows the administrator what the automatic allocation would look at: who asked for the duty, who
    is free and likes the place and the role, who is busy elsewhere, and how much each person
    already does that day. Empty groups are left out.
    """
    groups = {
        "want": CandidateGroup("want", _("Asked for this")),
        "favorite": CandidateGroup("favorite", _("Free, favorite place and role")),
        "free": CandidateGroup("free", _("Free")),
        "undeclared": CandidateGroup("undeclared", _("Declared nothing yet")),
        "unavailable": CandidateGroup("unavailable", _("Not free or not willing")),
        "busy": CandidateGroup("busy", _("On duty elsewhere at this time")),
    }
    user_ids = [volunteer.pk for volunteer in volunteers]
    profiles = {
        profile.user_id: profile
        for profile in VolunteerProfile.objects.filter(event_id=duty.event_id, user_id__in=user_ids)
    }
    known = preferences.declarations(profiles.values(), [duty])
    minutes, busy = _minutes_that_day(user_ids, duty)

    ranked: dict[str, list[tuple[tuple[int, int, int, str], Candidate]]] = defaultdict(list)
    for volunteer in volunteers:
        profile = profiles.get(volunteer.pk)
        fit = known.fit(profile.pk, duty) if profile else preferences.Fit()
        role_level = known.role_level(profile.pk, role.pk) if profile else Level.HAPPY
        if volunteer.pk in busy:
            key = "busy"
        elif profile is None:
            key = "undeclared"
        else:
            key = _candidate_key(fit, role_level, role)
        note = _candidate_note(fit, role_level, role) if profile else ""
        load = minutes.get(volunteer.pk, 0)
        # Asks by how much each person wants this one, then the better fit, the lighter load, and
        # the name.
        name = volunteer.label().casefold()
        order = (fit.choice(role.pk) or 0, fit.level + role_level, load, name)
        ranked[key].append((order, Candidate(volunteer, load, note)))
    for key, entries in ranked.items():
        entries.sort(key=lambda entry: entry[0])
        groups[key].candidates = [candidate for _order, candidate in entries]
    return [group for group in groups.values() if group.candidates]
