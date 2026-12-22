"""Views for volunteer-to-volunteer duty swap offers."""

from typing import TYPE_CHECKING, cast

from django.contrib.auth import get_user_model
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from utils.params import parse_id

from . import swaps
from .access import is_volunteer_for, require_volunteer
from .duties import duty_of, with_duty
from .models import Assignment, SwapOffer
from .views import chosen_spots, duty_or_404, no_role_picked, respond_with_grid


if TYPE_CHECKING:
    from users.models import CustomUser


@require_POST
def offer_swap_view(request: HttpRequest, assignment_id: int) -> HttpResponse:
    """Post an open swap offer for one of the logged-in volunteer's assignments."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    assignment = get_object_or_404(with_duty(Assignment.objects.all()), pk=assignment_id)
    duty = duty_of(assignment)
    if not is_volunteer_for(user, duty.event):
        raise Http404

    target_user: CustomUser | None = None
    target_id = parse_id(request.POST.get("target_user"))
    if target_id is not None:
        target_user = cast(
            "CustomUser | None",
            get_user_model().objects.filter(pk=target_id, is_active=True).first(),
        )
        # Answer the same for an unknown id and for someone outside this event, so the form cannot
        # be used to look up who has an account.
        if target_user is None or not is_volunteer_for(target_user, duty.event):
            raise Http404

    note = request.POST.get("note", "")
    outcomes = [
        swaps.offer_swap(user, spot, target_user=target_user, note=note)
        for spot in chosen_spots(request, user, assignment)
    ] or [no_role_picked()]
    outcome = next((result for result in outcomes if result.error), outcomes[-1])
    return respond_with_grid(request, duty, outcome)


@require_POST
def accept_swap_view(request: HttpRequest, swap_id: int) -> HttpResponse:
    """Accept an open swap offer and transfer the duty to the requesting volunteer."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    offer = get_object_or_404(
        SwapOffer.objects.select_related(
            "assignment__role",
            "assignment__talk__room",
            "assignment__talk__event",
            "assignment__shift__station__event",
            "offered_by",
        ),
        pk=swap_id,
    )
    # Not only the event: a talk hidden since the offer was posted is a 404 for volunteers.
    duty = duty_of(offer.assignment)
    duty = duty_or_404(user, duty.kind, duty.pk)

    outcome = swaps.accept_swap(user, offer)
    return respond_with_grid(request, duty, outcome)


@require_POST
def cancel_swap_view(request: HttpRequest, swap_id: int) -> HttpResponse:
    """Cancel an open swap offer."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)
    offer = get_object_or_404(
        SwapOffer.objects.select_related(
            "assignment__role",
            "assignment__talk__room",
            "assignment__talk__event",
            "assignment__shift__station__event",
        ),
        pk=swap_id,
    )
    duty = duty_of(offer.assignment)
    if not is_volunteer_for(user, duty.event):
        raise Http404

    outcome = swaps.cancel_swap(user, offer)
    return respond_with_grid(request, duty, outcome)
