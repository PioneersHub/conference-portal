"""Tests for the custom authentication views."""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from allauth.account.models import EmailAddress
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

    Verifies that an authorized email without an account gets a code, and still no account.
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

    mock_send = mocker.patch("users.views.send_code_to_new_address")
    mocker.patch.object(view, "get_success_url", return_value="/success/")

    # Call our view's form_valid method
    response = view.form_valid(form)

    # Check that the adapter's is_email_authorized was called
    mock_adapter.is_email_authorized.assert_called_once_with(login_form_data["email"].lower())

    # Nobody proved the address yet, so there is no account
    assert not user_model.objects.filter(email=login_form_data["email"].lower()).exists()

    # Assert the code was sent and a redirect returned
    mock_send.assert_called_once_with(request, login_form_data["email"].lower())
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

    Verifies that an unauthorized email gets no code and no error that would give it away.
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

    # Nothing may be sent
    send_code = mocker.patch.object(view, "_send_code")
    pretend = mocker.patch.object(view, "_pretend_to_send_code")

    # Call our view's form_valid method
    response = view.form_valid(form)

    # Check that the adapter's is_email_authorized was called
    mock_adapter.is_email_authorized.assert_called_once_with(login_form_data["email"].lower())

    # The form shows no error, which would tell that this address has no ticket
    form.add_error.assert_not_called()
    send_code.assert_not_called()
    pretend.assert_called_once_with(login_form_data["email"].lower())
    assert response is pretend.return_value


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
    send = mocker.patch("users.views.send_code_to_new_address")
    mocker.patch(
        "users.views.RequestLoginCodeView.form_valid", return_value=HttpResponse(b"success")
    )

    response = view.form_valid(form)

    send.assert_not_called()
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
def test_an_address_too_long_for_an_account_is_a_form_error(
    client: Client, mailoutbox: list[EmailMessage]
) -> None:
    """Django's form field allows 320 characters and the account 254, so say so before the mail."""
    Event.objects.create(
        name="Open", slug="open", is_active=True, visibility=Event.Visibility.PUBLIC
    )
    host = ".".join(["a" * 60] * 4) + ".example.com"

    response = client.post(reverse("account_login"), {"email": f"someone@{host}", "event": "open"})

    assert "Unable to create account" in response.content.decode()
    assert not mailoutbox


@pytest.mark.django_db
def test_the_text_mail_is_not_html_escaped(client: Client, mailoutbox: list[EmailMessage]) -> None:
    """A plain-text mail showed "Q&amp;A Days" for an event with an ampersand in its name."""
    Event.objects.create(
        name="Q&A Days", slug="open", is_active=True, visibility=Event.Visibility.PUBLIC
    )
    client.post(reverse("account_login"), {"email": "ada@example.com", "event": "open"})
    assert "Q&A Days" in mailoutbox[0].body
