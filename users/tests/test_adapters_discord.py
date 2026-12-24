"""Tests for the Discord social account adapter."""

import contextlib
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from allauth.account.models import EmailAddress
from allauth.core.context import request_context
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import get_adapter as get_social_adapter
from allauth.socialaccount.internal.flows.login import complete_login
from allauth.socialaccount.models import SocialAccount, SocialLogin, SocialToken
from allauth.socialaccount.providers.base.constants import AuthProcess
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.test import RequestFactory
from django.urls import reverse
from model_bakery import baker

from events.models import DiscordRoleRights, Event
from users.adapters import AccountAdapter
from users.adapters_social import SocialAccountAdapter, _DiscordNotInGuildError
from users.admin import CustomUserAdmin
from users.discord_rights import give_admin_flags, sync_discord_rights, take_back_admin_flags
from users.models import EventAccessGrant, grant_event_access


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test.client import Client
    from pytest_django import Settings


pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

DISCORD_ROLES_MAP = {
    "attendee": "111",
    "organiser": "222",
    "session_chair": "333",
    "program": "444",
    "diversity": "555",
    "steering": "666",
    "volunteer": "777",
}


def _make_sociallogin(
    *,
    provider: str = "discord",
    email: str = "user@example.com",
    verified: bool = True,
    is_existing: bool = False,
    user: Any = None,
    token: str = "fake-token",
    extra_data: dict[str, Any] | None = None,
    process: str = "login",
) -> MagicMock:
    """Build a mock sociallogin object for testing."""
    sl = MagicMock()
    sl.state = {"process": process}
    sl.account.provider = provider
    sl.account.extra_data = extra_data or {"email": email, "verified": verified}
    sl.is_existing = is_existing
    sl.user = user
    sl.token.token = token
    return sl


def _moderator_by_role(user_model: type[Any]) -> Any:
    """Return a user who moderates one event because of a Discord role."""
    event = Event.objects.create(slug="evt", name="E", year=2026)
    DiscordRoleRights.objects.create(event=event, role="session_chair", moderate=True)
    user = user_model.objects.create_user(email="moderator@test.com")
    sync_discord_rights(user, {"session_chair"})
    assert user.moderated_events.exists()
    return user


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def adapter() -> SocialAccountAdapter:
    """Return a fresh SocialAccountAdapter instance."""
    return SocialAccountAdapter()


@pytest.fixture
def rf() -> RequestFactory:
    """Return a Django RequestFactory."""
    return RequestFactory()


@pytest.fixture
def discord_settings(settings: Any) -> Any:
    """Configure the standard Discord settings for tests."""
    settings.DISCORD_GUILD_ID = "999"
    settings.DISCORD_ROLES = DISCORD_ROLES_MAP
    settings.DISCORD_ALLOWED_ROLES = ["attendee", "organiser", "session_chair", "steering"]
    settings.DISCORD_ADMIN_ROLES = ["organiser", "steering"]
    settings.DISCORD_API_TIMEOUT = 1
    # Social account provider config (needed for allauth)
    settings.SOCIALACCOUNT_PROVIDERS = {
        "discord": {
            "SCOPE": ["identify", "email", "guilds.members.read"],
            "APPS": [{"client_id": "test-id", "secret": "test-secret"}],
        },
    }
    return settings


# ---------------------------------------------------------------------------
# _fetch_member_role_ids
# ---------------------------------------------------------------------------


class TestFetchMemberRoleIds:
    """Tests for the _fetch_member_role_ids static method."""

    @patch("users.adapters_social.httpx2.get")
    def test_returns_role_ids(self, mock_get: MagicMock) -> None:
        """Successful API call returns the set of role IDs."""
        mock_get.return_value = MagicMock(
            status_code=200,
            json=lambda: {"roles": ["111", "222"]},
        )
        mock_get.return_value.raise_for_status = MagicMock()
        result = SocialAccountAdapter._fetch_member_role_ids("tok", "999")
        assert result == {"111", "222"}

    @patch("users.adapters_social.httpx2.get")
    def test_not_found_raises(self, mock_get: MagicMock) -> None:
        """A 404 response raises _DiscordNotInGuildError."""
        mock_get.return_value = MagicMock(status_code=404)
        with pytest.raises(_DiscordNotInGuildError):
            SocialAccountAdapter._fetch_member_role_ids("tok", "999")

    @patch("users.adapters_social.httpx2.get")
    def test_server_error_raises(self, mock_get: MagicMock) -> None:
        """A 500 response raises httpx2.HTTPStatusError."""
        resp = httpx2.Response(500, request=httpx2.Request("GET", "http://x"))
        mock_get.return_value = resp
        with pytest.raises(httpx2.HTTPStatusError):
            SocialAccountAdapter._fetch_member_role_ids("tok", "999")

    @pytest.mark.parametrize("body", [b"<html>Bad gateway</html>", b'["111"]'])
    @patch("users.adapters_social.httpx2.get")
    def test_body_that_is_not_a_json_object_raises_value_error(
        self, mock_get: MagicMock, body: bytes
    ) -> None:
        """An HTML error page or a JSON list is a bad reply, not a crash further down."""
        mock_get.return_value = httpx2.Response(
            200, content=body, request=httpx2.Request("GET", "http://x")
        )
        # JSONDecodeError for the HTML page, TypeError for the list.
        with pytest.raises((ValueError, TypeError)):
            SocialAccountAdapter._fetch_member_role_ids("tok", "999")


# ---------------------------------------------------------------------------
# _match_allowed_roles
# ---------------------------------------------------------------------------


class TestMatchAllowedRoles:
    """Tests for the _match_allowed_roles helper."""

    def test_matching_roles(self, adapter: SocialAccountAdapter, discord_settings: Any) -> None:
        """Role IDs that match allowed names are returned."""
        result = adapter._match_allowed_roles({"111", "222"})
        assert result == {"attendee", "organiser"}

    def test_no_match(self, adapter: SocialAccountAdapter, discord_settings: Any) -> None:
        """Unknown role IDs yield an empty set."""
        result = adapter._match_allowed_roles({"999"})
        assert result == set()

    def test_non_allowed_role_excluded(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
    ) -> None:
        """A role in DISCORD_ROLES but not in DISCORD_ALLOWED_ROLES is excluded."""
        # "program" is in DISCORD_ROLES but not in DISCORD_ALLOWED_ROLES for this test
        discord_settings.DISCORD_ALLOWED_ROLES = ["attendee"]
        result = adapter._match_allowed_roles({"111", "444"})
        assert result == {"attendee"}


# ---------------------------------------------------------------------------
# _grant_role_permissions
# ---------------------------------------------------------------------------


class TestGrantRolePermissions:
    """Tests for the _grant_role_permissions helper (additive; used on connect & signup)."""

    def test_admin_role_grants_superuser_and_staff(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A user with an admin role gets is_superuser=True and is_staff=True."""
        user = user_model.objects.create_user(email="admin@test.com")
        adapter._grant_role_permissions(user, {"organiser"})
        user.refresh_from_db()
        assert user.is_superuser is True
        assert user.is_staff is True

    def test_mapped_role_gives_event_rights_and_no_staff_status(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A role listed on an event gives its rights there, and no way into the admin site."""
        event = Event.objects.create(slug="evt", name="E", year=2026)
        DiscordRoleRights.objects.create(event=event, role="session_chair", moderate=True)
        user = user_model.objects.create_user(email="staff@test.com")
        adapter._grant_role_permissions(user, {"session_chair"})
        user.refresh_from_db()
        assert user.is_superuser is False
        assert user.is_staff is False
        assert list(user.moderated_events.all()) == [event]

    def test_regular_role_no_elevation(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A user with only a regular role keeps default permissions."""
        user = user_model.objects.create_user(email="reg@test.com")
        adapter._grant_role_permissions(user, {"attendee"})
        user.refresh_from_db()
        assert user.is_superuser is False
        assert user.is_staff is False

    def test_no_save_when_no_elevation(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """The account is not saved if no admin role is matched."""
        user = user_model.objects.create_user(email="ok@test.com")
        with patch.object(user, "save") as mock_save:
            adapter._grant_role_permissions(user, {"attendee"})
            mock_save.assert_not_called()

    def test_empty_admin_roles(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """Empty DISCORD_ADMIN_ROLES never elevate."""
        discord_settings.DISCORD_ADMIN_ROLES = []
        user = user_model.objects.create_user(email="noperms@test.com")
        adapter._grant_role_permissions(user, {"organiser", "session_chair"})
        user.refresh_from_db()
        assert user.is_superuser is False
        assert user.is_staff is False

    def test_never_demotes_existing_superuser(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A pre-existing superuser is not demoted when the Discord roles don't include admin."""
        user = user_model.objects.create_user(email="admin@test.com")
        user.is_superuser = True
        user.is_staff = True
        user.save(update_fields=["is_superuser", "is_staff"])
        adapter._grant_role_permissions(user, {"session_chair"})
        user.refresh_from_db()
        assert user.is_superuser is True
        assert user.is_staff is True

    def test_never_demotes_existing_staff(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A pre-existing staff user is not demoted when Discord roles grant no elevation."""
        user = user_model.objects.create_user(email="staff@test.com")
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        adapter._grant_role_permissions(user, {"attendee"})
        user.refresh_from_db()
        assert user.is_staff is True

    def test_promotes_existing_staff_to_superuser(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A staff-only user gets promoted to superuser when Discord roles include admin."""
        user = user_model.objects.create_user(email="staff@test.com")
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        adapter._grant_role_permissions(user, {"organiser"})
        user.refresh_from_db()
        assert user.is_superuser is True
        assert user.is_staff is True


# ---------------------------------------------------------------------------
# pre_social_login
# ---------------------------------------------------------------------------


class TestPreSocialLogin:
    """Tests for the pre_social_login hook."""

    def test_non_discord_provider_passes_through(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
    ) -> None:
        """Providers other than Discord are ignored."""
        sl = _make_sociallogin(provider="google")
        request = rf.get("/")
        adapter.pre_social_login(request, sl)  # Should not raise

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_not_in_guild_rejected(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
    ) -> None:
        """A user who is not in the guild is rejected."""
        mock_fetch.side_effect = _DiscordNotInGuildError
        sl = _make_sociallogin()
        request = rf.get("/")
        with pytest.raises(ImmediateHttpResponse) as exc_info:
            adapter.pre_social_login(request, sl)
        assert "not_in_server" in exc_info.value.response.headers["Location"]

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_http_error_rejected(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
    ) -> None:
        """An HTTP error during the role check redirects with discord_error."""
        mock_fetch.side_effect = httpx2.HTTPError("fail")
        sl = _make_sociallogin()
        request = rf.get("/")
        with pytest.raises(ImmediateHttpResponse) as exc_info:
            adapter.pre_social_login(request, sl)
        assert "discord_error" in exc_info.value.response.headers["Location"]

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_malformed_reply_rejected(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
    ) -> None:
        """A reply that is not a JSON object shows the Discord error page, not a 500."""
        mock_fetch.side_effect = ValueError("not JSON")
        sl = _make_sociallogin()
        request = rf.get("/")
        with pytest.raises(ImmediateHttpResponse) as exc_info:
            adapter.pre_social_login(request, sl)
        assert "discord_error" in exc_info.value.response.headers["Location"]

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_no_allowed_roles_rejected(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
    ) -> None:
        """A user with no allowed roles is rejected."""
        mock_fetch.return_value = {"999"}  # No matching role ID
        sl = _make_sociallogin()
        request = rf.get("/")
        with pytest.raises(ImmediateHttpResponse) as exc_info:
            adapter.pre_social_login(request, sl)
        assert "missing_role" in exc_info.value.response.headers["Location"]

    @pytest.mark.parametrize("left_the_server", [True, False])
    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_a_refused_login_takes_the_event_rights_back(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
        left_the_server: bool,  # noqa: FBT001
    ) -> None:
        """Without any role they can still sign in by email, but no longer moderate."""
        user = _moderator_by_role(user_model)
        if left_the_server:
            mock_fetch.side_effect = _DiscordNotInGuildError
        else:
            mock_fetch.return_value = {"999"}

        request = rf.get("/")
        sociallogin = _make_sociallogin(is_existing=True, user=user)
        with pytest.raises(ImmediateHttpResponse):
            adapter.pre_social_login(request, sociallogin)

        assert not user.moderated_events.exists()

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_a_discord_outage_takes_nothing_back(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """No answer about the roles is not the same as having none."""
        user = _moderator_by_role(user_model)
        mock_fetch.side_effect = httpx2.HTTPError("fail")

        request = rf.get("/")
        sociallogin = _make_sociallogin(is_existing=True, user=user)
        with pytest.raises(ImmediateHttpResponse):
            adapter.pre_social_login(request, sociallogin)

        assert user.moderated_events.exists()

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_a_refused_connect_leaves_the_owner_alone(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """Someone else connecting the Discord account must not change its owner's rights."""
        owner = _moderator_by_role(user_model)
        mock_fetch.return_value = {"999"}
        request = rf.get("/")
        request.user = user_model.objects.create_user(email="someone-else@test.com")
        login = _make_sociallogin(is_existing=True, user=owner, process="connect")

        with pytest.raises(ImmediateHttpResponse):
            adapter.pre_social_login(request, login)

        assert owner.moderated_events.exists()

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_existing_social_account_passes_through(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """An existing social account just passes through without touching permissions."""
        user = user_model.objects.create_user(email="existing@test.com")
        mock_fetch.return_value = {"111"}  # attendee
        sl = _make_sociallogin(is_existing=True, user=user)
        request = rf.get("/")
        adapter.pre_social_login(request, sl)
        # Permissions should NOT be modified for existing users
        user.refresh_from_db()
        assert user.is_superuser is False
        assert user.is_staff is False

    @patch.object(SocialAccountAdapter, "_add_default_event")
    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_existing_inactive_user_skips_side_effects(
        self,
        mock_fetch: MagicMock,
        mock_add_event: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A deactivated existing social account is not re-linked to events on login."""
        user = user_model.objects.create_user(email="banned@test.com", is_active=False)
        mock_fetch.return_value = {"111"}  # attendee
        sl = _make_sociallogin(is_existing=True, user=user)
        request = rf.get("/")
        adapter.pre_social_login(request, sl)
        mock_add_event.assert_not_called()

    @patch.object(SocialAccountAdapter, "_try_merge_accounts")
    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_existing_account_with_different_authenticated_user_triggers_merge(
        self,
        mock_fetch: MagicMock,
        mock_merge: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """Connecting a Discord account that belongs to someone else tries to merge it."""
        orphan = user_model.objects.create_user(email="orphan@test.com")
        current = user_model.objects.create_user(email="current@test.com")
        mock_fetch.return_value = {"111"}
        sl = _make_sociallogin(is_existing=True, user=orphan, process="connect")
        request = rf.get("/")
        request.user = current
        adapter.pre_social_login(request, sl)
        mock_merge.assert_called_once_with(request, sl)

    @patch.object(SocialAccountAdapter, "_add_default_event")
    @patch.object(SocialAccountAdapter, "_try_merge_accounts")
    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_declined_merge_leaves_the_owner_account_alone(
        self,
        mock_fetch: MagicMock,
        mock_merge: MagicMock,
        mock_add_event: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A merge that is declined adds no event to the account that keeps the Discord link."""
        owner = user_model.objects.create_user(email="owner@test.com")
        current = user_model.objects.create_user(email="current@test.com")
        mock_fetch.return_value = {"111"}
        mock_merge.return_value = None  # declined: it returns instead of redirecting
        sl = _make_sociallogin(is_existing=True, user=owner, process="connect")
        request = rf.get("/")
        request.user = current
        adapter.pre_social_login(request, sl)
        mock_add_event.assert_not_called()

    @patch.object(SocialAccountAdapter, "_try_merge_accounts")
    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_plain_login_while_someone_else_is_logged_in_never_merges(
        self,
        mock_fetch: MagicMock,
        mock_merge: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """
        Signing in with Discord in a browser where another user is logged in deletes no account.

        Merging deletes the Discord owner's account and moves its rights, so it must follow an
        explicit request to connect, never a sign-in that happens to find a stale session.
        """
        owner = user_model.objects.create_user(email="owner@test.com")
        still_logged_in = user_model.objects.create_user(email="other@test.com")
        mock_fetch.return_value = {"111"}
        sl = _make_sociallogin(is_existing=True, user=owner, process="login")
        request = rf.get("/")
        request.user = still_logged_in
        adapter.pre_social_login(request, sl)
        mock_merge.assert_not_called()

    @patch.object(SocialAccountAdapter, "_connect_to_existing_account")
    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_connecting_discord_never_links_by_email(
        self,
        mock_fetch: MagicMock,
        mock_connect: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """While a logged-in user connects Discord, a matching email elsewhere is not used."""
        mock_fetch.return_value = {"111"}
        sl = _make_sociallogin(email="match@test.com", process="connect")
        request = rf.get("/")
        request.user = user_model.objects.create_user(email="current@test.com")
        adapter.pre_social_login(request, sl)
        mock_connect.assert_not_called()

    @patch.object(SocialAccountAdapter, "_connect_to_existing_account")
    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_new_login_connects_to_existing_email_account(
        self,
        mock_fetch: MagicMock,
        mock_connect: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
    ) -> None:
        """A new Discord login tries to connect to an existing email-based account."""
        mock_fetch.return_value = {"111"}
        sl = _make_sociallogin(email="match@test.com")
        request = rf.get("/")
        adapter.pre_social_login(request, sl)
        mock_connect.assert_called_once_with(request, sl)

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_new_login_no_existing_email_proceeds(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
    ) -> None:
        """A brand-new Discord user with no existing email passes through to save_user."""
        mock_fetch.return_value = {"111"}
        sl = _make_sociallogin(email="newuser@test.com")
        request = rf.get("/")
        adapter.pre_social_login(request, sl)
        # matched_roles stored in extra_data for save_user to use
        assert "matched_roles" in sl.account.extra_data

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_unverified_email_still_authenticates(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A connected Discord account with an unverified email still logs in (role is enough)."""
        user = user_model.objects.create_user(email="known@test.com")
        mock_fetch.return_value = {"111"}  # attendee
        sl = _make_sociallogin(verified=False, is_existing=True, user=user)
        request = rf.get("/")
        adapter.pre_social_login(request, sl)  # Should not raise
        assert "matched_roles" in sl.account.extra_data

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_matched_roles_stored_in_extra_data(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """The matched role names are stored in sociallogin.account.extra_data."""
        user = user_model.objects.create_user(email="known@test.com")
        mock_fetch.return_value = {"111", "222"}  # attendee + organiser
        sl = _make_sociallogin(is_existing=True, user=user)
        request = rf.get("/")
        adapter.pre_social_login(request, sl)
        assert sorted(sl.account.extra_data["matched_roles"]) == ["attendee", "organiser"]


# ---------------------------------------------------------------------------
# _connect_to_existing_account
# ---------------------------------------------------------------------------


class TestConnectToExistingAccount:
    """Tests for connecting a social login to an existing email account."""

    def test_connect_when_verified_email_matches(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """Social login connects to an existing user when Discord email is verified."""
        user = user_model.objects.create_user(email="link@test.com")
        sl = _make_sociallogin(email="link@test.com", verified=True)
        request = rf.get("/")
        adapter._connect_to_existing_account(request, sl)
        sl.connect.assert_called_once_with(request, user)

    def test_no_connect_when_email_unverified(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """No connection attempt when Discord email is not verified."""
        user_model.objects.create_user(email="link@test.com")
        sl = _make_sociallogin(email="link@test.com", verified=False)
        request = rf.get("/")
        adapter._connect_to_existing_account(request, sl)
        sl.connect.assert_not_called()

    def test_no_connect_when_email_missing(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
    ) -> None:
        """No connection attempt when Discord extra_data has no email."""
        sl = _make_sociallogin(extra_data={"verified": True})
        request = rf.get("/")
        adapter._connect_to_existing_account(request, sl)
        sl.connect.assert_not_called()

    def test_no_connect_when_email_is_null(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
    ) -> None:
        """A null Discord email (an account without one) counts as no email, not a crash."""
        sl = _make_sociallogin(extra_data={"email": None, "verified": True})
        adapter._connect_to_existing_account(rf.get("/"), sl)
        sl.connect.assert_not_called()

    def test_no_connect_when_email_not_found(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
    ) -> None:
        """No connection when no EmailAddress record exists for the email."""
        sl = _make_sociallogin(email="nobody@test.com")
        request = rf.get("/")
        adapter._connect_to_existing_account(request, sl)
        sl.connect.assert_not_called()

    def test_no_connect_when_user_inactive(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """A deactivated account is never linked or granted permissions via Discord."""
        user = user_model.objects.create_user(email="banned@test.com", is_active=False)
        sl = _make_sociallogin(
            email="banned@test.com",
            verified=True,
            extra_data={
                "email": "banned@test.com",
                "verified": True,
                "matched_roles": ["organiser"],
            },
        )
        request = rf.get("/")
        with pytest.raises(ImmediateHttpResponse):
            adapter._connect_to_existing_account(request, sl)
        sl.connect.assert_not_called()
        user.refresh_from_db()
        assert user.is_superuser is False
        assert user.is_staff is False

    def test_case_insensitive_email_match(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """Email matching is case-insensitive."""
        user_model.objects.create_user(email="case@test.com")
        sl = _make_sociallogin(email="CASE@TEST.COM", verified=True)
        request = rf.get("/")
        adapter._connect_to_existing_account(request, sl)
        sl.connect.assert_called_once()

    def test_connect_grants_admin_permissions(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """Connecting Discord to an existing email account grants admin Discord permissions."""
        user = user_model.objects.create_user(email="link@test.com")
        sl = _make_sociallogin(
            email="link@test.com",
            verified=True,
            extra_data={
                "email": "link@test.com",
                "verified": True,
                "matched_roles": ["organiser"],
            },
        )
        request = rf.get("/")
        adapter._connect_to_existing_account(request, sl)
        user.refresh_from_db()
        assert user.is_superuser is True
        assert user.is_staff is True

    def test_connect_grants_event_rights(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """Connecting Discord to an existing email account gives the event rights of the roles."""
        event = Event.objects.create(slug="evt", name="E", year=2026)
        DiscordRoleRights.objects.create(event=event, role="session_chair", moderate=True)
        user = user_model.objects.create_user(email="link@test.com")
        sl = _make_sociallogin(
            email="link@test.com",
            verified=True,
            extra_data={
                "email": "link@test.com",
                "verified": True,
                "matched_roles": ["session_chair"],
            },
        )
        request = rf.get("/")
        adapter._connect_to_existing_account(request, sl)
        user.refresh_from_db()
        assert user.is_superuser is False
        assert user.is_staff is False
        assert list(user.moderated_events.all()) == [event]

    def test_connect_does_not_demote_existing_admin(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A pre-existing admin keeps their privileges when Discord roles grant less."""
        user = user_model.objects.create_user(email="link@test.com")
        user.is_superuser = True
        user.is_staff = True
        user.save(update_fields=["is_superuser", "is_staff"])
        sl = _make_sociallogin(
            email="link@test.com",
            verified=True,
            extra_data={
                "email": "link@test.com",
                "verified": True,
                "matched_roles": ["attendee"],
            },
        )
        request = rf.get("/")
        adapter._connect_to_existing_account(request, sl)
        user.refresh_from_db()
        assert user.is_superuser is True
        assert user.is_staff is True


# ---------------------------------------------------------------------------
# _try_merge_accounts
# ---------------------------------------------------------------------------


def _add_session(request: Any) -> None:
    """Attach session and messages middleware to a RequestFactory-produced request."""
    noop: Any = lambda _: None  # noqa: E731
    SessionMiddleware(noop).process_request(request)
    request.session.save()
    MessageMiddleware(noop).process_request(request)


class TestTryMergeAccounts:
    """Tests for the _try_merge_accounts helper."""

    @patch("users.adapters_social.get_account_adapter")
    def test_merge_deletes_orphan_and_reassigns(
        self,
        mock_get_adapter: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """Orphan user is deleted and the SocialAccount is assigned to the current user."""
        current_user = user_model.objects.create_user(email="me@test.com")
        orphan = user_model.objects.create_user(email="orphan@test.com")
        sa = SocialAccount.objects.create(
            user=orphan,
            provider="discord",
            uid="merge-uid",
            extra_data={},
        )

        mock_get_adapter.return_value.can_login_by_email.return_value = True

        sl = MagicMock()
        sl.account = sa
        sl.user = orphan
        sl.is_existing = True

        request = rf.get("/")
        request.user = current_user
        _add_session(request)

        with pytest.raises(ImmediateHttpResponse):
            adapter._try_merge_accounts(request, sl)

        sa.refresh_from_db()
        assert sa.user == current_user
        assert not user_model.objects.filter(pk=orphan.pk).exists()

    def test_merge_tells_the_owner(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
        settings: Any,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        """
        Somebody else in an open session could add their own Discord account this way.

        allauth mails the owner when an account is connected, but a merge takes another path.
        """
        settings.AUTHORIZED_EMAILS_WHITELIST = ["me@test.com"]
        current_user = user_model.objects.create_user(email="me@test.com")
        orphan = user_model.objects.create_user(email="orphan@test.com")
        account = SocialAccount.objects.create(user=orphan, provider="discord", uid="merge-uid")
        login = _make_sociallogin(is_existing=True, user=orphan, process="connect")
        login.account = account
        request = rf.get("/")
        request.user = current_user
        _add_session(request)

        with (
            request_context(request),
            django_capture_on_commit_callbacks(execute=True),
            pytest.raises(ImmediateHttpResponse),
        ):
            adapter._try_merge_accounts(request, login)

        [notice] = mail.outbox
        assert notice.to == ["me@test.com"]
        assert "Discord" in notice.body

    @patch("users.adapters_social.get_account_adapter")
    def test_merge_transfers_events(
        self,
        mock_get_adapter: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """Event associations are transferred from the orphan to the current user."""
        current_user = user_model.objects.create_user(email="me@test.com")
        orphan = user_model.objects.create_user(email="orphan@test.com")
        event = Event.objects.create(slug="evt", name="E", year=2026)
        orphan.events.add(event)
        orphan.staff_events.add(event)
        sa = SocialAccount.objects.create(
            user=orphan,
            provider="discord",
            uid="merge-uid-2",
            extra_data={},
        )

        mock_get_adapter.return_value.can_login_by_email.return_value = True

        sl = MagicMock()
        sl.account = sa
        sl.user = orphan
        sl.is_existing = True

        request = rf.get("/")
        request.user = current_user
        _add_session(request)

        with pytest.raises(ImmediateHttpResponse):
            adapter._try_merge_accounts(request, sl)

        assert current_user.events.filter(pk=event.pk).exists()
        # The per-event staff role moves with the membership, or the merge would demote them.
        assert current_user.staff_events.filter(pk=event.pk).exists()

    def test_after_a_merge_the_role_gives_the_default_event(
        self, settings: Any, user_model: type[Any]
    ) -> None:
        """As after any other way to connect Discord, a ticket check no longer ends the access."""
        event = Event.objects.create(slug="pycon-2026", name="PyCon", recheck_tickets=True)
        settings.DEFAULT_EVENT = "pycon-2026"
        user = user_model.objects.create_user(email="ada@example.com")
        grant_event_access(user, event, EventAccessGrant.Source.TICKET)
        orphan = user_model.objects.create_user(email="orphan@example.com")
        account = SocialAccount.objects.create(user=orphan, provider="discord", uid="42")
        sociallogin = SocialLogin(user=orphan, account=account)

        SocialAccountAdapter()._absorb_orphan(user, orphan, sociallogin)

        grant = EventAccessGrant.objects.get(event=event)
        assert (grant.user, grant.source) == (user, EventAccessGrant.Source.DISCORD_ROLE)

    @patch("users.adapters_social.get_account_adapter")
    def test_no_merge_when_no_verified_email(
        self,
        mock_get_adapter: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """Merge is skipped if the current user has no verified email."""
        # Use baker.make so no EmailAddress is auto-created.
        current_user = baker.make(user_model, email="me@test.com")
        orphan = user_model.objects.create_user(email="orphan@test.com")
        SocialAccount.objects.create(
            user=orphan,
            provider="discord",
            uid="no-merge",
            extra_data={},
        )

        sl = MagicMock()
        sl.user = orphan
        sl.is_existing = True

        request = rf.get("/")
        request.user = current_user

        adapter._try_merge_accounts(request, sl)

        # Orphan should still exist
        assert user_model.objects.filter(pk=orphan.pk).exists()

    @patch("users.adapters_social.get_account_adapter")
    def test_no_merge_when_email_not_validated(
        self,
        mock_get_adapter: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """Merge is skipped if the current user's email is not API-validated."""
        current_user = user_model.objects.create_user(email="me@test.com")
        orphan = user_model.objects.create_user(email="orphan@test.com")
        SocialAccount.objects.create(
            user=orphan,
            provider="discord",
            uid="no-merge-2",
            extra_data={},
        )

        mock_get_adapter.return_value.can_login_by_email.return_value = False

        sl = MagicMock()
        sl.user = orphan
        sl.is_existing = True

        request = rf.get("/")
        request.user = current_user

        adapter._try_merge_accounts(request, sl)

        assert user_model.objects.filter(pk=orphan.pk).exists()

    @patch("users.adapters_social.get_account_adapter")
    def test_merge_grants_admin_permissions(
        self,
        mock_get_adapter: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """Merging an orphan grants the current user's Discord admin permissions."""
        current_user = user_model.objects.create_user(email="me@test.com")
        orphan = user_model.objects.create_user(email="orphan@test.com")
        sa = SocialAccount.objects.create(
            user=orphan,
            provider="discord",
            uid="merge-perm",
            extra_data={"matched_roles": ["organiser"]},
        )

        mock_get_adapter.return_value.can_login_by_email.return_value = True

        sl = MagicMock()
        sl.account = sa
        sl.user = orphan
        sl.is_existing = True

        request = rf.get("/")
        request.user = current_user
        _add_session(request)

        with pytest.raises(ImmediateHttpResponse):
            adapter._try_merge_accounts(request, sl)

        current_user.refresh_from_db()
        assert current_user.is_superuser is True
        assert current_user.is_staff is True

    @patch("users.adapters_social.get_account_adapter")
    def test_merge_does_not_demote_existing_admin(
        self,
        mock_get_adapter: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A pre-existing admin keeps privileges when the merged Discord roles don't elevate."""
        current_user = user_model.objects.create_user(email="me@test.com")
        current_user.is_superuser = True
        current_user.is_staff = True
        current_user.save(update_fields=["is_superuser", "is_staff"])
        orphan = user_model.objects.create_user(email="orphan@test.com")
        sa = SocialAccount.objects.create(
            user=orphan,
            provider="discord",
            uid="merge-perm-2",
            extra_data={"matched_roles": ["attendee"]},
        )

        mock_get_adapter.return_value.can_login_by_email.return_value = True

        sl = MagicMock()
        sl.account = sa
        sl.user = orphan
        sl.is_existing = True

        request = rf.get("/")
        request.user = current_user
        _add_session(request)

        with pytest.raises(ImmediateHttpResponse):
            adapter._try_merge_accounts(request, sl)

        current_user.refresh_from_db()
        assert current_user.is_superuser is True
        assert current_user.is_staff is True


def _make_password_admin(user: Any) -> None:
    user.is_superuser = True
    user.is_staff = True
    user.set_password("an-admin-password")


def _make_manual_superuser(user: Any) -> None:
    user.is_superuser = True
    user.is_staff = True


def _make_manual_staff(user: Any) -> None:
    user.is_staff = True


def _add_second_login(user: Any) -> None:
    SocialAccount.objects.create(user=user, provider="discord", uid="second-login", extra_data={})


class TestMergeOnlyDeletesOrphans:
    """The merge deletes the other account, so it refuses one that is more than an orphan."""

    @staticmethod
    def _merge(
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        current_user: Any,
        orphan: Any,
        roles: list[str],
    ) -> bool:
        """Run the merge and return whether it went through."""
        sa = SocialAccount.objects.create(
            user=orphan, provider="discord", uid="orphan-uid", extra_data={"matched_roles": roles}
        )
        sl = MagicMock()
        sl.account = sa
        sl.user = orphan
        request = rf.get("/")
        request.user = current_user
        _add_session(request)
        with patch("users.adapters_social.get_account_adapter") as get_adapter:
            get_adapter.return_value.can_login_by_email.return_value = True
            try:
                adapter._try_merge_accounts(request, sl)
            except ImmediateHttpResponse:
                return True
        return False

    @pytest.mark.parametrize(
        ("prepare", "roles"),
        [
            pytest.param(_make_password_admin, ["organiser"], id="password"),
            pytest.param(_make_manual_superuser, ["attendee"], id="superuser_not_from_roles"),
            pytest.param(_make_manual_staff, ["attendee"], id="staff_not_from_roles"),
            pytest.param(_add_second_login, ["attendee"], id="second_social_login"),
        ],
    )
    @pytest.mark.usefixtures("discord_settings")
    def test_refuses_an_account_that_is_more_than_an_orphan(
        self,
        prepare: Callable[[Any], None],
        roles: list[str],
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """Nothing changes, and the other account keeps its rows and its Discord login."""
        current_user = user_model.objects.create_user(email="me@test.com")
        orphan = user_model.objects.create_user(email="orphan@test.com")
        prepare(orphan)
        orphan.save()
        event = Event.objects.create(slug="evt", name="E", year=2026)
        orphan.events.add(event)

        assert self._merge(adapter, rf, current_user, orphan, roles) is False

        assert user_model.objects.filter(pk=orphan.pk).exists()
        assert SocialAccount.objects.get(uid="orphan-uid").user_id == orphan.pk
        assert not current_user.events.exists()

    @pytest.mark.usefixtures("discord_settings")
    def test_merges_a_superuser_whose_rights_come_from_discord(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """A Discord admin role grants the same rights to the kept account, so nothing is lost."""
        current_user = user_model.objects.create_user(email="me@test.com")
        orphan = user_model.objects.create_user(email="orphan@test.com")
        _make_manual_superuser(orphan)
        orphan.save()

        assert self._merge(adapter, rf, current_user, orphan, ["organiser"]) is True

        current_user.refresh_from_db()
        assert current_user.is_superuser is True
        assert not user_model.objects.filter(pk=orphan.pk).exists()


# ---------------------------------------------------------------------------
# save_user
# ---------------------------------------------------------------------------


class TestSaveUser:
    """Tests for the save_user hook."""

    @patch.object(SocialAccountAdapter, "_grant_role_permissions")
    def test_permissions_applied_on_new_signup(
        self,
        mock_apply: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
    ) -> None:
        """Initial permissions are set when a brand-new user is created."""
        sl = _make_sociallogin(
            extra_data={
                "email": "new@test.com",
                "verified": True,
                "matched_roles": ["organiser"],
            },
        )
        request = rf.get("/")
        with patch(
            "users.adapters_social.DefaultSocialAccountAdapter.save_user",
        ) as mock_super:
            mock_user = MagicMock()
            mock_super.return_value = mock_user
            adapter.save_user(request, sl)
            mock_apply.assert_called_once_with(mock_user, {"organiser"})


# ---------------------------------------------------------------------------
# Role property defaults
# ---------------------------------------------------------------------------


class TestRoleProperties:
    """Tests for the role name properties."""

    def test_empty_by_default(self, settings: Any) -> None:
        """All role sets are empty when settings are not configured."""
        del settings.DISCORD_ALLOWED_ROLES
        del settings.DISCORD_ADMIN_ROLES
        adapter = SocialAccountAdapter()
        assert adapter._allowed_roles == frozenset()
        assert adapter._admin_roles == frozenset()

    def test_custom_roles_from_settings(self, discord_settings: Any) -> None:
        """Custom role lists from settings are used."""
        discord_settings.DISCORD_ALLOWED_ROLES = ["custom_role"]
        adapter = SocialAccountAdapter()
        assert adapter._allowed_roles == frozenset({"custom_role"})

    def test_empty_allowed_roles_rejects_all(
        self,
        adapter: SocialAccountAdapter,
        discord_settings: Any,
    ) -> None:
        """Empty DISCORD_ALLOWED_ROLES means no role IDs can match."""
        discord_settings.DISCORD_ALLOWED_ROLES = []
        result = adapter._match_allowed_roles({"111", "222"})
        assert result == set()


# ---------------------------------------------------------------------------
# _add_default_event
# ---------------------------------------------------------------------------


class TestAddDefaultEvent:
    """Tests for the _add_default_event helper."""

    def test_adds_default_event(self, settings: Any, user_model: type[Any]) -> None:
        """User is associated with the DEFAULT_EVENT."""
        event = Event.objects.create(slug="pycon-2026", name="PyCon 2026", year=2026)
        settings.DEFAULT_EVENT = "pycon-2026"
        user = user_model.objects.create_user(email="test@example.com")
        SocialAccountAdapter._add_default_event(user)
        assert event in user.events.all()

    def test_no_op_when_already_associated(self, settings: Any, user_model: type[Any]) -> None:
        """No duplicate is created if the user already has the event."""
        event = Event.objects.create(slug="pycon-2026", name="PyCon 2026", year=2026)
        settings.DEFAULT_EVENT = "pycon-2026"
        user = user_model.objects.create_user(email="test@example.com")
        user.events.add(event)
        SocialAccountAdapter._add_default_event(user)
        assert user.events.count() == 1

    @pytest.mark.parametrize(
        ("recheck", "expected"),
        [
            (True, EventAccessGrant.Source.DISCORD_ROLE),
            (False, EventAccessGrant.Source.TICKET),
        ],
    )
    def test_the_role_takes_over_from_the_ticket(
        self, settings: Any, user_model: type[Any], *, recheck: bool, expected: str
    ) -> None:
        """Otherwise the ticket check after this sign-in ends an access that the role gives."""
        event = Event.objects.create(slug="pycon-2026", name="PyCon", recheck_tickets=recheck)
        settings.DEFAULT_EVENT = "pycon-2026"
        user = user_model.objects.create_user(email="test@example.com")
        grant_event_access(user, event, EventAccessGrant.Source.TICKET)
        SocialAccountAdapter._add_default_event(user)
        assert EventAccessGrant.objects.get(user=user, event=event).source == expected

    def test_no_op_when_setting_empty(self, settings: Any, user_model: type[Any]) -> None:
        """No error when DEFAULT_EVENT is empty."""
        settings.DEFAULT_EVENT = ""
        user = user_model.objects.create_user(email="test@example.com")
        SocialAccountAdapter._add_default_event(user)
        assert user.events.count() == 0

    def test_no_op_when_event_not_found(self, settings: Any, user_model: type[Any]) -> None:
        """No error when the DEFAULT_EVENT slug doesn't match any Event."""
        settings.DEFAULT_EVENT = "nonexistent"
        user = user_model.objects.create_user(email="test@example.com")
        SocialAccountAdapter._add_default_event(user)
        assert user.events.count() == 0

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_existing_login_gets_default_event(
        self,
        mock_fetch: MagicMock,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """An existing social account login adds the DEFAULT_EVENT."""
        event = Event.objects.create(slug="pycon-2026", name="PyCon 2026", year=2026)
        discord_settings.DEFAULT_EVENT = "pycon-2026"
        mock_fetch.return_value = {"111"}  # attendee
        user = user_model.objects.create_user(email="existing@test.com")
        sl = _make_sociallogin(is_existing=True, user=user)
        request = RequestFactory().get("/")
        SocialAccountAdapter().pre_social_login(request, sl)
        assert event in user.events.all()

    @patch.object(SocialAccountAdapter, "_grant_role_permissions")
    def test_save_user_gets_default_event(
        self,
        mock_apply: MagicMock,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """
        A brand-new user created via save_user gets the DEFAULT_EVENT.

        Uses a real user rather than a MagicMock, so the grant record written alongside the
        membership is exercised too. With a mock, ``grant_event_access`` would be writing a row
        keyed on something that is not a user and the test would prove nothing about it.
        """
        event = Event.objects.create(slug="pycon-2026", name="PyCon 2026", year=2026)
        discord_settings.DEFAULT_EVENT = "pycon-2026"
        sl = _make_sociallogin(
            extra_data={"email": "new@test.com", "verified": True, "matched_roles": ["attendee"]},
        )
        request = RequestFactory().get("/")
        user = user_model.objects.create_user(email="new@test.com")
        with patch("users.adapters_social.DefaultSocialAccountAdapter.save_user") as mock_super:
            mock_super.return_value = user
            SocialAccountAdapter().save_user(request, sl)

        assert event in user.events.all()
        grant = EventAccessGrant.objects.get(user=user, event=event)
        assert grant.source == EventAccessGrant.Source.DISCORD_ROLE


@pytest.mark.django_db
class TestSignUpPathsEndOnTheLoginPage:
    """Sign-ups that allauth sends to pages this project does not route end on the login page."""

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_unverified_discord_email_is_refused(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """Without a verified email, no account is created and the login page explains why."""
        mock_fetch.return_value = {"111"}
        sl = _make_sociallogin(email="new@example.com", verified=False)
        request = rf.get("/")
        with pytest.raises(ImmediateHttpResponse) as exc_info:
            adapter.pre_social_login(request, sl)
        assert "error=email_unverified" in exc_info.value.response.headers["Location"]
        assert not user_model.objects.filter(email="new@example.com").exists()

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_email_of_a_deactivated_account_is_refused(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """A Discord email matching a deactivated account is neither linked nor signed up again."""
        user_model.objects.create_user(email="gone@example.com", is_active=False)
        mock_fetch.return_value = {"111"}
        sl = _make_sociallogin(email="gone@example.com", verified=True)
        request = rf.get("/")
        with pytest.raises(ImmediateHttpResponse) as exc_info:
            adapter.pre_social_login(request, sl)
        assert "error=inactive" in exc_info.value.response.headers["Location"]
        assert user_model.objects.filter(email="gone@example.com").count() == 1

    def test_inactive_response_is_the_login_page(
        self, rf: RequestFactory, user_model: type[Any]
    ) -> None:
        """Allauth's own inactive response points at a page that exists."""
        user = user_model.objects.create_user(email="gone@example.com", is_active=False)
        response = AccountAdapter().respond_user_inactive(rf.get("/"), user)
        assert response["Location"] == "/accounts/login/?error=inactive"

    @pytest.mark.parametrize("error", ["email_unverified", "inactive"])
    def test_login_page_explains_the_error(self, client: Any, error: str) -> None:
        """Each error code has its own message, not the generic one."""
        page = client.get(f"/accounts/login/?error={error}").content.decode()
        assert "An error occurred during login" not in page


def _real_sociallogin(
    request: Any, email: str, *, uid: str = "4242", process: str = AuthProcess.LOGIN
) -> Any:
    """Build an unsaved Discord ``SocialLogin`` as allauth's callback does, email verified."""
    user = get_user_model()(email=email)
    account = SocialAccount(
        provider="discord", uid=uid, extra_data={"email": email, "verified": True}
    )
    sociallogin = SocialLogin(
        user=user,
        account=account,
        token=SocialToken(account=account, token="fake-token"),
        email_addresses=[EmailAddress(email=email, verified=True, primary=True)],
        provider=get_social_adapter().get_provider(request, "discord"),
    )
    sociallogin.state = {"process": process}
    return sociallogin


def _anonymous_request(rf: RequestFactory) -> Any:
    """Return a request with a session, messages and an anonymous user, as allauth expects."""
    request = rf.get("/accounts/discord/login/callback/")
    _add_session(request)
    request.user = AnonymousUser()
    return request


@pytest.mark.django_db
class TestUnverifiedStub:
    """
    An account the login form created, whose code was never entered, meets a Discord sign-in.

    The login form creates the account with an unverified email. Discord vouches for the same
    address, so the sign-in claims that account instead of failing on allauth's mandatory email
    verification, which redirects to pages this project does not route.
    """

    @patch.object(
        SocialAccountAdapter, "_fetch_member_role_ids", new=staticmethod(lambda **_: {"111"})
    )
    def test_discord_sign_in_claims_the_stub(
        self,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """The sign-in lands on the stub account and marks its email verified."""
        stub = user_model.objects.create_user(email="stub@example.com", email_verified=False)
        request = _anonymous_request(rf)

        with request_context(request):
            response = complete_login(request, _real_sociallogin(request, "stub@example.com"))

        assert response is not None
        assert response.status_code == HTTPStatus.FOUND
        assert SocialAccount.objects.get(uid="4242").user == stub
        assert EmailAddress.objects.get(email="stub@example.com").verified is True
        assert user_model.objects.count() == 1

    def test_verified_address_wins_over_an_unverified_one(
        self,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        user_model: type[Any],
    ) -> None:
        """Two rows for one address (one verified) pick the verified owner, not an error."""
        owner = user_model.objects.create_user(email="shared@example.com")
        other = user_model.objects.create_user(email="other@example.com")
        EmailAddress.objects.create(user=other, email="shared@example.com", verified=False)
        sl = _make_sociallogin(email="shared@example.com", verified=True)
        request = rf.get("/")

        adapter._connect_to_existing_account(request, sl)

        sl.connect.assert_called_once_with(request, owner)

    @patch.object(
        SocialAccountAdapter, "_fetch_member_role_ids", new=staticmethod(lambda **_: {"111"})
    )
    @pytest.mark.parametrize("verified", [True, False])
    @pytest.mark.parametrize(
        ("own", "lookalike"),
        [
            # The dotless i. Only PostgreSQL takes it for an ordinary one.
            ("victim@gmail.com", "victim@gma\u0131l.com"),
            # The Kelvin sign, which Python's ``lower`` turns into a k.
            ("kim@example.com", "\u212aim@example.com"),
        ],
    )
    def test_a_lookalike_address_never_opens_another_account(
        self,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
        own: str,
        lookalike: str,
        *,
        verified: bool,
    ) -> None:
        """Somebody else can own the domain with the other letter."""
        victim = user_model.objects.create_user(email=own, email_verified=verified)
        request = _anonymous_request(rf)

        with request_context(request):
            response = complete_login(request, _real_sociallogin(request, lookalike))

        # Either an account of its own or the login page, never a server error.
        assert response is not None
        assert response.status_code == HTTPStatus.FOUND
        assert not SocialAccount.objects.filter(user=victim).exists()
        assert request.session.get("_auth_user_id") != str(victim.pk)

    @patch.object(
        SocialAccountAdapter, "_fetch_member_role_ids", new=staticmethod(lambda **_: {"111"})
    )
    @pytest.mark.parametrize("address", ["\u212aim@example.com", "v\u0130ctor@example.com"])
    def test_an_address_that_would_be_stored_as_another_one_is_refused(
        self, rf: RequestFactory, discord_settings: Any, user_model: type[Any], address: str
    ) -> None:
        """
        Nobody has the plain address yet, so no account protects it.

        The Kelvin sign turns into a k, and the new account would hold a verified address that
        belongs to somebody else. The capital I with a dot ended in a server error.
        """
        request = _anonymous_request(rf)

        with request_context(request):
            response = complete_login(request, _real_sociallogin(request, address))

        assert response is not None
        assert "error=email_unverified" in response.headers["Location"]
        assert not user_model.objects.exists()

    @patch.object(
        SocialAccountAdapter, "_fetch_member_role_ids", new=staticmethod(lambda **_: {"111"})
    )
    def test_unverified_secondary_address_is_not_claimed(
        self, rf: RequestFactory, discord_settings: Any, user_model: type[Any]
    ) -> None:
        """An unproven extra address does not hand the account over, nor end in a server error."""
        other = user_model.objects.create_user(email="other@example.com")
        EmailAddress.objects.create(user=other, email="extra@example.com", verified=False)
        request = _anonymous_request(rf)

        with request_context(request):
            response = complete_login(request, _real_sociallogin(request, "extra@example.com"))

        assert response is not None
        assert "error=email_unverified" in response.headers["Location"]
        assert not SocialAccount.objects.exists()
        assert EmailAddress.objects.get(email="extra@example.com").verified is False


@pytest.mark.django_db
class TestConnectNewDiscordAccount:
    """
    A signed-in user connects a Discord account that has never been used here.

    allauth's connect flow attaches it without calling ``save_user``, so the roles and the default
    event have to be applied when the account is added.
    """

    @patch.object(
        SocialAccountAdapter, "_fetch_member_role_ids", new=staticmethod(lambda **_: {"222"})
    )
    def test_roles_and_default_event_are_applied(
        self,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """An organiser role makes the user superuser, and the default event is granted."""
        event = Event.objects.create(slug="pycon-2026", name="PyCon 2026", year=2026)
        discord_settings.DEFAULT_EVENT = "pycon-2026"
        user = user_model.objects.create_user(email="me@example.com")
        request = rf.get("/accounts/discord/login/callback/")
        _add_session(request)
        request.user = user
        sociallogin = _real_sociallogin(request, "discord@example.com", process=AuthProcess.CONNECT)

        with request_context(request):
            complete_login(request, sociallogin)

        user.refresh_from_db()
        assert SocialAccount.objects.get(uid="4242").user == user
        assert user.is_superuser is True
        assert user.events.filter(pk=event.pk).exists()

    def test_plain_sign_in_is_left_to_the_other_paths(
        self, adapter: SocialAccountAdapter, user_model: type[Any]
    ) -> None:
        """Outside the connect flow nothing is granted here: sign-ins grant on their own path."""
        user = user_model.objects.create_user(email="me@example.com")
        sl = _make_sociallogin(
            user=user,
            extra_data={
                "email": "me@example.com",
                "verified": True,
                "matched_roles": ["organiser"],
            },
        )

        adapter.on_account_added(sl)

        user.refresh_from_db()
        assert user.is_superuser is False


class TestAdminFlagsGoWithTheRole:
    """What an admin role gave goes away with it, and what an administrator gave stays."""

    @pytest.mark.parametrize("role_id", ["111", "999"])  # "attendee" is left, or no allowed role.
    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_only_the_flags_from_the_role_are_taken_back(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
        role_id: str,
    ) -> None:
        """The second case is a login that Discord roles no longer allow at all."""
        by_role = user_model.objects.create_user(email="role@example.com")
        by_hand = user_model.objects.create_user(email="hand@example.com", is_staff=True)
        mock_fetch.return_value = {role_id}
        for user in (by_role, by_hand):
            adapter._grant_role_permissions(user, {"organiser"})
            login = _make_sociallogin(is_existing=True, user=user)
            with contextlib.suppress(ImmediateHttpResponse):
                adapter.pre_social_login(rf.get("/"), login)
            user.refresh_from_db()
        assert (by_role.is_superuser, by_role.is_staff) == (False, False)
        assert (by_hand.is_superuser, by_hand.is_staff) == (False, True)

    @patch.object(SocialAccountAdapter, "_fetch_member_role_ids")
    def test_flags_stay_while_the_role_does(
        self,
        mock_fetch: MagicMock,
        adapter: SocialAccountAdapter,
        rf: RequestFactory,
        discord_settings: Any,
        user_model: type[Any],
    ) -> None:
        """An ordinary login of an organizer changes nothing."""
        user = user_model.objects.create_user(email="role@example.com")
        adapter._grant_role_permissions(user, {"organiser"})
        mock_fetch.return_value = {DISCORD_ROLES_MAP["organiser"]}
        adapter.pre_social_login(rf.get("/"), _make_sociallogin(is_existing=True, user=user))
        user.refresh_from_db()
        assert (user.is_superuser, user.is_staff) == (True, True)

    def test_removing_discord_takes_the_flags_back(
        self, adapter: SocialAccountAdapter, discord_settings: Any, user_model: type[Any]
    ) -> None:
        """Without the account no later Discord login could take them."""
        user = user_model.objects.create_user(email="role@example.com")
        account = SocialAccount.objects.create(user=user, provider="discord", uid="1")
        adapter._grant_role_permissions(user, {"organiser"})
        account.delete()
        user.refresh_from_db()
        assert (user.is_superuser, user.is_staff) == (False, False)

    def test_a_flag_set_again_in_the_admin_stays(self, user_model: type[Any]) -> None:
        """An administrator who switches it off and on again has made the decision their own."""
        user = user_model.objects.create_user(email="role@example.com")
        give_admin_flags(user)
        admin = CustomUserAdmin(user_model, AdminSite())
        for value in (False, True):
            user.is_superuser = value
            form = MagicMock(changed_data=["is_superuser"])
            admin.save_model(RequestFactory().get("/"), user, form, change=True)
        take_back_admin_flags(user)
        user.refresh_from_db()
        assert (user.is_superuser, user.is_staff) == (True, False)


def test_discord_sign_in_sends_a_pkce_challenge(client: Client, settings: Settings) -> None:
    """The code Discord returns is then useless without the secret kept in this session."""
    discord = settings.SOCIALACCOUNT_PROVIDERS["discord"]
    apps = [{"client_id": "id", "secret": "unused"}]
    settings.SOCIALACCOUNT_PROVIDERS = {"discord": {**discord, "APPS": apps}}

    response = client.post(reverse("discord_login"))

    query = parse_qs(urlparse(response.headers["Location"]).query)
    assert query["code_challenge_method"] == ["S256"]
