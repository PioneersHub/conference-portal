"""Tests for the add-email and connections views."""

# cspell:words RPQJ NBKC TKLM BVWZ rpqj nbkc rpqjnbkc inputmode

import re
from datetime import timedelta
from http import HTTPStatus
from smtplib import SMTPRecipientsRefused
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.contrib.messages import get_messages
from django.core import mail as django_mail
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from users.adapters import AccountAdapter
from users.adapters_social import SocialAccountAdapter
from users.models import CustomUser, EventAccessGrant
from users.pending_access import PendingAccess
from users.ticket_details import TicketDetails
from users.views_connections import _ADD_EMAIL_SESSION_KEY
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def discord_user() -> CustomUser:
    """Return a user who signed up via Discord (no verified email, no password)."""
    user = baker.make(CustomUser, email="discord-user@example.com")
    user.set_unusable_password()
    user.save()
    return user


@pytest.fixture
def ticket_api(settings: Any) -> Iterator[None]:
    """Answer every ticket check with yes."""
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = "https://tickets.example.com/validate"
    with patch.object(AccountAdapter, "_call_validation_api", return_value={"valid": True}):
        yield


@pytest.fixture
def email_user() -> CustomUser:
    """Return a user who signed up via email (has verified email, no password)."""
    user = baker.make(CustomUser, email="email-user@example.com")
    user.set_unusable_password()
    user.save()
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


@pytest.fixture
def discord_social_account(discord_user: CustomUser) -> SocialAccount:
    """Link a Discord social account to the discord_user."""
    return SocialAccount.objects.create(
        user=discord_user,
        provider="discord",
        uid="123456789",
        extra_data={"username": "testuser", "email": "discord-user@example.com"},
    )


@pytest.fixture
def discord_user_with_verified_email(
    discord_user: CustomUser,
    discord_social_account: SocialAccount,
) -> CustomUser:
    """Discord user with a verified EmailAddress (created by allauth on Discord login)."""
    EmailAddress.objects.create(
        user=discord_user,
        email=discord_user.email,
        verified=True,
        primary=True,
    )
    return discord_user


@pytest.fixture
def email_user_with_discord(email_user: CustomUser) -> SocialAccount:
    """Link a Discord social account to the email_user (has both login methods)."""
    return SocialAccount.objects.create(
        user=email_user,
        provider="discord",
        uid="987654321",
        extra_data={"username": "email-user", "email": "email-user@example.com"},
    )


# ---------------------------------------------------------------------------
# Connections view
# ---------------------------------------------------------------------------


class TestConnectionsView:
    """Tests for the custom connections_view wrapper."""

    def test_discord_only_user_cannot_disconnect(
        self,
        client: Any,
        discord_user: CustomUser,
        discord_social_account: SocialAccount,
    ) -> None:
        """Discord-only user should not see the remove button."""
        client.force_login(discord_user)
        response = client.get(reverse("socialaccount_connections"))
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "Remove selected" not in content
        assert "only sign-in method" in content

    @patch("users.views_connections.get_adapter")
    def test_email_user_with_discord_can_disconnect(
        self,
        mock_get_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """User with API-authorized email should see the remove button."""
        mock_get_adapter.return_value.can_login_by_email.return_value = True
        client.force_login(email_user)
        response = client.get(reverse("socialaccount_connections"))
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "Remove selected" in content
        assert "only sign-in method" not in content

    @patch("users.views_connections.get_adapter")
    def test_verified_email_not_in_api_blocks_disconnect(
        self,
        mock_get_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """User with verified email NOT in validation API should not disconnect."""
        mock_get_adapter.return_value.can_login_by_email.return_value = False
        client.force_login(email_user)
        response = client.get(reverse("socialaccount_connections"))
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "Remove selected" not in content
        assert "not authorized" in content
        # The actual email should be shown in the blocked message
        assert email_user.email in content

    def test_discord_only_user_sees_add_email(
        self,
        client: Any,
        discord_user: CustomUser,
        discord_social_account: SocialAccount,
    ) -> None:
        """Discord-only user should see the add-email card."""
        client.force_login(discord_user)
        response = client.get(reverse("socialaccount_connections"))
        content = response.content.decode()
        assert "Add Email" in content

    @patch("users.views_connections.get_adapter")
    def test_email_user_does_not_see_add_email(
        self,
        mock_get_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """User with authorized verified email should not see the add-email card."""
        mock_get_adapter.return_value.can_login_by_email.return_value = True
        client.force_login(email_user)
        response = client.get(reverse("socialaccount_connections"))
        content = response.content.decode()
        assert reverse("add_email") not in content

    @patch("users.views_connections.get_adapter")
    def test_discord_user_unauthorized_email_sees_ticket_email_card(
        self,
        mock_get_adapter: Any,
        client: Any,
        discord_user_with_verified_email: CustomUser,
    ) -> None:
        """Discord user whose email is not in validation API sees 'Connect ticket email'."""
        mock_get_adapter.return_value.can_login_by_email.return_value = False
        client.force_login(discord_user_with_verified_email)
        response = client.get(reverse("socialaccount_connections"))
        content = response.content.decode()
        assert "Connect Ticket Email" in content
        assert reverse("add_email") in content

    def test_discord_user_does_not_see_link_discord_text(
        self,
        client: Any,
        discord_user: CustomUser,
        discord_social_account: SocialAccount,
    ) -> None:
        """User with Discord linked should not see 'Link your Discord account' text."""
        client.force_login(discord_user)
        response = client.get(reverse("socialaccount_connections"))
        content = response.content.decode()
        assert "Link your Discord" not in content

    def test_email_user_sees_link_discord_text(
        self,
        client: Any,
        email_user: CustomUser,
    ) -> None:
        """User without Discord should see 'Link your Discord account' text."""
        client.force_login(email_user)
        response = client.get(reverse("socialaccount_connections"))
        content = response.content.decode()
        assert "Link your Discord" in content

    @patch("users.views_connections.get_adapter")
    def test_discord_user_with_authorized_primary_can_disconnect(
        self,
        mock_get_adapter: Any,
        client: Any,
        discord_user_with_verified_email: CustomUser,
    ) -> None:
        """After connecting a ticket email, the primary email is authorized and can disconnect."""
        user = discord_user_with_verified_email
        # Old Discord email (non-primary, still verified)
        old = EmailAddress.objects.get(user=user, email=user.email)
        old.primary = False
        old.save()
        # New authorized ticket email
        EmailAddress.objects.create(
            user=user,
            email="ticket@example.com",
            verified=True,
            primary=True,
        )
        user.email = "ticket@example.com"
        user.save()

        mock_get_adapter.return_value.can_login_by_email.return_value = True
        client.force_login(user)
        response = client.get(reverse("socialaccount_connections"))
        content = response.content.decode()
        assert "Remove selected" in content
        assert "Connect Ticket Email" not in content

    def test_unauthenticated_redirect(self, client: Any) -> None:
        """Unauthenticated users are redirected."""
        response = client.get(reverse("socialaccount_connections"))
        assert response.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# Disconnect protection (allauth's built-in + custom error message)
# ---------------------------------------------------------------------------


class TestConnectionsPageReusesTheTicketCheck:
    """The page shows a recent ticket-API answer; the disconnect form never relies on it."""

    @patch("users.views_connections.get_adapter")
    def test_two_page_loads_call_the_ticket_api_once(
        self,
        mock_get_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """A second load within the cache period reuses the first answer."""
        mock_get_adapter.return_value.can_login_by_email.return_value = True
        client.force_login(email_user)

        client.get(reverse("socialaccount_connections"))
        response = client.get(reverse("socialaccount_connections"))

        assert "Remove selected" in response.content.decode()
        assert mock_get_adapter.return_value.can_login_by_email.call_count == 1

    @patch("users.views_connections.get_adapter")
    def test_a_no_is_not_cached(
        self,
        mock_get_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """A no can mean the API timed out, so the next load asks again and can show the button."""
        mock_get_adapter.return_value.can_login_by_email.side_effect = [False, True]
        client.force_login(email_user)

        client.get(reverse("socialaccount_connections"))
        response = client.get(reverse("socialaccount_connections"))

        assert "Remove selected" in response.content.decode()

    @patch("users.forms.get_account_adapter")
    @patch("users.views_connections.get_adapter")
    def test_disconnect_asks_the_api_again_despite_a_cached_yes(
        self,
        mock_view_adapter: Any,
        mock_form_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """A ticket refunded since the page loaded blocks the disconnect, cached answer or not."""
        mock_view_adapter.return_value.can_login_by_email.return_value = True
        mock_form_adapter.return_value.can_login_by_email.return_value = False
        client.force_login(email_user)
        client.get(reverse("socialaccount_connections"))

        client.post(reverse("socialaccount_connections"), {"account": email_user_with_discord.pk})

        assert SocialAccount.objects.filter(pk=email_user_with_discord.pk).exists()
        mock_form_adapter.return_value.can_login_by_email.assert_called_once()

    @patch("users.forms.get_account_adapter")
    @patch("users.views_connections.get_adapter")
    def test_a_refused_disconnect_drops_the_cached_yes(
        self,
        mock_view_adapter: Any,
        mock_form_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """
        The page the refusal renders hides the button, and the next load asks the API again.

        Otherwise the page kept offering a disconnect the form had just refused, for as long as the
        stale yes stayed in the cache.
        """
        mock_view_adapter.return_value.can_login_by_email.return_value = True
        mock_form_adapter.return_value.can_login_by_email.return_value = False
        client.force_login(email_user)
        client.get(reverse("socialaccount_connections"))

        response = client.post(
            reverse("socialaccount_connections"), {"account": email_user_with_discord.pk}
        )
        client.get(reverse("socialaccount_connections"))

        assert "Remove selected" not in response.content.decode()
        assert "Connect Ticket Email" in response.content.decode()
        assert mock_view_adapter.return_value.can_login_by_email.call_count == 2  # noqa: PLR2004


class TestDisconnectProtection:
    """Verify that allauth prevents disconnecting Discord for passwordless users."""

    def test_disconnect_blocked_no_password(
        self,
        client: Any,
        discord_user: CustomUser,
        discord_social_account: SocialAccount,
    ) -> None:
        """POST to disconnect should fail for a user with no password and no verified email."""
        client.force_login(discord_user)
        response = client.post(
            reverse("socialaccount_connections"),
            {"account": discord_social_account.pk},
        )
        # The form should re-render with an error (not actually disconnect)
        assert response.status_code == HTTPStatus.OK
        # Account should still exist
        assert SocialAccount.objects.filter(pk=discord_social_account.pk).exists()

    @patch("users.forms.get_account_adapter")
    def test_disconnect_allowed_with_api_authorized_email(
        self,
        mock_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """POST to disconnect should succeed when email passes validation API."""
        mock_adapter.return_value.can_login_by_email.return_value = True
        client.force_login(email_user)
        response = client.post(
            reverse("socialaccount_connections"),
            {"account": email_user_with_discord.pk},
        )
        assert response.status_code == HTTPStatus.FOUND
        assert not SocialAccount.objects.filter(pk=email_user_with_discord.pk).exists()

    @patch("users.forms.get_account_adapter")
    def test_disconnect_blocked_email_not_in_api(
        self,
        mock_adapter: Any,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
    ) -> None:
        """POST to disconnect should fail when email does NOT pass validation API."""
        mock_adapter.return_value.can_login_by_email.return_value = False
        client.force_login(email_user)
        response = client.post(
            reverse("socialaccount_connections"),
            {"account": email_user_with_discord.pk},
        )
        assert response.status_code == HTTPStatus.OK
        assert SocialAccount.objects.filter(pk=email_user_with_discord.pk).exists()

    @patch("users.forms.get_account_adapter")
    def test_disconnect_works_after_ticket_email_change(
        self,
        mock_adapter: Any,
        client: Any,
        discord_user_with_verified_email: CustomUser,
    ) -> None:
        """Disconnect should succeed when primary email is now authorized."""
        user = discord_user_with_verified_email
        sa = SocialAccount.objects.get(user=user)
        # Old Discord email demoted, new ticket email is primary
        old = EmailAddress.objects.get(user=user, email=user.email)
        old.primary = False
        old.save()
        EmailAddress.objects.create(
            user=user,
            email="ticket@example.com",
            verified=True,
            primary=True,
        )
        user.email = "ticket@example.com"
        user.save()

        mock_adapter.return_value.can_login_by_email.return_value = True
        client.force_login(user)
        response = client.post(
            reverse("socialaccount_connections"),
            {"account": sa.pk},
        )
        assert response.status_code == HTTPStatus.FOUND
        assert not SocialAccount.objects.filter(pk=sa.pk).exists()


# ---------------------------------------------------------------------------
# Add email view
# ---------------------------------------------------------------------------


class TestAddEmailView:
    """Tests for add_email_view (step 1)."""

    def test_get_renders_form(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """GET should render the add-email form."""
        client.force_login(discord_user)
        response = client.get(reverse("add_email"))
        assert response.status_code == HTTPStatus.OK
        assert b"Add Email Address" in response.content

    @patch("users.views_connections.get_adapter")
    def test_redirect_if_already_has_authorized_email(
        self,
        mock_get_adapter: Any,
        client: Any,
        email_user: CustomUser,
    ) -> None:
        """Users with a verified and authorized email should be redirected."""
        mock_get_adapter.return_value.can_login_by_email.return_value = True
        client.force_login(email_user)
        response = client.get(reverse("add_email"))
        assert response.status_code == HTTPStatus.FOUND
        assert reverse("socialaccount_connections") in response.url

    @patch("users.views_connections.get_adapter")
    def test_discord_user_unauthorized_email_sees_form(
        self,
        mock_get_adapter: Any,
        client: Any,
        discord_user_with_verified_email: CustomUser,
    ) -> None:
        """Discord user whose email is NOT in validation API should see the add-email form."""
        mock_get_adapter.return_value.can_login_by_email.return_value = False
        client.force_login(discord_user_with_verified_email)
        response = client.get(reverse("add_email"))
        assert response.status_code == HTTPStatus.OK
        assert b"Add Email Address" in response.content

    def test_invalid_email_format(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Invalid email format should re-render with error."""
        client.force_login(discord_user)
        response = client.post(reverse("add_email"), {"email": "not-an-email"})
        assert response.status_code == HTTPStatus.OK
        assert b"valid email" in response.content

    def test_email_taken_by_other_user(
        self,
        client: Any,
        discord_user: CustomUser,
        email_user: CustomUser,
    ) -> None:
        """Email already used by another user should be rejected."""
        client.force_login(discord_user)
        response = client.post(reverse("add_email"), {"email": email_user.email})
        assert response.status_code == HTTPStatus.OK
        assert b"already in use" in response.content

    def test_older_verified_email_of_other_user_is_taken(
        self,
        client: Any,
        discord_user: CustomUser,
        email_user: CustomUser,
    ) -> None:
        """An address another account kept as verified still logs into it, so it is taken."""
        EmailAddress.objects.create(user=email_user, email="kept@example.com", verified=True)
        client.force_login(discord_user)
        response = client.post(reverse("add_email"), {"email": "kept@example.com"})
        assert b"already in use" in response.content

    def test_email_taken_probe_is_rate_limited(
        self,
        client: Any,
        discord_user: CustomUser,
        email_user: CustomUser,
        settings: Any,
    ) -> None:
        """
        Count the "already in use" answer against the code allowance.

        That answer says whether an address has an account here, so asking it in a loop is a probe
        for who is registered. It shares the allowance with the code request rather than being free.
        """
        settings.ADD_EMAIL_RATE_LIMIT = 1
        settings.ADD_EMAIL_RATE_WINDOW = 3600
        client.force_login(discord_user)

        first = client.post(reverse("add_email"), {"email": email_user.email})
        assert b"already in use" in first.content

        second = client.post(reverse("add_email"), {"email": email_user.email})
        assert second.status_code == HTTPStatus.OK
        assert b"already in use" not in second.content
        assert b"verification codes recently" in second.content

    def test_invalid_format_is_not_counted(
        self,
        client: Any,
        discord_user: CustomUser,
        email_user: CustomUser,
        settings: Any,
    ) -> None:
        """A typo reveals nothing about any address, so it costs none of the allowance."""
        settings.ADD_EMAIL_RATE_LIMIT = 1
        settings.ADD_EMAIL_RATE_WINDOW = 3600
        client.force_login(discord_user)

        for _attempt in range(3):
            client.post(reverse("add_email"), {"email": "not-an-email"})

        response = client.post(reverse("add_email"), {"email": email_user.email})
        assert b"already in use" in response.content

    @patch("users.views_connections.get_adapter")
    @patch("users.views_connections._send_add_email_code")
    def test_unauthorized_email_rejected(
        self,
        mock_send: Any,
        mock_get_adapter: Any,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Email not authorized by the API should be rejected."""
        mock_adapter = mock_get_adapter.return_value
        mock_adapter.is_email_authorized.return_value = False
        client.force_login(discord_user)
        response = client.post(reverse("add_email"), {"email": "new@example.com"})
        assert response.status_code == HTTPStatus.OK
        assert b"not authorized" in response.content
        mock_send.assert_not_called()

    @patch("users.views_connections.get_adapter")
    @patch("users.views_connections._send_add_email_code")
    def test_authorized_email_sends_code(
        self,
        mock_send: Any,
        mock_get_adapter: Any,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Authorized email should store session data and send code."""
        mock_adapter = mock_get_adapter.return_value
        mock_adapter.is_email_authorized.return_value = True
        mock_adapter.pending_access.return_value = PendingAccess()
        client.force_login(discord_user)
        response = client.post(reverse("add_email"), {"email": "new@example.com"})
        assert response.status_code == HTTPStatus.FOUND
        assert reverse("confirm_add_email") in response.url
        mock_send.assert_called_once()
        # Verify session data was stored
        session = client.session
        assert _ADD_EMAIL_SESSION_KEY in session
        assert session[_ADD_EMAIL_SESSION_KEY]["email"] == "new@example.com"

    @patch("users.views_connections.get_adapter")
    def test_add_email_code_sends_html_email(
        self,
        mock_get_adapter: Any,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """The verification code email should include an HTML body with branding."""
        mock_adapter = mock_get_adapter.return_value
        mock_adapter.is_email_authorized.return_value = True
        mock_adapter.pending_access.return_value = PendingAccess()
        client.force_login(discord_user)
        client.post(reverse("add_email"), {"email": "new@example.com"})
        assert len(django_mail.outbox) == 1
        msg = django_mail.outbox[0]
        assert hasattr(msg, "alternatives")
        html_content, mime = msg.alternatives[0]  # type: ignore[union-attr]
        assert mime == "text/html"
        assert "verification code" in str(html_content).lower()
        assert "expire" in str(html_content).lower()

    @patch("users.views_connections.get_adapter")
    @patch("users.views_connections._send_add_email_code")
    def test_code_requests_are_rate_limited(
        self,
        mock_send: Any,
        mock_get_adapter: Any,
        client: Any,
        discord_user: CustomUser,
        settings: Any,
    ) -> None:
        """
        Stop one account requesting an unbounded number of codes.

        The flow mails a verification code to whatever address was typed in, and once any event is
        public ``is_email_authorized`` says yes to any well-formed address. Unbounded, that let a
        signed-in visitor have the site mail a code to any address they liked, from the conference's
        own From: address. This view is ours, not allauth's, so ACCOUNT_RATE_LIMITS does not reach
        it.
        """
        settings.ADD_EMAIL_RATE_LIMIT = 2
        settings.ADD_EMAIL_RATE_WINDOW = 3600
        mock_adapter = mock_get_adapter.return_value
        mock_adapter.is_email_authorized.return_value = True
        mock_adapter.pending_access.return_value = PendingAccess()
        client.force_login(discord_user)

        for attempt in range(settings.ADD_EMAIL_RATE_LIMIT):
            response = client.post(reverse("add_email"), {"email": f"ok{attempt}@example.com"})
            assert response.status_code == HTTPStatus.FOUND

        # One past the allowance: the form comes back with the wait message, nothing is sent,
        # and the ticket API is not called again either.
        calls_before = mock_adapter.is_email_authorized.call_count
        response = client.post(reverse("add_email"), {"email": "over@example.com"})

        assert response.status_code == HTTPStatus.OK
        assert "verification codes recently" in response.content.decode()
        assert mock_send.call_count == settings.ADD_EMAIL_RATE_LIMIT
        assert mock_adapter.is_email_authorized.call_count == calls_before

    @patch("users.views_connections.get_adapter")
    @patch("users.views_connections._send_add_email_code")
    def test_a_new_account_with_the_same_address_has_no_new_allowance(
        self, mock_send: Any, mock_get_adapter: Any, client: Any, settings: Any
    ) -> None:
        """Deleting the account and signing in again must not reset the counter."""
        settings.ADD_EMAIL_RATE_LIMIT = 1
        mock_get_adapter.return_value.is_email_authorized.return_value = True
        mock_get_adapter.return_value.pending_access.return_value = PendingAccess()

        for number in range(2):
            user = CustomUser.objects.create_user(email="same@example.com", email_verified=False)
            client.force_login(user)
            client.post(reverse("add_email"), {"email": f"ok{number}@example.com"})
            user.delete()

        assert mock_send.call_count == 1

    def test_unauthenticated_redirect(self, client: Any) -> None:
        """Unauthenticated users are redirected."""
        response = client.get(reverse("add_email"))
        assert response.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# Confirm add email view
# ---------------------------------------------------------------------------


class TestConfirmAddEmailView:
    """Tests for confirm_add_email_view (step 2)."""

    def _set_session(
        self,
        client: Any,
        email: str = "new@example.com",
        code: str = "123456",
        expires_delta: timedelta | None = None,
    ) -> None:
        """Store a valid add-email session entry."""
        expires = timezone.now() + (expires_delta or timedelta(minutes=5))
        session = client.session
        session[_ADD_EMAIL_SESSION_KEY] = {
            "email": email,
            "code": code,
            "expires": expires.isoformat(),
            "attempts": 0,
            "event_slug": "",
        }
        session.save()

    def test_redirect_without_session(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Without session data, redirect to add_email."""
        client.force_login(discord_user)
        response = client.get(reverse("confirm_add_email"))
        assert response.status_code == HTTPStatus.FOUND
        assert reverse("add_email") in response.url

    def test_get_renders_form(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """GET with valid session should render the code form."""
        client.force_login(discord_user)
        self._set_session(client)
        response = client.get(reverse("confirm_add_email"))
        assert response.status_code == HTTPStatus.OK
        assert b"Verification Code" in response.content

    def test_correct_code_creates_email(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Correct code should create a verified EmailAddress and redirect."""
        client.force_login(discord_user)
        self._set_session(client, code="RPQJ-NBKC")
        response = client.post(reverse("confirm_add_email"), {"code": "RPQJ-NBKC"})
        assert response.status_code == HTTPStatus.FOUND
        assert reverse("socialaccount_connections") in response.url
        # Verify EmailAddress was created
        assert EmailAddress.objects.filter(
            user=discord_user,
            email="new@example.com",
            verified=True,
        ).exists()

    def test_code_is_case_insensitive(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Code comparison should be case-insensitive."""
        client.force_login(discord_user)
        self._set_session(client, code="RPQJ-NBKC")
        response = client.post(reverse("confirm_add_email"), {"code": "rpqj-nbkc"})
        assert response.status_code == HTTPStatus.FOUND
        assert EmailAddress.objects.filter(
            user=discord_user,
            email="new@example.com",
            verified=True,
        ).exists()

    @pytest.mark.parametrize("typed", ["rpqjnbkc", " RPQJ NBKC "])
    def test_code_works_without_its_dash(
        self, client: Any, discord_user: CustomUser, typed: str
    ) -> None:
        """The dash only helps reading, and the login form accepts a code without it."""
        client.force_login(discord_user)
        self._set_session(client, code="RPQJ-NBKC")
        response = client.post(reverse("confirm_add_email"), {"code": typed})
        assert response.status_code == HTTPStatus.FOUND

    def test_the_mailed_code_fits_the_form(
        self, client: Any, discord_user: CustomUser, ticket_api: None
    ) -> None:
        """
        A browser cuts typed text at ``maxlength``.

        The field allowed 6 characters while the mailed code has 9, so no code was ever right.
        """
        client.force_login(discord_user)
        client.post(reverse("add_email"), {"email": "new@example.com"})
        code = client.session[_ADD_EMAIL_SESSION_KEY]["code"]
        assert code in django_mail.outbox[0].body

        page = client.get(reverse("confirm_add_email")).content.decode()
        limit = re.search(r'maxlength="(\d+)"', page)
        typed = code[: int(limit[1])] if limit else code
        assert 'inputmode="numeric"' not in page
        client.post(reverse("confirm_add_email"), {"code": typed})

        assert EmailAddress.objects.filter(email="new@example.com", verified=True).exists()

    def test_a_code_with_an_accent_is_just_wrong(
        self, client: Any, discord_user: CustomUser
    ) -> None:
        """The constant-time comparison refuses non-ASCII text, which used to be a 500."""
        client.force_login(discord_user)
        self._set_session(client, code="RPQJ-NBKC")
        response = client.post(reverse("confirm_add_email"), {"code": "caf\u00e9"})
        assert response.status_code == HTTPStatus.OK
        assert b"incorrect" in response.content

    def test_incorrect_code_shows_error(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Wrong code should re-render with error."""
        client.force_login(discord_user)
        self._set_session(client, code="RPQJ-NBKC")
        response = client.post(reverse("confirm_add_email"), {"code": "XXXX-YYYY"})
        assert response.status_code == HTTPStatus.OK
        assert b"incorrect" in response.content

    def test_expired_code_redirects(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Expired code should redirect back to add_email."""
        client.force_login(discord_user)
        self._set_session(client, expires_delta=timedelta(minutes=-1))
        response = client.post(reverse("confirm_add_email"), {"code": "123456"})
        assert response.status_code == HTTPStatus.FOUND
        assert reverse("add_email") in response.url

    def test_max_attempts_exceeded(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """Exceeding max attempts should redirect back to add_email."""
        client.force_login(discord_user)
        self._set_session(client, code="RPQJ-NBKC")
        # Exhaust attempts
        for _ in range(4):
            client.post(reverse("confirm_add_email"), {"code": "XXXX-YYYY"})
        # Session should be cleared, next attempt redirects
        response = client.get(reverse("confirm_add_email"))
        assert response.status_code == HTTPStatus.FOUND

    def test_updates_user_email_if_different(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """If the verified email differs from the user's current email, update it."""
        client.force_login(discord_user)
        new_email = "different@example.com"
        self._set_session(client, email=new_email, code="TKLM-BVWZ")
        client.post(reverse("confirm_add_email"), {"code": "TKLM-BVWZ"})
        discord_user.refresh_from_db()
        assert discord_user.email == new_email

    def test_associates_with_event(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """The confirmed code applies everything the ticket earned, not just the event link."""
        event = baker.make(Event, slug="test-event", is_active=True)
        access = PendingAccess(
            event_id=event.pk,
            source=EventAccessGrant.Source.TICKET,
            ticket=TicketDetails(name="Ada Lovelace", ticket_id="T-1", volunteers=True),
        )
        client.force_login(discord_user)
        expires = timezone.now() + timedelta(minutes=5)
        session = client.session
        session[_ADD_EMAIL_SESSION_KEY] = {
            "email": "new@example.com",
            "code": "123456",
            "expires": expires.isoformat(),
            "attempts": 0,
            "event_slug": "test-event",
            "access": access.to_session(),
        }
        session.save()
        client.post(reverse("confirm_add_email"), {"code": "123456"})
        discord_user.refresh_from_db()
        assert discord_user.events.filter(pk=event.pk).exists()
        assert list(discord_user.tickets.values_list("ticket_id", flat=True)) == ["T-1"]
        assert set(discord_user.staff_events.values_list("pk", flat=True)) == {event.pk}
        assert discord_user.display_name == "Ada Lovelace"

    def test_unauthenticated_redirect(self, client: Any) -> None:
        """Unauthenticated users are redirected."""
        response = client.get(reverse("confirm_add_email"))
        assert response.status_code == HTTPStatus.FOUND

    def test_old_primary_email_demoted(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """When a new email is verified, the old primary EmailAddress is demoted."""
        old_email = EmailAddress.objects.create(
            user=discord_user,
            email="old@example.com",
            verified=True,
            primary=True,
        )
        client.force_login(discord_user)
        self._set_session(client, email="new-ticket@example.com", code="777777")
        client.post(reverse("confirm_add_email"), {"code": "777777"})
        old_email.refresh_from_db()
        assert old_email.primary is False
        new_email = EmailAddress.objects.get(user=discord_user, email="new-ticket@example.com")
        assert new_email.primary is True
        assert new_email.verified is True

    def test_pre_existing_unverified_email_gets_promoted(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """A matching EmailAddress that existed unverified must be updated, not duplicated."""
        existing = EmailAddress.objects.create(
            user=discord_user,
            email="reuse@example.com",
            verified=False,
            primary=False,
        )
        client.force_login(discord_user)
        self._set_session(client, email="reuse@example.com", code="999999")
        client.post(reverse("confirm_add_email"), {"code": "999999"})
        existing.refresh_from_db()
        assert existing.verified is True
        assert existing.primary is True
        # Still exactly one record for this address (not duplicated).
        rows = EmailAddress.objects.filter(user=discord_user, email="reuse@example.com")
        assert rows.count() == 1

    def test_email_taken_while_confirming(
        self,
        client: Any,
        discord_user: CustomUser,
    ) -> None:
        """An account created for the address after the code went out is an error, not a 500."""
        old = EmailAddress.objects.create(
            user=discord_user, email=discord_user.email, verified=True, primary=True
        )
        client.force_login(discord_user)
        self._set_session(client, email="race@example.com", code="555555")
        # Someone logs in with the address while the user waits for the code.
        CustomUser.objects.create_user(email="race@example.com")

        response = client.post(reverse("confirm_add_email"), {"code": "555555"})

        assert response.status_code == HTTPStatus.FOUND
        assert reverse("add_email") in response.url
        assert _ADD_EMAIL_SESSION_KEY not in client.session
        discord_user.refresh_from_db()
        old.refresh_from_db()
        assert discord_user.email == "discord-user@example.com"
        assert old.primary is True
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        assert any("already in use" in m for m in messages)

    def test_an_account_nobody_ever_claimed_makes_way(
        self, client: Any, discord_user: CustomUser, ticket_api: None
    ) -> None:
        """
        Trying the login form first, without entering the code, must not block the address.

        The attempt leaves an account behind. What an organizer has put on it moves along.
        """
        event = Event.objects.create(name="Conf", slug="conf", is_active=True)
        abandoned = CustomUser.objects.create_user(email="mine@example.com", email_verified=False)
        abandoned.events.add(event)
        client.force_login(discord_user)

        client.post(reverse("add_email"), {"email": "mine@example.com"})
        code = client.session[_ADD_EMAIL_SESSION_KEY]["code"]
        assert CustomUser.objects.filter(pk=abandoned.pk).exists(), "nothing is proven yet"
        client.post(reverse("confirm_add_email"), {"code": code})

        discord_user.refresh_from_db()
        assert discord_user.email == "mine@example.com"
        assert event in discord_user.events.all()
        assert not CustomUser.objects.filter(pk=abandoned.pk).exists()

    @pytest.mark.parametrize("claimed_by", ["login", "verification", "deletion"])
    def test_an_account_that_changes_just_before_the_merge(
        self, client: Any, discord_user: CustomUser, claimed_by: str
    ) -> None:
        """The check and the lock are not one step, so somebody can get in between them."""
        event = Event.objects.create(name="Conf", slug="conf", is_active=True)
        other = CustomUser.objects.create_user(email="mine@example.com", email_verified=False)
        other.events.add(event)
        client.force_login(discord_user)
        self._set_session(client, email="mine@example.com", code="RPQJ-NBKC")

        def _get_in_first(*_accounts: CustomUser) -> None:
            account = CustomUser.objects.filter(pk=other.pk)
            if claimed_by == "login":
                account.update(last_login=timezone.now())
            elif claimed_by == "verification":
                EmailAddress.objects.filter(user=other).update(verified=True)
            else:
                account.delete()

        with patch("users.merge._lock_staffing_of", side_effect=_get_in_first):
            response = client.post(reverse("confirm_add_email"), {"code": "RPQJ-NBKC"})

        discord_user.refresh_from_db()
        if claimed_by == "deletion":
            assert discord_user.email == "mine@example.com"
            return
        assert reverse("add_email") in response.url
        assert CustomUser.objects.filter(pk=other.pk).exists()
        assert not discord_user.events.exists()

    @pytest.mark.parametrize(
        "change",
        [{"is_active": False}, {"is_staff": True}, {"last_login": timezone.now()}],
        ids=["deactivated", "staff", "used"],
    )
    def test_an_account_somebody_uses_does_not_make_way(
        self, client: Any, discord_user: CustomUser, ticket_api: None, change: dict[str, Any]
    ) -> None:
        """An unverified address alone does not make an account disposable."""
        other = CustomUser.objects.create_user(email="mine@example.com", email_verified=False)
        CustomUser.objects.filter(pk=other.pk).update(**change)
        client.force_login(discord_user)

        response = client.post(reverse("add_email"), {"email": "mine@example.com"})

        assert b"already in use" in response.content
        assert not django_mail.outbox


# ---------------------------------------------------------------------------
# Error message override
# ---------------------------------------------------------------------------


class TestCustomErrorMessages:
    """Verify the custom error_messages on SocialAccountAdapter."""

    def test_no_password_message_mentions_email(self) -> None:
        """The overridden no_password message should mention adding an email."""
        adapter = SocialAccountAdapter()
        msg = str(adapter.error_messages["no_password"])
        assert "email" in msg.lower()
        assert "password" not in msg.lower() or "without" in msg.lower()

    def test_email_not_authorized_message(self) -> None:
        """The email_not_authorized message should mention ticket purchase."""
        adapter = SocialAccountAdapter()
        msg = str(adapter.error_messages["email_not_authorized"])
        assert "ticket" in msg.lower()


# ---------------------------------------------------------------------------
# can_login_by_email on AccountAdapter
# ---------------------------------------------------------------------------


class TestCanLoginByEmail:
    """Verify AccountAdapter.can_login_by_email checks the validation API."""

    def test_privileged_email_always_allowed(self, settings: Any) -> None:
        """Whitelisted emails bypass the validation API."""
        settings.AUTHORIZED_EMAILS_WHITELIST = ["vip@example.com"]
        adapter = AccountAdapter()
        assert adapter.can_login_by_email("vip@example.com") is True

    @patch("users.adapters.AccountAdapter._call_validation_api")
    def test_api_validated_email_allowed(self, mock_api: Any) -> None:
        """Email recognized by the validation API should return True."""
        baker.make(Event, is_active=True, validation_api_url="https://api.test/validate")
        mock_api.return_value = {"valid": True}
        adapter = AccountAdapter()
        assert adapter.can_login_by_email("ticket@example.com") is True
        mock_api.assert_called_once()

    @patch("users.adapters.AccountAdapter._call_validation_api")
    def test_api_rejected_email_denied(self, mock_api: Any) -> None:
        """Email NOT recognized by the validation API should return False."""
        baker.make(Event, is_active=True, validation_api_url="https://api.test/validate")
        mock_api.return_value = {"valid": False}
        adapter = AccountAdapter()
        assert adapter.can_login_by_email("stranger@example.com") is False

    def test_no_api_configured_denies(self, settings: Any) -> None:
        """Without any validation API, non-privileged emails are denied."""
        settings.EMAIL_VALIDATION_API_URL_FALLBACK = ""
        adapter = AccountAdapter()
        assert adapter.can_login_by_email("nobody@example.com") is False

    @patch("users.adapters.AccountAdapter._call_validation_api")
    def test_fallback_api_used(self, mock_api: Any, settings: Any) -> None:
        """Fallback API URL should be used when no event has validation_api_url."""
        settings.EMAIL_VALIDATION_API_URL_FALLBACK = "https://fallback.test/validate"
        mock_api.return_value = {"valid": True}
        adapter = AccountAdapter()
        assert adapter.can_login_by_email("fallback@example.com") is True
        mock_api.assert_called_once_with("fallback@example.com", "https://fallback.test/validate")

    @patch("users.adapters.AccountAdapter._call_validation_api")
    def test_api_error_denies(self, mock_api: Any, settings: Any) -> None:
        """API errors should deny disconnect (fail closed)."""
        settings.EMAIL_VALIDATION_API_URL_FALLBACK = "https://fallback.test/validate"
        mock_api.side_effect = Exception("connection refused")
        adapter = AccountAdapter()
        assert adapter.can_login_by_email("broken@example.com") is False


def test_connections_view_no_n_plus_one(
    client: Any,
    email_user: CustomUser,
    email_user_with_discord: SocialAccount,
) -> None:
    """Connections page stays O(1) in SQL queries across many emails and active events."""
    for idx in range(5):
        EmailAddress.objects.create(
            user=email_user,
            email=f"extra-{idx}@example.com",
            verified=True,
            primary=False,
        )
        baker.make(Event, is_active=True, slug=f"conn-evt-{idx}", name=f"Conn {idx}")

    client.force_login(email_user)
    with assert_no_n_plus_one():
        response = client.get(reverse("socialaccount_connections"))
    assert response.status_code == HTTPStatus.OK


class TestTicketCheckLimit:
    """Reloading the account pages must not flood the ticket shop, nor wait inside a transaction."""

    @pytest.mark.django_db(transaction=True)
    def test_account_pages_limit_the_calls_and_hold_no_transaction(
        self,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
        monkeypatch: Any,
    ) -> None:
        """Three APIs that say no, asked by both pages and by the form that removes Discord."""
        for number in range(3):
            api = f"https://tickets-{number}.example.com/"
            baker.make(Event, slug=f"e{number}", is_active=True, validation_api_url=api)
        in_transaction: list[bool] = []

        def no_ticket(*_args: Any) -> dict[str, bool]:
            in_transaction.append(connection.in_atomic_block)
            return {"valid": False}

        monkeypatch.setattr(AccountAdapter, "_call_validation_api", staticmethod(no_ticket))
        monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", value=True)
        client.force_login(email_user)
        connections = reverse("socialaccount_connections")
        for _load in range(10):
            client.get(connections)
            client.get(reverse("add_email"))
            client.post(connections, {"account": email_user_with_discord.pk})

        # Two minutes at most, ten rounds in each, three APIs.
        assert len(in_transaction) <= 2 * 10 * 3
        assert not any(in_transaction)
        assert SocialAccount.objects.filter(pk=email_user_with_discord.pk).exists()


class TestAddEmailMailAndAttempts:
    """What happens when the mail does not go out, and when codes are tried at the same time."""

    @patch("users.views_connections.get_adapter")
    def test_a_refused_address_is_a_form_error(
        self, get_adapter: Any, client: Any, discord_user: CustomUser, caplog: Any
    ) -> None:
        """The page says so, and the address stays out of the logs."""
        get_adapter.return_value.is_email_authorized.return_value = True
        client.force_login(discord_user)
        refused = SMTPRecipientsRefused({"new@example.com": (550, b"no")})
        with patch("users.views_connections.send_mail", side_effect=refused):
            response = client.post(reverse("add_email"), {"email": "new@example.com"})
        assert response.status_code == HTTPStatus.OK
        assert "could not send" in response.content.decode()
        assert "new@example.com" not in caplog.text
        assert _ADD_EMAIL_SESSION_KEY not in client.session

    def test_parallel_wrong_codes_share_one_allowance(
        self, client: Any, discord_user: CustomUser
    ) -> None:
        """Each request here reads the same stored session, as parallel ones do."""
        client.force_login(discord_user)
        expires = (timezone.now() + timedelta(minutes=5)).isoformat()
        codes = []
        for _ in range(4):
            session = client.session
            session[_ADD_EMAIL_SESSION_KEY] = {
                "email": "n@example.com",
                "code": "BBBB-CCCC",
                "expires": expires,
            }
            session.save()
            codes.append(client.post(reverse("confirm_add_email"), {"code": "XXXX"}).status_code)
        assert codes == [200, 200, 200, 302]


class TestNoticesAboutSignInMethods:
    """Whoever adds or removes a sign-in method in an open session must not go unnoticed."""

    @pytest.fixture
    def confirm(self, client: Any, email_user: CustomUser) -> Callable[..., Any]:
        """Return a function that enters the right code for a second address."""

        def enter_code(new: str = "new@example.com") -> Any:
            client.force_login(email_user)
            session = client.session
            session[_ADD_EMAIL_SESSION_KEY] = {
                "email": new,
                "code": "RPQJ-NBKC",
                "expires": (timezone.now() + timedelta(minutes=5)).isoformat(),
            }
            session.save()
            return client.post(reverse("confirm_add_email"), {"code": "RPQJ-NBKC"})

        return enter_code

    def test_the_old_address_is_told_about_the_new_one(
        self, confirm: Callable[..., Any], django_capture_on_commit_callbacks: Any
    ) -> None:
        """Only the new address got the code."""
        with django_capture_on_commit_callbacks(execute=True):
            confirm()

        assert [mail.to for mail in django_mail.outbox] == [["email-user@example.com"]]
        body = str(django_mail.outbox[0].body)
        assert "new@example.com is now the main address" in body
        assert "email-user@example.com still works" in body

    def test_a_lookalike_does_not_silence_the_notice(
        self, confirm: Callable[..., Any], django_capture_on_commit_callbacks: Any
    ) -> None:
        """PostgreSQL takes the dotless i for an ordinary one, so ``iexact`` skipped the owner."""
        with django_capture_on_commit_callbacks(execute=True):
            confirm("ema\u0131l-user@example.com")

        assert [mail.to for mail in django_mail.outbox] == [["email-user@example.com"]]

    def test_a_mail_server_that_is_down_does_not_undo_the_change(
        self, confirm: Callable[..., Any], django_capture_on_commit_callbacks: Any, caplog: Any
    ) -> None:
        """The address is saved, and none of them gets into the log."""
        refused = SMTPRecipientsRefused({"email-user@example.com": (550, b"no")})
        with (
            patch("django.core.mail.EmailMessage.send", side_effect=refused),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = confirm()

        assert response["Location"] == reverse("socialaccount_connections")
        assert EmailAddress.objects.filter(email="new@example.com", verified=True).exists()
        assert "Could not send an account notice" in caplog.text
        assert "email-user@example.com" not in caplog.text

    @pytest.mark.usefixtures("ticket_api")
    def test_removing_discord_is_announced(
        self,
        client: Any,
        email_user: CustomUser,
        email_user_with_discord: SocialAccount,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        """The notice comes from allauth, in the portal's own wording around it."""
        client.force_login(email_user)
        with django_capture_on_commit_callbacks(execute=True):
            client.post(
                reverse("socialaccount_connections"), {"account": email_user_with_discord.pk}
            )
        assert not SocialAccount.objects.filter(user=email_user).exists()
        assert [mail.to for mail in django_mail.outbox] == [["email-user@example.com"]]
        assert "sign-in methods of your account" in str(django_mail.outbox[0].body)
