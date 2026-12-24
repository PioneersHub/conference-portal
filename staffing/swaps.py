"""
Volunteer-to-volunteer swap rules.

A volunteer who cannot make a duty may offer their spot for swap instead of giving it up right away.
They stay responsible for the spot until another eligible volunteer accepts, at which point the
assignment transfers atomically under the event and user locks with full conflict and role-
combination validation.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from . import notices, preferences, services
from .access import (
    is_staffing_admin,
    is_volunteer_for,
    staffable_talks,
    staffing_events,
)
from .duties import Duty, duty_of
from .models import Assignment, SwapOffer


if TYPE_CHECKING:
    from users.models import CustomUser


@dataclass(frozen=True)
class OpenSwap:
    """An open swap offer enriched with its wrapped ``Duty`` for display."""

    offer: SwapOffer
    duty: Duty
    # Whether the viewer administers the event, and so may see the email of who offers it.
    viewer_is_admin: bool = False


def offer_swap(
    user: CustomUser,
    assignment: Assignment,
    *,
    target_user: CustomUser | None = None,
    note: str = "",
) -> services.Outcome:
    """
    Create an open ``SwapOffer`` for *assignment* on behalf of its holder *user*.

    Refused if *user* does not hold *assignment*, if the duty has already ended, if an open offer
    already exists, or if *target_user* is not an active volunteer for the event.
    """
    if assignment.user_id != user.pk:
        raise PermissionDenied
    duty = duty_of(assignment)
    if duty.end <= timezone.now():
        return services.Outcome(error=_("This is over already."))
    if target_user is not None:
        if target_user.pk == user.pk:
            return services.Outcome(error=_("Choose another volunteer to swap with."))
        if not is_volunteer_for(target_user, duty.event):
            # No name here: the volunteer could not pick this person, so the reply must not tell
            # them who the account belongs to.
            return services.Outcome(error=_("Choose a volunteer of this event to swap with."))

    with transaction.atomic():
        services.lock_staffing(duty.event_id)
        current = Assignment.objects.filter(pk=assignment.pk, user=user).first()
        if current is None:
            return services.Outcome(error=_("You no longer hold this spot."))
        if SwapOffer.objects.filter(assignment=current, status=SwapOffer.Status.OPEN).exists():
            return services.Outcome(error=_("This spot is already offered for swap."))
        SwapOffer.objects.create(
            assignment=current,
            offered_by=user,
            target_user=target_user,
            note=note.strip()[:300],
        )
    return services.Outcome(
        warning=_("Swap offer posted. You stay on duty until another volunteer takes it."),
    )


def cancel_swap(user: CustomUser, offer: SwapOffer) -> services.Outcome:
    """Cancel an open swap offer (allowed for the volunteer who offered it or a staffing admin)."""
    duty = duty_of(offer.assignment)
    if offer.offered_by_id != user.pk and not is_staffing_admin(user, duty.event_id):
        raise PermissionDenied
    with transaction.atomic():
        services.lock_staffing(duty.event_id)
        locked = SwapOffer.objects.select_for_update().filter(pk=offer.pk).first()
        if locked is None or locked.status != SwapOffer.Status.OPEN:
            return services.Outcome(error=_("This swap offer is no longer open."))
        locked.status = SwapOffer.Status.CANCELLED
        locked.resolved_at = timezone.now()
        locked.save(update_fields=["status", "resolved_at"])
    return services.Outcome(warning=_("Swap offer cancelled."))


def accept_swap(user: CustomUser, offer: SwapOffer) -> services.Outcome:
    """
    Accept an open swap offer and transfer the assignment to *user* atomically.

    Enforces volunteer membership, target restriction (if targeted), conflict/combination rules, and
    ensures the duty has not ended.
    """
    duty = duty_of(offer.assignment)
    if not is_volunteer_for(user, duty.event):
        raise PermissionDenied
    if offer.offered_by_id == user.pk:
        return services.Outcome(error=_("You already hold this spot."))
    if offer.target_user_id is not None and offer.target_user_id != user.pk:
        raise PermissionDenied
    if duty.end <= timezone.now():
        return services.Outcome(error=_("This is over already."))

    with transaction.atomic():
        services.lock_staffing(duty.event_id)
        services.lock_users([offer.offered_by_id, user.pk])
        # of=("self",): the joins below are nullable (a duty is a talk or a shift), and PostgreSQL
        # refuses to lock the nullable side of an outer join. SQLite ignores row locks, so only the
        # PostgreSQL test run notices.
        locked = (
            SwapOffer.objects.select_for_update(of=("self",))
            .select_related(
                "assignment",
                "assignment__role",
                "assignment__talk__room",
                "assignment__talk__event",
                "assignment__shift__station__event",
            )
            .filter(pk=offer.pk)
            .first()
        )
        if locked is None or locked.status != SwapOffer.Status.OPEN:
            return services.Outcome(error=_("This swap offer is no longer available."))
        assignment = locked.assignment
        if assignment.user_id != locked.offered_by_id:
            locked.status = SwapOffer.Status.CANCELLED
            locked.resolved_at = timezone.now()
            locked.save(update_fields=["status", "resolved_at"])
            return services.Outcome(error=_("This spot has already changed hands."))

        error = services.assign_refusal(user, user, duty, assignment.role)
        if error:
            return services.Outcome(error=error)

        assignment.user = user
        assignment.source = Assignment.Source.SWAPPED
        assignment.locked = False
        assignment.flag = ""
        assignment.flagged_at = None
        assignment.reminder_sent_at = None
        assignment.checked_in_at = None
        assignment.checked_in_by = None
        assignment.save(
            update_fields=[
                "user",
                "source",
                "locked",
                "flag",
                "flagged_at",
                "reminder_sent_at",
                "checked_in_at",
                "checked_in_by",
            ],
        )

        # Both made up their minds about this duty: the one who swapped it away must not be planned
        # back into it, and an old "declined" of the one who takes it no longer holds.
        preferences.note_declined(offer.offered_by, duty, [assignment.role_id])
        preferences.forget_declined(user, duty)
        # The one who offered it gets an email that someone took it: they were waiting for that.
        notices.acknowledge(user, duty)

        locked.status = SwapOffer.Status.ACCEPTED
        locked.accepted_by = user
        locked.resolved_at = timezone.now()
        locked.save(update_fields=["status", "accepted_by", "resolved_at"])
    return services.Outcome(warning=_("Swap complete. This duty is now yours."))


def open_swaps_for(user: CustomUser, event_id: int | None = None) -> list[OpenSwap]:
    """
    Return upcoming open swap offers that *user* is eligible to accept, in time order.

    An offer in a talk that was hidden since is left out for everyone who cannot see that talk.
    """
    events = staffing_events(user)
    if event_id:
        events = events.filter(pk=event_id)
    offers = (
        SwapOffer.objects.filter(status=SwapOffer.Status.OPEN)
        .filter(
            Q(assignment__talk__in=staffable_talks(user).filter(event__in=events))
            | Q(assignment__shift__station__event__in=events),
        )
        .filter(Q(target_user__isnull=True) | Q(target_user=user))
        .exclude(offered_by=user)
        .select_related(
            "offered_by",
            "target_user",
            "assignment__role",
            "assignment__talk__room",
            "assignment__talk__event",
            "assignment__shift__station__event",
        )
    )
    now = timezone.now()
    duties = [(offer, duty_of(offer.assignment)) for offer in offers]
    items = [
        OpenSwap(offer, duty, viewer_is_admin=is_staffing_admin(user, duty.event_id))
        for offer, duty in duties
    ]
    return sorted(
        (item for item in items if item.duty.end > now),
        key=lambda item: (item.duty.start, item.duty.place_name),
    )


def open_swap_by_assignment(assignment_ids: list[int]) -> dict[int, SwapOffer]:
    """Return a map of assignment pk -> its open ``SwapOffer``, if one exists."""
    if not assignment_ids:
        return {}
    return {
        offer.assignment_id: offer
        for offer in SwapOffer.objects.filter(
            assignment_id__in=assignment_ids,
            status=SwapOffer.Status.OPEN,
        ).select_related("target_user")
    }
