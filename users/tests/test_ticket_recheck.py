"""Tests for asking the ticket API again when someone who has access signs in."""

import json
import re
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import respx
from allauth.account.models import EmailAddress
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.models import Talk
from users.models import CustomUser, EventAccessGrant, Ticket, grant_event_access


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.core.mail import EmailMessage
    from django.test import Client
    from pytest_django import DjangoCaptureOnCommitCallbacks, Settings


API_URL = "https://fake-api.example.com/validate"
EMAIL = "ada@example.com"
NOTICE = "Your ticket for Ticketed is no longer valid"
Source = EventAccessGrant.Source

pytestmark = [pytest.mark.django_db, pytest.mark.httpx2(assert_all_called=False)]


@pytest.fixture
def event() -> Event:
    """Return a ticketed event that wants its tickets checked again."""
    return Event.objects.create(
        name="Ticketed", slug="ticketed", validation_api_url=API_URL, recheck_tickets=True
    )


@pytest.fixture
def user(event: Event) -> CustomUser:
    """Return someone who once came in with a ticket."""
    user = CustomUser.objects.create_user(email=EMAIL)
    grant_event_access(user, event, Source.TICKET)
    EventAccessGrant.objects.update(created_at=timezone.now() - timedelta(days=30))
    Ticket.objects.create(user=user, event=event, ticket_id="P37N9-1")
    return user


@pytest.fixture
def holders(settings: Settings, httpx2_mock: respx.Router) -> set[str]:
    """Return the addresses that have a ticket: a test adds some to change the API's answer."""
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID = ""
    valid: set[str] = set()

    def answer(request: Any) -> respx.MockResponse:
        email = json.loads(request.content)["email"]
        return respx.MockResponse(200, json={"valid": email in valid})

    httpx2_mock.post(API_URL).mock(side_effect=answer)
    return valid


@pytest.fixture
def sign_in(
    client: Client,
    mailoutbox: list[EmailMessage],
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> Callable[..., None]:
    """Return a function that signs in with an emailed code."""

    def _sign_in(slug: str = "ticketed") -> None:
        cache.clear()
        client.post(reverse("account_login"), {"email": EMAIL, "event": slug})
        match = re.search(r"code is: ([A-Z0-9-]+)", str(mailoutbox[-1].body))
        assert match
        with django_capture_on_commit_callbacks(execute=True):
            done = client.post(reverse("account_confirm_login_code"), {"code": match.group(1)})
        assert done.status_code == HTTPStatus.FOUND
        assert "_auth_user_id" in client.session

    return _sign_in


def _has_access(user: CustomUser, event: Event) -> bool:
    """Return whether the membership is still there."""
    return user.events.filter(pk=event.pk).exists()


@pytest.mark.usefixtures("holders")
class TestTicketGone:
    """The ticket API says no for every address."""

    def test_access_ends(
        self,
        user: CustomUser,
        event: Event,
        sign_in: Callable[..., None],
        client: Client,
        mailoutbox: list[EmailMessage],
    ) -> None:
        """The ticket is free for its new holder, and no code comes any more."""
        sign_in()
        assert not _has_access(user, event)
        assert not EventAccessGrant.objects.exists()
        assert not user.tickets.exists()

        client.logout()
        client.post(reverse("account_login"), {"email": EMAIL, "event": "ticketed"})
        assert len(mailoutbox) == 1

    def test_typing_an_address_changes_nothing(
        self, client: Client, user: CustomUser, event: Event, httpx2_mock: respx.Router
    ) -> None:
        """Strangers must not cause calls for others, nor learn from the wait who has a ticket."""
        client.post(reverse("account_login"), {"email": EMAIL, "event": "ticketed"})
        assert not httpx2_mock.calls
        assert _has_access(user, event)

    def test_every_way_to_sign_in_counts(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Discord ends in the same signal, and would otherwise be the way around the check."""
        with django_capture_on_commit_callbacks(execute=True):
            client.force_login(user)
        assert not _has_access(user, event)

    def test_another_event_is_no_way_around(
        self,
        user: CustomUser,
        event: Event,
        sign_in: Callable[..., None],
    ) -> None:
        """They may sign in to the public archive, but without the access to this event."""
        Event.objects.create(name="Archive", slug="archive", visibility=Event.Visibility.PUBLIC)
        sign_in("archive")
        assert not _has_access(user, event)

    def test_off_by_default(
        self,
        user: CustomUser,
        event: Event,
        sign_in: Callable[..., None],
        httpx2_mock: respx.Router,
    ) -> None:
        """Without the switch one check is enough, and the API is not asked at all."""
        assert Event(name="New").recheck_tickets is False
        Event.objects.update(recheck_tickets=False)
        sign_in()
        assert _has_access(user, event)
        assert not httpx2_mock.calls

    @pytest.mark.parametrize(
        "source",
        [Source.DISCORD_ROLE, Source.TRANSFER, Source.PRIVILEGED, Source.OPEN_REGISTRATION, None],
    )
    def test_other_access_stays(
        self, user: CustomUser, event: Event, sign_in: Callable[..., None], source: str | None
    ) -> None:
        """Access that did not come from a ticket does not depend on one."""
        if source:
            EventAccessGrant.objects.update(source=source)
        else:
            EventAccessGrant.objects.all().delete()
        sign_in()
        assert _has_access(user, event)

    @pytest.mark.parametrize(
        "relation", ["staff_events", "moderated_events", "edited_events", "managed_events"]
    )
    def test_the_team_stays(
        self, user: CustomUser, event: Event, sign_in: Callable[..., None], relation: str
    ) -> None:
        """Somebody with a right at the event is removed by an administrator, not by the API."""
        getattr(user, relation).add(event)
        sign_in()
        assert _has_access(user, event)

    def test_superusers_stay(
        self, user: CustomUser, event: Event, sign_in: Callable[..., None]
    ) -> None:
        """An administrator needs no ticket."""
        CustomUser.objects.update(is_superuser=True, is_staff=True)
        sign_in()
        assert _has_access(user, event)

    def test_listed_addresses_stay(
        self,
        user: CustomUser,
        event: Event,
        sign_in: Callable[..., None],
        settings: Settings,
    ) -> None:
        """Neither does an account with a listed address, whichever address signs in."""
        EmailAddress.objects.create(user=user, email="listed@example.com", verified=True)
        settings.AUTHORIZED_EMAILS_WHITELIST = ["Listed@example.com"]
        sign_in()
        assert _has_access(user, event)

    def test_public_event_is_not_checked(
        self,
        user: CustomUser,
        event: Event,
        sign_in: Callable[..., None],
        httpx2_mock: respx.Router,
    ) -> None:
        """It is open to everyone."""
        Event.objects.update(visibility=Event.Visibility.PUBLIC)
        sign_in()
        assert _has_access(user, event)
        assert not httpx2_mock.calls


class TestTicketKept:
    """Every answer but a clear no for all addresses leaves the access alone."""

    @pytest.mark.parametrize("verified", [True, False])
    def test_ticket_on_another_address(
        self,
        user: CustomUser,
        event: Event,
        sign_in: Callable[..., None],
        holders: set[str],
        *,
        verified: bool,
    ) -> None:
        """The ticket counts on any address they proved, and only on those."""
        holders.add("old@example.com")
        EmailAddress.objects.create(user=user, email="Old@example.com", verified=verified)
        sign_in()
        assert _has_access(user, event) is verified

    @pytest.mark.usefixtures("holders")
    @pytest.mark.parametrize(
        "answer",
        [
            respx.MockResponse(500),
            respx.MockResponse(403),
            respx.MockResponse(200, text="<html>"),
            respx.MockResponse(200, json={}),
            respx.MockResponse(200, json={"valid": None}),
            respx.MockResponse(200, json={"valid": "false"}),
            respx.MockResponse(200, json=["valid"]),
            httpx2.ReadError("broken"),
        ],
    )
    def test_no_clear_answer(
        self,
        user: CustomUser,
        event: Event,
        sign_in: Callable[..., None],
        httpx2_mock: respx.Router,
        answer: respx.MockResponse | Exception,
    ) -> None:
        """A broken API must not throw everybody out."""
        route = httpx2_mock.post(API_URL).mock(side_effect=[answer])
        sign_in()
        assert route.call_count == 1
        assert _has_access(user, event)

    @pytest.mark.usefixtures("holders")
    def test_no_api_at_all(
        self, user: CustomUser, event: Event, sign_in: Callable[..., None]
    ) -> None:
        """The switch does nothing for an event without a ticket API."""
        Event.objects.update(validation_api_url="")
        sign_in()
        assert _has_access(user, event)

    def test_a_ticket_checked_just_now_is_not_checked_twice(
        self,
        event: Event,
        sign_in: Callable[..., None],
        holders: set[str],
        httpx2_mock: respx.Router,
    ) -> None:
        """The sign-in form asked a moment ago."""
        holders.add(EMAIL)
        sign_in()
        assert _has_access(CustomUser.objects.get(), event)
        assert httpx2_mock.calls.call_count == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("holders")
def test_they_are_told_once(
    client: Client, user: CustomUser, event: Event, sign_in: Callable[..., None]
) -> None:
    """With real transactions: the check runs after the commit, but before the answer goes out."""
    sign_in()
    assert not _has_access(user, event)
    assert NOTICE in client.get(reverse("home")).content.decode()
    assert NOTICE not in client.get(reverse("home")).content.decode()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("holders", "user")
def test_the_next_person_on_this_browser_is_not_told(
    client: Client, sign_in: Callable[..., None]
) -> None:
    """The notice ends with the session of the person it is for."""
    sign_in()
    client.post(reverse("account_logout"))
    client.force_login(CustomUser.objects.create_user(email="grace@example.com"))
    assert NOTICE not in client.get(reverse("home")).content.decode()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("holders", "user")
def test_a_page_with_messages_of_its_own_does_not_repeat_it(
    client: Client, sign_in: Callable[..., None]
) -> None:
    """A talk page lists the messages, and this notice is not one of them."""
    public = Event.objects.create(name="Open", slug="open", visibility=Event.Visibility.PUBLIC)
    talk = baker.make(Talk, event=public)
    sign_in()
    page = client.get(reverse("talk_detail", args=[talk.pk])).content.decode()
    assert page.count(NOTICE) == 1
