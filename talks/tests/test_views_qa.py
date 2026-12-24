"""Tests for Q&A views (QuestionListView, voting, moderation)."""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.test import RequestFactory
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.models import Talk
from talks.models_qa import CONTENT_MAX_LENGTH, Question, QuestionVote
from talks.views_qa import _get_status_filter
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from django.test.client import Client


@pytest.fixture
def event() -> Event:
    """Return the event the test talk and users share (talks are event-scoped)."""
    return Event.objects.create(slug="qa", name="QA", year=2099)


@pytest.fixture
def user(event: Event) -> CustomUser:
    """Create a regular user with access to the test event."""
    user = baker.make(CustomUser, email="user@example.com")
    user.events.add(event)
    return user


@pytest.fixture
def staff_user(event: Event) -> CustomUser:
    """Create a staff user with access to the test event."""
    user = baker.make(CustomUser, email="staff@example.com")
    user.events.add(event)
    user.moderated_events.add(event)
    return user


@pytest.fixture
def talk(event: Event) -> Talk:
    """Create a talk in the test event."""
    return baker.make(Talk, title="Test Talk", event=event)


@pytest.fixture
def question(talk: Talk, user: CustomUser) -> Question:
    """Create a question for testing."""
    return baker.make(Question, talk=talk, user=user, content="What is Python?")


@pytest.mark.django_db
class TestQuestionListView:
    """Tests for QuestionListView."""

    def test_authenticated_user_can_view_questions(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """Authenticated users can view the question list."""
        client.force_login(user)
        url = reverse("talk_questions", args=[talk.pk])
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        assert "Questions for" in response.content.decode()

    def test_unauthenticated_user_redirected(
        self,
        client: Client,
        talk: Talk,
    ) -> None:
        """Unauthenticated users are redirected to login."""
        url = reverse("talk_questions", args=[talk.pk])
        response = client.get(url)
        assert response.status_code == HTTPStatus.FOUND
        assert "login" in response.headers.get("Location", "")

    def test_htmx_request_returns_fragment(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """HTMX requests return only the question list fragment."""
        client.force_login(user)
        url = reverse("talk_questions", args=[talk.pk])
        response = client.get(url, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        # Fragment should not contain full HTML structure
        content = response.content.decode()
        assert "<html>" not in content.lower()

    def test_question_list_has_auto_refresh_polling(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """The question list includes HTMX polling attributes for auto-refresh."""
        client.force_login(user)
        url = reverse("talk_questions", args=[talk.pk])
        response = client.get(url)
        content = response.content.decode()
        assert 'hx-trigger="every 10s, poll-now"' in content
        assert "data-poll-when-visible" in content
        assert "data-poll-pause-while-editing" in content
        assert 'hx-swap="outerMorph"' in content
        # The poll gets the fragment, which is the list itself, so nothing needs selecting.
        assert "hx-select" not in content

    def test_submit_indicator_relies_on_htmx_class_not_inline_display_none(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """HTMX 4 toggles indicator opacity/visibility, so inline display:none would hide it."""
        client.force_login(user)
        response = client.get(reverse("talk_questions", args=[talk.pk]))
        content = response.content.decode()
        marker = 'id="question-submit-indicator"'
        assert marker in content
        span_tag = content[content.index(marker) :].split(">", maxsplit=1)[0]
        assert "htmx-indicator" in span_tag
        assert "display:none" not in span_tag.replace(" ", "").lower()

    def test_vote_button_has_accessible_label_and_delete_requires_confirmation(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
        question: Question,
    ) -> None:
        """Vote button carries an aria-label and 44px size; author Delete carries hx-confirm."""
        client.force_login(user)
        html = client.get(reverse("talk_questions", args=[talk.pk])).content.decode()
        assert 'aria-label="Upvote question"' in html
        assert "w-11 h-11" in html
        assert 'hx-disable="this"' in html
        assert 'id="network-toast"' in html
        assert 'hx-confirm="Delete this question?"' in html

    def test_htmx_history_restore_returns_the_full_page(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """
        A history restore gets the whole page, because htmx 4 swaps it into the body.

        It still carries ``HX-Request``, so a view that looked only at that header would answer with
        the fragment and the restored page would lose its header and navigation.
        """
        client.force_login(user)
        url = reverse("talk_questions", args=[talk.pk])
        response = client.get(
            url,
            headers={
                "HX-Request": "true",
                "HX-Request-Type": "full",
                "HX-History-Restore-Request": "true",
            },
        )
        assert response.status_code == HTTPStatus.OK
        assert "<html" in response.content.decode().lower()

    def test_question_list_polling_preserves_status_filter(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """The polling URL includes the active status filter."""
        client.force_login(user)
        url = reverse("talk_questions", args=[talk.pk]) + "?status_filter=approved"
        response = client.get(url)
        content = response.content.decode()
        assert "status_filter=approved" in content

    def test_question_list_no_n_plus_one(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """Many questions must not trigger a per-row query for user or vote count."""
        for i in range(8):
            asker = baker.make(CustomUser, email=f"asker{i}@example.com")
            baker.make(Question, talk=talk, user=asker, content=f"Q{i}")

        client.force_login(user)
        with assert_no_n_plus_one():
            response = client.get(reverse("talk_questions", args=[talk.pk]))
        assert response.status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestQuestionVoting:
    """Tests for question voting functionality."""

    def test_vote_creates_vote(
        self,
        client: Client,
        user: CustomUser,
        question: Question,
    ) -> None:
        """Voting on a question creates a QuestionVote."""
        client.force_login(user)
        # First, clear any auto-created vote from question fixture
        QuestionVote.objects.filter(question=question, user=user).delete()

        url = reverse("question_vote", args=[question.pk])
        response = client.post(url, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        assert QuestionVote.objects.filter(question=question, user=user).exists()

    def test_vote_toggle_removes_vote(
        self,
        client: Client,
        user: CustomUser,
        question: Question,
    ) -> None:
        """Voting again on an already-voted question removes the vote."""
        client.force_login(user)
        # Ensure vote exists
        QuestionVote.objects.get_or_create(question=question, user=user)

        url = reverse("question_vote", args=[question.pk])
        response = client.post(url, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        assert not QuestionVote.objects.filter(question=question, user=user).exists()

    def test_unauthenticated_user_cannot_vote(
        self,
        client: Client,
        question: Question,
    ) -> None:
        """Unauthenticated users cannot vote."""
        url = reverse("question_vote", args=[question.pk])
        response = client.post(url)
        assert response.status_code == HTTPStatus.FOUND


@pytest.mark.django_db
class TestQuestionModeration:
    """Tests for question moderation actions."""

    def test_moderator_can_reject_question(
        self,
        client: Client,
        staff_user: CustomUser,
        question: Question,
    ) -> None:
        """Staff users can reject questions."""
        client.force_login(staff_user)
        url = reverse("question_reject", args=[question.pk])
        response = client.post(url, {"seen": question.content_digest}, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        question.refresh_from_db()
        assert question.status == Question.Status.REJECTED

    def test_regular_user_cannot_reject_question(
        self,
        client: Client,
        question: Question,
    ) -> None:
        """Regular users cannot reject questions."""
        # Create another user who doesn't own the question
        other_user: CustomUser = baker.make(CustomUser, email="other@example.com")
        client.force_login(other_user)
        url = reverse("question_reject", args=[question.pk])
        response = client.post(url)
        assert response.status_code == HTTPStatus.FORBIDDEN

    def test_moderator_can_mark_answered(
        self,
        client: Client,
        staff_user: CustomUser,
        question: Question,
    ) -> None:
        """Staff users can mark questions as answered."""
        client.force_login(staff_user)
        url = reverse("question_mark_answered", args=[question.pk])
        response = client.post(url, {"seen": question.content_digest}, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        question.refresh_from_db()
        assert question.status == Question.Status.ANSWERED

    def test_moderator_can_approve_question(
        self,
        client: Client,
        staff_user: CustomUser,
        question: Question,
    ) -> None:
        """Staff users can approve rejected questions."""
        question.status = Question.Status.REJECTED
        question.save()
        client.force_login(staff_user)
        url = reverse("question_approve", args=[question.pk])
        response = client.post(url, {"seen": question.content_digest}, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        question.refresh_from_db()
        assert question.status == Question.Status.APPROVED

    def test_mark_answered_preserves_status_filter(
        self,
        client: Client,
        staff_user: CustomUser,
        question: Question,
    ) -> None:
        """Marking a question as answered keeps the active status filter."""
        client.force_login(staff_user)
        url = reverse("question_mark_answered", args=[question.pk])
        response = client.post(
            url,
            {"status_filter": "approved", "seen": question.content_digest},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        # The returned fragment should have "approved" selected in the filter dropdown
        assert 'value="approved"' in content
        assert "selected" in content.split('value="approved"')[1].split(">")[0]

    def test_reject_preserves_status_filter(
        self,
        client: Client,
        staff_user: CustomUser,
        question: Question,
    ) -> None:
        """Rejecting a question keeps the active status filter."""
        client.force_login(staff_user)
        url = reverse("question_reject", args=[question.pk])
        response = client.post(
            url,
            {"status_filter": "approved", "seen": question.content_digest},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert 'value="approved"' in content
        assert "selected" in content.split('value="approved"')[1].split(">")[0]


@pytest.mark.django_db
class TestQuestionCreate:
    """Tests for creating questions."""

    def test_authenticated_user_can_create_question(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """Authenticated users can create questions."""
        client.force_login(user)
        url = reverse("question_create", args=[talk.pk])
        response = client.post(
            url,
            {"content": "How do I use HTMX?"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.OK
        assert Question.objects.filter(talk=talk, content="How do I use HTMX?").exists()
        html = response.content.decode()
        assert 'id="question-list-container" hx-swap-oob="innerHTML"' in html
        assert "How do I use HTMX?" in html
        assert 'hx-trigger="load"' not in html

    def test_question_auto_votes_for_author(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """Creating a question automatically adds the author's vote."""
        client.force_login(user)
        url = reverse("question_create", args=[talk.pk])
        client.post(
            url,
            {"content": "What is Django?"},
            HTTP_HX_REQUEST="true",
        )
        question = Question.objects.get(talk=talk, content="What is Django?")
        assert QuestionVote.objects.filter(question=question, user=user).exists()

    def test_over_length_question_is_rejected(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """A question longer than CONTENT_MAX_LENGTH is rejected, not stored (abuse guard)."""
        client.force_login(user)
        url = reverse("question_create", args=[talk.pk])
        response = client.post(
            url,
            {"content": "x" * (CONTENT_MAX_LENGTH + 1)},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert not Question.objects.filter(talk=talk).exists()


@pytest.mark.django_db
class TestQuestionDelete:
    """Tests for deleting questions."""

    def test_owner_can_delete_question(
        self,
        client: Client,
        user: CustomUser,
        question: Question,
    ) -> None:
        """Question owners can delete their questions."""
        client.force_login(user)
        url = reverse("question_delete", args=[question.pk])
        response = client.post(url, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        assert not Question.objects.filter(pk=question.pk).exists()

    def test_non_owner_cannot_delete_question(
        self,
        client: Client,
        question: Question,
        event: Event,
    ) -> None:
        """A non-owner who can see the talk still can't delete someone else's question."""
        other_user: CustomUser = baker.make(CustomUser, email="other@example.com")
        other_user.events.add(event)
        client.force_login(other_user)
        url = reverse("question_delete", args=[question.pk])
        response = client.post(url)
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert Question.objects.filter(pk=question.pk).exists()

    @pytest.mark.parametrize("status", [Question.Status.PENDING, Question.Status.REJECTED])
    def test_someone_elses_hidden_question_is_not_found(
        self,
        client: Client,
        question: Question,
        event: Event,
        status: str,
    ) -> None:
        """A held or rejected question of another user answers 404, as a missing id does."""
        question.status = status
        question.save(update_fields=["status"])
        other_user: CustomUser = baker.make(CustomUser, email="other@example.com")
        other_user.events.add(event)
        client.force_login(other_user)

        response = client.post(reverse("question_delete", args=[question.pk]))

        assert response.status_code == HTTPStatus.NOT_FOUND
        assert Question.objects.filter(pk=question.pk).exists()

    def test_owner_can_delete_own_held_question(
        self,
        client: Client,
        user: CustomUser,
        question: Question,
    ) -> None:
        """The author still sees, and may delete, a question that waits for a moderator."""
        question.status = Question.Status.PENDING
        question.save(update_fields=["status"])
        client.force_login(user)

        response = client.post(
            reverse("question_delete", args=[question.pk]), HTTP_HX_REQUEST="true"
        )

        assert response.status_code == HTTPStatus.OK
        assert not Question.objects.filter(pk=question.pk).exists()

    @pytest.mark.parametrize("status", [Question.Status.ANSWERED, Question.Status.REJECTED])
    def test_owner_cannot_delete_a_settled_question(
        self,
        client: Client,
        user: CustomUser,
        question: Question,
        status: str,
    ) -> None:
        """An answered or rejected question stays: deleting it would leave a gap in the session."""
        question.status = status
        question.save(update_fields=["status"])
        client.force_login(user)
        url = reverse("question_delete", args=[question.pk])

        response = client.post(url, HTTP_HX_REQUEST="true")
        page = client.get(reverse("talk_questions", args=[question.talk_id]))

        assert response.status_code == HTTPStatus.CONFLICT
        assert Question.objects.filter(pk=question.pk).exists()
        assert url not in page.content.decode()

    def test_owner_cannot_delete_after_the_qa_closes(
        self,
        client: Client,
        user: CustomUser,
        question: Question,
        event: Event,
    ) -> None:
        """Once the Q&A is closed, the author's questions are frozen, as for editing."""
        event.qa_mode = Event.QAMode.FROZEN
        event.save(update_fields=["qa_mode"])
        client.force_login(user)

        response = client.post(
            reverse("question_delete", args=[question.pk]), HTTP_HX_REQUEST="true"
        )

        assert response.status_code == HTTPStatus.CONFLICT
        assert Question.objects.filter(pk=question.pk).exists()

    def test_moderator_can_delete_a_settled_question(
        self,
        client: Client,
        staff_user: CustomUser,
        question: Question,
    ) -> None:
        """The freeze binds authors only: deleting an answered question is moderation."""
        question.status = Question.Status.ANSWERED
        question.save(update_fields=["status"])
        client.force_login(staff_user)

        response = client.post(
            reverse("question_delete", args=[question.pk]), HTTP_HX_REQUEST="true"
        )

        assert response.status_code == HTTPStatus.OK
        assert not Question.objects.filter(pk=question.pk).exists()

    def test_moderator_can_delete_any_question(
        self,
        client: Client,
        staff_user: CustomUser,
        question: Question,
    ) -> None:
        """Staff users can delete any question."""
        client.force_login(staff_user)
        url = reverse("question_delete", args=[question.pk])
        response = client.post(url, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        assert not Question.objects.filter(pk=question.pk).exists()


def test_get_status_filter_rejects_unknown_values() -> None:
    """An unknown status_filter collapses to 'all' so it can't be reflected into templates."""
    factory = RequestFactory()
    assert _get_status_filter(factory.get("/", {"status_filter": '"><script>'})) == "all"
    assert _get_status_filter(factory.get("/", {"status_filter": "rejected"})) == "rejected"


@pytest.mark.django_db
class TestQuestionEditAccess:
    """The edit endpoint must respect event access, not just ownership."""

    def test_owner_without_event_access_gets_404(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """A user who owns a question but lost access to its talk's event cannot edit it."""
        # ``user`` belongs to the shared ``event`` fixture, not to this one.
        other_event = Event.objects.create(slug="other", name="Other", year=2099)
        other_talk = baker.make(Talk, title="Inaccessible", event=other_event)
        question = baker.make(Question, talk=other_talk, user=user, content="mine")

        client.force_login(user)
        url = reverse("question_edit", args=[question.pk])

        assert client.get(url).status_code == HTTPStatus.NOT_FOUND
        assert client.post(url, {"content": "edited"}).status_code == HTTPStatus.NOT_FOUND
        question.refresh_from_db()
        assert question.content == "mine"  # unchanged

    def test_owner_with_event_access_can_edit(
        self,
        client: Client,
        user: CustomUser,
        question: Question,
    ) -> None:
        """The normal path still works: an owner with access reaches the edit form."""
        client.force_login(user)
        url = reverse("question_edit", args=[question.pk])
        assert client.get(url).status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestQaMessages:
    """Confirmations reach full-page requests only, styled by level."""

    def test_htmx_moderation_leaves_no_message_behind(
        self,
        client: Client,
        staff_user: CustomUser,
        question: Question,
        talk: Talk,
    ) -> None:
        """An HTMX approve answers with a fragment; nothing piles up for the next page load."""
        question.status = Question.Status.PENDING
        question.save(update_fields=["status"])
        client.force_login(staff_user)

        response = client.post(
            reverse("question_approve", args=[question.pk]),
            {"seen": question.content_digest},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.OK
        page = client.get(reverse("talk_questions", args=[talk.pk]))

        assert list(page.context["messages"]) == []

    def test_full_page_confirmation_is_not_styled_as_an_error(
        self,
        client: Client,
        user: CustomUser,
        question: Question,
    ) -> None:
        """Without JavaScript, the delete confirmation shows as a success, not a red alert."""
        client.force_login(user)

        page = client.post(reverse("question_delete", args=[question.pk]), follow=True)
        content = page.content.decode()

        assert "Your question has been deleted." in content
        assert 'class="alert-success' in content
        assert 'class="alert-error' not in content
