"""
Revocable signed iCalendar (.ics) feed for a volunteer's assigned duties.

Calendar apps poll feed URLs without session cookies, so ``calendar_feed_view`` authenticates by
verifying a Django-signed payload against ``VolunteerCalendarToken`` using constant-time comparison.
Rotating or revoking the token invalidates old links immediately, and deactivating the user or
removing them from an event's staff stops serving those duties on the very next poll.
"""

import hmac
from typing import TYPE_CHECKING, cast

from django.contrib import messages
from django.core.signing import BadSignature, Signer
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_safe

from utils.ical import CalendarEntry, add_event, ical_response, new_calendar

from . import services
from .access import require_volunteer
from .duties import held_duties
from .models import VolunteerCalendarToken


if TYPE_CHECKING:
    from users.models import CustomUser

    from .duties import HeldDuty


_FEED_SIGNER_SALT = "staffing-calendar-feed"
# Use "." instead of ":" as the signature separator so calendar clients never misread the URL path.
_SIGNER_SEP = "."


def _signer() -> Signer:
    """Return a fresh ``Signer`` so runtime ``SECRET_KEY`` changes in tests are honored."""
    return Signer(salt=_FEED_SIGNER_SALT, sep=_SIGNER_SEP)


def sign_calendar_token(record: VolunteerCalendarToken) -> str:
    """Sign *record*'s user id and secret token for inclusion in the feed URL."""
    return _signer().sign(f"{record.user_id}:{record.token}")


def signed_feed_url(request: HttpRequest, user: CustomUser) -> str:
    """Return the absolute signed feed URL for *user*, or "" if they have not generated one."""
    record = VolunteerCalendarToken.objects.filter(user=user).first()
    if record is None:
        return ""
    signed = sign_calendar_token(record)
    return request.build_absolute_uri(
        reverse("staffing_calendar_feed", kwargs={"signed_token": signed}),
    )


def _resolve_feed_user(signed_token: str) -> CustomUser | None:
    """Verify *signed_token* against the database and return the active user, or None."""
    try:
        unsigned = _signer().unsign(signed_token)
    except BadSignature:
        return None
    if ":" not in unsigned:
        return None
    user_id_str, raw_token = unsigned.split(":", 1)
    try:
        user_id = int(user_id_str)
    except ValueError:
        return None

    record = VolunteerCalendarToken.objects.select_related("user").filter(user_id=user_id).first()
    if record is None or not hmac.compare_digest(record.token, raw_token):
        return None
    if not record.user.is_active:
        return None
    return cast("CustomUser", record.user)


def _description(held: HeldDuty, detail_url: str) -> str:
    """Return the text of a calendar entry: the roles, the speakers and the link."""
    lines = []
    for assignment in held.assignments:
        lines.append(f"Role: {assignment.role.name}")
        if assignment.role.description:
            lines.append(assignment.role.description.strip())
    talk = held.duty.talk
    if talk is not None and talk.speaker_names:
        lines.append(f"Speakers: {talk.speaker_names}")
    if detail_url:
        lines.append(detail_url)
    return "\n\n".join(lines)


@require_safe
def calendar_feed_view(request: HttpRequest, signed_token: str) -> HttpResponse:
    """Serve the signed ``.ics`` feed of a volunteer's assigned duties."""
    user = _resolve_feed_user(signed_token)
    if user is None:
        raise Http404

    # Without hidden talks, like the "My duties" page and the emails.
    visible = services.assignments_of(user).exclude(talk__hide=True)
    assignments = visible.prefetch_related("talk__speakers")

    host = request.get_host().split(":", 1)[0] or "conference-portal"
    cal = new_calendar("Volunteer Duties")
    for held in held_duties(assignments):
        duty = held.duty
        if duty.talk is not None and not duty.talk.is_scheduled:
            continue
        detail_url = request.build_absolute_uri(duty.url) if duty.url else ""

        add_event(
            cal,
            CalendarEntry(
                # Named after the duty, not a role in it: with another UID a calendar shows the duty
                # twice after a role was added or taken away.
                uid=f"staffing-{duty.kind}-{duty.pk}@{host}",
                summary=f"{held.role_names}: {duty.title}",
                start=duty.start,
                end=duty.end,
                location=duty.place_name,
                description=_description(held, detail_url),
                url=detail_url,
                categories=(duty.event.name, *(a.role.name for a in held.assignments)),
            ),
        )

    return ical_response(
        cal,
        filename="volunteer-duties.ics",
        inline=True,
        private_no_cache=True,
    )


@require_POST
def calendar_rotate_view(request: HttpRequest) -> HttpResponse:
    """Create or rotate the logged-in volunteer's signed calendar feed link."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)

    record, created = VolunteerCalendarToken.objects.get_or_create(user=user)
    if created:
        messages.success(request, _("Calendar feed link created."))
    else:
        record.rotate()
        messages.success(
            request,
            _("Calendar feed link reset. Any earlier link will no longer work."),
        )
    return redirect("staffing_mine")


@require_POST
def calendar_revoke_view(request: HttpRequest) -> HttpResponse:
    """Delete the logged-in volunteer's calendar feed token so the link stops working."""
    user = cast("CustomUser", request.user)
    require_volunteer(user)

    deleted, _details = VolunteerCalendarToken.objects.filter(user=user).delete()
    if deleted:
        messages.success(request, _("Calendar feed link revoked."))
    return redirect("staffing_mine")
