"""
Tests for a question that its author and a moderator change at the same time.

They need PostgreSQL, because SQLite ignores row locks.
"""

import threading
from http import HTTPStatus

import pytest
from django.db import connection
from django.test import Client
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks import views_qa
from talks.models import Talk
from talks.models_qa import Question
from users.models import CustomUser


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route", ["question_reject", "question_delete"])
def test_an_edit_does_not_undo_a_moderator(
    monkeypatch: pytest.MonkeyPatch, client: Client, route: str
) -> None:
    """Whoever comes second either waits for the other, or finds the question changed."""
    if not connection.features.has_select_for_update:
        pytest.skip("SQLite has no row locks")
    event = baker.make(Event, visibility=Event.Visibility.PUBLIC)
    author, moderator = (baker.make(CustomUser, email=f"{name}@example.com") for name in "am")
    moderator.moderated_events.add(event)
    question = baker.make(Question, talk=baker.make(Talk, event=event), user=author)
    other = Client(headers={"HX-Request": "true"})
    other.force_login(moderator)
    codes: list[int] = []

    def decide() -> None:
        url = reverse(route, args=[question.pk])
        codes.append(other.post(url, {"seen": question.content_digest}).status_code)
        connection.close()

    thread = threading.Thread(target=decide)

    def decide_meanwhile(_text: str) -> str:
        """
        Run between load and save.

        The join times out when the edit holds the row lock.
        """
        thread.start()
        thread.join(1)
        return ""

    monkeypatch.setattr(views_qa, "spam_flag_reason", decide_meanwhile)
    client.force_login(author)
    client.post(reverse("question_edit", args=[question.pk]), {"content": "New"})
    thread.join()

    left = list(Question.objects.filter(pk=question.pk).values_list("status", flat=True))
    assert codes == [HTTPStatus.CONFLICT] or left in ([], ["rejected"])
