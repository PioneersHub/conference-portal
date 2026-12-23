"""
The contract for which URLs are reachable without logging in.

This is a policy test rather than a behaviour test: it exists so that opening a URL to anonymous
visitors has to be a deliberate edit here as well as in ``talks/urls.py``. Q&A and ratings are
checked against a *public* event on purpose, because "public event" must not imply "public Q&A" -
moderating is volunteer work, and that is the whole reason those stay closed.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.models import OpenSpaceSession, Room, Speaker, Talk
from talks.models_qa import Question
from talks.models_rating import AttendeeCalendarToken
from talks.views_ical import sign_saved_calendar_token
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test import Client


# (url name, kwargs needing the talk pk, http method). Everything here must redirect an
# anonymous visitor to the login page even when the event is fully public.
CLOSED_ENDPOINTS = [
    ("talk_questions", "talk", "get"),
    ("question_create", "talk", "post"),
    ("question_redirect", "talk", "get"),
    ("question_vote", "question", "post"),
    ("question_edit", "question", "post"),
    ("question_delete", "question", "post"),
    ("question_reject", "question", "post"),
    ("question_approve", "question", "post"),
    ("question_mark_answered", "question", "post"),
    ("question_answer", "question", "post"),
    ("rate_talk", "talk", "post"),
    ("delete_rating", "talk", "post"),
    ("talk_rating_stats", "talk", "get"),
    ("toggle_save_talk", "talk", "post"),
    ("toggle_going", "talk", "post"),
    ("save_talk_note", "talk", "post"),
    ("export_notes_markdown", "none", "get"),
    ("merge_saved_talks", "none", "post"),
    ("saved_talks_ical", "none", "get"),
    ("saved_talks_feed_rotate", "none", "post"),
    ("saved_talks_feed_revoke", "none", "post"),
    ("open_spaces_board", "none", "get"),
    ("open_space_create", "none", "post"),
    ("open_space_toggle_interest", "open_space", "post"),
    ("open_space_cancel", "open_space", "post"),
    ("chair_grid", "none", "get"),
]

# Read-only browsing, reachable without an account. Each one scopes its own contents, so the
# check here is only that the door is open; the leak tests live in test_anonymous_access.py.
OPEN_ENDPOINTS = [
    ("talk_list", "none"),
    ("schedule", "none"),
    ("kiosk", "none"),
    ("kiosk_room", "room"),
    ("speaker_list", "none"),
    ("speaker_detail", "speaker"),
    ("upcoming_talks", "none"),
    ("dashboard_stats", "none"),
    ("talk_detail", "pk"),
    ("talk_ical", "pk"),
    ("talk_qr", "pk"),
    ("talk_questions_qr", "pk"),
    ("saved_talks_feed", "signed_token"),
    # Answers with a redirect to the talk rather than a body, so the assertion below checks
    # where it sends the visitor rather than the status alone.
    ("talk_redirect", "talk"),
]


@pytest.fixture
def public_talk() -> Talk:
    """Return a talk on a fully public event, the hardest case for the closed endpoints."""
    event = Event.objects.create(
        name="Public Event",
        slug="public-event",
        visibility=Event.Visibility.PUBLIC,
    )
    room = baker.make(Room, name="Public Room", event=event)
    talk = baker.make(
        Talk,
        event=event,
        room=room,
        title="A public talk",
        start_time=timezone.now(),
    )
    speaker = baker.make(Speaker, name="Ada Lovelace", pretalx_id="ADA1")
    talk.speakers.add(speaker)
    return talk


@pytest.mark.django_db
@pytest.mark.parametrize(("url_name", "kwarg_kind", "method"), CLOSED_ENDPOINTS)
def test_endpoint_stays_closed_to_anonymous(
    client: Client,
    public_talk: Talk,
    url_name: str,
    kwarg_kind: str,
    method: str,
) -> None:
    """Every non-browsing endpoint redirects anonymous visitors, even on a public event."""
    if kwarg_kind == "talk":
        url = reverse(url_name, kwargs={"talk_id": public_talk.pk})
    elif kwarg_kind == "question":
        question = baker.make(
            Question,
            talk=public_talk,
            user=baker.make(CustomUser, email="asker@example.com"),
        )
        url = reverse(url_name, kwargs={"question_id": question.pk})
    elif kwarg_kind == "open_space":
        proposer = baker.make(CustomUser, email="proposer@example.com")
        session = OpenSpaceSession.objects.create(
            event=public_talk.event,
            proposer=proposer,
            title="BoF",
        )
        url = reverse(url_name, kwargs={"session_id": session.pk})
    else:
        url = reverse(url_name)

    response = getattr(client, method)(url)

    assert response.status_code == HTTPStatus.FOUND, f"{url_name} did not redirect"
    assert "/accounts/login/" in response.headers.get("Location", ""), (
        f"{url_name} redirected somewhere other than the login page"
    )


@pytest.mark.django_db
@pytest.mark.parametrize(("url_name", "kwarg_kind"), OPEN_ENDPOINTS)
def test_endpoint_is_open_to_anonymous(
    client: Client,
    public_talk: Talk,
    url_name: str,
    kwarg_kind: str,
) -> None:
    """
    Browsing endpoints serve anonymous visitors instead of sending them to log in.

    Stated as "not the login page" rather than "200", because one of these answers with a redirect
    of its own: ``talk_redirect`` resolves an id or Pretalx code and forwards to the talk. What the
    policy is about is where the visitor ends up, not the status code.
    """
    if kwarg_kind == "pk":
        url = reverse(url_name, kwargs={"pk": public_talk.pk})
    elif kwarg_kind == "talk":
        url = reverse(url_name, kwargs={"talk_id": public_talk.pk})
    elif kwarg_kind == "room":
        assert public_talk.room is not None
        url = reverse(url_name, kwargs={"room_id": public_talk.room.pk})
    elif kwarg_kind == "speaker":
        speaker = public_talk.speakers.first()
        assert speaker is not None
        url = reverse(url_name, kwargs={"pk": speaker.pk})
    elif kwarg_kind == "signed_token":
        subscriber = baker.make(CustomUser, email="subscriber@example.com", is_active=True)
        token_row = AttendeeCalendarToken.objects.create(user=subscriber)
        url = reverse(url_name, kwargs={"signed_token": sign_saved_calendar_token(token_row)})
    else:
        url = reverse(url_name)

    response = client.get(url)

    assert response.status_code in (HTTPStatus.OK, HTTPStatus.FOUND), (
        f"{url_name} did not answer an anonymous request"
    )
    assert "/accounts/login/" not in response.headers.get("Location", ""), (
        f"{url_name} sent an anonymous visitor to the login page"
    )


@pytest.mark.django_db
def test_talk_detail_url_uses_pk_not_talk_id(public_talk: Talk) -> None:
    """
    Guard the kwarg name the parametrized test relies on.

    ``talk_detail`` takes ``pk`` while the endpoints above take ``talk_id``; if that ever changes,
    ``reverse`` would fail loudly here rather than silently skipping coverage.
    """
    assert reverse("talk_detail", kwargs={"pk": public_talk.pk})


def test_every_talks_url_is_classified() -> None:
    """
    Every URL in ``talks.urls`` appears in exactly one of the two lists above.

    Without this the policy is only as good as someone's memory: a URL nobody adds here is simply
    never checked, whichever way it is wrapped. That is not hypothetical. ``merge_saved_talks`` (a
    POST that writes bookmarks), ``question_redirect`` and ``talk_redirect`` were all missing, so
    nothing asserted which side of the login wall they were on.

    Failing here is the prompt to decide: put the name in CLOSED_ENDPOINTS or OPEN_ENDPOINTS, which
    is the deliberate edit this module exists to force.
    """
    from talks import urls as talks_urls  # noqa: PLC0415

    defined = {pattern.name for pattern in talks_urls.urlpatterns if pattern.name}
    closed = {name for name, _kind, _method in CLOSED_ENDPOINTS}
    opened = {name for name, _kind in OPEN_ENDPOINTS}

    assert defined - (closed | opened) == set(), "new talks URL is not classified open or closed"
    assert (closed | opened) - defined == set(), "policy lists a URL that no longer exists"
    assert closed & opened == set(), "a URL cannot be both open and closed"
