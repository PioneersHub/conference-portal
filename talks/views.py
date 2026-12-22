"""
Views for managing and displaying Talk objects.

Core browsing: list, detail, dashboard, upcoming, and ID-or-pretalx redirect. Rating endpoints live
in ``talks.views_rating`` and the bookmark toggle in ``talks.views_saved``.
"""

from datetime import timedelta
from http import HTTPStatus
from textwrap import shorten
from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.db.models.functions import TruncDate
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_safe
from django.views.generic import DetailView, ListView

from events.models import Event
from events.session import (
    ALL_EVENTS,
    event_param,
    events_visible_to,
    resolve_default_event,
    selected_event_id,
)
from staffing.access import is_staffing_admin, is_volunteer_for
from staffing.duties import Duty
from staffing.services import staffing_for
from staffing.views import staffing_grid_url
from utils.params import parse_id

from .list_fingerprint import FINGERPRINT_PARAM, talk_list_fingerprint
from .models import (
    TIMING_MARGIN,
    Rating,
    Room,
    SavedTalk,
    Talk,
    TalkNote,
    TalkQuerySet,
    can_answer_officially,
    prefetch_streamings,
    unlock_video_access,
    user_can_edit_talk,
    user_can_rate,
)
from .models_qa import Answer, Question
from .search import SearchOptions
from .utils import (
    find_conflicting_talk_ids,
    get_talk_by_id_or_pretalx,
    parse_iso_date,
    pretalx_code_q,
    wants_htmx_fragment,
)
from .views_qa import is_moderator


if TYPE_CHECKING:
    from django.db.models.query import QuerySet

    from users.models import CustomUser


def _can_see_rating_summary(user: Any, event: Event | None) -> bool:
    """Return True if the user may see aggregate rating stats for this event."""
    if is_moderator(user, event):
        return True
    if event is None:
        # No event context (e.g. "all events" filter): default to hidden so per-event
        # show_rating_summary=False is not silently bypassed.
        return False
    return event.show_rating_summary


class TalkDetailView(DetailView[Talk]):
    """
    Display detailed information about a specific Talk.

    Open to anonymous visitors; what they see is scoped by ``accessible_to`` and the video gate.
    """

    model = Talk
    template_name = "talks/talk_detail.html"
    context_object_name = "talk"

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """
        Render the talk, sending anonymous visitors to log in rather than showing a bare 404.

        A talk on a hidden event is not in ``accessible_to`` for a logged-out visitor, so the
        default would be a 404. That is right for a logged-in non-member (saying "no such talk"
        avoids confirming it exists) but wrong for a member who simply has no session yet, who
        should be asked to sign in. Only anonymous visitors get the redirect.
        """
        try:
            return super().get(request, *args, **kwargs)
        except Http404:
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path(), str(settings.LOGIN_URL))
            raise

    def get_queryset(self) -> QuerySet[Talk]:
        """Optimize query with related data."""
        # select_related("event"): the detail template's get_image_url and the rating-summary
        # check both dereference talk.event, which would otherwise be a separate query per page.
        return (
            Talk.objects.select_related("room", "event")
            .prefetch_related("speakers")
            .accessible_to(self.request.user)
        )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Enhance context with rating statistics and user's existing rating."""
        context = super().get_context_data(**kwargs)
        talk = self.object

        # Resolve the video gate before the template reads get_video_link, which returns "" for
        # every viewer until it is set.
        talk.allow_videos_for(self.request.user)

        stats = talk.get_rating_stats()
        show_summary = _can_see_rating_summary(self.request.user, talk.event)

        if show_summary:
            context["rating_count"] = stats.total
            context["average_rating"] = stats.average
        else:
            context["rating_count"] = 0
            context["average_rating"] = None
        context["show_rating_summary"] = show_summary

        context["user_can_moderate"] = is_moderator(self.request.user, talk.event)
        context["can_edit_talk"] = user_can_edit_talk(self.request.user, talk)
        # Only the event's volunteers see who staffs the talk. That is narrower than moderating
        # its Q&A: staff status without membership of the event is not enough.
        can_see_staff = is_volunteer_for(cast("CustomUser", self.request.user), talk.event)
        staffing = staffing_for([Duty(talk)])[("talk", talk.pk)] if can_see_staff else []
        context["staff_roles"] = [row for row in staffing if row.names]
        # Volunteers ask for a spot on the staffing grid, so the talk page links to its day there.
        # Administrators fill spots rather than ask, so their link says so.
        context["staff_grid_url"] = (
            staffing_grid_url(Duty(talk))
            if can_see_staff
            and talk.is_scheduled
            and talk.room_id
            and talk.start_time + talk.duration > timezone.now()
            else ""
        )
        context["staffing_admin"] = is_staffing_admin(cast("CustomUser", self.request.user))
        context["can_update_room_capacity"] = bool(
            can_see_staff and talk.room_id and talk.event.is_active,
        )

        context["can_rate"] = user_can_rate(self.request.user, talk)

        # Get user's existing rating if authenticated
        if self.request.user.is_authenticated:
            context["user_rating"] = Rating.objects.filter(
                talk=talk,
                user=self.request.user,
            ).first()
            context["is_saved"] = SavedTalk.objects.filter(
                talk=talk,
                user=self.request.user,
            ).exists()
            context["user_note"] = TalkNote.objects.filter(
                talk=talk,
                user=self.request.user,
            ).first()

        # Expose rating comments to superusers only. The field is otherwise kept private
        # (hence the admin-only copy in the Rating model's help_text), but superusers need to
        # read attendee feedback from the frontend in addition to the admin site.
        if getattr(self.request.user, "is_superuser", False):
            context["rating_comments"] = list(
                Rating.objects.filter(talk=talk)
                .exclude(comment="")
                .select_related("user")
                .order_by("-created_at"),
            )

        speakers = list(talk.speakers.all())
        context["speakers"] = speakers
        context["has_speaker_profiles"] = any(
            speaker.biography or speaker.avatar or speaker.pronouns for speaker in speakers
        )

        user_can_answer = can_answer_officially(self.request.user, talk)
        context["user_can_answer"] = user_can_answer
        context["official_qa_questions"] = _official_qa_questions(
            talk,
            self.request.user,
            include_unanswered=user_can_answer,
        )

        image_url = talk.get_image_url()
        context["talk_image_url"] = image_url
        context["talk_og_image_url"] = (
            self.request.build_absolute_uri(image_url) if image_url else ""
        )
        context["talk_meta_description"] = _talk_meta_description(talk)

        return context


def _talk_meta_description(talk: Talk) -> str:
    """Return a concise single-line description for meta and Open Graph tags."""
    raw = (talk.abstract or talk.description or "").strip()
    if raw:
        return shorten(" ".join(raw.split()), width=200, placeholder="...")
    speakers = talk.speaker_names
    if speakers and talk.event:
        return f"{speakers} ({talk.event.name})"
    return speakers or talk.title


def _official_qa_questions(
    talk: Talk,
    user: Any,
    *,
    include_unanswered: bool,
) -> list[Question]:
    """
    Return published Q&A questions to display on the talk page, with official answers prefetched.

    Stays empty for anonymous visitors and when the event's Q&A is disabled, matching the Q&A
    thread's auth boundary. Regular attendees see questions that already have an official answer;
    moderators and speakers also see unanswered published questions so they can reply inline.
    """
    if not talk.event.qa_visible or not getattr(user, "is_authenticated", False):
        return []
    published = Question.objects.filter(
        talk=talk,
        status__in=(Question.Status.APPROVED, Question.Status.ANSWERED),
    )
    if not include_unanswered:
        # A subquery, not a join on the answers: a join repeats the question once per answer.
        published = published.filter(
            Exists(Answer.objects.filter(question=OuterRef("pk"), is_official=True)),
        )
    official_answers = Prefetch(
        "answers",
        queryset=Answer.objects.filter(is_official=True)
        .select_related("user")
        .order_by("created_at"),
        to_attr="official_answers",
    )
    return list(
        published.select_related("user").prefetch_related(official_answers).sorted_by_votes()
    )


def _filters_active(context: dict[str, Any], search_options: SearchOptions) -> bool:
    """
    Return whether any filter inside the collapsible filter panel narrows the list.

    The template collapses the filter block on small screens, so it needs to say whether anything
    inside it is set: a closed panel that is quietly filtering the list would otherwise look like a
    short list. Stale selections are already blanked, and the event filter is left out on purpose,
    since it always has a value. The two matching switches count as well, but only with a query to
    narrow: the search box sits outside the panel, so a closed panel is the only place that says
    why a query returned fewer talks than expected. Without a query they filter nothing.
    """
    switches_narrowing = bool(search_options.query) and (
        search_options.whole_word or search_options.case_sensitive
    )
    selects = ("selected_room", "selected_date", "selected_track", "selected_type")
    return any(context[key] for key in selects) or bool(
        context["selected_status"] or context["filter_saved"] or switches_narrowing
    )


class TalkListView(ListView[Talk]):
    """
    Display a list of Talk objects with filtering capabilities.

    Supports filtering by room and date, and provides context for filter options. Open to anonymous
    visitors, who see the talks of publicly listed events only (``Talk.accessible_to``).
    """

    model = Talk
    template_name = "talks/talk_list.html"
    context_object_name = "talks"

    def get_template_names(self) -> list[str]:
        """
        Determine which template to use.

        Return a partial fragment for HTMX requests.
        """
        if wants_htmx_fragment(self.request):
            return ["talks/talk_list.html#talk-list"]
        return [cast("str", self.template_name)]  # type: ignore[redundant-cast]

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """
        Render the list, or answer 204 to a poll whose list has not changed.

        The page's 5-minute poll sends the fingerprint of the list it shows. htmx swaps nothing on a
        204, so an unchanged list costs a few aggregate queries instead of a full render.
        """
        sent = request.GET.get(FINGERPRINT_PARAM)
        if sent and wants_htmx_fragment(request) and sent == self._fingerprint():
            return HttpResponse(status=HTTPStatus.NO_CONTENT)
        return super().get(request, *args, **kwargs)

    def _fingerprint(self) -> str:
        """Return the fingerprint of the list this request renders, computed once per request."""
        if not hasattr(self, "_list_fingerprint"):
            self._list_fingerprint = talk_list_fingerprint(
                self.request, self._filter_options_queryset()
            )
        return self._list_fingerprint

    def get_queryset(self) -> QuerySet[Talk]:
        """Get the list of talks filtered by room, date, track, presentation type, and query."""
        queryset = self._base_queryset()

        queryset = self._apply_event_filter(queryset)
        queryset = self._apply_list_filters(queryset)
        queryset = _apply_search_filter(queryset, self.request)

        return queryset.with_rating_stats().order_by("start_time")

    def _base_queryset(self) -> TalkQuerySet:
        """Return talks scoped to user access with list-view optimizations."""
        # Defer large text fields not needed in list view to reduce memory usage.
        # select_related("event"): ``unlock_video_access`` reads each row's event visibility,
        # which would otherwise be a query per row.
        return (
            Talk.objects.select_related("room", "event")
            .prefetch_related("speakers")
            .defer("description", "abstract")
            .accessible_to(self.request.user)
        )

    def _filter_options_queryset(self) -> TalkQuerySet:
        """Return talks used to build filter options for the selected event/search scope."""
        queryset = self._base_queryset()
        queryset = self._apply_event_filter(queryset)
        return _apply_search_filter(queryset, self.request)

    def _apply_event_filter(self, queryset: TalkQuerySet) -> TalkQuerySet:
        """
        Filter talks by event.

        Defaults to the current event from session/settings.
        """
        event_id = selected_event_id(self.request)
        return queryset if event_id is None else queryset.filter(event_id=event_id)

    def _apply_list_filters(self, queryset: TalkQuerySet) -> TalkQuerySet:
        """
        Apply room, date, track, type, and saved filters from GET params.

        Each value is validated against the event-scoped ``queryset`` to discard stale params left
        over from a previous event switch. All valid params are then applied together in a single
        ``.filter()`` so that intersecting criteria (e.g. Room A + April 6) correctly produce an
        empty result when no talks match both.
        """
        active: dict[str, str] = {}

        # parse_id, so a non-numeric, Unicode-digit or oversized ?room= is dropped instead of
        # raising from the filter. A valid id from another event is harmless: the queryset is
        # already event-scoped, so .exists() is False and the stale param is dropped.
        room_id = parse_id(self.request.GET.get("room"))
        if room_id is not None and queryset.filter(room_id=room_id).exists():
            active["room_id"] = str(room_id)

        date_value = self.request.GET.get("date")
        if (
            date_value
            and parse_iso_date(date_value)
            and queryset.filter(start_time__date=date_value).exists()
        ):
            active["start_time__date"] = date_value

        track = self.request.GET.get("track")
        if track and queryset.filter(track=track).exists():
            active["track"] = track

        presentation_type = self.request.GET.get("presentation_type")
        if presentation_type and queryset.filter(presentation_type=presentation_type).exists():
            active["presentation_type"] = presentation_type

        if active:
            queryset = queryset.filter(**active)

        # Filter by saved talks. Anonymous bookmarks are not in the database (there is no user
        # to hang them off), and filtering on AnonymousUser raises TypeError rather than
        # returning nothing, so skip the filter entirely for logged-out visitors.
        if self.request.GET.get("saved") == "1" and self.request.user.is_authenticated:
            queryset = queryset.filter(
                saved_by__user=self.request.user,
            )

        # Filter by talk status
        status = self.request.GET.get("status", "")
        if status:
            queryset = _apply_status_filter(queryset, status)

        return queryset

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Enhance the template context with filter options and selected values."""
        context = super().get_context_data(**kwargs)

        # Event filter options & selection
        context["events"] = events_visible_to(self.request.user)

        # Only a parsed choice is echoed back, so a malformed value shows the default it fell to.
        choice = event_param(self.request)
        if choice is not None:
            context["selected_event"] = str(choice)
        else:
            default_event = resolve_default_event(self.request)
            context["selected_event"] = str(default_event.pk) if default_event else ""

        self._add_filter_options(context)
        self._add_selected_filters(context)
        search_options = self._add_search_and_status(context)
        context["filters_active"] = _filters_active(context, search_options)
        context["list_fingerprint"] = self._fingerprint()

        # Build a set of saved talk IDs for the current user. Anonymous visitors keep their
        # bookmarks in the browser, so there is nothing to look up for them.
        context["saved_talk_ids"] = (
            SavedTalk.talk_ids_for(cast("CustomUser", self.request.user))
            if self.request.user.is_authenticated
            else set()
        )

        # Rating summary visibility: overall for the selected event, and per talk for ?event=all.
        selected_event = self._resolve_selected_event()
        context["show_rating_summary"] = _can_see_rating_summary(
            self.request.user,
            selected_event,
        )
        for talk in context["talks"]:
            talk.show_rating_summary = _can_see_rating_summary(self.request.user, talk.event)
        context["wants_htmx_fragment"] = wants_htmx_fragment(self.request)

        # Cache streamings for the rows actually rendered to dodge per-row queries
        # from ``talk.get_video_link`` / ``talk.get_transcription_url`` in the template, and
        # resolve the video gate for the same rows, or both would return "" for everyone.
        # ``object_list`` here is already a list (a paginator Page or ListView's queryset).
        page_obj = context.get("page_obj")
        rendered_talks = list(page_obj.object_list if page_obj else context.get("talks", []))
        prefetch_streamings(rendered_talks)
        unlock_video_access(rendered_talks, self.request.user)
        saved_talk_ids: set[int] = context.get("saved_talk_ids", set())
        if len(saved_talk_ids) > 1 and rendered_talks:
            # Check conflicts across all of the viewer's saved talks in the selected event scope,
            # not only the currently filtered list, so filtering by room or track never hides an
            # overlap. Intersect with rendered talks so the banner reflects conflicts visible here.
            all_saved = self._apply_event_filter(
                Talk.objects.accessible_to(self.request.user).filter(pk__in=saved_talk_ids),
            ).only("id", "start_time", "duration")
            rendered_ids = {t.pk for t in rendered_talks}
            context["conflicting_talk_ids"] = find_conflicting_talk_ids(all_saved) & rendered_ids
        else:
            context["conflicting_talk_ids"] = set()

        return context

    def _add_filter_options(self, context: dict[str, Any]) -> None:
        """Add the rooms, days, tracks, and types the filter dropdowns offer."""
        # Scope filter options to selected event/search, not current room/date/track/type
        talk_qs = self._filter_options_queryset()

        # Get unique rooms
        context["rooms"] = Room.objects.filter(talks__in=talk_qs).distinct().order_by("name")
        # Get unique days
        # ``scheduled()``: a talk with no slot yet sits at the 2050 sentinel, which is not a real
        # day to offer, and would also make the dropdown think the event spans several years.
        context["dates"] = (
            talk_qs.scheduled()
            .annotate(date=TruncDate("start_time"))
            .values_list("date", flat=True)
            .distinct()
            .order_by("date")
        )

        # Check if there are multiple years
        years = {d.year for d in context["dates"]}
        context["has_multiple_years"] = len(years) > 1

        # Get unique tracks
        context["tracks"] = talk_qs.values_list("track", flat=True).distinct().order_by("track")
        # Get presentation types
        existing_types = (
            talk_qs.values_list("presentation_type", flat=True)
            .distinct()
            .order_by("presentation_type")
        )
        context["presentation_types"] = [
            (ptype, Talk.PresentationType(ptype).label) for ptype in existing_types
        ]

    def _add_selected_filters(self, context: dict[str, Any]) -> None:
        """Echo back each selected filter value, blanking one the options no longer contain."""
        # Selected values: clear stale selections that no longer match the event
        selected_room = self.request.GET.get("room", "")
        room_ids = {str(room.pk) for room in context["rooms"]}
        context["selected_room"] = selected_room if selected_room in room_ids else ""

        selected_date = self.request.GET.get("date", "")
        valid_dates = {d.strftime("%Y-%m-%d") for d in context["dates"]}
        context["selected_date"] = selected_date if selected_date in valid_dates else ""

        selected_track = self.request.GET.get("track", "")
        valid_tracks = set(context["tracks"])
        context["selected_track"] = selected_track if selected_track in valid_tracks else ""

        selected_type = self.request.GET.get("presentation_type", "")
        valid_types = {t[0] for t in context["presentation_types"]}
        context["selected_type"] = selected_type if selected_type in valid_types else ""

    def _add_search_and_status(self, context: dict[str, Any]) -> SearchOptions:
        """Add the search and status filter values, and return the parsed search options."""
        # The highlight filter takes the whole options object, not just the text, so the marks in
        # the results agree with what actually matched.
        search_options = SearchOptions.from_request(self.request)
        context["search_options"] = search_options
        context["search_query"] = search_options.query
        context["search_in"] = self.request.GET.getlist("search_in") or ["all"]
        context["search_whole_word"] = search_options.whole_word
        context["search_case_sensitive"] = search_options.case_sensitive
        context["filter_saved"] = self.request.GET.get("saved", "")

        # Status filter
        context["selected_status"] = self.request.GET.get("status", "")
        context["status_choices"] = [
            ("current", _("Happening Now")),
            ("upcoming", _("Upcoming")),
            ("completed", _("Completed")),
        ]

        return search_options

    def _resolve_selected_event(self) -> Event | None:
        """Return the currently filtered event, or the default event."""
        choice = event_param(self.request)
        if choice == ALL_EVENTS:
            return None
        if choice is not None:
            return Event.objects.filter(pk=choice, is_active=True).first()
        return resolve_default_event(self.request)


def _recorded_by_event(countable: TalkQuerySet) -> dict[int | None, int]:
    """
    Count, per event, the talks that ``Talk.has_recording`` reports as recorded.

    A talk with its own video link is counted in the database. Only talks without one, that have a
    room, can still borrow a link from their room's stream, so only those are loaded, with their
    streams in one batch. Before, every accessible talk of every visible event was loaded on each
    view of the home page, which grew with every archived event. Same rule as ``has_recording``,
    so the number does not depend on who is looking: an upcoming talk counts only when upcoming
    links are shown.
    """
    if not getattr(settings, "SHOW_UPCOMING_TALKS_LINKS", False):
        countable = countable.exclude(start_time__gt=timezone.now() + TIMING_MARGIN)
    recorded: dict[int | None, int] = dict(
        countable.exclude(video_link="")
        .values_list("event_id")
        .annotate(cnt=Count("id"))
        .values_list("event_id", "cnt"),
    )
    may_borrow = (
        countable.filter(video_link="", room__isnull=False)
        .select_related("room")
        .only("id", "video_link", "start_time", "duration", "room", "room__id", "event")
        .with_streamings()
    )
    for talk in may_borrow:
        if talk.has_recording():
            eid = talk.event_id  # type: ignore[attr-defined]
            recorded[eid] = recorded.get(eid, 0) + 1
    return recorded


@require_safe
def dashboard_stats(request: HttpRequest) -> HttpResponse:
    """
    Generate per-event statistics for the dashboard, respecting what the viewer may see.

    Open to anonymous visitors, who get the figures for publicly listed events only.

    Deliberately uncached. ``cache_page`` keyed on the cookie header (via ``vary_on_cookie``) was
    safe only while every visitor was authenticated and so carried a distinct session cookie;
    anonymous visitors can share a cookie header, or have none, and would then be served a member's
    totals. The counts are a few aggregate queries plus the streams of talks that have no video link
    of their own, so caching them bought little against that.
    """
    user = request.user
    # Local date: the ``start_time__date`` lookup below converts to TIME_ZONE, so a UTC date
    # counted yesterday's talks as today's between midnight and 01:00 or 02:00 in Berlin.
    current_date = timezone.localdate()

    # Determine which events the user may see. Materialize once so we iterate the
    # same in-memory list later instead of re-querying for the row data.
    events = list(events_visible_to(user))
    event_ids = [event.id for event in events]  # type: ignore[attr-defined]

    # Count only the talks this viewer could actually reach. Filtering on event alone would
    # include talks held back with ``hide``, so the totals would not match the list they are
    # shown next to.
    countable = Talk.objects.accessible_to(user).filter(event_id__in=event_ids)

    recorded_by_event = _recorded_by_event(countable)

    # Aggregate counts per event in two queries
    total_by_event = dict(
        countable.values_list("event_id").annotate(cnt=Count("id")).values_list("event_id", "cnt"),
    )
    today_by_event = dict(
        countable.filter(start_time__date=current_date)
        .values_list("event_id")
        .annotate(cnt=Count("id"))
        .values_list("event_id", "cnt"),
    )

    # Build per-event rows
    event_rows = []
    for event in events:
        eid = event.id  # type: ignore[attr-defined]
        event_rows.append(
            {
                "name": event.name,
                "total": total_by_event.get(eid, 0),
                "today": today_by_event.get(eid, 0),
                "recorded": recorded_by_event.get(eid, 0),
            },
        )

    totals = {
        "total": sum(cast("int", r["total"]) for r in event_rows),
        "today": sum(cast("int", r["today"]) for r in event_rows),
        "recorded": sum(cast("int", r["recorded"]) for r in event_rows),
    }

    context = {
        "event_rows": event_rows,
        "totals": totals,
        "single_event": len(event_rows) == 1,
    }
    return render(request, "talks/partials/dashboard_stats.html", context)


@require_safe
def upcoming_talks(request: HttpRequest) -> HttpResponse:
    """
    Display the next 8 upcoming talks, scoped to what the viewer may see.

    Deliberately uncached. It used to be ``cache_page(30)`` keyed on the cookie header via
    ``vary_on_cookie``, which was only safe while every visitor was authenticated and so had a
    distinct session cookie. Anonymous visitors can share a cookie header (or have none at all),
    which would let one viewer be served another's fragment, including the recording links of an
    event they cannot access. The view is one indexed query for eight rows, so the cache bought
    little against that.
    """
    current_time = timezone.now()
    talks_qs = (
        Talk.objects.select_related("room", "event")
        .prefetch_related("speakers")
        .filter(start_time__gt=current_time)
        .scheduled()
        .accessible_to(request.user)
    )
    # ``with_video_access`` avoids an N+1 when the template calls
    # ``get_transcription_url`` / ``get_video_link`` (both fall back to ``streaming``), and
    # resolves the video gate for the rendered rows.
    talks = (
        talks_qs.with_rating_stats()
        .order_by("start_time")[:8]
        .with_video_access(
            request.user,
        )
    )
    # Decided per talk, because the rows can come from several events. One answer for the whole
    # list (taken from the default event) showed the hidden ratings of every other event to
    # anyone whose default event shows them, or who is staff for it.
    for talk in talks:
        talk.show_rating_summary = _can_see_rating_summary(request.user, talk.event)
    saved_talk_ids: set[int] = set()
    if request.user.is_authenticated:
        saved_talk_ids = SavedTalk.talk_ids_for(cast("CustomUser", request.user))
    # Pass real dates for the Today/Tomorrow badges: the template cannot do date arithmetic
    # (chaining |date|add on the {% now %} string never produced a valid date).
    today = timezone.localdate()
    context = {
        "upcoming_talks": talks,
        "saved_talk_ids": saved_talk_ids,
        "today": today.isoformat(),
        "tomorrow": (today + timedelta(days=1)).isoformat(),
    }
    return render(request, "talks/partials/upcoming_talks.html", context)


@require_safe
def talk_redirect_view(request: HttpRequest, talk_id: str) -> HttpResponse:
    """
    Get talk detail view by Talk ID or Pretalx ID.

    Mirrors ``TalkDetailView.get``: an anonymous visitor following a link to a talk they cannot
    currently see is asked to log in, while a logged-in non-member gets a 404 so the response does
    not confirm the talk exists.
    """
    talk = get_talk_by_id_or_pretalx(talk_id, user=request.user)
    if talk:
        return redirect("talk_detail", pk=talk.pk)
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path(), str(settings.LOGIN_URL))
    raise Http404


def _apply_status_filter(queryset: TalkQuerySet, status: str) -> TalkQuerySet:
    """Filter talks by timing status (current, upcoming, completed)."""
    now = timezone.now()
    margin = timedelta(minutes=5)

    if status == "current":
        return queryset.filter(
            start_time__lte=now + margin,
            end_time__gte=now - margin,
        )
    if status == "upcoming":
        # A talk with no slot yet starts at the 2050 sentinel, which is in the future but not
        # upcoming in any sense a visitor means.
        return queryset.filter(start_time__gt=now + margin).scheduled()
    if status == "completed":
        return queryset.filter(end_time__lt=now - margin)

    return queryset


def _apply_search_filter(queryset: TalkQuerySet, request: HttpRequest) -> TalkQuerySet:
    """Apply free-text search with scope filtering to the talk queryset."""
    options = SearchOptions.from_request(request)
    if not options.query:
        return queryset

    raw_scopes = [s.strip() for s in request.GET.getlist("search_in") if s.strip()]
    scopes = set(raw_scopes or ["all"])
    if "all" in scopes or not scopes:
        scopes = {"title", "author", "description"}

    q_obj = Q()
    if "title" in scopes:
        q_obj |= options.field_q("title")
    if "description" in scopes:
        q_obj |= options.field_q("description") | options.field_q("abstract")
    if "author" in scopes:
        q_obj |= options.field_q("speakers__name")

    # Always match pretalx codes: they are unique identifiers, not scoped content. The match is on
    # the whole code, so narrowing the scope to titles still cannot be widened by a stray URL
    # substring. The whole-word and case switches are about prose and do not apply to an
    # identifier, which is already matched whole.
    q_obj |= pretalx_code_q(options.query)

    return queryset.filter(q_obj).distinct()
