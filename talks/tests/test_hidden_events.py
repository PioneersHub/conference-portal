"""
A talk on a hidden event looks missing in every view that works on one talk.

``accessible_to`` itself is tested in ``test_visibility.py``. These tests show that the views call
it: without them, the filter could be removed from most of them and no test would fail.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.models import Talk, TalkNote
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test import Client


@pytest.fixture
def outsider(client: Client) -> CustomUser:
    """Sign in an account without access to any event."""
    user = baker.make(CustomUser, email="outsider@example.com")
    client.force_login(user)
    return user


@pytest.fixture
def hidden_talk() -> Talk:
    """Return a talk only ticket holders may know about."""
    return baker.make(Talk, title="Secret Talk", event__visibility=Event.Visibility.HIDDEN)


@pytest.mark.django_db
@pytest.mark.usefixtures("outsider")
@pytest.mark.parametrize(
    ("name", "method"),
    [
        ("talk_questions", "get"),
        ("question_create", "post"),
        ("rate_talk", "post"),
        ("delete_rating", "post"),
        ("talk_rating_stats", "get"),
        ("toggle_save_talk", "post"),
    ],
)
def test_an_outsider_gets_404(client: Client, hidden_talk: Talk, name: str, method: str) -> None:
    """A signed-in visitor without access cannot tell the talk from one that does not exist."""
    response = getattr(client, method)(reverse(name, args=[hidden_talk.pk]))
    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.django_db
def test_the_notes_export_leaves_out_a_talk_without_access(
    client: Client, outsider: CustomUser, hidden_talk: Talk
) -> None:
    """Someone whose access to the event ended does not learn its new title from the export."""
    baker.make(TalkNote, user=outsider, talk=hidden_talk, content="My note")
    response = client.get(reverse("export_notes_markdown"))
    assert response.status_code == HTTPStatus.OK
    assert "Secret Talk" not in response.content.decode()
