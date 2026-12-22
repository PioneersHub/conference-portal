"""Tests for the event access a login earns, held until the login completes."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from allauth.account.authentication import AUTHENTICATION_METHODS_SESSION_KEY
from allauth.account.models import EmailAddress
from django.test import RequestFactory
from django.utils import timezone

from events.models import Event
from users.adapters import AccountAdapter
from users.models import CustomUser, EventAccessGrant
from users.pending_access import (
    LOGIN_SESSION_KEY,
    PendingAccess,
    apply_pending_login_access,
    clear_login_access,
    remember_login_access,
)
from users.ticket_details import TicketDetails


if TYPE_CHECKING:
    from pytest_django import Settings


class _Request:
    """The one part of a request these functions use."""

    def __init__(self, *, code_email: str | None = None) -> None:
        self.session: dict[str, Any] = {}
        if code_email is not None:
            self.session[AUTHENTICATION_METHODS_SESSION_KEY] = [
                {"method": "code", "email": code_email},
            ]


@pytest.fixture
def event() -> Event:
    """Return an active event."""
    return Event.objects.create(name="Conf", slug="conf", year=2099, is_active=True)


def _pending(event: Event) -> PendingAccess:
    return PendingAccess(
        event_id=event.pk,
        source=EventAccessGrant.Source.TICKET,
        ticket=TicketDetails(name="Ada Lovelace", volunteers=True),
    )


@pytest.mark.django_db
class TestApplyPendingLoginAccess:
    """What the login earned lands only on an account that owns the email it was earned for."""

    def test_owner_of_the_email_gets_it(self, event: Event) -> None:
        """The account the code was sent to gets access, name and staff rights."""
        user = CustomUser.objects.create_user(email="ada@example.com")
        request = _Request(code_email="ada@example.com")
        remember_login_access(request, "Ada@Example.com", _pending(event))  # type: ignore[arg-type]

        apply_pending_login_access(request, user)  # type: ignore[arg-type]

        user.refresh_from_db()
        assert user.events.filter(pk=event.pk).exists()
        assert user.display_name == "Ada Lovelace"
        assert set(user.staff_events.values_list("pk", flat=True)) == {event.pk}
        assert LOGIN_SESSION_KEY not in request.session

    def test_older_verified_address_counts(self, event: Event) -> None:
        """An address the account verified earlier still proves ownership when confirmed by code."""
        user = CustomUser.objects.create_user(email="new@example.com")
        EmailAddress.objects.create(user=user, email="old@example.com", verified=True)
        request = _Request(code_email="old@example.com")
        remember_login_access(request, "old@example.com", _pending(event))  # type: ignore[arg-type]

        apply_pending_login_access(request, user)  # type: ignore[arg-type]

        assert user.events.filter(pk=event.pk).exists()

    def test_social_login_cannot_claim_pending_code_access(self, event: Event) -> None:
        """A Discord login on the same session must not claim access stashed for a login code."""
        user = CustomUser.objects.create_user(email="personal@example.com")
        EmailAddress.objects.create(user=user, email="old-work@example.com", verified=True)
        request = _Request()
        request.session[AUTHENTICATION_METHODS_SESSION_KEY] = [
            {"method": "socialaccount", "provider": "discord"},
        ]
        remember_login_access(request, "old-work@example.com", _pending(event))  # type: ignore[arg-type]

        apply_pending_login_access(request, user)  # type: ignore[arg-type]

        user.refresh_from_db()
        assert not user.events.exists()
        assert not user.staff_events.exists()
        assert user.display_name == ""
        assert LOGIN_SESSION_KEY not in request.session

    def test_non_code_login_without_auth_records_gets_nothing(self, event: Event) -> None:
        """A password or direct login with no code record does not apply pending code access."""
        user = CustomUser.objects.create_user(email="ada@example.com")
        request = _Request()
        remember_login_access(request, "ada@example.com", _pending(event))  # type: ignore[arg-type]

        apply_pending_login_access(request, user)  # type: ignore[arg-type]

        assert not user.events.exists()
        assert LOGIN_SESSION_KEY not in request.session

    def test_code_for_different_email_on_same_account_gets_nothing(self, event: Event) -> None:
        """Confirming a code for one address does not apply access stashed for another address."""
        user = CustomUser.objects.create_user(email="primary@example.com")
        EmailAddress.objects.create(user=user, email="other@example.com", verified=True)
        request = _Request(code_email="primary@example.com")
        remember_login_access(request, "other@example.com", _pending(event))  # type: ignore[arg-type]

        apply_pending_login_access(request, user)  # type: ignore[arg-type]

        assert not user.events.exists()

    def test_clear_login_access_drops_pending_key(self, event: Event) -> None:
        """Clearing removes stashed pending access without touching anything else."""
        request = _Request()
        remember_login_access(request, "ada@example.com", _pending(event))  # type: ignore[arg-type]
        clear_login_access(request)  # type: ignore[arg-type]
        assert LOGIN_SESSION_KEY not in request.session

    def test_other_account_gets_nothing(self, event: Event) -> None:
        """A different account logging in on the same session does not inherit the access."""
        other = CustomUser.objects.create_user(email="mallory@example.com")
        request = _Request(code_email="ada@example.com")
        remember_login_access(request, "ada@example.com", _pending(event))  # type: ignore[arg-type]

        apply_pending_login_access(request, other)  # type: ignore[arg-type]

        assert not other.events.exists()
        assert LOGIN_SESSION_KEY not in request.session

    def test_deactivated_event_grants_nothing(self, event: Event) -> None:
        """An event switched off between the code request and the login is not handed out."""
        user = CustomUser.objects.create_user(email="ada@example.com")
        request = _Request(code_email="ada@example.com")
        remember_login_access(request, "ada@example.com", _pending(event))  # type: ignore[arg-type]
        Event.objects.filter(pk=event.pk).update(is_active=False)

        apply_pending_login_access(request, user)  # type: ignore[arg-type]

        assert not user.events.exists()

    @pytest.mark.parametrize("stored", [None, "junk", {"ticket": {"bogus": 1}}])
    def test_missing_or_malformed_session_is_ignored(self, stored: object) -> None:
        """Nothing to apply is not an error, and neither is a session written by other code."""
        user = CustomUser.objects.create_user(email="ada@example.com")
        request = _Request()
        if stored is not None:
            request.session[LOGIN_SESSION_KEY] = stored

        apply_pending_login_access(request, user)  # type: ignore[arg-type]

        assert not user.events.exists()

    def test_request_without_session_is_ignored(self) -> None:
        """A login outside a browser session (a test client helper, say) has nothing pending."""
        user = CustomUser.objects.create_user(email="ada@example.com")
        apply_pending_login_access(RequestFactory().get("/"), user)
        apply_pending_login_access(None, user)
        assert not user.events.exists()

    def test_access_older_than_the_code_expires(self, event: Event, settings: Settings) -> None:
        """
        An abandoned code request does not wait in the session for whatever login comes next.

        A login code is only good for ``ACCOUNT_LOGIN_BY_CODE_TIMEOUT``, so a login that completes
        later did not come from that code (a Discord sign-in hours later, say).
        """
        settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT = 300
        user = CustomUser.objects.create_user(email="ada@example.com")
        # Proven by the right code, so the expiry is the only thing left to refuse it.
        request = _Request(code_email="ada@example.com")
        remember_login_access(request, "ada@example.com", _pending(event))  # type: ignore[arg-type]

        later = timezone.now() + timedelta(seconds=301)
        with patch("users.pending_access.timezone.now", return_value=later):
            apply_pending_login_access(request, user)  # type: ignore[arg-type]

        assert not user.events.exists()
        assert user.display_name == ""
        assert LOGIN_SESSION_KEY not in request.session

    def test_open_registration_needs_the_event_still_public(self, event: Event) -> None:
        """An event that stopped being public no longer lets anyone in without a ticket."""
        Event.objects.filter(pk=event.pk).update(visibility=Event.Visibility.PUBLIC)
        pending = PendingAccess(event_id=event.pk, source=EventAccessGrant.Source.OPEN_REGISTRATION)
        user = CustomUser.objects.create_user(email="ada@example.com")
        Event.objects.filter(pk=event.pk).update(visibility=Event.Visibility.HIDDEN)

        pending.apply(user)

        assert not user.events.exists()

    def test_open_registration_on_a_public_event_is_granted(self, event: Event) -> None:
        """The re-check does not get in the way while the event is still public."""
        Event.objects.filter(pk=event.pk).update(visibility=Event.Visibility.PUBLIC)
        pending = PendingAccess(event_id=event.pk, source=EventAccessGrant.Source.OPEN_REGISTRATION)
        user = CustomUser.objects.create_user(email="ada@example.com")

        pending.apply(user)

        assert user.events.filter(pk=event.pk).exists()

    def test_whitelisted_login_records_privileged_grant_source(
        self,
        event: Event,
        settings: Any,
    ) -> None:
        """Whitelisted logins record PRIVILEGED instead of mislabeling as TICKET."""
        settings.AUTHORIZED_EMAILS_WHITELIST = ["vip@example.com"]
        adapter = AccountAdapter()
        adapter._selected_event = event

        assert adapter.is_email_authorized("vip@example.com") is True
        pending = adapter.pending_access()
        assert pending.source == EventAccessGrant.Source.PRIVILEGED
