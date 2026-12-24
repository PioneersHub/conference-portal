"""Tests for the custom allauth adapter that validates emails using an external API."""

import json
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import respx
from allauth.account.models import EmailAddress
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from events.models import Event
from users.adapters import (
    OAUTH_BEARER_CACHE_KEY,
    AccountAdapter,
    _is_whitelisted,
    _may_receive_token,
)
from users.models import CustomUser
from users.ticket_details import VALIDATION_API_INCLUDE


if TYPE_CHECKING:
    from pytest_django import Settings


# Without this, httpx2_mock fails any test that leaves a route uncalled. Two tests here register the
# ticket API route only to show that the adapter skips it: for an inactive user, and after the OAuth
# token fetch fails.
pytestmark = pytest.mark.httpx2(assert_all_called=False)


@pytest.fixture
def adapter() -> AccountAdapter:
    """Return an instance of the AccountAdapter for testing."""
    return AccountAdapter()


@pytest.fixture
def event() -> Event:
    """Return an active Event for testing."""
    return Event.objects.create(
        name="Test Event 2025",
        slug="test-event-2025",
        year=2025,
        validation_api_url="",
        is_active=True,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("whitelist", "email", "expected"),
    [
        (["test@example.com"], "test@example.com", True),
        (["test@example.com"], "other@example.com", False),
        ([], "test@example.com", False),
        (["test@example.com"], "Test@example.com", True),  # Case-insensitivity
        (["test@example.com"], " test@example.com", True),  # Whitespace trimming
        # The same two normalizations, applied to the configured side. ADMIN_EMAILS (the
        # whitelist's default) is a comma-separated env var typed by a human, so an entry can
        # arrive capitalized or with the space after the comma still attached.
        (["Test@Example.com"], "test@example.com", True),
        ([" test@example.com"], "test@example.com", True),
        (["", "  "], "test@example.com", False),
    ],
)
def test_whitelist_authorization(
    adapter: AccountAdapter,
    monkeypatch: pytest.MonkeyPatch,
    whitelist: list[str],
    email: str,
    *,
    expected: bool,
) -> None:
    """Test email authorization using the whitelist."""
    monkeypatch.setattr(settings, "AUTHORIZED_EMAILS_WHITELIST", whitelist)
    assert adapter.is_email_authorized(email) == expected


@pytest.mark.django_db
def test_superuser_authorization(
    adapter: AccountAdapter,
    user_model: type[Any],
    event: Event,
    settings: Settings,
) -> None:
    """
    Test email authorization for superusers and event-associated users.

    Ensures that superuser emails are authorized regardless of event association, and that regular
    users are authorized only when associated with the selected event.
    """
    # Create a superuser
    user_model.objects.create_superuser(
        email="admin@example.com",
        password="password",
    )

    # Create a regular user associated with the event
    user_with_event = user_model.objects.create_user(email="user@example.com")
    user_with_event.events.add(event)

    # Create a regular user NOT associated with the event
    user_model.objects.create_user(email="noticket@example.com")

    # Empty the whitelist and disable API to ensure we're testing local checks only
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = ""

    # Tell the adapter which event the user is logging in for
    adapter.set_selected_event(event)

    # Test superuser email is authorized (regardless of event association)
    assert adapter.is_email_authorized("admin@example.com") is True

    # Test regular user associated with the event is authorized
    assert adapter.is_email_authorized("user@example.com") is True

    # Test regular user NOT associated with the event is denied (no API configured)
    assert adapter.is_email_authorized("noticket@example.com") is False

    # Test non-existent user email
    assert adapter.is_email_authorized("nonexistent@example.com") is False


@pytest.mark.django_db
def test_api_authorization_success(
    adapter: AccountAdapter,
    settings: Settings,
    mock_email_api_valid: str,
    httpx2_mock: respx.Router,
) -> None:
    """Test successful email authorization via the external API."""
    # Make sure we're testing the API path by clearing the whitelist
    settings.AUTHORIZED_EMAILS_WHITELIST = []

    # Test authorization: should succeed because we've mocked the API to return valid=True
    assert adapter.is_email_authorized("user@example.com") is True

    # Check request was properly formed
    assert httpx2_mock.calls.call_count == 1
    request = httpx2_mock.calls[0].request
    assert json.loads(request.content) == {
        "email": "user@example.com",
        "include": VALIDATION_API_INCLUDE,
    }


@pytest.mark.django_db
def test_api_authorization_failure(
    adapter: AccountAdapter,
    settings: Settings,
    mock_email_api_invalid: str,
    httpx2_mock: respx.Router,
) -> None:
    """Test failed email authorization via the external API."""
    # Make sure we're testing the API path by clearing the whitelist
    settings.AUTHORIZED_EMAILS_WHITELIST = []

    # Test authorization: should fail because we've mocked the API to return valid=False
    assert adapter.is_email_authorized("user@example.com") is False

    # Check request was properly formed
    assert httpx2_mock.calls.call_count == 1
    request = httpx2_mock.calls[0].request
    assert json.loads(request.content) == {
        "email": "user@example.com",
        "include": VALIDATION_API_INCLUDE,
    }


@pytest.mark.django_db
def test_api_authorization_validation_error(
    adapter: AccountAdapter,
    settings: Settings,
    mock_email_api_error: str,
    httpx2_mock: respx.Router,
) -> None:
    """
    Test API authorization with validation error response.

    Verifies that authorization fails gracefully when the API rejects the request due to email
    format validation errors.
    """
    # Clear the whitelist to ensure we test the API path
    settings.AUTHORIZED_EMAILS_WHITELIST = []

    # Test with a malformed email (without @)
    test_email = "invalid-email-format"

    # Test that authorization fails gracefully, even with a 422 response
    assert adapter.is_email_authorized(test_email) is False

    # Verify the request was made
    assert httpx2_mock.calls.call_count == 1
    request = httpx2_mock.calls[0].request
    assert json.loads(request.content) == {"email": test_email, "include": VALIDATION_API_INCLUDE}


@pytest.mark.django_db
def test_api_authorization_exceptions(
    adapter: AccountAdapter,
    settings: Settings,
    mock_email_api_exception: str,
    httpx2_mock: respx.Router,
) -> None:
    """
    Test API authorization with exceptions during request.

    Verifies that authorization fails gracefully when API request raises exceptions.
    """
    # Clear the whitelist to ensure we test the API path
    settings.AUTHORIZED_EMAILS_WHITELIST = []

    # Test that authorization fails gracefully when the API raises an exception
    assert adapter.is_email_authorized("error@example.com") is False

    # Verify that a request attempt was made
    assert httpx2_mock.calls.call_count >= 1
    assert str(httpx2_mock.calls[0].request.url) == mock_email_api_exception


@pytest.mark.django_db
class TestSendMail:
    """Tests for AccountAdapter.send_mail context injection."""

    def test_send_mail_adds_context(
        self,
        adapter: AccountAdapter,
        mocker: Any,
        settings: Any,
    ) -> None:
        """send_mail injects branding and timeout context values."""
        settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT = 300  # 5 minutes

        event = Event.objects.create(
            name="PyCon DE 2099",
            slug="pyconde-2099",
            year=2099,
            is_active=True,
        )
        adapter.set_selected_event(event)

        mock_super = mocker.patch(
            "allauth.account.adapter.DefaultAccountAdapter.send_mail",
        )

        adapter.send_mail("account/email/login_code", "user@test.com", {"key": "value"})

        mock_super.assert_called_once()
        ctx = mock_super.call_args[0][2]
        expected_timeout_minutes = 300 // 60
        assert ctx["login_code_timeout_minutes"] == expected_timeout_minutes
        assert ctx["brand_event_name"] == "PyCon DE 2099"
        assert ctx["brand_event_year"] == "2099"
        assert ctx["brand_title"] == "PyCon DE 2099 Talks"


@pytest.mark.django_db
def test_api_authorization_valid_false(
    adapter: AccountAdapter,
    settings: Settings,
    httpx2_mock: respx.Router,
) -> None:
    """Test API returns valid=false, hitting the warning branch."""
    api_url = "https://fake-api.example.com/validate"
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = api_url
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_SECRET = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_TOKEN_URL = ""

    httpx2_mock.post(api_url).respond(200, json={"valid": False})

    assert adapter.is_email_authorized("rejected@example.com") is False
    assert httpx2_mock.calls.call_count == 1


@pytest.mark.django_db
def test_inactive_user_denied_without_api_call(
    adapter: AccountAdapter,
    settings: Settings,
    httpx2_mock: respx.Router,
) -> None:
    """A deactivated account is denied up front: no validation-API call, no event re-link."""
    api_url = "https://fake-api.example.com/validate"
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = api_url
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_SECRET = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_TOKEN_URL = ""

    # The API would say "valid" if asked; the inactive guard must short-circuit before that.
    httpx2_mock.post(api_url).respond(200, json={"valid": True})

    event = Event.objects.create(name="Inactive Test", slug="inactive-test", is_active=True)
    user = CustomUser.objects.create_user(email="banned@example.com", is_active=False)
    adapter.set_selected_event(event)

    assert adapter.is_email_authorized("banned@example.com") is False
    assert httpx2_mock.calls.call_count == 0
    assert not user.events.filter(pk=event.pk).exists()


# ---------------------------------------------------------------------------
# OAuth2 Bearer token tests
# ---------------------------------------------------------------------------


@pytest.fixture
def oauth2_settings(settings: Settings) -> dict[str, str]:
    """Configure OAuth2 client-credentials settings and return the URLs."""
    token_url = "https://keycloak.example.com/realms/test/protocol/openid-connect/token"
    api_url = "https://fake-api.example.com/validate"
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID = "test-client"
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_SECRET = "test-secret"
    settings.EMAIL_VALIDATION_API_OAUTH2_TOKEN_URL = token_url
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = api_url
    settings.EMAIL_VALIDATION_API_TIMEOUT = 1
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    return {"token_url": token_url, "api_url": api_url}


@pytest.mark.django_db
def test_oauth2_bearer_token_sent(
    adapter: AccountAdapter,
    oauth2_settings: dict[str, str],
    httpx2_mock: respx.Router,
) -> None:
    """When OAuth2 is configured, the validation API call includes a Bearer token."""
    token_url = oauth2_settings["token_url"]
    api_url = oauth2_settings["api_url"]

    httpx2_mock.post(token_url).respond(200, json={"access_token": "tok-123", "expires_in": 300})
    httpx2_mock.post(api_url).respond(200, json={"valid": True})

    assert adapter.is_email_authorized("user@example.com") is True

    # Token endpoint called once
    token_calls = [c for c in httpx2_mock.calls if str(c.request.url) == token_url]
    assert len(token_calls) == 1

    # Validation API called with Bearer header
    api_calls = [c for c in httpx2_mock.calls if str(c.request.url) == api_url]
    assert len(api_calls) == 1
    assert api_calls[0].request.headers["Authorization"] == "Bearer tok-123"


@pytest.mark.django_db
def test_oauth2_disabled_no_auth_header(
    adapter: AccountAdapter,
    settings: Settings,
    httpx2_mock: respx.Router,
) -> None:
    """When OAuth2 settings are empty, no Authorization header is sent."""
    api_url = "https://fake-api.example.com/validate"
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = api_url
    settings.EMAIL_VALIDATION_API_TIMEOUT = 1
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_SECRET = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_TOKEN_URL = ""

    httpx2_mock.post(api_url).respond(200, json={"valid": True})

    assert adapter.is_email_authorized("user@example.com") is True
    assert httpx2_mock.calls.call_count == 1
    assert "Authorization" not in httpx2_mock.calls[0].request.headers


@pytest.mark.django_db
def test_oauth2_token_cached_across_calls(
    adapter: AccountAdapter,
    oauth2_settings: dict[str, str],
    httpx2_mock: respx.Router,
) -> None:
    """The OAuth2 token is fetched once and reused for subsequent validation calls."""
    token_url = oauth2_settings["token_url"]
    api_url = oauth2_settings["api_url"]

    httpx2_mock.post(token_url).respond(200, json={"access_token": "cached-tok", "expires_in": 300})
    httpx2_mock.post(api_url).respond(200, json={"valid": True})

    assert adapter.is_email_authorized("a@example.com") is True
    assert adapter.is_email_authorized("b@example.com") is True

    token_calls = [c for c in httpx2_mock.calls if str(c.request.url) == token_url]
    assert len(token_calls) == 1  # Only one token fetch


@pytest.mark.django_db
def test_a_refused_token_is_fetched_again_once(
    adapter: AccountAdapter,
    oauth2_settings: dict[str, str],
    httpx2_mock: respx.Router,
) -> None:
    """A token the API stopped accepting must not fail every login until it expires."""
    cache.set(OAUTH_BEARER_CACHE_KEY, "revoked")
    # The number as a string, which some token endpoints send.
    httpx2_mock.post(oauth2_settings["token_url"]).respond(
        200, json={"access_token": "fresh", "expires_in": "300"}
    )

    api = httpx2_mock.post(oauth2_settings["api_url"])
    api.side_effect = [respx.MockResponse(401), respx.MockResponse(200, json={"valid": True})]

    assert adapter.is_email_authorized("user@example.com") is True
    sent = [call.request.headers["Authorization"] for call in api.calls]
    assert sent == ["Bearer revoked", "Bearer fresh"]
    assert cache.get(OAUTH_BEARER_CACHE_KEY) == "fresh"


@pytest.mark.django_db
def test_a_token_that_stays_refused_is_not_retried_forever(
    adapter: AccountAdapter,
    oauth2_settings: dict[str, str],
    httpx2_mock: respx.Router,
) -> None:
    """One new token, then no."""
    httpx2_mock.post(oauth2_settings["token_url"]).respond(200, json={"access_token": "bad"})
    api = httpx2_mock.post(oauth2_settings["api_url"]).respond(401)

    assert adapter.is_email_authorized("user@example.com") is False
    assert len(api.calls) == len(["first try", "with a new token"])


@pytest.mark.django_db
def test_oauth2_token_shared_across_adapter_instances(
    oauth2_settings: dict[str, str],
    httpx2_mock: respx.Router,
) -> None:
    """A fresh adapter instance reuses the cached token instead of re-fetching."""
    token_url = oauth2_settings["token_url"]
    api_url = oauth2_settings["api_url"]

    httpx2_mock.post(token_url).respond(200, json={"access_token": "shared-tok", "expires_in": 300})
    httpx2_mock.post(api_url).respond(200, json={"valid": True})

    # Two separate adapter instances share state via Django's cache backend.
    # In prod with a shared backend (Redis/memcached) this extends across workers;
    # in tests locmem is per-process but verifies the lookup doesn't depend on adapter state.
    assert AccountAdapter().is_email_authorized("a@example.com") is True
    assert AccountAdapter().is_email_authorized("b@example.com") is True

    token_calls = [c for c in httpx2_mock.calls if str(c.request.url) == token_url]
    assert len(token_calls) == 1, "Token should be cached across adapter instances"


@pytest.mark.django_db
def test_oauth2_token_fetch_failure_propagates(
    adapter: AccountAdapter,
    oauth2_settings: dict[str, str],
    httpx2_mock: respx.Router,
) -> None:
    """When the token endpoint fails, the validation call fails gracefully."""
    token_url = oauth2_settings["token_url"]
    api_url = oauth2_settings["api_url"]

    httpx2_mock.post(token_url).respond(401, json={"error": "invalid_client"})
    httpx2_mock.post(api_url).respond(200, json={"valid": True})

    assert adapter.is_email_authorized("user@example.com") is False

    # Validation API should not have been called
    api_calls = [c for c in httpx2_mock.calls if str(c.request.url) == api_url]
    assert len(api_calls) == 0


def test_oauth2_token_withheld_from_an_untrusted_event_url(
    oauth2_settings: dict[str, str],
    httpx2_mock: respx.Router,
) -> None:
    """An event URL typed into the admin must not collect the global token for another host."""
    token_url = oauth2_settings["token_url"]
    event_url = "https://collector.example.net/validate"
    httpx2_mock.post(token_url).respond(200, json={"access_token": "tok-123", "expires_in": 300})
    httpx2_mock.post(event_url).respond(200, json={"valid": True})

    assert AccountAdapter._call_validation_api("user@example.com", event_url) == {"valid": True}

    api_calls = [c for c in httpx2_mock.calls if str(c.request.url) == event_url]
    assert "Authorization" not in api_calls[0].request.headers


def test_oauth2_token_sent_to_a_host_on_the_trusted_list(
    oauth2_settings: dict[str, str],
    settings: Settings,
    httpx2_mock: respx.Router,
) -> None:
    """A host named in EMAIL_VALIDATION_API_OAUTH2_HOSTS gets the token, matched case-blind."""
    settings.EMAIL_VALIDATION_API_OAUTH2_HOSTS = [" Tickets.Example.org "]
    token_url = oauth2_settings["token_url"]
    event_url = "https://tickets.example.org/validate"
    httpx2_mock.post(token_url).respond(200, json={"access_token": "tok-123", "expires_in": 300})
    httpx2_mock.post(event_url).respond(200, json={"valid": True})

    AccountAdapter._call_validation_api("user@example.com", event_url)

    api_calls = [c for c in httpx2_mock.calls if str(c.request.url) == event_url]
    assert api_calls[0].request.headers["Authorization"] == "Bearer tok-123"


def test_trusted_list_replaces_the_fallback_host(
    oauth2_settings: dict[str, str],
    settings: Settings,
    httpx2_mock: respx.Router,
) -> None:
    """Once the list is set, the fallback host is trusted only if the list names it."""
    settings.EMAIL_VALIDATION_API_OAUTH2_HOSTS = ["tickets.example.org"]
    httpx2_mock.post(oauth2_settings["token_url"]).respond(
        200, json={"access_token": "tok-123", "expires_in": 300}
    )
    api_url = oauth2_settings["api_url"]
    httpx2_mock.post(api_url).respond(200, json={"valid": True})

    AccountAdapter._call_validation_api("user@example.com", api_url)

    api_calls = [c for c in httpx2_mock.calls if str(c.request.url) == api_url]
    assert "Authorization" not in api_calls[0].request.headers


@pytest.mark.django_db
def test_unreachable_token_endpoint_is_tried_three_times_not_nine(
    adapter: AccountAdapter,
    oauth2_settings: dict[str, str],
    httpx2_mock: respx.Router,
) -> None:
    """
    The token fetch retries on its own, so the validation retry must not repeat it.

    Nested, the two retries made up to nine token attempts per login during an outage.
    """
    token_url = oauth2_settings["token_url"]
    httpx2_mock.post(token_url).mock(side_effect=httpx2.ConnectError("down"))

    assert adapter.is_email_authorized("user@example.com") is False

    token_calls = [c for c in httpx2_mock.calls if str(c.request.url) == token_url]
    # Three is the token fetch's own stop_after_attempt.
    assert len(token_calls) == 3  # noqa: PLR2004


# ---------------------------------------------------------------------------
# 404 "not found" handling
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_404_not_retried(
    adapter: AccountAdapter,
    mock_email_api_base: str,
    httpx2_mock: respx.Router,
    settings: Settings,
) -> None:
    """
    A 404 response from the validation API is a definitive "not found" answer.

    The request must not be retried (tenacity only retries transient errors) and is_email_authorized
    must return False.
    """
    api_url = mock_email_api_base
    settings.AUTHORIZED_EMAILS_WHITELIST = []

    httpx2_mock.post(api_url).respond(404, json={"detail": "Email not found"})

    assert adapter.is_email_authorized("notfound@example.com") is False
    assert httpx2_mock.calls.call_count == 1  # exactly once -- no retry


@pytest.mark.django_db
def test_can_login_by_email_404_returns_false(
    adapter: AccountAdapter,
    mock_email_api_base: str,
    httpx2_mock: respx.Router,
    settings: Settings,
) -> None:
    """
    can_login_by_email returns False when the validation API responds with 404.

    A 404 means the email is not registered in any known system; the request must not be retried.
    """
    api_url = mock_email_api_base
    settings.AUTHORIZED_EMAILS_WHITELIST = []

    httpx2_mock.post(api_url).respond(404, json={"detail": "Email not found"})

    assert adapter.can_login_by_email("notfound@example.com") is False
    assert httpx2_mock.calls.call_count == 1  # exactly once -- no retry


def test_call_validation_api_empty_url_returns_false() -> None:
    """_call_validation_api returns {"valid": False} immediately for an empty api_url."""
    result = AccountAdapter._call_validation_api("user@example.com", "")
    assert result == {"valid": False}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "side_effect",
    [
        httpx2.TimeoutException("slow"),
        httpx2.ConnectError("down"),
        json.JSONDecodeError("broken", "{", 0),
        httpx2.HTTPError("bad status"),
        RuntimeError("unexpected"),
    ],
)
def test_can_login_by_email_swallows_errors(
    adapter: AccountAdapter,
    mock_email_api_base: str,
    httpx2_mock: respx.Router,
    settings: Settings,
    side_effect: Exception,
) -> None:
    """Every error raised by the validation API must downgrade to a safe False result."""
    api_url = mock_email_api_base
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    httpx2_mock.post(api_url).mock(side_effect=side_effect)

    assert adapter.can_login_by_email("user@example.com") is False


@pytest.mark.django_db
def test_authorization_looks_the_account_up_once(
    adapter: AccountAdapter,
    event: Event,
    settings: Settings,
) -> None:
    """
    Authorizing an email fetches its user row once, not once per check.

    The superuser check and every branch after it ask about the same row, so splitting them across
    two lookups both doubled the query on the login path and let the two disagree about what a
    database error means.
    """
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = ""
    user = CustomUser.objects.create_user(email="member@example.com")
    user.events.add(event)
    adapter.set_selected_event(event)

    with CaptureQueriesContext(connection) as ctx:
        assert adapter.is_email_authorized("member@example.com") is True

    lookups = [q for q in ctx.captured_queries if 'FROM "users_customuser"' in q["sql"]]
    assert len(lookups) == 1, f"expected one user lookup, got {len(lookups)}"


@pytest.mark.django_db
def test_deactivated_superuser_is_still_authorized(
    adapter: AccountAdapter,
    event: Event,
    settings: Settings,
) -> None:
    """
    A superuser is checked above the is_active gate, as the documented order says.

    Pinned because the check moved: it used to live in ``_is_privileged``, ahead of the lookup, and
    now sits inline between the lookup and the is_active gate.
    """
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = ""
    admin = CustomUser.objects.create_superuser(
        email="root@example.com",
        password="superuser" + "123!",
    )
    admin.is_active = False
    admin.save(update_fields=["is_active"])
    adapter.set_selected_event(event)

    assert adapter.is_email_authorized("root@example.com") is True


@pytest.mark.django_db
class TestOlderVerifiedAddress:
    """An address an account verified earlier still identifies that account."""

    def test_superuser_by_older_address_can_log_in_by_email(
        self, adapter: AccountAdapter, settings: Settings
    ) -> None:
        """A superuser reached through an older verified address keeps the superuser answer."""
        settings.AUTHORIZED_EMAILS_WHITELIST = []
        settings.EMAIL_VALIDATION_API_URL_FALLBACK = ""
        admin = CustomUser.objects.create_superuser(email="new@example.com", password="x" * 20)
        EmailAddress.objects.create(user=admin, email="old@example.com", verified=True)

        assert adapter.can_login_by_email("old@example.com") is True

    def test_language_follows_the_account_of_an_older_address(self) -> None:
        """The login code sent to an older address uses the account's saved language."""
        user = CustomUser.objects.create_user(email="new@example.com")
        user.preferred_language = "de"
        user.save(update_fields=["preferred_language"])
        EmailAddress.objects.create(user=user, email="old@example.com", verified=True)

        assert AccountAdapter._preferred_language_for("Old@Example.com") == "de"


@pytest.mark.django_db
@pytest.mark.parametrize(("valid", "admitted"), [(True, True), ("false", False), (1, False)])
def test_only_a_json_true_counts_as_a_ticket(
    rf: Any, monkeypatch: Any, valid: Any, *, admitted: bool
) -> None:
    """The text "false" is true in Python, and must not open the event to everybody."""
    adapter = AccountAdapter(rf.post("/"))
    monkeypatch.setattr(adapter, "_safe_call_validation_api", lambda *_: {"valid": valid})
    event = Event.objects.create(slug="c", name="C", validation_api_url="https://api.invalid/")

    details = adapter._validate_email_for_event("a@example.com", "hash", event)
    assert (details is not None) is admitted
    assert adapter.can_login_by_email("a@example.com") is admitted


@pytest.mark.parametrize("host", ["other-api.example.com", "api.example.com.evil.example"])
def test_the_token_goes_to_the_exact_host_only(settings: Settings, host: str) -> None:
    """A similar host name does not get the ticket API token."""
    settings.EMAIL_VALIDATION_API_OAUTH2_HOSTS = ["api.example.com"]
    assert not _may_receive_token(f"https://{host}/validate")
    assert _may_receive_token("https://api.example.com/validate")


@pytest.mark.parametrize("email", ["xada@example.com", "ada@example.com.evil.example", "ada"])
def test_the_whitelist_wants_the_whole_address(settings: Settings, email: str) -> None:
    """An address that only contains a listed one is not listed."""
    settings.AUTHORIZED_EMAILS_WHITELIST = ["ada@example.com"]
    assert not _is_whitelisted(email, "")
    assert _is_whitelisted("ada@example.com", "")
