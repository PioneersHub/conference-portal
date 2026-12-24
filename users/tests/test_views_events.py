"""Tests for event-related logic in the user views (login flow)."""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from django.db import connection
from django.http import HttpResponse, HttpResponseRedirect
from django.test import RequestFactory
from django.urls import reverse

from events.models import Event
from users.views import CustomRequestLoginCodeView


if TYPE_CHECKING:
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
    """Return a RequestFactory instance."""
    return RequestFactory()


@pytest.fixture
def view() -> CustomRequestLoginCodeView:
    """Return a CustomRequestLoginCodeView instance."""
    return CustomRequestLoginCodeView()


@pytest.fixture
def event() -> Event:
    """Create an active test event."""
    return Event.objects.create(
        name="Test Event 2025",
        slug="test-2025",
        year=2025,
        is_active=True,
    )


@pytest.mark.django_db
class TestFormValidEventSelection:
    """Verify event selection in the login form_valid flow."""

    def test_event_resolved_from_post_data(
        self,
        request_factory: RequestFactory,
        view: CustomRequestLoginCodeView,
        event: Event,
        mocker: MockerFixture,
        allauth_settings: None,
    ) -> None:
        """form_valid resolves event from POST data and sets it on adapter."""
        form = mocker.MagicMock()
        form.is_valid.return_value = True
        form.cleaned_data = {"email": "user@example.com"}

        # POST with event slug
        request = request_factory.post(
            reverse("account_login"),
            {"email": "user@example.com", "event": event.slug},
        )
        view.request = request

        mock_adapter = mocker.MagicMock()
        mock_adapter.is_email_authorized.return_value = True
        mocker.patch("users.views.get_adapter", return_value=mock_adapter)

        mocker.patch("users.views.send_code_to_new_address")
        mocker.patch.object(view, "get_success_url", return_value="/success/")

        view.form_valid(form)

        # Adapter should have been called with the event
        mock_adapter.set_selected_event.assert_called_once_with(event)

    def test_inactive_event_resolves_to_none(
        self,
        request_factory: RequestFactory,
        view: CustomRequestLoginCodeView,
        mocker: MockerFixture,
        allauth_settings: None,
    ) -> None:
        """Inactive event slug resolves to None."""
        Event.objects.create(name="Old", slug="old-event", year=2025, is_active=False)

        form = mocker.MagicMock()
        form.is_valid.return_value = True
        form.cleaned_data = {"email": "user@example.com"}

        request = request_factory.post(
            reverse("account_login"),
            {"email": "user@example.com", "event": "old-event"},
        )
        view.request = request

        mock_adapter = mocker.MagicMock()
        mock_adapter.is_email_authorized.return_value = True
        mocker.patch("users.views.get_adapter", return_value=mock_adapter)

        mocker.patch("users.views.send_code_to_new_address")
        mocker.patch.object(view, "get_success_url", return_value="/success/")

        view.form_valid(form)
        mock_adapter.set_selected_event.assert_called_once_with(None)

    def test_new_user_not_linked_before_code(
        self,
        request_factory: RequestFactory,
        view: CustomRequestLoginCodeView,
        event: Event,
        mocker: MockerFixture,
        allauth_settings: None,
        user_model: type[Any],
        remembered: Any,
    ) -> None:
        """A new user gets no event access at submit; it is remembered for the completed login."""
        form = mocker.MagicMock()
        form.is_valid.return_value = True
        form.cleaned_data = {"email": "newuser@example.com"}

        request = request_factory.post(
            reverse("account_login"),
            {"email": "newuser@example.com", "event": event.slug},
        )
        view.request = request

        mock_adapter = mocker.MagicMock()
        mock_adapter.is_email_authorized.return_value = True
        mocker.patch("users.views.get_adapter", return_value=mock_adapter)

        # Mock the login code flow so we don't actually send emails
        mocker.patch("users.views.send_code_to_new_address")
        mocker.patch.object(view, "get_success_url", return_value="/success/")

        result = view.form_valid(form)

        # Not even an account yet: the email is only typed so far.
        assert not user_model.objects.filter(email="newuser@example.com").exists()
        remembered.assert_called_once_with(
            request, "newuser@example.com", mock_adapter.pending_access.return_value
        )
        assert isinstance(result, HttpResponseRedirect)

    def test_existing_user_not_linked_before_code(
        self,
        request_factory: RequestFactory,
        view: CustomRequestLoginCodeView,
        event: Event,
        mocker: MockerFixture,
        allauth_settings: None,
        user_model: type[Any],
        remembered: Any,
    ) -> None:
        """An existing user gets no event access at submit, only once the login completes."""
        # Pre-create the user without the event
        user_model.objects.create_user(email="existing@example.com", is_active=True)

        form = mocker.MagicMock()
        form.is_valid.return_value = True
        form.cleaned_data = {"email": "existing@example.com"}

        request = request_factory.post(
            reverse("account_login"),
            {"email": "existing@example.com", "event": event.slug},
        )
        view.request = request

        mock_adapter = mocker.MagicMock()
        mock_adapter.is_email_authorized.return_value = True
        mocker.patch("users.views.get_adapter", return_value=mock_adapter)

        mocker.patch.object(
            view.__class__.__bases__[0],
            "form_valid",
            return_value=HttpResponse("success"),
        )

        view.form_valid(form)

        user = user_model.objects.get(email="existing@example.com")
        assert not user.events.exists()
        remembered.assert_called_once()

    def test_session_stores_selected_event_slug(
        self,
        client: Client,
        event: Event,
        mocker: MockerFixture,
        allauth_settings: None,
    ) -> None:
        """Logging in with an event stores the slug in the session."""
        mock_adapter = mocker.MagicMock()
        mock_adapter.is_email_authorized.return_value = True
        mocker.patch("users.views.get_adapter", return_value=mock_adapter)

        mocker.patch(
            "users.views.send_code_to_new_address",
        )

        client.post(
            reverse("account_login"),
            {"email": "sessiontest@example.com", "event": event.slug},
        )
        assert client.session.get("selected_event_slug") == event.slug


@pytest.mark.django_db
class TestGetContextDataEvents:
    """Verify get_context_data provides event context."""

    def test_context_includes_active_events(self, client: Client) -> None:
        """Context includes only active events."""
        Event.objects.create(name="Active", slug="active-ctx", year=2025, is_active=True)
        Event.objects.create(
            name="Inactive",
            slug="inactive-ctx",
            year=2025,
            is_active=False,
        )

        response = client.get(reverse("account_login"))
        events = list(response.context["events"])
        slugs = [e.slug for e in events]
        assert "active-ctx" in slugs
        assert "inactive-ctx" not in slugs

    def test_context_includes_default_event_slug(
        self,
        client: Client,
        settings: object,
    ) -> None:
        """Context includes DEFAULT_EVENT from settings."""
        settings.DEFAULT_EVENT = "test-default-2025"  # type: ignore[attr-defined]
        response = client.get(reverse("account_login"))
        assert response.context["default_event_slug"] == "test-default-2025"


@pytest.mark.django_db(transaction=True)
class TestLoginValidationOutsideTransaction:
    """
    External ticket-API calls on the login path must not hold an open database transaction.

    ``ATOMIC_REQUESTS`` is enabled globally. Uses ``transaction=True`` so pytest-django does not
    wrap the test itself in an outer transaction that would mask ``connection.in_atomic_block``.
    """

    def test_ticket_api_call_runs_outside_transaction(
        self,
        client: Client,
        mocker: MockerFixture,
        allauth_settings: None,
    ) -> None:
        """POSTing to the login view calls the ticket API with ``in_atomic_block`` False."""
        assert connection.settings_dict["ATOMIC_REQUESTS"] is True
        event = Event.objects.create(
            name="Private Conf",
            slug="private-conf",
            year=2026,
            is_active=True,
            visibility=Event.Visibility.HIDDEN,
            validation_api_url="https://tickets.example.com/validate",
        )
        observed_atomic: list[bool] = []

        def fake_post(email: str, api_url: str, headers: dict[str, str]) -> dict[str, Any]:
            del email, api_url, headers
            observed_atomic.append(connection.in_atomic_block)
            return {"valid": True}

        mocker.patch("users.adapters._post_validation_request", side_effect=fake_post)
        mocker.patch("users.adapters._get_oauth_token", return_value=None)
        mocker.patch("users.views.send_code_to_new_address")

        response = client.post(
            reverse("account_login"),
            {"email": "attendee@example.com", "event": event.slug},
        )

        assert response.status_code == HTTPStatus.FOUND
        assert observed_atomic == [False]

    def test_add_email_ticket_api_call_runs_outside_transaction(
        self,
        client: Client,
        mocker: MockerFixture,
        user_model: Any,
    ) -> None:
        """POSTing to add-email calls the ticket API with ``in_atomic_block`` False."""
        assert connection.settings_dict["ATOMIC_REQUESTS"] is True
        event = Event.objects.create(
            name="Private Conf",
            slug="private-add-email",
            year=2026,
            is_active=True,
            visibility=Event.Visibility.HIDDEN,
            validation_api_url="https://tickets.example.com/validate",
        )
        user = user_model.objects.create_user(email="discord@example.com", is_active=True)
        client.force_login(user)

        observed_atomic: list[bool] = []

        def fake_post(email: str, api_url: str, headers: dict[str, str]) -> dict[str, Any]:
            del email, api_url, headers
            observed_atomic.append(connection.in_atomic_block)
            return {"valid": True}

        mocker.patch("users.adapters._post_validation_request", side_effect=fake_post)
        mocker.patch("users.adapters._get_oauth_token", return_value=None)
        mocker.patch("users.views_connections._send_add_email_code")

        response = client.post(
            reverse("add_email"),
            {"email": "ticket@example.com", "event": event.slug},
        )

        assert response.status_code == HTTPStatus.FOUND
        assert observed_atomic == [False]


@pytest.mark.django_db
def test_the_login_page_lists_hidden_events_but_no_inactive_ones(client: Any) -> None:
    """Ticket holders have to find their event, so only an inactive one keeps its name secret."""
    Event.objects.create(slug="planned", name="Planned")  # HIDDEN is the default
    Event.objects.create(slug="secret", name="Secret", is_active=False)

    listed = client.get(reverse("account_login")).context["events"]

    assert [event.slug for event in listed] == ["planned"]
