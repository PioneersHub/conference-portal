"""Tests for how people get into the admin site, and for what its actions ask of them."""

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from allauth.account.models import EmailAddress
from django.contrib import admin
from django.contrib.auth.models import Permission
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


@pytest.mark.parametrize("location", list(admin.ActionLocation))
def test_every_action_names_a_permission(location: admin.ActionLocation) -> None:
    """Django offers an action without one to everybody who may open the page, also allauth's."""
    open_actions = [
        f"{model._meta.label}.{action.name}"
        for model, model_admin in admin.site._registry.items()
        for action in model_admin._get_base_actions(location)  # type: ignore[attr-defined]
        if not getattr(action.func, "allowed_permissions", None)
    ]
    assert open_actions == []


@pytest.mark.django_db
@pytest.mark.parametrize(("codename", "verified"), [("view", False), ("change", True)])
def test_only_who_may_change_an_address_can_verify_it(
    client: Client, codename: str, *, verified: bool
) -> None:
    """The action comes from allauth, which names no permission for it."""
    person = CustomUser.objects.create_user("person@example.com", email_verified=False)
    staff = CustomUser.objects.create_user("staff@example.com", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename=f"{codename}_emailaddress"))
    client.force_login(staff)
    address = EmailAddress.objects.get(user=person)

    client.post(
        reverse("admin:account_emailaddress_changelist"),
        {"action": "make_verified", "_selected_action": [address.pk]},
    )

    address.refresh_from_db()
    assert address.verified is verified
