"""Tests for talks.admin covering all admin classes and actions."""

# ruff: noqa: PLC0415, PLR2004

import re
import time
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from django.contrib.admin import ActionLocation
from django.contrib.admin.models import LogEntry
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Permission
from django.test import RequestFactory
from django.urls import ResolverMatch, reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.admin import (
    RoomAdmin,
    SpeakerAdmin,
    StreamingAdmin,
    TalkAdmin,
    TalkHasRatingCommentsFilter,
)
from talks.admin_qa import AnswerAdmin, QuestionAdmin, QuestionVoteAdmin
from talks.admin_rating import HasCommentFilter, RatingAdmin
from talks.models import PendingPretalxChange, Rating, Room, SavedTalk, Speaker, Streaming, Talk
from talks.models_qa import Answer, Question, QuestionVote
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from django.db.models import Model
    from django.test import Client


site = AdminSite()


@pytest.fixture
def rf() -> RequestFactory:
    """Return a Django RequestFactory for building test requests."""
    return RequestFactory()


@pytest.fixture
def admin_user() -> CustomUser:
    """Return a superuser required to access admin views."""
    return CustomUser.objects.create_superuser(
        email="admin@admin.com",
        password="admin123!",
    )


# ---------------------------------------------------------------------------
# RoomAdmin
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestRoomAdmin:
    """Verify RoomAdmin list display helpers and computed columns."""

    def test_talk_count(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """Annotated talk_count column returns the number of talks in a room."""
        room = baker.make(Room, name="Test Room")
        baker.make(Talk, room=room, _quantity=3)
        admin = RoomAdmin(Room, site)
        request = rf.get("/")
        request.user = admin_user
        qs = admin.get_queryset(request)
        room_obj = qs.get(pk=room.pk)
        assert admin.talk_count(room_obj) == 3

    def test_streaming_count(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """Annotated streaming_count column returns the number of streamings in a room."""
        room = baker.make(Room, name="Stream Room")
        now = timezone.now()
        for i in range(2):
            baker.make(
                Streaming,
                room=room,
                start_time=now + timedelta(days=i, hours=1),
                end_time=now + timedelta(days=i, hours=5),
                video_link=f"https://youtube.com/live{i}",
            )
        admin = RoomAdmin(Room, site)
        request = rf.get("/")
        request.user = admin_user
        qs = admin.get_queryset(request)
        room_obj = qs.get(pk=room.pk)
        assert admin.streaming_count(room_obj) == 2

    def test_has_slido_link(self) -> None:
        """Boolean column returns True when the room has a Slido link, False otherwise."""
        admin = RoomAdmin(Room, site)
        room_yes = baker.prepare(Room, slido_link="https://slido.com/123")
        room_no = baker.prepare(Room, slido_link="")
        assert admin.has_slido_link(room_yes) is True
        assert admin.has_slido_link(room_no) is False


# ---------------------------------------------------------------------------
# Rating filters: the "no value" (unselected) branch
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestRatingFiltersNoValue:
    """The two rating filters leave the queryset untouched when nothing is selected."""

    def test_has_comment_filter_returns_input_when_unselected(
        self,
        rf: RequestFactory,
    ) -> None:
        """HasCommentFilter with no value passes the queryset through unchanged."""
        talk = baker.make(Talk)
        user = baker.make(CustomUser, email="filter-user@example.com")
        baker.make(Rating, talk=talk, user=user, score=5, comment="Nice")

        request = rf.get("/")
        instance = HasCommentFilter(
            request=request,
            params={},
            model=Rating,
            model_admin=RatingAdmin(Rating, site),
        )
        qs = Rating.objects.all()
        assert list(instance.queryset(request, qs)) == list(qs)

    def test_talk_rating_comments_filter_returns_input_when_unselected(
        self,
        rf: RequestFactory,
    ) -> None:
        """TalkHasRatingCommentsFilter with no value passes the queryset through unchanged."""
        baker.make(Talk)

        request = rf.get("/")
        instance = TalkHasRatingCommentsFilter(
            request=request,
            params={},
            model=Talk,
            model_admin=TalkAdmin(Talk, site),
        )
        qs = Talk.objects.all()
        assert list(instance.queryset(request, qs)) == list(qs)


# ---------------------------------------------------------------------------
# StreamingAdmin
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestStreamingAdmin:
    """Verify StreamingAdmin display helpers for video links."""

    def test_formatted_video_link(self) -> None:
        """Render the video link as a clickable HTML anchor tag."""
        admin = StreamingAdmin(Streaming, site)
        streaming = baker.make(
            Streaming,
            video_link="https://youtube.com/live",
            start_time=timezone.now(),
            end_time=timezone.now() + timedelta(hours=1),
        )
        result = admin.formatted_video_link(streaming)
        assert "youtube.com" in result
        assert "<a " in result

    def test_formatted_video_link_empty(self) -> None:
        """Return a dash placeholder when no video link is set."""
        admin = StreamingAdmin(Streaming, site)
        streaming = baker.make(
            Streaming,
            video_link="",
            start_time=timezone.now(),
            end_time=timezone.now() + timedelta(hours=1),
        )
        assert admin.formatted_video_link(streaming) == "-"

    def test_formatted_transcription_url(self) -> None:
        """Render the transcription URL as a clickable HTML anchor tag."""
        admin = StreamingAdmin(Streaming, site)
        streaming = baker.make(
            Streaming,
            transcription_url="https://transcripts.example.com/123",
            start_time=timezone.now(),
            end_time=timezone.now() + timedelta(hours=1),
        )
        result = admin.formatted_transcription_url(streaming)
        assert "transcripts.example.com" in result
        assert "<a " in result

    def test_formatted_transcription_url_empty(self) -> None:
        """Return a dash placeholder when no transcription URL is set."""
        admin = StreamingAdmin(Streaming, site)
        streaming = baker.make(
            Streaming,
            transcription_url="",
            start_time=timezone.now(),
            end_time=timezone.now() + timedelta(hours=1),
        )
        assert admin.formatted_transcription_url(streaming) == "-"

    def test_room_event_display(self) -> None:
        """The room_event column shows the room's event to disambiguate same-named rooms."""
        admin = StreamingAdmin(Streaming, site)
        event = Event.objects.create(slug="ev", name="My Event", year=2099)
        room = Room.objects.create(name="Hall", event=event)
        streaming = baker.make(
            Streaming,
            room=room,
            start_time=timezone.now(),
            end_time=timezone.now() + timedelta(hours=1),
        )
        assert admin.room_event(streaming) == str(event)


# ---------------------------------------------------------------------------
# SpeakerAdmin
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSpeakerAdmin:
    """Verify SpeakerAdmin display helpers for avatar and talk count."""

    def test_display_avatar(self) -> None:
        """Render the speaker avatar as an HTML img tag when a URL is set."""
        admin = SpeakerAdmin(Speaker, site)
        speaker = baker.make(Speaker, avatar="https://example.com/avatar.jpg")
        result = admin.display_avatar(speaker)
        assert "img" in result.lower()

    def test_display_avatar_empty(self) -> None:
        """Return a dash placeholder when the speaker has no avatar URL."""
        admin = SpeakerAdmin(Speaker, site)
        speaker = baker.make(Speaker, avatar="")
        assert admin.display_avatar(speaker) == "-"

    def test_talk_count(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """Annotated talk_count returns the number of talks for a speaker."""
        admin = SpeakerAdmin(Speaker, site)
        speaker = baker.make(Speaker)
        talk = baker.make(Talk)
        talk.speakers.add(speaker)
        request = rf.get("/")
        request.user = admin_user
        qs = admin.get_queryset(request)
        speaker_obj = qs.get(pk=speaker.pk)
        assert admin.talk_count(speaker_obj) == 1


# ---------------------------------------------------------------------------
# TalkAdmin
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestTalkAdmin:
    """Verify TalkAdmin list display columns, image preview, and streaming info."""

    def test_room_name(self) -> None:
        """Display the associated room name for a talk."""
        admin = TalkAdmin(Talk, site)
        room = baker.make(Room, name="Main Hall")
        talk = baker.make(Talk, room=room)
        assert admin.room_name(talk) == "Main Hall"

    def test_room_name_none(self) -> None:
        """Return an empty string when the talk has no room assigned."""
        admin = TalkAdmin(Talk, site)
        talk = baker.make(Talk, room=None)
        assert admin.room_name(talk) == ""

    def test_display_image_preview_image(self) -> None:
        """Render an img tag when the talk has an uploaded image."""
        admin = TalkAdmin(Talk, site)
        talk = baker.make(Talk, image="talk_images/test.jpg")
        result = admin.display_image_preview(talk)
        assert "img" in result.lower()

    def test_display_image_preview_external(self) -> None:
        """Render an img tag when the talk has an external image URL instead of an upload."""
        admin = TalkAdmin(Talk, site)
        talk = baker.make(Talk, image="", external_image_url="https://example.com/img.jpg")
        result = admin.display_image_preview(talk)
        assert "img" in result.lower()

    def test_display_image_preview_none(self) -> None:
        """Return a dash placeholder when the talk has no image at all."""
        admin = TalkAdmin(Talk, site)
        talk = baker.make(Talk, image="", external_image_url="")
        assert admin.display_image_preview(talk) == "-"

    def test_is_upcoming(self) -> None:
        """Boolean column returns True for talks scheduled in the future."""
        admin = TalkAdmin(Talk, site)
        talk = baker.make(
            Talk,
            start_time=timezone.now() + timedelta(days=1),
            duration=timedelta(minutes=30),
        )
        assert admin.is_upcoming(talk) is True

    def test_has_video(self) -> None:
        """Boolean column reflects whether a video link is set on the talk."""
        admin = TalkAdmin(Talk, site)
        talk = baker.make(
            Talk,
            video_link="https://youtube.com/watch?v=abc",
            start_time=timezone.now() - timedelta(hours=2),
            duration=timedelta(minutes=30),
        )
        assert admin.has_video(talk) is True
        talk2 = baker.make(
            Talk,
            video_link="",
            room=None,
            start_time=timezone.now() - timedelta(hours=2),
            duration=timedelta(minutes=30),
        )
        assert admin.has_video(talk2) is False

    def test_display_active_streaming_no_room(self) -> None:
        """Show 'No room' message when the talk has no room assigned."""
        admin = TalkAdmin(Talk, site)
        talk = baker.make(Talk, room=None)
        result = str(admin.display_active_streaming(talk))
        assert "No room" in result

    def test_display_active_streaming_with_streaming(self) -> None:
        """Show the active streaming link when a live stream covers the talk's time slot."""
        admin = TalkAdmin(Talk, site)
        room = baker.make(Room)
        now = timezone.now()
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            video_link="https://youtube.com/live",
        )
        talk = baker.make(Talk, room=room, start_time=now, duration=timedelta(minutes=30))
        result = str(admin.display_active_streaming(talk))
        assert "youtube.com" in result

    def test_display_active_streaming_no_streaming(self) -> None:
        """Show 'No active streaming' when the room has no live stream at talk time."""
        admin = TalkAdmin(Talk, site)
        room = baker.make(Room)
        talk = baker.make(
            Talk,
            room=room,
            start_time=timezone.now() + timedelta(days=30),
            duration=timedelta(minutes=30),
        )
        result = str(admin.display_active_streaming(talk))
        assert "No active streaming" in result

    def test_avg_rating_with_ratings(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """The annotated ``avg_rating`` column shows one decimal when ratings exist."""
        talk = baker.make(Talk)
        Rating.objects.create(talk=talk, user=admin_user, score=4)
        other = baker.make(CustomUser, email="other@example.com")
        Rating.objects.create(talk=talk, user=other, score=5)

        admin = TalkAdmin(Talk, site)
        request = rf.get("/")
        request.user = admin_user
        qs = admin.get_queryset(request)
        talk_obj = qs.get(pk=talk.pk)
        assert admin.avg_rating(talk_obj) == "4.5"
        assert admin.num_ratings(talk_obj) == 2

    def test_avg_rating_without_ratings(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """The annotated ``avg_rating`` column returns ``-`` when no ratings exist."""
        talk = baker.make(Talk)
        admin = TalkAdmin(Talk, site)
        request = rf.get("/")
        request.user = admin_user
        qs = admin.get_queryset(request)
        talk_obj = qs.get(pk=talk.pk)
        assert admin.avg_rating(talk_obj) == "-"
        assert admin.num_ratings(talk_obj) == 0
        assert admin.num_saves(talk_obj) == 0

    def test_room_choices_scoped_to_talk_event(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """The change form limits room choices to the talk's own event."""
        event_a = Event.objects.create(slug="a", name="A", year=2099)
        event_b = Event.objects.create(slug="b", name="B", year=2099)
        room_a = Room.objects.create(name="Hall", event=event_a)
        Room.objects.create(name="Hall", event=event_b)  # same name, different event
        talk = baker.make(Talk, event=event_a, room=room_a)

        admin = TalkAdmin(Talk, site)
        request = rf.get(f"/admin/talks/talk/{talk.pk}/change/")
        request.user = admin_user
        request.resolver_match = ResolverMatch(
            func=lambda *_a, **_k: None,
            args=(),
            kwargs={"object_id": str(talk.pk)},
        )

        formfield = admin.formfield_for_foreignkey(Talk._meta.get_field("room"), request)
        assert list(formfield.queryset) == [room_a]

    def test_search_by_pretalx_code(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """The changelist search finds a talk by its whole pretalx code."""
        wanted = baker.make(
            Talk,
            title="Ministry of Silly Walks",
            pretalx_link="https://pretalx.com/pycon/talk/XYZ789/",
        )
        baker.make(Talk, title="Dead Parrot Sketch", pretalx_link="")

        admin = TalkAdmin(Talk, site)
        request = rf.get("/")
        request.user = admin_user
        results, _ = admin.get_search_results(request, admin.get_queryset(request), "xyz789")
        assert list(results) == [wanted]

    @pytest.mark.parametrize("term", ["pretalx", "talk", "XYZ"])
    def test_search_does_not_match_url_around_the_code(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
        term: str,
    ) -> None:
        """The rest of the pretalx URL stays out of the changelist search."""
        baker.make(
            Talk,
            title="Ministry of Silly Walks",
            description="Ambulation, but funnier.",
            pretalx_link="https://pretalx.com/pycon/talk/XYZ789/",
        )

        admin = TalkAdmin(Talk, site)
        request = rf.get("/")
        request.user = admin_user
        results, _ = admin.get_search_results(request, admin.get_queryset(request), term)
        assert not results.exists()

    def test_search_by_code_respects_active_filters(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """A code search cannot pull in rows the changelist filters already excluded."""
        event_a = Event.objects.create(slug="code-a", name="A", year=2099)
        event_b = Event.objects.create(slug="code-b", name="B", year=2099)
        baker.make(
            Talk,
            event=event_b,
            title="Ministry of Silly Walks",
            pretalx_link="https://pretalx.com/pycon/talk/XYZ789/",
        )

        admin = TalkAdmin(Talk, site)
        request = rf.get("/")
        request.user = admin_user
        filtered = admin.get_queryset(request).filter(event=event_a)
        results, _ = admin.get_search_results(request, filtered, "XYZ789")
        assert not results.exists()

    def test_num_saves_annotation(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """``num_saves`` reflects the bookmark count annotated on the queryset."""
        talk = baker.make(Talk)
        user_a = baker.make(CustomUser, email="save-a@example.com")
        user_b = baker.make(CustomUser, email="save-b@example.com")
        SavedTalk.objects.create(user=user_a, talk=talk)
        SavedTalk.objects.create(user=user_b, talk=talk)

        admin = TalkAdmin(Talk, site)
        request = rf.get("/")
        request.user = admin_user
        qs = admin.get_queryset(request)
        talk_obj = qs.get(pk=talk.pk)
        assert admin.num_saves(talk_obj) == 2


# ---------------------------------------------------------------------------
# QuestionAdmin
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestQuestionAdmin:
    """Verify QuestionAdmin display columns and bulk moderation actions."""

    def test_content_preview_short(self) -> None:
        """Return the full content when it fits within the truncation limit."""
        admin = QuestionAdmin(Question, site)
        q = baker.make(Question, content="Short")
        assert admin.content_preview(q) == "Short"

    def test_content_preview_long(self) -> None:
        """Truncate long content with an ellipsis to keep the list view readable."""
        admin = QuestionAdmin(Question, site)
        q = baker.make(Question, content="x" * 100)
        assert admin.content_preview(q).endswith("...")

    def test_has_answers(self) -> None:
        """Boolean column reflects whether the question has at least one answer."""
        admin = QuestionAdmin(Question, site)
        q = baker.make(Question)
        assert admin.has_answers(q) is False
        baker.make(Answer, question=q)
        assert admin.has_answers(q) is True

    def test_has_answers_uses_annotation_when_present(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """``has_answers`` should read the annotated ``_has_answers`` Exists() column."""
        admin = QuestionAdmin(Question, site)
        q_with = baker.make(Question)
        q_without = baker.make(Question)
        baker.make(Answer, question=q_with)

        request = rf.get("/")
        request.user = admin_user
        qs = admin.get_queryset(request)

        with_obj = qs.get(pk=q_with.pk)
        without_obj = qs.get(pk=q_without.pk)
        # Annotation populated by get_queryset drives the result.
        assert with_obj._has_answers is True  # type: ignore[attr-defined]
        assert without_obj._has_answers is False  # type: ignore[attr-defined]
        assert admin.has_answers(with_obj) is True
        assert admin.has_answers(without_obj) is False

    def test_vote_count_display(self) -> None:
        """Vote count column returns zero for a question with no votes."""
        admin = QuestionAdmin(Question, site)
        q = baker.make(Question)
        assert admin.vote_count(q) == 0

    def test_reject_questions_action(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """Bulk reject action sets selected questions to REJECTED status."""
        admin = QuestionAdmin(Question, site)
        q1 = baker.make(Question, status=Question.Status.APPROVED)
        q2 = baker.make(Question, status=Question.Status.APPROVED)
        request = rf.post("/")
        request.user = admin_user
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]
        admin.reject_questions(request, Question.objects.filter(pk__in=[q1.pk, q2.pk]))
        q1.refresh_from_db()
        q2.refresh_from_db()
        assert q1.status == Question.Status.REJECTED
        assert q2.status == Question.Status.REJECTED

    def test_mark_as_answered_action(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """Bulk mark-as-answered action sets selected questions to ANSWERED status."""
        admin = QuestionAdmin(Question, site)
        q = baker.make(Question, status=Question.Status.PENDING, flag_reason="link")
        request = rf.post("/")
        request.user = admin_user
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]
        admin.mark_as_answered(request, Question.objects.filter(pk=q.pk))
        q.refresh_from_db()
        assert q.status == Question.Status.ANSWERED
        # Same rule as the model method: the moderator's decision clears the auto-flag.
        assert q.flag_reason == ""

    def test_approve_questions_action(self, rf: RequestFactory, admin_user: CustomUser) -> None:
        """Bulk approve action sets previously rejected questions back to APPROVED."""
        admin = QuestionAdmin(Question, site)
        q = baker.make(Question, status=Question.Status.REJECTED)
        request = rf.post("/")
        request.user = admin_user
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]
        admin.approve_questions(request, Question.objects.filter(pk=q.pk))
        q.refresh_from_db()
        assert q.status == Question.Status.APPROVED

    def test_approve_questions_clears_the_flag(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """Bulk approve clears the auto-flag, the same way ``Question.approve()`` does."""
        admin = QuestionAdmin(Question, site)
        q = baker.make(
            Question,
            status=Question.Status.PENDING,
            flag_reason="many_links",
        )
        request = rf.post("/")
        request.user = admin_user
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]
        admin.approve_questions(request, Question.objects.filter(pk=q.pk))
        q.refresh_from_db()
        assert q.status == Question.Status.APPROVED
        assert q.flag_reason == ""

    def test_reject_questions_keeps_the_flag(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """Keep the auto-flag on a rejected question: it records why the queue caught it."""
        admin = QuestionAdmin(Question, site)
        q = baker.make(
            Question,
            status=Question.Status.PENDING,
            flag_reason="many_links",
        )
        request = rf.post("/")
        request.user = admin_user
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]
        admin.reject_questions(request, Question.objects.filter(pk=q.pk))
        q.refresh_from_db()
        assert q.status == Question.Status.REJECTED
        assert q.flag_reason == "many_links"


# ---------------------------------------------------------------------------
# QuestionVoteAdmin
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestQuestionVoteAdmin:
    """Verify QuestionVoteAdmin preview helpers for the parent question."""

    def test_question_preview_short(self) -> None:
        """Return the full question content when it is short enough."""
        admin = QuestionVoteAdmin(QuestionVote, site)
        q = baker.make(Question, content="Short")
        vote = baker.make(QuestionVote, question=q)
        assert admin.question_preview(vote) == "Short"

    def test_question_preview_long(self) -> None:
        """Truncate the question content with an ellipsis when it is too long."""
        admin = QuestionVoteAdmin(QuestionVote, site)
        q = baker.make(Question, content="x" * 100)
        vote = baker.make(QuestionVote, question=q)
        assert admin.question_preview(vote).endswith("...")


# ---------------------------------------------------------------------------
# AnswerAdmin
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestAnswerAdmin:
    """Verify AnswerAdmin preview helpers for both answer and question content."""

    def test_content_preview(self) -> None:
        """Return the full answer content when it fits within the truncation limit."""
        admin = AnswerAdmin(Answer, site)
        a = baker.make(Answer, content="Short answer")
        assert admin.content_preview(a) == "Short answer"

    def test_content_preview_long(self) -> None:
        """Truncate long answer content with an ellipsis for readability."""
        admin = AnswerAdmin(Answer, site)
        a = baker.make(Answer, content="y" * 100)
        assert admin.content_preview(a).endswith("...")

    def test_question_preview(self) -> None:
        """Display the parent question's content from the answer row."""
        admin = AnswerAdmin(Answer, site)
        q = baker.make(Question, content="Question text")
        a = baker.make(Answer, question=q)
        assert admin.question_preview(a) == "Question text"

    def test_question_preview_long(self) -> None:
        """Truncate the parent question content with an ellipsis when too long."""
        admin = AnswerAdmin(Answer, site)
        q = baker.make(Question, content="z" * 100)
        a = baker.make(Answer, question=q)
        assert admin.question_preview(a).endswith("...")


# ---------------------------------------------------------------------------
# Changelist query counts
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestChangelistQueryCounts:
    """Pin the admin changelists that render a column from a related row per result."""

    def test_talk_changelist_resolves_streamings_in_one_query(
        self,
        client: Client,
        admin_user: CustomUser,
    ) -> None:
        """
        Render the "Has Video" column without a Streaming query per row.

        The column calls ``Talk.has_recording``, which falls back to the talk's covering streaming
        whenever the talk carries no ``video_link`` of its own, i.e. every talk between the Pretalx
        import and the YouTube upload.
        """
        event = baker.make(Event, slug="qc", name="QC", year=2099)
        room = baker.make(Room, name="QC Room", event=event)
        start = timezone.now() - timedelta(days=1)
        for offset in range(6):
            baker.make(
                Talk,
                event=event,
                room=room,
                video_link="",
                start_time=start + timedelta(hours=offset),
                duration=timedelta(minutes=30),
            )

        client.force_login(admin_user)
        url = reverse("admin:talks_talk_changelist")
        with assert_no_n_plus_one(exempt=("SAVEPOINT", "django_session", "users_customuser")):
            response = client.get(url)

        assert response.status_code == HTTPStatus.OK

    @pytest.mark.parametrize(
        "url_name",
        [
            "admin:talks_rating_changelist",
            "admin:talks_savedtalk_changelist",
            "admin:talks_question_changelist",
        ],
    )
    def test_talk_column_does_not_query_speakers_per_row(
        self,
        client: Client,
        admin_user: CustomUser,
        url_name: str,
    ) -> None:
        """The talk column prints ``Talk.__str__``, which lists speakers; prefetch them once."""
        event = baker.make(Event, slug="speaker-queries", name="Speaker queries", year=2099)
        for offset in range(6):
            talk = baker.make(Talk, event=event, title=f"Talk {offset}")
            talk.speakers.add(baker.make(Speaker, name=f"Speaker {offset}"))
            voter = baker.make(CustomUser, email=f"voter{offset}@example.com")
            baker.make(Rating, talk=talk, user=voter, score=4)
            baker.make(SavedTalk, talk=talk, user=voter)
            baker.make(Question, talk=talk, user=voter, content=f"Question {offset}")

        client.force_login(admin_user)
        with assert_no_n_plus_one(exempt=("SAVEPOINT", "django_session", "users_customuser")):
            response = client.get(reverse(url_name))

        assert response.status_code == HTTPStatus.OK

    @pytest.mark.parametrize(
        "url_name", ["admin:talks_room_changelist", "admin:talks_speaker_changelist"]
    )
    def test_count_columns_do_not_query_per_row(
        self,
        client: Client,
        admin_user: CustomUser,
        url_name: str,
    ) -> None:
        """The count columns read the annotation instead of counting again for each row."""
        event = baker.make(Event, slug="counts", name="Counts", year=2099)
        for offset in range(6):
            baker.make(Room, event=event, name=f"Room {offset}")
            baker.make(Speaker, name=f"Speaker {offset}")

        client.force_login(admin_user)
        with assert_no_n_plus_one(exempt=("SAVEPOINT", "django_session", "users_customuser")):
            response = client.get(reverse(url_name))

        assert response.status_code == HTTPStatus.OK

    @pytest.mark.parametrize("model", [Rating, Question, QuestionVote, Answer])
    def test_forms_do_not_list_every_related_row(
        self,
        client: Client,
        admin_user: CustomUser,
        model: type[Model],
    ) -> None:
        """The pickers for talk, question and user load their choices while typing."""
        baker.make(Talk, title="Unrelated talk")
        baker.make(Question, content="Unrelated question")
        baker.make(CustomUser, email="unrelated@example.com")

        client.force_login(admin_user)
        response = client.get(reverse(f"admin:talks_{model._meta.model_name}_add"))

        assert response.status_code == HTTPStatus.OK
        assert "unrelated" not in response.content.decode().lower()

    def test_question_changelist_filter_does_not_scale_with_talks(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """
        Keep the Q&A sidebar filters bounded by events, not by the number of talks.

        Filtering on ``talk__title`` made Django render an AllValuesFieldListFilter: one sidebar
        link per distinct title, which for a conference is hundreds of links nobody scrolls through.
        The event is the division a moderator triages by, and there is one of those per conference.
        """
        event = baker.make(Event, slug="qc3", name="QC3", year=2099)
        for offset in range(8):
            talk = baker.make(Talk, event=event, title=f"Distinct title {offset}")
            baker.make(Question, talk=talk, content=f"Question {offset}")

        model_admin = QuestionAdmin(Question, site)
        request = rf.get("/")
        request.user = admin_user
        changelist = model_admin.get_changelist_instance(request)

        title_choices = [
            choice
            for spec in changelist.get_filters(request)[0]
            for choice in spec.choices(changelist)
            if "Distinct title" in str(choice.get("display", ""))
        ]
        assert title_choices == [], "the sidebar must not list one entry per talk title"

    def test_pending_change_changelist_joins_event_and_talk(
        self,
        client: Client,
        admin_user: CustomUser,
    ) -> None:
        """Render the event column and the summary without a query per row."""
        event = baker.make(Event, slug="qc2", name="QC2", year=2099)
        for offset in range(6):
            talk = baker.make(Talk, event=event, title=f"Talk {offset}")
            PendingPretalxChange.objects.create(
                event=event,
                pretalx_code=f"CODE{offset}",
                kind=PendingPretalxChange.Kind.UPDATE,
                talk=talk,
                field_diffs={"title": {"old": "a", "new": "b"}},
                speaker_diffs={"added": [], "removed": []},
                pretalx_payload={},
            )

        client.force_login(admin_user)
        url = reverse("admin:talks_pendingpretalxchange_changelist")
        with assert_no_n_plus_one(exempt=("SAVEPOINT", "django_session", "users_customuser")):
            response = client.get(url)

        assert response.status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestTalkImageLock:
    """An image uploaded in the admin is locked, so the importer leaves it alone."""

    @pytest.mark.parametrize(("changed", "locked"), [(["image"], True), (["title"], False)])
    def test_upload_sets_the_lock(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
        changed: list[str],
        locked: bool,  # noqa: FBT001
    ) -> None:
        """Only a change to the image field locks it; editing other fields does not."""
        talk = baker.make(Talk, image="talk_images/hand-picked.jpg")
        form = Mock(changed_data=changed)
        request = rf.post("/")
        request.user = admin_user

        TalkAdmin(Talk, site).save_model(request, talk, form, change=True)

        talk.refresh_from_db()
        assert talk.image_locked is locked

    @pytest.mark.parametrize(
        ("image", "was_locked", "changed", "locked"),
        [
            # The Clear checkbox: the importer may build a card again.
            ("", True, ["image"], False),
            # The admin cleared the lock box while uploading: their choice stands.
            ("talk_images/new.jpg", True, ["image", "image_locked"], False),
            # The admin ticked the lock while clearing: their choice stands.
            ("", False, ["image", "image_locked"], True),
        ],
        ids=["clear-unlocks", "explicit-unlock-on-upload", "explicit-lock-on-clear"],
    )
    def test_clearing_and_explicit_choices(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
        image: str,
        was_locked: bool,  # noqa: FBT001
        changed: list[str],
        locked: bool,  # noqa: FBT001
    ) -> None:
        """Clearing the image unlocks it, unless the admin set the lock box in the same save."""
        talk = baker.make(Talk, image=image, image_locked=was_locked)
        if "image_locked" in changed:
            # The form has already applied the admin's lock choice to the instance.
            talk.image_locked = locked
        form = Mock(changed_data=changed)
        request = rf.post("/")
        request.user = admin_user

        TalkAdmin(Talk, site).save_model(request, talk, form, change=True)

        talk.refresh_from_db()
        assert talk.image_locked is locked


@pytest.mark.django_db
class TestActionsAskForTheChangePermission:
    """Django offers an action without a permission to everybody who may open the list."""

    @pytest.fixture
    def question(self) -> Question:
        """Return a question that waits for a moderator."""
        return baker.make(Question, status=Question.Status.PENDING, user=baker.make(CustomUser))

    @staticmethod
    def _approve(client: Client, question: Question) -> None:
        client.post(
            reverse("admin:talks_question_changelist"),
            {"action": "approve_questions", "_selected_action": [question.pk]},
        )
        question.refresh_from_db()

    def test_who_may_only_look_cannot_approve(self, client: Client, question: Question) -> None:
        """The view permission opens the list, and that is all it does."""
        viewer = CustomUser.objects.create_user(email="viewer@example.com", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_question"))
        client.force_login(viewer)
        self._approve(client, question)
        assert question.status == Question.Status.PENDING

    def test_an_approval_is_recorded(
        self, client: Client, admin_user: CustomUser, question: Question
    ) -> None:
        """The admin history says who approved the question."""
        client.force_login(admin_user)
        self._approve(client, question)
        assert question.status == Question.Status.APPROVED
        entry = LogEntry.objects.get()
        assert (entry.user, entry.object_id) == (admin_user, str(question.pk))

    def test_an_edit_after_the_page_was_opened_is_not_approved(
        self, client: Client, admin_user: CustomUser, question: Question
    ) -> None:
        """Nobody has read the new text yet, whether the action runs in the list or on the form."""
        client.force_login(admin_user)
        changelist = reverse("admin:talks_question_changelist")
        shown_at = re.search(
            r'name="shown_at" value="([0-9.]+)"', client.get(changelist).content.decode()
        )
        assert shown_at is not None
        question.content = "Something else"
        question.save()

        data = {"action": "approve_questions", "_selected_action": [question.pk]}
        response = client.post(changelist, {**data, "shown_at": shown_at[1]}, follow=True)
        question.refresh_from_db()
        assert question.status == Question.Status.PENDING
        assert "changed since you opened this page" in response.content.decode()

        client.post(changelist, {**data, "shown_at": time.time()})
        question.refresh_from_db()
        assert question.status == Question.Status.APPROVED

    def test_the_form_of_one_question_sends_the_time_as_well(
        self, client: Client, admin_user: CustomUser, question: Question
    ) -> None:
        """Django gives the fields of that action menu another name."""
        client.force_login(admin_user)
        url = reverse("admin:talks_question_change", args=[question.pk])
        names = re.findall(r'name="([^"]*shown_at)"', client.get(url).content.decode())
        assert names == [f"{ActionLocation.CHANGE_FORM.value}-shown_at"]
        prefix = names[0].removesuffix("-shown_at")
        client.post(
            url,
            {
                f"{prefix}-action": "approve_questions",
                "_selected_action": [question.pk],
                names[0]: 0,
            },
        )
        question.refresh_from_db()
        assert question.status == Question.Status.PENDING
