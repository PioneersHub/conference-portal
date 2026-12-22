"""
Tests for the sign-in form against bots.

The Turnstile check in front of the form keeps them out.
"""

from typing import TYPE_CHECKING, Any

import pytest
from django.core.cache import cache
from django.urls import reverse

from events.models import Event


if TYPE_CHECKING:
    import respx
    from django.core.mail import EmailMessage
    from django.test import Client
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
