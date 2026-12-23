"""
ICalendar (.ics) export views for single talks and the talks a user is going to.

Single-talk downloads mirror ``TalkDetailView`` access rules (public talks are downloadable without
an account; hidden events send anonymous visitors to log in and return 404 to non-members). The
export of a user's own talks always requires a login because the "I'm going" marks live on the
account. Talks that are only bookmarked stay out of it: many are saved to watch the recording later,
and would fill the calendar with overlapping entries.
"""

import hmac
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.signing import BadSignature, Signer
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_safe

from utils.ical import CalendarEntry, add_event, ical_response, new_calendar
from utils.params import parse_id

from .models import Talk
from .models_rating import AttendeeCalendarToken


if TYPE_CHECKING:
    from icalendar import Calendar

    from users.models import CustomUser


def _add_talk_event(cal: Calendar, talk: Talk, request: HttpRequest) -> None:
    """Append *talk* to *cal* as a single ``VEVENT``."""
    end_time = talk.end_time or (talk.start_time + talk.duration)
    talk_url = request.build_absolute_uri(reverse("talk_detail", kwargs={"pk": talk.pk}))
    lines: list[str] = []
    if talk.speaker_names:
        lines.append(f"Speakers: {talk.speaker_names}")
    if talk.abstract:
        lines.append(talk.abstract.strip())
    elif talk.description:
        lines.append(talk.description.strip())
    lines.append(talk_url)

    host = request.get_host().split(":", 1)[0] or "conference-portal"
    add_event(
        cal,
        CalendarEntry(
            uid=f"talk-{talk.pk}@{host}",
            summary=talk.title,
            start=talk.start_time,
            end=end_time,
            location=talk.room.name if talk.room else "",
            description="\n\n".join(lines),
            url=talk_url,
            categories=(talk.event.name, talk.track),
        ),
    )


@require_safe
def talk_ical_view(request: HttpRequest, pk: int) -> HttpResponse:
    """Download a single scheduled talk as an ``.ics`` file."""
    talk = (
        Talk.objects.select_related("room", "event")
        .prefetch_related("speakers")
        .accessible_to(request.user)
        .filter(pk=pk)
        .first()
    )
    if talk is None:
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path(), str(settings.LOGIN_URL))
        raise Http404
    if not talk.is_scheduled:
        raise Http404

    cal = new_calendar(talk.event.name)
    _add_talk_event(cal, talk, request)
    return ical_response(cal, filename=f"talk-{talk.pk}.ics")


def _saved_talks_calendar(request: HttpRequest, user: CustomUser) -> Calendar:
    """Build an iCalendar object with the accessible, scheduled talks *user* is going to."""
    talks = (
        Talk.objects.select_related("room", "event")
        .prefetch_related("speakers")
        .accessible_to(user)
        .scheduled()
        .filter(saved_by__user=user, saved_by__going=True)
        .order_by("start_time")
    )
    event_id = parse_id(request.GET.get("event"))
    if event_id is not None:
        talks = talks.filter(event_id=event_id)

    cal = new_calendar("My Talks")
    for talk in talks:
        _add_talk_event(cal, talk, request)
    return cal


@login_required
@require_safe
def saved_talks_ical_view(request: HttpRequest) -> HttpResponse:
    """Download the scheduled talks the logged-in user is going to as an ``.ics`` file."""
    user = cast("CustomUser", request.user)
    cal = _saved_talks_calendar(request, user)
    return ical_response(cal, filename="my-talks.ics", private_no_cache=True)


_FEED_SIGNER_SALT = "saved-talks-calendar-feed"
# Use "." instead of ":" as separator so calendar clients never misread the URL path.
_SIGNER_SEP = "."


def _feed_signer() -> Signer:
    """Return a fresh ``Signer`` so runtime ``SECRET_KEY`` changes in tests are honored."""
    return Signer(salt=_FEED_SIGNER_SALT, sep=_SIGNER_SEP)


def sign_saved_calendar_token(record: AttendeeCalendarToken) -> str:
    """Sign *record*'s user id and secret token for inclusion in the subscription feed URL."""
    return _feed_signer().sign(f"{record.user_id}:{record.token}")


def signed_saved_feed_url(request: HttpRequest, user: CustomUser) -> str:
    """Return the absolute signed saved-talks feed URL for *user*, or "" if none exists."""
    record = AttendeeCalendarToken.objects.filter(user=user).first()
    if record is None:
        return ""
    signed = sign_saved_calendar_token(record)
    return request.build_absolute_uri(
        reverse("saved_talks_feed", kwargs={"signed_token": signed}),
    )


def _resolve_saved_feed_user(signed_token: str) -> CustomUser | None:
    """Verify *signed_token* against the database and return the active user, or None."""
    try:
        unsigned = _feed_signer().unsign(signed_token)
    except BadSignature:
        return None
    if ":" not in unsigned:
        return None
    user_id_str, raw_token = unsigned.split(":", 1)
    try:
        user_id = int(user_id_str)
    except ValueError:
        return None

    record = AttendeeCalendarToken.objects.select_related("user").filter(user_id=user_id).first()
    if record is None or not hmac.compare_digest(record.token, raw_token):
        return None
    if not record.user.is_active:
        return None
    return cast("CustomUser", record.user)


@require_safe
def saved_talks_feed_view(request: HttpRequest, signed_token: str) -> HttpResponse:
    """Serve the signed subscribable ``.ics`` feed of the talks an attendee is going to."""
    user = _resolve_saved_feed_user(signed_token)
    if user is None:
        raise Http404
    cal = _saved_talks_calendar(request, user)
    return ical_response(cal, filename="my-talks.ics", inline=True, private_no_cache=True)


@login_required
@require_POST
def saved_talks_feed_rotate_view(request: HttpRequest) -> HttpResponse:
    """Create or rotate the logged-in attendee's saved-talks calendar feed link."""
    user = cast("CustomUser", request.user)
    record, created = AttendeeCalendarToken.objects.get_or_create(user=user)
    if created:
        messages.success(
            request,
            _("Calendar feed link created."),
            extra_tags="profile",
        )
    else:
        record.rotate()
        messages.success(
            request,
            _("Calendar feed link reset. Any earlier link will no longer work."),
            extra_tags="profile",
        )
    return redirect("user_profile")


@login_required
@require_POST
def saved_talks_feed_revoke_view(request: HttpRequest) -> HttpResponse:
    """Delete the logged-in attendee's saved-talks calendar token so old links stop working."""
    user = cast("CustomUser", request.user)
    deleted, _details = AttendeeCalendarToken.objects.filter(user=user).delete()
    if deleted:
        messages.success(
            request,
            _("Calendar feed link revoked."),
            extra_tags="profile",
        )
    return redirect("user_profile")
