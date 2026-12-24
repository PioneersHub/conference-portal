"""
Tests for the sign-in form against bots.

Two things keep them out: the Turnstile check in front of the form, and that a typed address leaves
no account behind until its code comes back.
"""

import re
from http import HTTPStatus
from smtplib import SMTPRecipientsRefused
from typing import TYPE_CHECKING, Any

import pytest
import structlog
from allauth.account.models import EmailAddress
from django.core.cache import cache
from django.db import IntegrityError
from django.test import Client
from django.urls import reverse

from events.models import Event
from users.login_code import account_for_proven_email
from users.models import CustomUser
from users.pending_access import LOGIN_SESSION_KEY


if TYPE_CHECKING:
    import respx
    from django.core.mail import EmailMessage
    from pytest_django import Settings
    from pytest_mock import MockerFixture


VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
EMAIL = "ada@example.com"

pytestmark = [pytest.mark.django_db, pytest.mark.httpx2(assert_all_called=False)]


@pytest.fixture(autouse=True)
def _public_event() -> None:
    """Offer an event that anyone may sign in to, and start with fresh rate limits."""
    cache.clear()
    Event.objects.create(name="Open", slug="open", visibility=Event.Visibility.PUBLIC)


@pytest.fixture
def _turnstile_on(settings: Settings) -> None:
    """Switch the check on with test keys."""
    settings.TURNSTILE_SITE_KEY = "site-key"
    settings.TURNSTILE_SECRET_KEY = "secret-key"
    settings.TURNSTILE_VERIFY_URL = VERIFY_URL
    settings.TURNSTILE_FAIL_OPEN = True


def _request_code(client: Client, email: str = EMAIL, **extra: str) -> Any:
    """Submit the sign-in form."""
    return client.post(reverse("account_login"), {"email": email, "event": "open", **extra})


def _confirm(client: Client, code: str) -> Any:
    """Submit the code page."""
    return client.post(reverse("account_confirm_login_code"), {"code": code})


def _code(mail: EmailMessage) -> str:
    """Return the code in the mail."""
    match = re.search(r"code is: ([A-Z0-9-]+)", str(mail.body))
    assert match, mail.body
    return match.group(1)


class TestNoAccountBeforeTheCode:
    """An account exists only once somebody proved the address."""

    def test_asking_for_a_code_creates_nothing(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """The mail goes out and the code page opens, but there is no account."""
        response = _request_code(client)

        assert response["Location"] == reverse("account_confirm_login_code")
        assert client.get(response["Location"]).status_code == HTTPStatus.OK
        assert [mail.to for mail in mailoutbox] == [[EMAIL]]
        assert not CustomUser.objects.exists()

    def test_the_code_creates_the_account_and_signs_in(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """The new account has a verified address and the event the person picked."""
        _request_code(client)
        _confirm(client, _code(mailoutbox[0]))

        user = CustomUser.objects.get(email=EMAIL)
        assert client.session["_auth_user_id"] == str(user.pk)
        assert user.emailaddress_set.get().verified
        assert user.emailaddress_set.get().primary
        assert [event.slug for event in user.events.all()] == ["open"]

    def test_wrong_codes_create_nothing(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """Guessing ends the attempt, and the right code is worth nothing after that."""
        _request_code(client)
        for _attempt in range(3):
            _confirm(client, "WRONG")
        _confirm(client, _code(mailoutbox[0]))

        assert not CustomUser.objects.exists()
        assert "_auth_user_id" not in client.session

    def test_a_late_code_creates_nothing(
        self, client: Client, mailoutbox: list[EmailMessage], settings: Settings
    ) -> None:
        """A code past its lifetime is refused."""
        _request_code(client)
        settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT = -1
        _confirm(client, _code(mailoutbox[0]))

        assert not CustomUser.objects.exists()

    def test_an_account_made_in_the_meantime_is_used(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """A Discord login or a second tab may have made the account first."""
        _request_code(client)
        user = CustomUser.objects.create_user(email=EMAIL)
        _confirm(client, _code(mailoutbox[0]))

        assert client.session["_auth_user_id"] == str(user.pk)
        assert CustomUser.objects.count() == 1

    def test_an_account_deactivated_in_the_meantime_stays_out(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """The proven address does not get around a ban."""
        _request_code(client)
        CustomUser.objects.create_user(email=EMAIL, is_active=False)
        response = _confirm(client, _code(mailoutbox[0]))

        assert response["Location"] == f"{reverse('account_login')}?error=inactive"
        assert "_auth_user_id" not in client.session

    def test_an_account_without_a_code_confirmed_can_still_sign_in(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """Accounts from before this change that never signed in keep working."""
        user = CustomUser.objects.create_user(email=EMAIL, email_verified=False)
        _request_code(client)
        _confirm(client, _code(mailoutbox[0]))

        assert client.session["_auth_user_id"] == str(user.pk)
        assert user.emailaddress_set.get().verified

    def test_an_account_the_form_missed_gets_its_code(
        self,
        client: Client,
        mailoutbox: list[EmailMessage],
        mocker: MockerFixture,
    ) -> None:
        """
        The page must not say that a code was sent when none was.

        The form looks the account up before the ticket check, so it misses one that a second tab
        creates during that check.
        """
        user = CustomUser.objects.create_user(email="old@example.com")

        def _meanwhile(*_args: object) -> bool:
            EmailAddress.objects.create(user=user, email=EMAIL, verified=True)
            return True

        mocker.patch("users.adapters.AccountAdapter.is_email_authorized", _meanwhile)

        _request_code(client)
        _confirm(client, _code(mailoutbox[0]))

        assert client.session["_auth_user_id"] == str(user.pk)
        assert CustomUser.objects.count() == 1

    def test_losing_the_race_against_a_second_tab(self, mocker: MockerFixture) -> None:
        """The account that the other tab just created is the answer, not an error."""
        user = CustomUser.objects.create_user(email=EMAIL)
        mocker.patch.object(CustomUser.objects, "for_login_email", side_effect=[None, user])

        assert account_for_proven_email(EMAIL) == user

    def test_a_database_error_without_an_account_is_not_hidden(self, mocker: MockerFixture) -> None:
        """Only a lost race is forgiven."""
        mocker.patch.object(CustomUser.objects, "create_user", side_effect=IntegrityError)

        with pytest.raises(IntegrityError):
            account_for_proven_email(EMAIL)

    def test_a_lookalike_address_is_not_the_same_account(self, mocker: MockerFixture) -> None:
        """PostgreSQL finds gmail.com for a domain with a dotless i, which someone else can own."""
        user = CustomUser.objects.create_user(email="victim@gmail.com")
        # SQLite does not fold these letters, so hand out the row that PostgreSQL would find.
        found = mocker.patch("users.models.EmailAddress.objects.filter")
        found.return_value.select_related.return_value = list(user.emailaddress_set.all())

        assert (
            CustomUser.objects.for_login_email("victim@gma\N{LATIN SMALL LETTER DOTLESS I}l.com")
            is None
        )

    @pytest.mark.parametrize(
        "error",
        [SMTPRecipientsRefused({EMAIL: (550, b"no")}), UnicodeEncodeError("ascii", "", 0, 1, "")],
    )
    @pytest.mark.parametrize("known", [True, False])
    def test_a_mail_that_cannot_be_sent_is_a_form_error(
        self,
        client: Client,
        mocker: MockerFixture,
        known: bool,  # noqa: FBT001
        error: Exception,
    ) -> None:
        """A mail server that refuses gives a message, not an error page, and logs no address."""
        if known:
            CustomUser.objects.create_user(email=EMAIL)
        mocker.patch("django.core.mail.EmailMessage.send", side_effect=error)

        with structlog.testing.capture_logs() as logs:
            response = _request_code(client)

        assert response.status_code == HTTPStatus.OK
        assert "We could not send the login code" in response.content.decode()
        assert EMAIL not in str(logs)
        assert not any(entry.get("exc_info") for entry in logs)


class TestTurnstileOff:
    """Without keys the page is as it always was."""

    def test_no_widget(self, client: Client) -> None:
        """No script from Cloudflare, and the form is not held back."""
        body = client.get(reverse("account_login")).content.decode()

        assert "cf-turnstile" not in body
        assert "challenges.cloudflare.com" not in body
        assert "data-wait-for-turnstile" not in body


@pytest.mark.usefixtures("_turnstile_on")
class TestTurnstileOn:
    """With keys, nothing happens before the check has passed."""

    def test_the_widget_is_there(self, client: Client) -> None:
        """The page has the widget, its script, and a way in without JavaScript."""
        body = client.get(reverse("account_login")).content.decode()

        assert 'data-sitekey="site-key"' in body
        assert "https://challenges.cloudflare.com/turnstile/v0/api.js" in body
        assert "data-wait-for-turnstile" in body
        assert "or sign in with Discord below" in body
        assert "secret-key" not in body

    def test_a_passed_check_sends_the_code(
        self, client: Client, httpx2_mock: respx.Router, mailoutbox: list[EmailMessage]
    ) -> None:
        """The ordinary way in, asking Cloudflare once: a token works only once."""
        route = httpx2_mock.post(VERIFY_URL).respond(json={"success": True})

        _request_code(client, **{"cf-turnstile-response": "a-token"})

        assert len(mailoutbox) == 1
        assert route.call_count == 1

    @pytest.mark.parametrize(
        ("token", "message"),
        [("", "complete the anti-spam check"), ("bad", "check did not pass")],
    )
    def test_a_failed_check_costs_nothing(
        self,
        client: Client,
        httpx2_mock: respx.Router,
        mocker: MockerFixture,
        mailoutbox: list[EmailMessage],
        token: str,
        message: str,
    ) -> None:
        """
        No mail, no ticket lookup, and no attempt taken from the address's owner.

        More tries than the rate limit allows, or a bot could lock the owner out.
        """
        httpx2_mock.post(VERIFY_URL).respond(
            json={"success": False, "error-codes": ["invalid-input-response"]}
        )
        authorize = mocker.patch("users.adapters.AccountAdapter.is_email_authorized")

        for _attempt in range(7):
            response = _request_code(client, **{"cf-turnstile-response": token})

        body = response.content.decode()
        assert message in body
        assert f'value="{EMAIL}"' in body
        assert "Too many" not in body
        assert not mailoutbox
        authorize.assert_not_called()

        httpx2_mock.post(VERIFY_URL).respond(json={"success": True})
        authorize.return_value = True
        _request_code(client, **{"cf-turnstile-response": "good"})
        assert len(mailoutbox) == 1

    def test_an_outage_at_cloudflare_lets_people_in(
        self, client: Client, httpx2_mock: respx.Router, mailoutbox: list[EmailMessage]
    ) -> None:
        """Nobody is locked out of the conference by another company's outage."""
        httpx2_mock.post(VERIFY_URL).respond(503)

        _request_code(client, **{"cf-turnstile-response": "a-token"})

        assert len(mailoutbox) == 1


def test_an_opening_rush_behind_one_address_gets_its_codes() -> None:
    """The venue shares one address, so 100 people in a few minutes all have to get a code."""
    # 100 is above the old limit of 60 and keeps the test short.
    answers = [_request_code(Client(), f"person{number}@example.com") for number in range(100)]

    assert {answer.status_code for answer in answers} == {HTTPStatus.FOUND}


class TestOneAnswer:
    """The form must not tell who holds a ticket or who is an administrator."""

    @pytest.fixture(autouse=True)
    def _gated(self, settings: Settings) -> None:
        """Offer an event that needs a ticket, with one member, one admin and one listed address."""
        settings.AUTHORIZED_EMAILS_WHITELIST = ["listed@example.com"]
        settings.EMAIL_VALIDATION_API_URL_FALLBACK = ""
        gated = Event.objects.create(name="Gated", slug="gated", visibility=Event.Visibility.HIDDEN)
        CustomUser.objects.create_user(email="member@example.com").events.add(gated)
        CustomUser.objects.create_superuser(email="root@example.com", password="a-test-Value-1")

    @staticmethod
    def _seen(name: str, slug: str) -> list[tuple[int, str | None, str]]:
        """Return what a visitor sees who asks for a code and then guesses it wrong."""
        client = Client()
        address = f"{name}@example.com"
        steps = [
            _request_code(client, address, event=slug),
            client.get(reverse("account_confirm_login_code")),
            *(_confirm(client, "WRONG") for _attempt in range(3)),
            client.get(reverse("account_login")),
        ]
        # The page repeats the address that was typed, and every form has its own CSRF token.
        noise = re.compile(r'csrfmiddlewaretoken" value="[^"]+"|nonce="[^"]+"|X-CSRFToken[^}]+')
        return [
            (
                step.status_code,
                step.get("Location"),
                noise.sub("", step.content.decode().replace(address, "ADDRESS")),
            )
            for step in steps
        ]

    @pytest.mark.parametrize("slug", ["gated", "", "no-such-event"])
    def test_every_address_gets_the_same_answer(self, slug: str) -> None:
        """Status, redirects and the text of the pages are the same."""
        stranger = self._seen("stranger", slug)
        assert stranger[0][0] == HTTPStatus.FOUND
        for name in ("member", "root", "listed"):
            assert self._seen(name, slug) == stranger, name

    def test_a_refused_address_gets_no_mail(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """Anyone can type any address, so a refusal must not write to it."""
        _request_code(client, "stranger@example.com", event="gated")
        assert not mailoutbox

    @pytest.mark.parametrize("code", ["-", "", " ", "0", "None"])
    def test_no_code_works_for_a_refused_address(self, client: Client, code: str) -> None:
        """No code was made, and one that is empty or only a dash must not match that."""
        _request_code(client, "stranger@example.com", event="gated")
        _confirm(client, code)
        assert "_auth_user_id" not in client.session
        assert not CustomUser.objects.filter(email="stranger@example.com").exists()

    def test_start_again_with_another_address(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """
        The button on the code page leads back to the form, and the first code is worth nothing.

        Without it the form would lead back to the code page, and people who mistyped would be stuck
        there, because no error tells them any more.
        """
        _request_code(client, "ada@example.com")
        assert client.get(reverse("account_login")).status_code == HTTPStatus.FOUND
        page = client.get(reverse("account_confirm_login_code"), {"next": "/x/?a=1&b=2"})
        match = re.search(r'name="next"\s+value="(/accounts/login/\?[^"]*)"', page.content.decode())
        assert match

        back = client.post(reverse("account_logout"), {"next": match.group(1)})
        assert back["Location"] == f"{reverse('account_login')}?next=%2Fx%2F%3Fa%3D1%26b%3D2"
        assert client.get(back["Location"]).status_code == HTTPStatus.OK

        _request_code(client, "stranger@example.com", event="gated")
        _confirm(client, _code(mailoutbox[0]))
        assert "_auth_user_id" not in client.session
        assert LOGIN_SESSION_KEY not in client.session
