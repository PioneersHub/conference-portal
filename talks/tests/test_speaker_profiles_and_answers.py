"""
Tests for speaker profiles, Slido links, and official Q&A answers on the talk page.

Covers rendering and XSS sanitization of speaker biographies, avatars, and pronouns, rendering of
``talk.get_slido_link()`` on ``talk_detail.html``, and the moderator/speaker official answer flow.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.models import Room, Speaker, Talk
from talks.models_qa import Answer, Question, QuestionVote
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test.client import Client


@pytest.fixture
def public_event() -> Event:
    """Return a public event with Q&A open."""
    return Event.objects.create(
        name="PyCon 2026",
        slug="pycon-2026",
        year=2026,
        visibility=Event.Visibility.PUBLIC,
        qa_mode=Event.QAMode.OPEN,
    )


@pytest.fixture
def attendee(public_event: Event) -> CustomUser:
    """Return an ordinary logged-in attendee for the event."""
    user = baker.make(CustomUser, email="attendee@example.com", display_name="Alex Attendee")
    user.events.add(public_event)
    return user


@pytest.fixture
def moderator(public_event: Event) -> CustomUser:
    """Return an event-scoped Q&A moderator."""
    user = baker.make(CustomUser, email="mod@example.com", display_name="Morgan Mod")
    user.events.add(public_event)
    user.moderated_events.add(public_event)
    return user


@pytest.fixture
def speaker_user(public_event: Event) -> CustomUser:
    """Return a non-moderator user linked to a speaker profile."""
    user = baker.make(CustomUser, email="speaker@example.com", display_name="Sam Speaker")
    user.events.add(public_event)
    return user


@pytest.mark.django_db
class TestSpeakerProfilesOnTalkDetail:
    """Speaker avatar, pronouns, and sanitized Markdown biography render on talk_detail."""

    def test_renders_avatar_pronouns_and_sanitized_biography(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """Biography Markdown is rendered and dangerous tags are stripped by nh3."""
        speaker = Speaker.objects.create(
            name="Ada Lovelace",
            pretalx_id="ADA001",
            pronouns="she/her",
            avatar="https://pretalx.com/media/avatars/ada.png",
            biography="Writes **engines** <script>alert('xss')</script> and [notes](https://example.com).",
        )
        talk = baker.make(Talk, event=public_event, title="Analytical Engines")
        talk.speakers.add(speaker)

        response = client.get(reverse("talk_detail", kwargs={"pk": talk.pk}))
        html = response.content.decode()

        assert response.status_code == HTTPStatus.OK
        assert "Ada Lovelace" in html
        assert "she/her" in html
        assert "https://pretalx.com/media/avatars/ada.png" in html
        assert "<strong>engines</strong>" in html
        assert '<a href="https://example.com"' in html
        assert "<script>" not in html

    def test_omits_speaker_section_when_no_profile_fields_are_set(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """A speaker with only a name does not add a redundant profile section."""
        speaker = Speaker.objects.create(name="Plain Speaker", pretalx_id="PLAIN1")
        talk = baker.make(Talk, event=public_event, title="Minimal Talk")
        talk.speakers.add(speaker)

        response = client.get(reverse("talk_detail", kwargs={"pk": talk.pk}))
        assert 'id="speakers-heading"' not in response.content.decode()


@pytest.mark.django_db
class TestSlidoLinkOnTalkDetail:
    """Talk detail shows the Slido link from the talk or its room."""

    def test_renders_slido_button_from_room_fallback(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """A room's slido_link surfaces on talk_detail when the talk has none of its own."""
        room = Room.objects.create(
            event=public_event,
            name="Main Hall",
            slido_link="https://app.sli.do/event/room123",
        )
        talk = baker.make(Talk, event=public_event, room=room, slido_link="")

        response = client.get(reverse("talk_detail", kwargs={"pk": talk.pk}))
        html = response.content.decode()

        assert "https://app.sli.do/event/room123" in html
        assert "Slido" in html

    def test_hides_slido_button_when_unset(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """No Slido button appears when neither talk nor room has a Slido link."""
        room = Room.objects.create(event=public_event, name="Quiet Room", slido_link="")
        talk = baker.make(Talk, event=public_event, room=room, slido_link="")

        response = client.get(reverse("talk_detail", kwargs={"pk": talk.pk}))
        assert "Slido" not in response.content.decode()


@pytest.mark.django_db
class TestOfficialAnswersFlow:
    """Moderators and linked speakers can post official answers; attendees see them safely."""

    def test_official_answer_renders_on_talk_detail_for_authenticated_user(
        self,
        client: Client,
        public_event: Event,
        attendee: CustomUser,
        moderator: CustomUser,
    ) -> None:
        """Official answers appear sanitized on talk_detail; non-official ones stay off it."""
        talk = baker.make(Talk, event=public_event, title="Async Patterns")
        question = Question.objects.create(
            talk=talk,
            user=attendee,
            content="Where are the slides?",
            status=Question.Status.APPROVED,
        )
        Answer.objects.create(
            question=question,
            user=moderator,
            content="See [slides](https://example.com/slides) <script>bad()</script>",
            is_official=True,
        )
        Answer.objects.create(
            question=question,
            user=attendee,
            content="Unofficial reply should not show in official section",
            is_official=False,
        )

        # Anonymous visitor does not see Q&A content on talk_detail.
        anon_html = client.get(reverse("talk_detail", kwargs={"pk": talk.pk})).content.decode()
        assert "Where are the slides?" not in anon_html

        # Authenticated attendee sees the sanitized official answer, not the unofficial one or form.
        client.force_login(attendee)
        html = client.get(reverse("talk_detail", kwargs={"pk": talk.pk})).content.decode()
        assert "Where are the slides?" in html
        assert "https://example.com/slides" in html
        assert "<script>" not in html
        assert "Unofficial reply should not show" not in html
        assert "Post official answer" not in html

    def test_two_official_answers_do_not_double_the_votes(
        self,
        client: Client,
        public_event: Event,
        attendee: CustomUser,
        moderator: CustomUser,
    ) -> None:
        """The question is listed once, with its real vote count."""
        talk = baker.make(Talk, event=public_event)
        question = Question.objects.create(
            talk=talk, user=attendee, content="Slides?", status=Question.Status.ANSWERED
        )
        baker.make(QuestionVote, question=question, _quantity=3)
        baker.make(Answer, question=question, user=moderator, is_official=True, _quantity=2)

        client.force_login(attendee)
        response = client.get(reverse("talk_detail", kwargs={"pk": talk.pk}))

        shown = response.context["official_qa_questions"]
        assert [(q.pk, q.vote_count) for q in shown] == [(question.pk, 3)]

    def test_moderator_can_post_official_answer_from_talk_detail(
        self,
        client: Client,
        public_event: Event,
        attendee: CustomUser,
        moderator: CustomUser,
    ) -> None:
        """Posting an official answer marks the question answered and returns to talk_detail."""
        talk = baker.make(Talk, event=public_event, title="Mod Talk")
        question = Question.objects.create(
            talk=talk,
            user=attendee,
            content="Will this work on Python 3.14?",
            status=Question.Status.APPROVED,
        )
        client.force_login(moderator)
        detail_url = reverse("talk_detail", kwargs={"pk": talk.pk})

        # Moderator sees unanswered question and form on talk_detail.
        assert "Post official answer" in client.get(detail_url).content.decode()

        response = client.post(
            reverse("question_answer", kwargs={"question_id": question.pk}),
            {
                "content": "Yes, tested on **3.14**.",
                "next": detail_url,
                "seen": question.content_digest,
            },
        )
        assert response.status_code == HTTPStatus.FOUND
        assert response["Location"] == detail_url

        answer = Answer.objects.get(question=question)
        assert answer.is_official is True
        assert answer.user == moderator
        question.refresh_from_db()
        assert question.status == Question.Status.ANSWERED

    def test_linked_speaker_can_answer_own_talk_only(
        self,
        client: Client,
        public_event: Event,
        attendee: CustomUser,
        speaker_user: CustomUser,
    ) -> None:
        """A speaker linked via Speaker.user can answer their own talk, not another talk."""
        speaker = Speaker.objects.create(
            name="Sam Speaker",
            pretalx_id="SAM001",
            user=speaker_user,
        )
        own_talk = baker.make(Talk, event=public_event, title="Sam's Talk")
        own_talk.speakers.add(speaker)
        other_talk = baker.make(Talk, event=public_event, title="Someone Else's Talk")

        own_q = Question.objects.create(
            talk=own_talk,
            user=attendee,
            content="Own talk question?",
            status=Question.Status.APPROVED,
        )
        other_q = Question.objects.create(
            talk=other_talk,
            user=attendee,
            content="Other talk question?",
            status=Question.Status.APPROVED,
        )

        client.force_login(speaker_user)
        # HTMX post on own talk succeeds and returns updated fragment containing the answer.
        ok = client.post(
            reverse("question_answer", kwargs={"question_id": own_q.pk}),
            {"content": "Speaker reply here!", "seen": own_q.content_digest},
            headers={"HX-Request": "true"},
        )
        assert ok.status_code == HTTPStatus.OK
        assert "Speaker reply here!" in ok.content.decode()

        # Posting on another talk is forbidden.
        forbidden = client.post(
            reverse("question_answer", kwargs={"question_id": other_q.pk}),
            {"content": "Not my talk"},
        )
        assert forbidden.status_code == HTTPStatus.FORBIDDEN

    def test_attendee_cannot_post_official_answer(
        self,
        client: Client,
        public_event: Event,
        attendee: CustomUser,
    ) -> None:
        """An ordinary attendee gets 403 when posting to question_answer."""
        talk = baker.make(Talk, event=public_event)
        question = Question.objects.create(
            talk=talk,
            user=attendee,
            content="Question?",
            status=Question.Status.APPROVED,
        )
        client.force_login(attendee)
        response = client.post(
            reverse("question_answer", kwargs={"question_id": question.pk}),
            {"content": "Trying to answer"},
        )
        assert response.status_code == HTTPStatus.FORBIDDEN

    def test_pending_question_and_blank_answer_and_external_next_are_handled(
        self,
        client: Client,
        public_event: Event,
        attendee: CustomUser,
        moderator: CustomUser,
    ) -> None:
        """Pending questions refuse answers (409), blank bodies fail (422), unsafe next ignored."""
        talk = baker.make(Talk, event=public_event)
        pending_q = Question.objects.create(
            talk=talk,
            user=attendee,
            content="Held question",
            status=Question.Status.PENDING,
        )
        approved_q = Question.objects.create(
            talk=talk,
            user=attendee,
            content="Live question",
            status=Question.Status.APPROVED,
        )
        client.force_login(moderator)

        # Pending question -> 409 on HTMX
        pending_resp = client.post(
            reverse("question_answer", kwargs={"question_id": pending_q.pk}),
            {"content": "Too early", "seen": pending_q.content_digest},
            headers={"HX-Request": "true"},
        )
        assert pending_resp.status_code == HTTPStatus.CONFLICT
        assert "Only published questions can receive" in pending_resp.content.decode()

        # Blank content -> 422 on HTMX
        blank_resp = client.post(
            reverse("question_answer", kwargs={"question_id": approved_q.pk}),
            {"content": "   "},
            headers={"HX-Request": "true"},
        )
        assert blank_resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

        # Unsafe external next URL is ignored, falling back to talk_questions.
        redirect_resp = client.post(
            reverse("question_answer", kwargs={"question_id": approved_q.pk}),
            {
                "content": "Good answer",
                "next": "https://evil.example.com/phish",
                "seen": approved_q.content_digest,
            },
        )
        assert redirect_resp.status_code == HTTPStatus.FOUND
        assert redirect_resp["Location"] == reverse("talk_questions", kwargs={"talk_id": talk.pk})

    def test_answer_display_name_fallback(self, public_event: Event) -> None:
        """An answer with user=None falls back cleanly to Organizer."""
        talk = baker.make(Talk, event=public_event)
        question = Question.objects.create(talk=talk, content="Q?", status=Question.Status.APPROVED)
        answer = Answer.objects.create(question=question, user=None, content="A", is_official=True)
        assert str(answer.display_name) == "Organizer"
