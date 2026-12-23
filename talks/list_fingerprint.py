"""
A short hash of everything the talk list shows, so its 5-minute poll can skip an unchanged list.

The list page polls itself to refresh the live badges and pick up new recordings. Each poll used to
render the whole list again, as costly as a full page load, although almost every poll changes
nothing. The rendered list carries this fingerprint, the poll sends it back, and the view answers
204 (htmx keeps the page as it is) while it still matches.

A fingerprint must change whenever the rendered list could. That is the talks themselves (also a
talk added or removed), how many of them have started or ended (the live badges), their ratings, the
speakers and rooms shown on each talk, the room recordings that give a talk its video link, the
events' settings (visibility unlocks videos), and the viewer: language, saved talks, the clashes
between the ones they attend, and the event access that decides what they see. Speakers and rooms
are hashed by content, not by ``Talk.updated_at``, because the Pretalx import renames them without
saving the talk.

Polls that differ only in a field the list does not show cost one extra render. Anything else the
list draws from must be added here, or an open list keeps answering 204 after it changed.
"""

import hashlib
import json
from typing import TYPE_CHECKING, Any, cast

from django.db.models import Count, Max, Q
from django.utils import timezone
from django.utils.translation import get_language

from events.models import Event
from talks.models import ROOM_CAPACITY_STATUS_TTL, TIMING_MARGIN, Room, Streaming, Talk
from talks.models_rating import Rating


if TYPE_CHECKING:
    from django.http import HttpRequest

    from talks.models import TalkQuerySet
    from users.models import CustomUser

#: The query parameter that carries the fingerprint. It is left out of the hash itself.
FINGERPRINT_PARAM = "fp"


def talk_list_fingerprint(request: HttpRequest, talks: TalkQuerySet, saved: dict[str, Any]) -> str:
    """
    Return the fingerprint of the list *request* renders from *talks*.

    *talks* is every talk the page draws on, including the ones the filters hide, since the filter
    dropdowns are rebuilt from them in the same response. *saved* is the ``saved_context`` of the
    request.
    """
    now = timezone.now()
    parts: list[Any] = [
        _query(request),
        get_language(),
        _viewer(request, saved),
        list(
            talks.order_by()
            .aggregate(
                count=Count("pk"),
                changed=Max("updated_at"),
                # The same rule as Talk.get_timing, margin included, since these drive its badges.
                started=Count("pk", filter=Q(start_time__lte=now + TIMING_MARGIN)),
                ended=Count("pk", filter=Q(end_time__lt=now - TIMING_MARGIN)),
            )
            .values(),
        ),
        list(
            Rating.objects.filter(talk__in=talks.values("pk"))
            .aggregate(count=Count("pk"), changed=Max("updated_at"))
            .values(),
        ),
        # Which speakers each talk has and what they are called, since the list shows the names.
        list(
            Talk.speakers.through.objects.filter(talk__in=talks.values("pk"))
            .order_by("talk_id", "speaker_id")
            .values_list("talk_id", "speaker_id", "speaker__name"),
        ),
        list(
            Streaming.objects.filter(room__in=talks.values("room"))
            .order_by("pk")
            .values_list("pk", "start_time", "end_time", "video_link", "transcription_url"),
        ),
        [
            (
                pk,
                name,
                status
                if status != Room.CapacityStatus.OPEN
                and updated_at is not None
                and now - updated_at <= ROOM_CAPACITY_STATUS_TTL
                else Room.CapacityStatus.OPEN,
            )
            for pk, name, status, updated_at in Room.objects.filter(pk__in=talks.values("room"))
            .order_by("pk")
            .values_list("pk", "name", "capacity_status", "capacity_status_updated_at")
        ],
        list(Event.objects.filter(pk__in=talks.values("event")).order_by("pk").values()),
    ]
    encoded = json.dumps(parts, default=str, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()[:32]


def _query(request: HttpRequest) -> str:
    """Return the request's query string without the fingerprint, in a stable order."""
    query = request.GET.copy()
    query.pop(FINGERPRINT_PARAM, None)
    return "&".join(f"{key}={sorted(query.getlist(key))}" for key in sorted(query))


def _viewer(request: HttpRequest, saved: dict[str, Any]) -> list[Any]:
    """Return what about the viewer changes the list: identity, saves, clashes and access."""
    if not request.user.is_authenticated:
        return ["anonymous"]
    user = cast("CustomUser", request.user)
    return [
        user.pk,
        user.is_staff,
        user.is_superuser,
        sorted(saved["saved_talk_ids"]),
        sorted(saved["going_talk_ids"]),
        # The banner names these talks, and they can belong to an event the list does not show.
        [
            (talk.pk, talk.title, talk.start_time, talk.duration)
            for clash in saved["clashes"]
            for talk in clash
        ],
        sorted(user.events.values_list("pk", flat=True)),
        sorted(user.team_event_ids),
        sorted(user.moderated_event_ids),
    ]
