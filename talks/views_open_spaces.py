"""Views for the opt-in Open Spaces / BoF / Lightning Talk signup board."""

from http import HTTPStatus
from math import ceil
from typing import TYPE_CHECKING, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import (
    gettext as _,
    ngettext,
)
from django.views.decorators.http import require_POST, require_safe

from events.models import Event
from events.session import event_param, resolve_default_event
from utils.params import parse_id
from utils.ratelimit import RateLimit, claim, refund, seconds_until_reset

from .forms_open_spaces import OpenSpaceSessionForm
from .models_open_spaces import OpenSpaceSession
from .utils import wants_htmx_fragment
from .views_qa import is_moderator


if TYPE_CHECKING:
    from users.models import CustomUser


_OPEN_SPACE_CREATE_SCOPE = "open_space_create"
_OPEN_SPACE_BURST_LIMIT = RateLimit(limit=5, window_seconds=600)
_OPEN_SPACE_HOURLY_LIMIT = RateLimit(limit=15, window_seconds=3600)


def _enabled_events_for(user: CustomUser) -> list[Event]:
    """
    Return active events where *user* may participate in Open Spaces.

    Matches ``user_can_join_qa``: requires a ticket (``user.events``), a right at the event
    (volunteer, moderator, talk editor), superuser status, or ``Event.Visibility.PUBLIC``. Non-
    ticket holders browsing a ``SCHEDULE_ONLY`` event cannot propose or join sessions.
    """
    qs = Event.objects.filter(is_active=True, open_spaces_enabled=True)
    if user.is_superuser:
        return list(qs)
    return list(
        qs.filter(
            Q(pk__in=user.events.values("pk"))
            | Q(pk__in=user.team_event_ids)
            | Q(visibility=Event.Visibility.PUBLIC),
        ).distinct(),
    )


def _claim_open_space_limit(user: CustomUser, event: Event) -> RateLimit | None:
    """Claim burst + hourly creation limits, returning the violated rule or ``None`` if allowed."""
    if is_moderator(user, event):
        return None
    identity = str(user.pk)
    if not claim(f"{_OPEN_SPACE_CREATE_SCOPE}:burst", identity, _OPEN_SPACE_BURST_LIMIT):
        return _OPEN_SPACE_BURST_LIMIT
    if not claim(f"{_OPEN_SPACE_CREATE_SCOPE}:hourly", identity, _OPEN_SPACE_HOURLY_LIMIT):
        refund(f"{_OPEN_SPACE_CREATE_SCOPE}:burst", identity, _OPEN_SPACE_BURST_LIMIT)
        return _OPEN_SPACE_HOURLY_LIMIT
    return None


def _refund_open_space_limit(user: CustomUser, event: Event) -> None:
    """Refund a claimed creation allowance when validation rejects the submission."""
    if is_moderator(user, event):
        return
    identity = str(user.pk)
    refund(f"{_OPEN_SPACE_CREATE_SCOPE}:burst", identity, _OPEN_SPACE_BURST_LIMIT)
    refund(f"{_OPEN_SPACE_CREATE_SCOPE}:hourly", identity, _OPEN_SPACE_HOURLY_LIMIT)


def _resolve_open_space_event(request: HttpRequest, enabled: list[Event]) -> Event | None:
    """Pick the active Open Spaces event from ``?event=`` or the default event."""
    if not enabled:
        return None
    by_id = {event.pk: event for event in enabled}
    choice = event_param(request)
    if isinstance(choice, int) and choice in by_id:
        return by_id[choice]
    default = resolve_default_event(request)
    if default is not None and default.pk in by_id:
        return by_id[default.pk]
    return enabled[0]


def _card_context(session: OpenSpaceSession, user: CustomUser) -> dict[str, object]:
    """Build template context for rendering one OpenSpaceSession card."""
    interested_count = session.interested_users.count()
    is_interested = session.interested_users.filter(pk=user.pk).exists()
    can_cancel = session.proposer_id == user.pk or is_moderator(user, session.event)
    return {
        "session": session,
        "interested_count": interested_count,
        "is_interested": is_interested,
        "can_cancel": can_cancel,
    }


@login_required
@require_safe
def open_spaces_board_view(request: HttpRequest) -> HttpResponse:
    """List Open Spaces, BoF, and Lightning Talk proposals for the selected event."""
    user = cast("CustomUser", request.user)
    enabled_events = _enabled_events_for(user)
    selected_event = _resolve_open_space_event(request, enabled_events)

    sessions: list[OpenSpaceSession] = []
    interested_ids: set[int] = set()
    user_is_mod = False
    if selected_event is not None:
        user_is_mod = is_moderator(user, selected_event)
        qs = (
            OpenSpaceSession.objects.filter(event=selected_event)
            .select_related("proposer", "event")
            .annotate(interest_count=Count("interested_users", distinct=True))
        )
        if not user_is_mod:
            qs = qs.filter(is_cancelled=False)
        sessions = list(qs)
        interested_ids = set(
            OpenSpaceSession.objects.filter(
                event=selected_event,
                interested_users=user,
            ).values_list("pk", flat=True),
        )

    return render(
        request,
        "talks/open_spaces.html",
        {
            "events": enabled_events,
            "selected_event": selected_event,
            "sessions": sessions,
            "interested_ids": interested_ids,
            "user_is_moderator": user_is_mod,
            "kind_choices": OpenSpaceSession.Kind.choices,
        },
    )


@login_required
@require_POST
def open_space_create_view(request: HttpRequest) -> HttpResponse:
    """Propose a new Open Space, BoF, or Lightning Talk on an enabled event."""
    user = cast("CustomUser", request.user)
    enabled_events = _enabled_events_for(user)
    event_id = parse_id(request.POST.get("event"))
    event = next((e for e in enabled_events if e.pk == event_id), None)
    if event is None:
        raise Http404

    board_redirect = f"{reverse('open_spaces_board')}?event={event.pk}"
    violated_rule = _claim_open_space_limit(user, event)
    if violated_rule is not None:
        minutes = max(ceil(seconds_until_reset(violated_rule) / 60), 1)
        messages.error(
            request,
            ngettext(
                "You have posted too many sessions recently. Please try again in %(minutes)d"
                " minute.",
                "You have posted too many sessions recently. Please try again in %(minutes)d"
                " minutes.",
                minutes,
            )
            % {"minutes": minutes},
        )
        return redirect(board_redirect)

    form = OpenSpaceSessionForm(request.POST, event=event)
    if not form.is_valid():
        _refund_open_space_limit(user, event)
        for field_errors in form.errors.values():
            for error in field_errors:
                messages.error(request, str(error))
        return redirect(board_redirect)

    session = OpenSpaceSession.objects.create(event=event, proposer=user, **form.cleaned_data)
    session.interested_users.add(user)
    messages.success(request, _("Your session has been posted to the board."))
    return redirect(board_redirect)


def _get_accessible_session(user: CustomUser, session_id: int) -> OpenSpaceSession:
    """Fetch *session_id* only if its event is accessible to *user* and has Open Spaces enabled."""
    enabled_ids = [e.pk for e in _enabled_events_for(user)]
    return get_object_or_404(
        OpenSpaceSession.objects.select_related("event", "proposer"),
        pk=session_id,
        event_id__in=enabled_ids,
    )


@login_required
@require_POST
def open_space_toggle_interest_view(request: HttpRequest, session_id: int) -> HttpResponse:
    """Toggle the signed-in attendee's interest vote on an active Open Space session."""
    user = cast("CustomUser", request.user)
    session = _get_accessible_session(user, session_id)
    if session.is_cancelled:
        return HttpResponse(status=HTTPStatus.BAD_REQUEST)

    if session.interested_users.filter(pk=user.pk).exists():
        session.interested_users.remove(user)
    else:
        session.interested_users.add(user)

    if wants_htmx_fragment(request):
        return render(
            request,
            "talks/partials/open_space_card.html",
            _card_context(session, user),
        )
    return redirect(f"{reverse('open_spaces_board')}?event={session.event_id}")


@login_required
@require_POST
def open_space_cancel_view(request: HttpRequest, session_id: int) -> HttpResponse:
    """Cancel an Open Space session (proposer or event moderator only)."""
    user = cast("CustomUser", request.user)
    session = _get_accessible_session(user, session_id)
    if session.proposer_id != user.pk and not is_moderator(user, session.event):
        return HttpResponse(status=HTTPStatus.FORBIDDEN)

    session.is_cancelled = True
    session.save(update_fields=["is_cancelled"])

    if wants_htmx_fragment(request):
        return render(
            request,
            "talks/partials/open_space_card.html",
            _card_context(session, user),
        )
    return redirect(f"{reverse('open_spaces_board')}?event={session.event_id}")
