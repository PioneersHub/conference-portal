"""
URL configuration for the talks app.

``LoginRequiredMiddleware`` gates everything by default, so a URL is public only if it is wrapped in
``login_not_required`` below. That wrapper opens a view completely, for every method, so only the
read-only browsing views get it: what an anonymous visitor actually sees is then decided per row by
``TalkQuerySet.accessible_to`` and, for recordings, by the video gate. Q&A, ratings, bookmarks and
the staffing pages stay closed, and also carry their own ``LoginRequiredMixin`` /
``@login_required`` so this file is not the only thing holding them shut.
``talks/tests/test_access_policy.py`` pins that split.
"""

from django.contrib.auth.decorators import login_not_required
from django.urls import path

from staffing.views import legacy_chair_grid_redirect

from .views import (
    TalkDetailView,
    TalkListView,
    dashboard_stats,
    talk_redirect_view,
    upcoming_talks,
)
from .views_ical import (
    saved_talks_feed_revoke_view,
    saved_talks_feed_rotate_view,
    saved_talks_feed_view,
    saved_talks_ical_view,
    talk_ical_view,
)
from .views_kiosk import kiosk_view
from .views_notes import export_notes_markdown, save_talk_note
from .views_open_spaces import (
    open_space_cancel_view,
    open_space_create_view,
    open_space_toggle_interest_view,
    open_spaces_board_view,
)
from .views_qa import (
    QuestionCreateView,
    QuestionListView,
    QuestionUpdateView,
    approve_question,
    create_answer,
    delete_question,
    mark_question_answered,
    question_redirect_view,
    reject_question,
    vote_question,
)
from .views_qr import talk_qr_view, talk_questions_qr_view
from .views_rating import delete_rating, get_talk_rating_stats, rate_talk
from .views_saved import merge_saved_talks, toggle_going, toggle_save_talk
from .views_schedule import schedule_view
from .views_speakers import speaker_detail_view, speaker_list_view


urlpatterns = [
    path("", login_not_required(TalkListView.as_view()), name="talk_list"),
    path("schedule/", login_not_required(schedule_view), name="schedule"),
    path("kiosk/", login_not_required(kiosk_view), name="kiosk"),
    path("kiosk/<int:room_id>/", login_not_required(kiosk_view), name="kiosk_room"),
    path("speakers/", login_not_required(speaker_list_view), name="speaker_list"),
    path("speakers/<int:pk>/", login_not_required(speaker_detail_view), name="speaker_detail"),
    path("open-spaces/", open_spaces_board_view, name="open_spaces_board"),
    path("open-spaces/create/", open_space_create_view, name="open_space_create"),
    path(
        "open-spaces/<int:session_id>/interest/",
        open_space_toggle_interest_view,
        name="open_space_toggle_interest",
    ),
    path(
        "open-spaces/<int:session_id>/cancel/",
        open_space_cancel_view,
        name="open_space_cancel",
    ),
    # The staffing grid lived here when the only role was the session chair. Listed before the
    # talk routes, which would otherwise read "chairs" as a Pretalx code.
    path("chairs/", legacy_chair_grid_redirect, name="chair_grid"),
    path("<int:pk>/", login_not_required(TalkDetailView.as_view()), name="talk_detail"),
    path("<int:pk>/calendar.ics", login_not_required(talk_ical_view), name="talk_ical"),
    path("<int:pk>/qr.svg", login_not_required(talk_qr_view), name="talk_qr"),
    path(
        "<int:pk>/questions/qr.svg",
        login_not_required(talk_questions_qr_view),
        name="talk_questions_qr",
    ),
    path("dashboard-stats/", login_not_required(dashboard_stats), name="dashboard_stats"),
    path("upcoming-talks/", login_not_required(upcoming_talks), name="upcoming_talks"),
    # Rating URLs
    path("<int:talk_id>/rate/", rate_talk, name="rate_talk"),
    path("<int:talk_id>/rate/delete/", delete_rating, name="delete_rating"),
    path("<int:talk_id>/rating-stats/", get_talk_rating_stats, name="talk_rating_stats"),
    # Save/Bookmark URLs
    path("<int:talk_id>/save/", toggle_save_talk, name="toggle_save_talk"),
    path("<int:talk_id>/going/", toggle_going, name="toggle_going"),
    path("<int:talk_id>/note/", save_talk_note, name="save_talk_note"),
    path("notes/export.md", export_notes_markdown, name="export_notes_markdown"),
    path("saved/merge/", merge_saved_talks, name="merge_saved_talks"),
    path("saved/calendar.ics", saved_talks_ical_view, name="saved_talks_ical"),
    path(
        "saved/feed/<str:signed_token>.ics",
        login_not_required(saved_talks_feed_view),
        name="saved_talks_feed",
    ),
    path("saved/feed/rotate/", saved_talks_feed_rotate_view, name="saved_talks_feed_rotate"),
    path("saved/feed/revoke/", saved_talks_feed_revoke_view, name="saved_talks_feed_revoke"),
    path("<str:talk_id>/", login_not_required(talk_redirect_view), name="talk_redirect"),
    # Q&A URLs
    path("<int:talk_id>/questions/", QuestionListView.as_view(), name="talk_questions"),
    path("<str:talk_id>/questions/", question_redirect_view, name="question_redirect"),
    path(
        "<int:talk_id>/questions/new/",
        QuestionCreateView.as_view(),
        name="question_create",
    ),
    path("questions/<int:question_id>/vote/", vote_question, name="question_vote"),
    path("questions/<int:question_id>/edit/", QuestionUpdateView.as_view(), name="question_edit"),
    path("questions/<int:question_id>/delete/", delete_question, name="question_delete"),
    path("questions/<int:question_id>/reject/", reject_question, name="question_reject"),
    path(
        "questions/<int:question_id>/mark-answered/",
        mark_question_answered,
        name="question_mark_answered",
    ),
    path("questions/<int:question_id>/approve/", approve_question, name="question_approve"),
    path("questions/<int:question_id>/answer/", create_answer, name="question_answer"),
]
