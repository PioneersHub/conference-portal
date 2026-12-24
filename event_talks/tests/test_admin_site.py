"""Tests for how people get into the admin site."""

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse

from events.models import Event
from users.models import CustomUser


if TYPE_CHECKING:
    from django.core.mail import EmailMessage
    from django.test import Client
    from pytest_django import Settings


PASSWORD = "correct-horse-" + "battery-staple"
LOGIN = {"username": "root@example.com", "password": PASSWORD}


@pytest.fixture
def root() -> CustomUser:
    """Return a superuser with a password."""
    return CustomUser.objects.create_superuser("root@example.com", PASSWORD)


@pytest.mark.django_db
@pytest.mark.usefixtures("root")
class TestAdminLogin:
    """The admin site has no password form of its own: that one has no limit on wrong guesses."""

    def test_a_right_password_signs_nobody_in(self, client: Client) -> None:
        """Whoever posts to the old form lands on the portal's login."""
        response = client.post("/admin/login/?next=/admin/users/", LOGIN)

        assert "_auth_user_id" not in client.session
        assert response.status_code == HTTPStatus.FOUND
        assert response["Location"] == f"{reverse('account_login')}?next=/admin/users/"

    def test_an_emailed_code_leads_back_to_the_admin(
        self, client: Client, mailoutbox: list[EmailMessage]
    ) -> None:
        """From the admin through the portal's login and back, as a superuser would do it."""
        Event.objects.create(name="One", slug="one", is_active=True)
        first = client.get("/admin/", follow=True)
        assert first.redirect_chain[-1][0].startswith(reverse("account_login"))

        client.post(
            f"{reverse('account_request_login_code')}?next=/admin/",
            {"email": "root@example.com", "event": "one"},
        )
        code = re.search(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b", str(mailoutbox[-1].body))
        assert code is not None
        done = client.post(
            reverse("account_confirm_login_code"),
            {"code": code.group(), "next": "/admin/"},
            follow=True,
        )

        assert done.redirect_chain[-1][0] == "/admin/"
        assert done.status_code == HTTPStatus.OK

    def test_a_signed_in_superuser_skips_the_login(self, client: Client, root: CustomUser) -> None:
        """The old address of the form still leads to the admin site."""
        client.force_login(root)
        assert client.get("/admin/login/")["Location"] == "/admin/"

    def test_an_attendee_is_refused(self, client: Client) -> None:
        """Signing in again would not help an attendee, so there is no redirect to the login."""
        client.force_login(CustomUser.objects.create_user("attendee@example.com"))
        assert client.get("/admin/login/").status_code == HTTPStatus.FORBIDDEN

    def test_the_emergency_switch_brings_the_password_back(
        self, client: Client, settings: Settings
    ) -> None:
        """Without a working mail server a superuser still needs a way in."""
        settings.ADMIN_PASSWORD_LOGIN = True
        response = client.post("/admin/login/?next=/admin/", LOGIN)
        assert response["Location"] == "/admin/"
        assert "_auth_user_id" in client.session
