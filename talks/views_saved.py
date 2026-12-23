"""
Saved-talk views: the two toggles, and the merge of bookmarks made while logged out.

Split out from ``talks.views`` so the bookmark endpoints are isolated from the browsing and rating
views.
"""

import json
from http import HTTPStatus
from typing import TYPE_CHECKING, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from utils.params import MAX_DB_ID

from .attendance import (
    CLASH_SCOPE_DAY,
    CLASH_SCOPE_TALK,
    clashes_for,
    clashing_talk_ids,
    scoped_clashes,
)
from .models import SavedTalk, Talk
from .utils import htmx_target_id, wants_htmx_fragment


if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from users.models import CustomUser


# Upper bound on a merge payload, matching the cap the browser applies when storing. Bounded so
# a hand-crafted request cannot make the server look up an unlimited number of ids.
MAX_MERGE_IDS = 500


@login_required
@require_POST
def toggle_save_talk(request: HttpRequest, talk_id: int) -> HttpResponse:
    """
    Toggle a talk's saved/bookmarked status for the current user.

    If the talk is already saved, it removes the saved status, and with it the "Attending" mark.
    Otherwise, it saves the talk. Returns an HTMX partial with the updated buttons.

    ``login_required`` alongside ``LoginRequiredMiddleware``, matching ``merge_saved_talks`` and
    every other write endpoint here. The middleware already closes this view, but ``talks.urls``
    says in so many words that the bookmark endpoints carry their own decorator as well, and this
    one did not. A ``login_not_required`` added to the URL later would have opened it with nothing
    behind it, which is the exact thing that docstring promises cannot happen.
    """
    user = cast("CustomUser", request.user)
    talk = get_object_or_404(Talk.objects.accessible_to(user), pk=talk_id)
    saved_talk, created = SavedTalk.objects.get_or_create(
        user=request.user,
        talk=talk,
    )

    if not created:
        saved_talk.delete()

    if wants_htmx_fragment(request):
        return _render_buttons(request, talk, is_saved=created, is_going=False)
    if created:
        messages.success(request, _("Talk saved!"))
    else:
        messages.info(request, _("Talk removed from saved."))
    return redirect("talk_detail", pk=talk_id)


@login_required
@require_POST
def toggle_going(request: HttpRequest, talk_id: int) -> HttpResponse:
    """
    Mark a talk as one the user attends or attended, or take that back.

    Marking it bookmarks it as well, and taking it back keeps the bookmark, so "going" is always a
    part of the saved list. A past talk can be marked as well, by somebody who was there without
    planning it. A talk without a slot cannot. A page left open can still offer that, and the answer
    then simply shows the talk as it is.

    The button sends the state it wants as ``?going=1`` or ``?going=0``. A plain flip would take the
    mark back when an outdated button is tapped, or when a tap whose answer got lost is repeated.
    """
    user = cast("CustomUser", request.user)
    talk = get_object_or_404(Talk.objects.accessible_to(user), pk=talk_id)
    mine = SavedTalk.objects.filter(user=user, talk=talk)
    is_going = mine.filter(going=True).exists()
    wanted = {"1": True, "0": False}.get(request.GET.get("going", ""), not is_going)

    if not wanted:
        is_saved, is_going = bool(mine.update(going=False)), False
        notice = _("The mark is removed. The talk stays in your saved talks.")
    elif talk.is_scheduled:
        SavedTalk.objects.update_or_create(user=user, talk=talk, defaults={"going": True})
        is_saved, is_going = True, True
        notice = _("This talk is now marked as one you attend.")
    else:
        is_saved = mine.exists()
        notice = _("This talk has no time slot yet, so you cannot attend it.")

    if wants_htmx_fragment(request):
        return _render_buttons(
            request, talk, is_saved=is_saved, is_going=is_going, tapped_going=True
        )
    messages.info(request, notice)
    return redirect("talk_detail", pk=talk_id)


def _render_buttons(
    request: HttpRequest,
    talk: Talk,
    *,
    is_saved: bool,
    is_going: bool,
    tapped_going: bool = False,
) -> HttpResponse:
    """Return the buttons that were tapped in their new state, and the clash banner to go with."""
    # Schedule cards use a compact icon-only partial (no text label).
    target_id = htmx_target_id(request)
    other_variant = "" if target_id.startswith("sched-save-agenda-") else "agenda-"
    # Only the known values go back into the page.
    sent = request.GET.get("clash_scope", "")
    clash_scope = sent if sent in {CLASH_SCOPE_TALK, CLASH_SCOPE_DAY} else ""
    clashes = scoped_clashes(clash_scope, talk, clashes_for(cast("CustomUser", request.user)))
    context = {
        "talk": talk,
        "is_saved": is_saved,
        "is_going": is_going,
        # The card of a past talk has the button only while the talk is marked. Leave it there after
        # the tap that took the mark back, so that a slip can be undone.
        "keep_going_button": tapped_going and talk.is_scheduled,
        "compact": target_id.startswith("sched-save-"),
        # The schedule renders each talk twice, as an agenda row and as a grid card. The new
        # button must point its next tap at the wrapper that held this one, so it keeps the
        # agenda row's id prefix. Without it the second tap swapped the hidden grid card.
        "variant": "" if other_variant else "agenda-",
        "other_variant": other_variant,
        "clash_scope": clash_scope,
        "clashes": clashes,
        "clashing_talk_ids": clashing_talk_ids(clashes),
    }
    return render(request, "talks/partials/saved_response.html", context)


def _parse_merge_ids(body: bytes) -> list[int] | None:
    """Return the talk ids from a merge payload, or None when it is not usable."""
    try:
        payload = json.loads(body or b"{}")
    except ValueError, RecursionError:
        # ValueError covers bad JSON, bytes that are not UTF-8 and numbers with too many digits.
        # Lists nested thousands deep raise RecursionError.
        return None
    if not isinstance(payload, dict):
        return None

    raw_ids = payload.get("ids", [])
    if not isinstance(raw_ids, list) or len(raw_ids) > MAX_MERGE_IDS:
        return None
    # ``True`` is an int in Python, so exclude bools explicitly rather than by type alone. An id the
    # database column cannot hold would raise in the query instead of matching nothing.
    return [
        i for i in raw_ids if isinstance(i, int) and not isinstance(i, bool) and 0 < i <= MAX_DB_ID
    ]


@login_required
@require_POST
def merge_saved_talks(request: HttpRequest) -> JsonResponse:
    """
    Fold bookmarks made while logged out into the account.

    Called once by ``saved-talks.js`` on the first authenticated page view after a login that
    followed anonymous browsing. It has to be client-initiated: the bookmarks live in localStorage,
    which a login signal on the server cannot see.

    Ids are scoped through ``accessible_to``, so a hand-crafted payload cannot be used to probe
    which talk ids exist on an event the user cannot see. The merge is a union and never deletes, so
    an account's own bookmarks always win, and it is idempotent: the client clears its copy only on
    a 200, and retries on the next page view otherwise.
    """
    talk_ids = _parse_merge_ids(request.body)
    if talk_ids is None:
        return JsonResponse({"error": "invalid payload"}, status=HTTPStatus.BAD_REQUEST)

    user = cast("CustomUser", request.user)
    accessible = set(
        Talk.objects.accessible_to(user).filter(pk__in=talk_ids).values_list("pk", flat=True),
    )
    existing = SavedTalk.talk_ids_for(user)
    to_add = accessible - existing

    SavedTalk.objects.bulk_create(
        [SavedTalk(user=user, talk_id=pk) for pk in to_add],
        # Belt and braces against a double submit racing itself: the unique constraint on
        # (user, talk) already prevents duplicates, and this keeps the race from being a 500.
        ignore_conflicts=True,
    )

    return JsonResponse({"merged": len(to_add), "saved": sorted(accessible | existing)})
