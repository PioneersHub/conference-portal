"""
In-app Speaker Directory and Speaker Detail views.

Both views derive visibility exclusively from ``Talk.objects.accessible_to(request.user)``, so a
speaker who only appears on a hidden event is never exposed to anonymous visitors or non-members.
"""

from collections import defaultdict
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_safe

from events.session import events_visible_to, selected_event_id

from .models import FAR_FUTURE, Speaker, Talk
from .search import search_term
from .utils import wants_htmx_fragment


if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from events.models import Event


def _one_per_person(
    speakers: Iterable[Speaker], talks: Iterable[tuple[int, int, datetime]]
) -> list[tuple[Speaker, int]]:
    """
    Return one profile for each person, with the number of talks on all of their profiles.

    *talks* holds the speaker id, talk id, and start of each talk that the viewer may see, and
    *speakers* only people with such a talk. A profile from a hidden event is therefore neither
    shown nor counted. The profile with the latest talk is the one returned. A profile whose talks
    all have no slot yet counts as the newest: that is normal before an event has its schedule.
    """
    talk_ids: defaultdict[int, set[int]] = defaultdict(set)
    latest: dict[int, datetime] = {}
    for speaker_id, talk_id, start in talks:
        talk_ids[speaker_id].add(talk_id)
        if start != FAR_FUTURE:
            latest[speaker_id] = max(latest.get(speaker_id, start), start)

    people: defaultdict[tuple[str, int], list[int]] = defaultdict(list)
    for speaker in speakers:
        people[_person_key(speaker)].append(speaker.pk)
    # A set, because one talk can have two profiles of the same person.
    talk_counts = {
        max(profiles, key=lambda pk: (latest.get(pk, FAR_FUTURE), pk)): len(
            set().union(*(talk_ids[pk] for pk in profiles))
        )
        for profiles in people.values()
    }
    return [(speaker, talk_counts[speaker.pk]) for speaker in speakers if speaker.pk in talk_counts]


def _person_key(speaker: Speaker) -> tuple[str, int]:
    """Return what the linked profiles of a person have in common, or a key of its own."""
    if speaker.person_id is None:
        return ("speaker", speaker.pk)
    return ("person", speaker.person_id)


def _by_event(talks: Iterable[Talk]) -> list[tuple[Event, list[Talk]]]:
    """
    Return *talks* grouped by event, the newest event first.

    The latest talk with a slot dates the event. An event where no talk has one is still to come.
    """
    groups: dict[Event, list[Talk]] = {}
    for talk in talks:
        groups.setdefault(talk.event, []).append(talk)
    return sorted(
        groups.items(),
        key=lambda group: max(
            (talk.start_time for talk in group[1] if talk.is_scheduled), default=FAR_FUTURE
        ),
        reverse=True,
    )


@require_safe
def speaker_list_view(request: HttpRequest) -> HttpResponse:
    """Render a searchable, event-scoped directory of speakers with accessible talks."""
    event_id = selected_event_id(request)
    available_events = events_visible_to(request.user)
    query = search_term(request)

    accessible_talks = Talk.objects.accessible_to(request.user)
    if event_id is not None:
        accessible_talks = accessible_talks.filter(event_id=event_id)

    speakers_qs = Speaker.objects.filter(talks__in=accessible_talks).distinct()
    if query:
        matches = speakers_qs.filter(Q(name__icontains=query) | Q(biography__icontains=query))
        # The other profiles of a match come along, so that its card is the same with and without
        # a search. Ordering is cleared because these are subqueries.
        people = matches.order_by().filter(person__isnull=False).values("person")
        speakers_qs = speakers_qs.filter(
            Q(pk__in=matches.order_by().values("pk")) | Q(person__in=people)
        )

    cards = _one_per_person(
        list(speakers_qs.order_by("name", "pk")),
        accessible_talks.filter(speakers__isnull=False)
        .order_by()
        .values_list("speakers", "pk", "start_time"),
    )

    context = {
        "cards": cards,
        "events": available_events,
        "selected_event": str(event_id) if event_id else "all",
        "search_query": query,
    }
    template_name = (
        "talks/speaker_list.html#speaker-grid"
        if wants_htmx_fragment(request)
        else "talks/speaker_list.html"
    )
    return render(request, template_name, context)


@require_safe
def speaker_detail_view(request: HttpRequest, pk: int) -> HttpResponse:
    """
    Render a speaker's profile and all of their talks accessible to the viewer.

    The talks include those of linked profiles, see ``Person``. The profile itself must have a talk
    the viewer may see: a link does not open the profile of a hidden event.
    """
    accessible_talks = Talk.objects.accessible_to(request.user)
    if not accessible_talks.filter(speakers__pk=pk).exists():
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path(), str(settings.LOGIN_URL))
        raise Http404

    speaker = get_object_or_404(Speaker, pk=pk)
    profiles = Speaker.objects.filter(pk=pk)
    if speaker.person_id is not None:
        profiles = Speaker.objects.filter(person_id=speaker.person_id)
    talks = list(
        accessible_talks.filter(speakers__in=profiles.order_by())
        .distinct()
        .select_related("room", "event")
        .order_by("start_time", "pk"),
    )
    return render(
        request,
        "talks/speaker_detail.html",
        {"speaker": speaker, "talks": talks, "talks_by_event": _by_event(talks)},
    )
