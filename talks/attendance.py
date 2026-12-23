"""
What a signed-in visitor attends: the saved filter, and the talks that clash.

A bookmark alone is often a note to watch the recording later, so it never counts as a clash. Only
talks marked with "Attend" (``SavedTalk.going``) are compared with each other, and only until they
are over. That holds for remote attendees as well, who cannot follow two talks at once either.
"""

from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from django.utils import timezone

from .models import TIMING_MARGIN, SavedTalk, Talk
from .models_rating import SavedMarks


if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date

    from django.http import HttpRequest

    from users.models import CustomUser


#: The values of ``?saved=``: every bookmarked talk, or only the ones the visitor attends.
SAVED_ALL: Final = "1"
SAVED_GOING: Final = "going"

#: What the clash banner of a page covers: everything (empty), the talk whose page it is, or the day
#: the schedule shows. The buttons send it along, so the answer to a tap brings the same banner.
CLASH_SCOPE_TALK: Final = "talk"
CLASH_SCOPE_DAY: Final = "day"


class Clash(NamedTuple):
    """
    Two talks that overlap in time.

    ``first`` starts no later than ``second``.
    """

    first: Talk
    second: Talk


def saved_filter(request: HttpRequest) -> str:
    """
    Return the saved filter *request* asks for: ``SAVED_ALL``, ``SAVED_GOING`` or an empty string.

    A logged-out visitor has bookmarks in the browser but cannot mark talks as going, so a shared
    "going" link shows them their bookmarks instead of an empty page.
    """
    value = request.GET.get("saved", "")
    if value == SAVED_GOING and not request.user.is_authenticated:
        return SAVED_ALL
    return value if value in {SAVED_ALL, SAVED_GOING} else ""


def find_clashes(talks: Iterable[Talk]) -> list[Clash]:
    """
    Return every pair of scheduled talks whose ``[start_time, end)`` slots overlap.

    Back-to-back talks (where one ends exactly when the next begins), unscheduled talks, and zero-
    duration talks do not clash.
    """
    slots = sorted(
        (talk for talk in talks if talk.is_scheduled and talk.duration),
        key=lambda talk: (talk.start_time, talk.pk),
    )
    clashes: list[Clash] = []
    for index, first in enumerate(slots):
        end = first.start_time + first.duration
        for second in slots[index + 1 :]:
            # Sorted by start, so nothing after this one can overlap *first* either.
            if second.start_time >= end:
                break
            clashes.append(Clash(first, second))
    return clashes


def clashes_for(user: CustomUser) -> list[Clash]:
    """
    Return the clashes among the talks *user* attends that are not over yet.

    All events count, whichever one the page shows, because nobody can follow two talks at once.
    "Over" is the same rule as ``Talk.get_timing``, margin included.
    """
    talks = (
        Talk.objects.accessible_to(user)
        .scheduled()
        .filter(
            saved_by__user=user,
            saved_by__going=True,
            end_time__gte=timezone.now() - TIMING_MARGIN,
        )
        .only("pk", "title", "start_time", "duration")
    )
    return find_clashes(talks)


def clashes_of(talk: Talk, clashes: Iterable[Clash]) -> list[Clash]:
    """Return the ones among *clashes* that *talk* takes part in."""
    return [clash for clash in clashes if talk in clash]


def clashes_on(day: date | None, clashes: Iterable[Clash]) -> list[Clash]:
    """Return the ones among *clashes* with a talk that starts on *day*, in local time."""
    return [
        clash
        for clash in clashes
        if any(timezone.localtime(talk.start_time).date() == day for talk in clash)
    ]


def scoped_clashes(scope: str, talk: Talk, clashes: list[Clash]) -> list[Clash]:
    """Return the *clashes* that a page with this *scope* shows after a tap on *talk*."""
    if scope == CLASH_SCOPE_TALK:
        return clashes_of(talk, clashes)
    if scope == CLASH_SCOPE_DAY:
        return clashes_on(timezone.localtime(talk.start_time).date(), clashes)
    return clashes


def clashing_talk_ids(clashes: Iterable[Clash]) -> set[int]:
    """Return the ids of all talks that take part in *clashes*."""
    return {talk.pk for clash in clashes for talk in clash}


def saved_context(request: HttpRequest) -> dict[str, Any]:
    """
    Return the template context for the save buttons and the clash banner on a page of talks.

    Anonymous visitors keep their bookmarks in the browser, so there is nothing to look up for them.
    """
    marks = SavedMarks(saved=set(), going=set())
    clashes: list[Clash] = []
    if request.user.is_authenticated:
        user = cast("CustomUser", request.user)
        marks = SavedTalk.marks_for(user)
        clashes = clashes_for(user) if marks.going else []
    return {
        "saved_talk_ids": marks.saved,
        "going_talk_ids": marks.going,
        "clashes": clashes,
        "clashing_talk_ids": clashing_talk_ids(clashes),
    }
