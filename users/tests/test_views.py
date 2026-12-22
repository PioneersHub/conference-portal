"""Tests for the custom authentication views."""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
import structlog
from allauth.account.models import EmailAddress
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import IntegrityError
from django.http import HttpResponse, HttpResponseRedirect
from django.test import RequestFactory, override_settings
from django.urls import reverse

from events.models import Event
from users.views import CustomRequestLoginCodeView


if TYPE_CHECKING:
    from django.core.mail import EmailMessage
    from django.test.client import Client
    from pytest_mock import MockerFixture


@pytest.fixture(autouse=True)
def remembered(mocker: MockerFixture) -> Any:
    """
    Stand in for the session store of what a login earns.

    These tests drive ``form_valid`` with a mock adapter and a bare request, which carry neither a
    real ``PendingAccess`` nor a session. Tests that care about what is remembered read this mock.
    """
    return mocker.patch("users.views.remember_login_access")


@pytest.fixture
def request_factory() -> RequestFactory:
    """Return a RequestFactory instance for creating test requests."""
    return RequestFactory()


@pytest.fixture
def login_form_data() -> dict[str, str]:
    """Return test data for the login form with email only (for passwordless login)."""
    return {"email": "test@example.com"}


@pytest.fixture
def view() -> CustomRequestLoginCodeView:
    """Return an instance of the CustomRequestLoginCodeView."""
    return CustomRequestLoginCodeView()


@pytest.mark.django_db
def test_form_valid_authorized_existing_user(
    request_factory: RequestFactory,
    login_form_data: dict[str, str],
    view: CustomRequestLoginCodeView,
    mocker: MockerFixture,
    allauth_settings: None,
    user_model: type[Any],
) -> None:
    """
    Test form_valid with an authorized email for an existing user.

    Verifies that when an authorized email belonging to an existing user is submitted, the view
    proceeds with the login code process.
    """
    # Create a user
    user_model.objects.create_user(email=login_form_data["email"])

    # Create form with valid data
    form = mocker.MagicMock()
    form.is_valid.return_value = True
    form.cleaned_data = {"email": login_form_data["email"].lower()}

    # Mock the request
    request = request_factory.post(reverse("account_login"))
    view.request = request

    # Mock the adapter's is_email_authorized method to return True
    mock_adapter = mocker.MagicMock()
    mock_adapter.is_email_authorized.return_value = True

    # Patch get_adapter to return our mock adapter
    mocker.patch("users.views.get_adapter", return_value=mock_adapter)

    # Mock the parent class's form_valid method
    # (because CustomRequestLoginCodeView.form_valid calls super().form_valid)
    mocker.patch.object(
        view.__class__.__bases__[0],
        "form_valid",
        return_value=HttpResponse("success"),
    )

    # Call our view's form_valid method
    response = view.form_valid(form)

    # Check that the adapter's is_email_authorized was called with the correct email
    mock_adapter.is_email_authorized.assert_called_once_with(login_form_data["email"].lower())

    # Assert that the response is the one from the parent class
    assert response.content == b"success"


@pytest.mark.django_db
def test_form_valid_authorized_new_user(
    request_factory: RequestFactory,
    login_form_data: dict[str, str],
    view: CustomRequestLoginCodeView,
    mocker: MockerFixture,
    allauth_settings: None,
    user_model: type[Any],
) -> None:
    """
    Test form_valid with an authorized email for a new user.

    Verifies that when an authorized email for a non-existing user is submitted, a new user is
    created and the view proceeds with the login code process.
    """
    # Make sure the user is not in the database
    assert not user_model.objects.filter(email=login_form_data["email"].lower()).exists()

    # Create form with valid data
    form = mocker.MagicMock()
    form.is_valid.return_value = True
    form.cleaned_data = {"email": login_form_data["email"].lower()}

    # Mock the request
    request = request_factory.post(reverse("account_login"))
    view.request = request

    # Mock the adapter's is_email_authorized method to return True
    mock_adapter = mocker.MagicMock()
    mock_adapter.is_email_authorized.return_value = True

    # Patch get_adapter to return our mock adapter
    mocker.patch("users.views.get_adapter", return_value=mock_adapter)

    # Mock the parent class's form_valid method
    mock_initiate = mocker.patch(
        "users.views.flows.login_by_code.LoginCodeVerificationProcess.initiate",
    )
    mocker.patch.object(view, "get_success_url", return_value="/success/")

    # Call our view's form_valid method
    response = view.form_valid(form)

    # Check that the adapter's is_email_authorized was called
    mock_adapter.is_email_authorized.assert_called_once_with(login_form_data["email"].lower())

    # Check that a new user was created
    assert user_model.objects.filter(email=login_form_data["email"].lower()).exists()

    # Assert the flow was initiated and a redirect returned
    mock_initiate.assert_called_once()
    assert isinstance(response, HttpResponseRedirect)
    assert response.status_code == HTTPStatus.FOUND
    assert response["Location"] == "/success/"


@pytest.mark.django_db
def test_form_valid_unauthorized_email(
    request_factory: RequestFactory,
    login_form_data: dict[str, str],
    view: CustomRequestLoginCodeView,
    mocker: MockerFixture,
    allauth_settings: None,
) -> None:
    """
    Test form_valid with an unauthorized email.

    Verifies that when an unauthorized email is submitted, the view adds an error to the form and
    calls form_invalid.
    """
    # Create form with valid data
    form = mocker.MagicMock()
    form.is_valid.return_value = True
    form.cleaned_data = {"email": login_form_data["email"].lower()}
    form.add_error = mocker.MagicMock()

    # Mock the request
    request = request_factory.post(reverse("account_login"))
    view.request = request

    # Mock the adapter's is_email_authorized method to return False
    mock_adapter = mocker.MagicMock()
    mock_adapter.is_email_authorized.return_value = False

    # Patch get_adapter to return our mock adapter
    mocker.patch("users.views.get_adapter", return_value=mock_adapter)

    # Mock form_invalid
    mock_form_invalid = mocker.patch.object(view, "form_invalid")

    # Call our view's form_valid method
    view.form_valid(form)

    # Check that the adapter's is_email_authorized was called
    mock_adapter.is_email_authorized.assert_called_once_with(login_form_data["email"].lower())

    # Check that the form has an error
    form.add_error.assert_called_once_with("email", "This email is not authorized for access.")

    # Assert that form_invalid was called with the form
    mock_form_invalid.assert_called_once_with(form)


@pytest.mark.django_db
def test_form_valid_user_creation_error(
    request_factory: RequestFactory,
    login_form_data: dict[str, str],
    view: CustomRequestLoginCodeView,
    mocker: MockerFixture,
    allauth_settings: None,
) -> None:
    """
    Test form_valid when user creation fails.

    Verifies that when an authorized email is submitted but user creation fails, the view adds an
    error to the form and calls form_invalid.
    """
    # Create form with valid data
    form = mocker.MagicMock()
    form.is_valid.return_value = True
    form.cleaned_data = {"email": login_form_data["email"].lower()}
    form.add_error = mocker.MagicMock()

    # Mock the request with all necessary attributes
    request = request_factory.post(reverse("account_login"))

    # Add session using middleware
    middleware = SessionMiddleware(lambda _: HttpResponse())
    middleware.process_request(request)
    request.session.save()

    # Add message middleware
    message_middleware = MessageMiddleware(lambda _: HttpResponse())
    message_middleware.process_request(request)

    request.user = AnonymousUser()
    view.request = request

    # Mock the adapter
    mock_adapter = mocker.MagicMock()
    mock_adapter.is_email_authorized.return_value = True
    mocker.patch("users.views.get_adapter", return_value=mock_adapter)

    # Make sure the user doesn't exist but creation fails
    mock_user_model = mocker.MagicMock()
    mock_user_model.objects.for_login_email.return_value = None
    mock_user_model.objects.create_user.side_effect = Exception("User creation failed")

    # Patch at the exact point it's used in the view
    mocker.patch("users.views.get_user_model", return_value=mock_user_model)

    # Mock form_invalid
    mock_form_invalid = mocker.patch.object(view, "form_invalid")

    # Call the method being tested
    view.form_valid(form)

    # Verify error was added to the form
    form.add_error.assert_called_once()
    args = form.add_error.call_args[0]
    assert args[0] == "email"  # First arg should be field name
    assert "Error creating user" in args[1]  # Second arg is error message

    # Verify form_invalid was called with the form
    mock_form_invalid.assert_called_once_with(form)


@pytest.mark.django_db
def test_form_valid_user_creation_integrity_error(
    request_factory: RequestFactory,
    login_form_data: dict[str, str],
    view: CustomRequestLoginCodeView,
    mocker: MockerFixture,
    allauth_settings: None,
) -> None:
    """Test form_valid when user creation raises IntegrityError (duplicate email)."""
    form = mocker.MagicMock()
    form.is_valid.return_value = True
    form.cleaned_data = {"email": login_form_data["email"].lower()}
    form.add_error = mocker.MagicMock()

    request = request_factory.post(reverse("account_login"))
    middleware = SessionMiddleware(lambda _: HttpResponse())
    middleware.process_request(request)
    request.session.save()
    message_middleware = MessageMiddleware(lambda _: HttpResponse())
    message_middleware.process_request(request)
    request.user = AnonymousUser()
    view.request = request

    mock_adapter = mocker.MagicMock()
    mock_adapter.is_email_authorized.return_value = True
    mocker.patch("users.views.get_adapter", return_value=mock_adapter)

    mock_user_model = mocker.MagicMock()
    mock_user_model.objects.for_login_email.return_value = None
    mock_user_model.objects.create_user.side_effect = IntegrityError("Duplicate email")

    mocker.patch("users.views.get_user_model", return_value=mock_user_model)
    mock_form_invalid = mocker.patch.object(view, "form_invalid")

    view.form_valid(form)

    form.add_error.assert_called_once()
    args = form.add_error.call_args[0]
    assert args[0] == "email"
    assert "Unable to create account" in args[1]
    mock_form_invalid.assert_called_once_with(form)


@pytest.mark.django_db
def test_get_context_data_includes_timeout(
    client: Client,
) -> None:
    """Test that login page context includes login_code_timeout_minutes."""
    with override_settings(ACCOUNT_LOGIN_BY_CODE_TIMEOUT=300):
        response = client.get(reverse("account_login"))
        assert response.status_code == HTTPStatus.OK
        expected_timeout_minutes = 300 // 60
        assert response.context["login_code_timeout_minutes"] == expected_timeout_minutes


@pytest.mark.django_db
def test_form_valid_secondary_verified_email_logs_into_that_account(
    request_factory: RequestFactory,
    view: CustomRequestLoginCodeView,
    mocker: MockerFixture,
    allauth_settings: None,
    user_model: type[Any],
) -> None:
    """
    An older verified address of an account logs into that account; it is not a new signup.

    Adding an email replaces ``CustomUser.email`` and keeps the old address verified. Treating a
    login with it as new broke allauth's unique verified email constraint (a 500 on PostgreSQL).
    """
    user = user_model.objects.create_user(email="new@example.com")
    EmailAddress.objects.create(user=user, email="old@example.com", verified=True, primary=False)
    form = mocker.MagicMock()
    form.cleaned_data = {"email": "old@example.com"}
    view.request = request_factory.post(reverse("account_login"))
    mock_adapter = mocker.MagicMock()
    mock_adapter.is_email_authorized.return_value = True
    mocker.patch("users.views.get_adapter", return_value=mock_adapter)
    create = mocker.patch.object(view, "_create_new_user")
    mocker.patch(
        "users.views.RequestLoginCodeView.form_valid", return_value=HttpResponse(b"success")
    )

    response = view.form_valid(form)

    create.assert_not_called()
    assert response.content == b"success"
    assert user_model.objects.count() == 1


@pytest.mark.django_db
class TestForLoginEmail:
    """CustomUser.objects.for_login_email finds the account a login address belongs to."""

    def test_by_the_account_email(self, user_model: type[Any]) -> None:
        """The account's own address matches, whatever its case."""
        user = user_model.objects.create_user(email="me@example.com")
        assert user_model.objects.for_login_email(" Me@Example.com ") == user

    def test_by_another_verified_address(self, user_model: type[Any]) -> None:
        """An older verified address still leads to the account."""
        user = user_model.objects.create_user(email="new@example.com")
        EmailAddress.objects.create(user=user, email="old@example.com", verified=True)
        assert user_model.objects.for_login_email("old@example.com") == user

    def test_not_by_an_unverified_address(self, user_model: type[Any]) -> None:
        """An address nobody confirmed is not proof of the account."""
        user = user_model.objects.create_user(email="new@example.com")
        EmailAddress.objects.create(user=user, email="maybe@example.com", verified=False)
        assert user_model.objects.for_login_email("maybe@example.com") is None


@pytest.mark.django_db
def test_an_address_too_long_for_an_account_is_a_form_error(client: Client) -> None:
    """The form allows 320 characters and the account 254, which used to be logged as a crash."""
    Event.objects.create(
        name="Open", slug="open", is_active=True, visibility=Event.Visibility.PUBLIC
    )
    host = ".".join(["a" * 60] * 4) + ".example.com"

    with structlog.testing.capture_logs() as logs:
        response = client.post(
            reverse("account_login"), {"email": f"someone@{host}", "event": "open"}
        )

    assert "Unable to create account" in response.content.decode()
    assert [entry["log_level"] for entry in logs if "user" in entry["event"].lower()][-1] == (
        "warning"
    )
    assert host not in str(logs)


@pytest.mark.django_db
def test_the_text_mail_is_not_html_escaped(client: Client, mailoutbox: list[EmailMessage]) -> None:
    """A plain-text mail showed "Q&amp;A Days" for an event with an ampersand in its name."""
    Event.objects.create(
        name="Q&A Days", slug="open", is_active=True, visibility=Event.Visibility.PUBLIC
    )
    client.post(reverse("account_login"), {"email": "ada@example.com", "event": "open"})
    assert "Q&A Days" in mailoutbox[0].body
