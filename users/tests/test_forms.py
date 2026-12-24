"""Tests for users.forms covering all form classes."""

from typing import TYPE_CHECKING

import pytest
from allauth.account.models import EmailAddress
from model_bakery import baker

from events.models import Event
from users.forms import (
    CustomUserChangeForm,
    ProfileForm,
    RegularUserCreationForm,
    StaffUserCreationForm,
    SuperUserCreationForm,
)
from users.models import CustomUser


if TYPE_CHECKING:
    from django import forms


@pytest.mark.django_db
class TestSuperUserCreationForm:
    """Verify SuperUserCreationForm validates credentials and sets superuser flags."""

    def test_valid_form(self) -> None:
        """Accept valid email, matching passwords, and required boolean fields."""
        data = {
            "email": "admin@example.com",
            "password1": "securePass123!",
            "password2": "securePass123!",
            "is_active": True,
            "is_staff": True,
        }
        form = SuperUserCreationForm(data=data)
        assert form.is_valid(), form.errors

    def test_password_mismatch(self) -> None:
        """Reject the form when password1 and password2 do not match."""
        data = {
            "email": "admin@example.com",
            "password1": "securePass123!",
            "password2": "differentPass!",
            "is_active": True,
            "is_staff": True,
        }
        form = SuperUserCreationForm(data=data)
        assert not form.is_valid()
        assert "password2" in form.errors

    @pytest.mark.parametrize("password", ["1", "password", "alexandra.muster"])
    def test_weak_passwords_are_refused(self, password: str) -> None:
        """The rules of AUTH_PASSWORD_VALIDATORS hold, the likeness to the email included."""
        data = {
            "email": "alexandra.muster@example.com",
            "password1": password,
            "password2": password,
            "is_active": True,
        }
        form = SuperUserCreationForm(data=data)
        assert not form.is_valid()
        assert "password2" in form.errors

    def test_save_sets_superuser(self) -> None:
        """Set is_superuser=True and save a usable password on form save."""
        data = {
            "email": "super@example.com",
            "password1": "securePass123!",
            "password2": "securePass123!",
            "is_active": True,
            "is_staff": True,
        }
        form = SuperUserCreationForm(data=data)
        assert form.is_valid()
        user = form.save()
        assert user.is_superuser is True
        assert user.has_usable_password()

    def test_save_forces_staff_even_without_checkbox(self) -> None:
        """Set is_staff=True, because a superuser without it cannot open the admin site."""
        data = {
            "email": "super-nostaff@example.com",
            "password1": "securePass123!",
            "password2": "securePass123!",
            "is_active": True,
        }
        form = SuperUserCreationForm(data=data)
        assert form.is_valid(), form.errors
        assert form.save().is_staff is True

    def test_save_no_commit(self) -> None:
        """Set is_superuser=True without persisting the user to the database."""
        data = {
            "email": "nocommit@example.com",
            "password1": "securePass123!",
            "password2": "securePass123!",
            "is_active": True,
            "is_staff": True,
        }
        form = SuperUserCreationForm(data=data)
        assert form.is_valid()
        user = form.save(commit=False)
        assert user.is_superuser is True
        assert user.pk is None


@pytest.mark.django_db
class TestRegularUserCreationForm:
    """Verify RegularUserCreationForm creates users with unusable passwords."""

    def test_valid_form(self) -> None:
        """Accept email and boolean fields without requiring a password."""
        data = {
            "email": "regular@example.com",
            "is_active": True,
            "is_staff": False,
        }
        form = RegularUserCreationForm(data=data)
        assert form.is_valid(), form.errors

    def test_save_sets_unusable_password(self) -> None:
        """Save the user with an unusable password and is_superuser=False."""
        data = {
            "email": "regular2@example.com",
            "is_active": True,
            "is_staff": False,
        }
        form = RegularUserCreationForm(data=data)
        assert form.is_valid()
        user = form.save()
        assert user.is_superuser is False
        assert not user.has_usable_password()

    def test_save_no_commit(self) -> None:
        """Set an unusable password without persisting to the database."""
        data = {
            "email": "nocommit2@example.com",
            "is_active": True,
            "is_staff": False,
        }
        form = RegularUserCreationForm(data=data)
        assert form.is_valid()
        user = form.save(commit=False)
        assert user.pk is None
        assert not user.has_usable_password()

    def test_ignores_posted_staff_and_superuser_flags(self) -> None:
        """Ignore role flags in the POST data, so a regular user stays a plain attendee."""
        data = {
            "email": "sneaky@example.com",
            "is_active": True,
            "is_staff": True,
            "is_superuser": True,
        }
        form = RegularUserCreationForm(data=data)
        assert form.is_valid(), form.errors
        user = form.save()
        assert user.is_staff is False
        assert user.is_superuser is False


@pytest.mark.django_db
class TestStaffUserCreationForm:
    """Verify StaffUserCreationForm creates passwordless event staff who are never superusers."""

    def test_save_sets_no_role_flags(self) -> None:
        """
        Neither staff status nor superuser: being staff is per event.

        No usable password.
        """
        data = {"email": "chair@example.com", "is_active": True, "is_superuser": True}
        form = StaffUserCreationForm(data=data)
        assert form.is_valid(), form.errors
        user = form.save()
        assert user.is_staff is False
        assert user.is_superuser is False
        assert not user.has_usable_password()

    def test_save_assigns_staff_events(self) -> None:
        """Save the selected events as the ones the user is staff for."""
        event = baker.make(Event)
        data = {"email": "chair2@example.com", "is_active": True, "staff_events": [event.pk]}
        form = StaffUserCreationForm(data=data)
        assert form.is_valid(), form.errors
        user = form.save()
        assert list(user.staff_events.all()) == [event]


@pytest.mark.django_db
class TestCustomUserChangeForm:
    """Verify CustomUserChangeForm adjusts fields based on superuser status."""

    def test_superuser_has_password_field(self) -> None:
        """Include the password field when editing a superuser."""
        user = CustomUser.objects.create_superuser(
            email="changesu@example.com",
            password="pass123!",
        )
        form = CustomUserChangeForm(instance=user)
        assert "password" in form.fields

    def test_regular_user_no_password_field(self) -> None:
        """Exclude the password field when editing a regular (non-superuser) user."""
        user = CustomUser.objects.create_user(email="changeuser@example.com")
        form = CustomUserChangeForm(instance=user)
        assert "password" not in form.fields

    def test_clean_password_returns_initial(self) -> None:
        """Return the initial password value to prevent accidental password changes."""
        user = CustomUser.objects.create_superuser(
            email="cleanpw@example.com",
            password="pass123!",
        )
        form = CustomUserChangeForm(instance=user)
        result = form.clean_password()
        assert result == str(form.initial.get("password", ""))


@pytest.mark.django_db
class TestProfileForm:
    """Verify ProfileForm validates and saves display name and name fields."""

    def test_valid_form(self) -> None:
        """Accept first_name, last_name, and display_name fields."""
        user = baker.make(CustomUser)
        data = {
            "first_name": "Jane",
            "last_name": "Doe",
            "display_name": "JaneDoe",
        }
        form = ProfileForm(data=data, instance=user)
        assert form.is_valid()

    def test_save(self) -> None:
        """Persist the updated display_name to the database."""
        user = baker.make(CustomUser)
        data = {
            "first_name": "Updated",
            "last_name": "Name",
            "display_name": "Updated Name",
        }
        form = ProfileForm(data=data, instance=user)
        assert form.is_valid()
        saved_user = form.save()
        assert saved_user.display_name == "Updated Name"


@pytest.mark.django_db
class TestVerifiedEmailOnAnotherAccount:
    """An email another account verified is refused before it reaches allauth's constraint."""

    @pytest.fixture
    def holder(self) -> CustomUser:
        """Return an account that holds taken@example.com as a verified secondary address."""
        user = CustomUser.objects.create_user(email="holder@example.com")
        EmailAddress.objects.create(user=user, email="taken@example.com", verified=True)
        return user

    @pytest.mark.parametrize(
        ("form_class", "extra"),
        [
            (SuperUserCreationForm, {"password1": "securePass123!", "password2": "securePass123!"}),
            (RegularUserCreationForm, {}),
            (StaffUserCreationForm, {}),
        ],
    )
    @pytest.mark.usefixtures("holder")
    def test_creation_refuses_it(
        self, form_class: type[forms.ModelForm[CustomUser]], extra: dict[str, str]
    ) -> None:
        """The admin sees a form error instead of a server error."""
        form = form_class(data={"email": "TAKEN@example.com", "is_active": True, **extra})
        assert not form.is_valid()
        assert "email" in form.errors

    @pytest.mark.usefixtures("holder")
    def test_edit_refuses_it(self) -> None:
        """Another user's email cannot be changed to it, so the two never disagree."""
        other = CustomUser.objects.create_user(email="other@example.com")
        form = CustomUserChangeForm(
            data={"email": "taken@example.com", "is_active": True}, instance=other
        )
        assert not form.is_valid()
        assert "email" in form.errors

    def test_edit_accepts_the_users_own_verified_address(self, holder: CustomUser) -> None:
        """Promoting one of the user's own addresses to their main email is fine."""
        form = CustomUserChangeForm(
            data={"email": "taken@example.com", "is_active": True}, instance=holder
        )
        assert form.is_valid(), form.errors


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["first_name", "last_name"])
def test_full_name_follows_the_display_name_rule(field: str) -> None:
    """The full name is the public author name when the display name is empty."""
    data = {"first_name": "", "last_name": "", "display_name": ""}
    user = baker.make(CustomUser)
    hidden = ProfileForm({**data, field: "Ada\u200bLove"}, instance=user)
    assert list(hidden.errors) == [field]
    assert ProfileForm({**data, field: "Zoë O'Neil 山田"}, instance=user).is_valid()


@pytest.mark.django_db
def test_a_lookalike_address_does_not_block_the_user_form() -> None:
    """PostgreSQL's ``iexact`` takes the dotless i of another account for an ordinary one."""
    user = CustomUser.objects.create_user("jim@example.com")
    CustomUser.objects.create_user("j\u0131m@example.com")
    form = CustomUserChangeForm(instance=user)
    form.cleaned_data = {"email": user.email}

    assert form.clean_email() == user.email


@pytest.mark.django_db
def test_an_address_that_is_stored_as_a_taken_one_is_refused() -> None:
    """The Kelvin sign turns into a k when the user is saved, which ended in a database error."""
    owner = CustomUser.objects.create_user("owner@example.com")
    EmailAddress.objects.create(user=owner, email="kim@example.com", verified=True)

    form = RegularUserCreationForm(data={"email": "\u212aim@example.com", "is_active": True})

    assert "email" in form.errors
