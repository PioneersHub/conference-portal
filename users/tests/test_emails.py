"""Tests for keeping ``CustomUser.email`` and allauth's ``EmailAddress`` in step."""

from typing import TYPE_CHECKING

import pytest
from allauth.account.models import EmailAddress
from django.contrib.admin.sites import site
from django.test import RequestFactory

from users.admin import CustomUserAdmin
from users.emails import promote_primary_email
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Iterable


pytestmark = pytest.mark.django_db

REAL = "ada@gmail.com"
# With a dotless i. Only PostgreSQL's case-insensitive lookup takes it for the real one.
LOOKALIKE = "ada@gma\u0131l.com"


def _rows(user: CustomUser) -> Iterable[tuple[str, bool]]:
    """Return each address of *user*, and whether it is the primary one."""
    return set(EmailAddress.objects.filter(user=user).values_list("email", "primary"))


def test_a_lookalike_does_not_replace_the_real_address() -> None:
    """The owner keeps the address they sign in with."""
    user = CustomUser.objects.create_user(email=REAL)

    promote_primary_email(user, LOOKALIKE)

    assert _rows(user) == {(REAL, False), (LOOKALIKE, True)}


def test_another_case_is_the_same_address() -> None:
    """No second row appears for it."""
    user = CustomUser.objects.create_user(email=REAL)
    EmailAddress.objects.filter(user=user).update(email="Ada@Gmail.com", verified=False)

    promote_primary_email(user, REAL)

    assert _rows(user) == {(REAL, True)}
    assert EmailAddress.objects.get(user=user).verified


def test_an_admin_who_corrects_a_lookalike_removes_it() -> None:
    """It would still sign in to the account otherwise."""
    user = CustomUser.objects.create_user(email=LOOKALIKE)
    user.email = REAL
    user.save()

    CustomUserAdmin(CustomUser, site)._sync_primary_email_address(
        RequestFactory().post("/"), user, LOOKALIKE
    )

    assert _rows(user) == {(REAL, True)}


def test_an_admin_who_replaces_an_address_keeps_its_lookalike() -> None:
    """It is another address, which the person confirmed as well."""
    user = CustomUser.objects.create_user(email=REAL)
    EmailAddress.objects.create(user=user, email=LOOKALIKE, verified=True)
    user.email = "ada@example.com"
    user.save()

    CustomUserAdmin(CustomUser, site)._sync_primary_email_address(
        RequestFactory().post("/"), user, REAL
    )

    assert _rows(user) == {("ada@example.com", True), (LOOKALIKE, False)}
