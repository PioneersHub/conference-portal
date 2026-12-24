"""
Custom forms for user management.

These forms are used for creating and updating users in the admin interface. Regular users do not
have password fields. Everyone signs in with an emailed code, but a superuser also has a password
for the day no email gets out (``ADMIN_PASSWORD_LOGIN``), so their form has the fields.
"""

from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.forms import RequestLoginCodeForm
from allauth.account.models import EmailAddress
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.forms import DisconnectForm
from allauth.socialaccount.models import SocialAccount
from django import forms
from django.contrib.auth.forms import ReadOnlyPasswordHashField
from django.contrib.auth.password_validation import validate_password
from django.utils.translation import gettext_lazy as _

from utils import turnstile
from utils.admin import KeepConcurrentChangesMixin
from utils.email_utils import is_same_address

from .adapters import public_access_suffices
from .adapters_social import DISCORD_PROVIDER
from .display_auth_cache import forget_authorized, may_ask_ticket_apis
from .models import RIGHT_RELATIONS, CustomUser
from .validators import validate_visible_characters


if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

    from .adapters import AccountAdapter


# What the account's own email field can hold.
MAX_EMAIL_LENGTH: Final = 254


class SignInForm(RequestLoginCodeForm):  # type: ignore[misc]
    """
    The form that asks for a login code, with a Turnstile check when that is configured.

    Bots used it to send codes to strangers. A failed check must cost nothing: no mail, no call to
    the ticket API, and none of the attempts that the rate limit allows for the typed address, or a
    bot could still lock its owner out.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Add the check in front of the email, because fields are cleaned in order."""
        super().__init__(*args, **kwargs)
        if turnstile.is_enabled():
            self.fields[turnstile.RESPONSE_FIELD_NAME] = turnstile.TurnstileField()
            self.order_fields([turnstile.RESPONSE_FIELD_NAME])

    def clean_email(self) -> str:
        """Leave out allauth's lookup and rate limit when the check failed."""
        email: str = self.cleaned_data["email"]
        if self.has_error(turnstile.RESPONSE_FIELD_NAME):
            return email
        # Django's form field takes longer addresses than an account can hold. Say so now, and not
        # after the person has typed the code.
        if len(email) > MAX_EMAIL_LENGTH:
            raise forms.ValidationError(
                _("Unable to create account. Please ensure your email is valid."),
            )
        return str(super().clean_email())


class _VerifiedEmailIsFreeMixin:
    """
    Refuse an email that another account holds as a verified ``EmailAddress``.

    ``CustomUser.email`` is unique, which the model form checks, but an account can also hold
    verified secondary addresses. allauth allows a verified address on one account only, so saving
    such an email crashed user creation with a database error, and on an edit it left the user's
    email pointing at an address their allauth record could not take.
    """

    instance: CustomUser
    cleaned_data: dict[str, Any]

    def clean_email(self) -> str:
        """Return the email, or raise if another account already verified it."""
        email: str = self.cleaned_data.get("email") or ""
        # What ``CustomUser.clean`` is going to store.
        stored = email.lower()
        taken = EmailAddress.objects.filter(email__iexact=stored, verified=True)
        if self.instance.pk is not None:
            taken = taken.exclude(user_id=self.instance.pk)
        # Compared again, because PostgreSQL also matches letters that only look alike.
        if any(is_same_address(address.email, stored) for address in taken):
            raise forms.ValidationError(
                _("Another account already has this email address as a verified address."),
            )
        return email


class SuperUserCreationForm(_VerifiedEmailIsFreeMixin, forms.ModelForm[CustomUser]):
    """A form for creating new superusers with required password fields."""

    password1 = forms.CharField(
        label=_("Password"),
        widget=forms.PasswordInput,
        required=True,
        help_text=_("Required for superuser accounts."),
    )

    password2 = forms.CharField(
        label=_("Password confirmation"),
        widget=forms.PasswordInput,
        required=True,
        help_text=_("Enter the same password as above, for verification."),
    )

    class Meta:
        """Meta class for SuperUserCreationForm."""

        model = CustomUser
        fields = ("email", "first_name", "last_name", "is_active")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize form and set initial values for superuser fields."""
        super().__init__(*args, **kwargs)
        # In the first step of user creation, this field might not be present yet
        if "is_superuser" in self.fields:  # pragma: no cover (only via admin fieldsets)
            self.fields["is_superuser"].initial = True
            self.fields["is_superuser"].widget.attrs["disabled"] = True
            self.fields["is_superuser"].help_text = _(
                "Superusers have full access to the admin site.",
            )

    def clean(self) -> dict[str, Any]:
        """Validate form input, ensuring passwords match."""
        cleaned_data = super().clean() or {}
        password1 = cleaned_data.get("password1", "")
        password2 = cleaned_data.get("password2", "")

        if password1 != password2:
            self.add_error("password2", _("The two password fields didn't match."))

        return cleaned_data

    def _post_clean(self) -> None:
        """
        Apply AUTH_PASSWORD_VALIDATORS, which Django leaves to the form.

        Not in ``clean``: only now does the instance hold the email address and the name, which one
        of the rules compares the password with.
        """
        super()._post_clean()  # type: ignore[misc]
        password = self.cleaned_data.get("password2")
        if password:
            try:
                validate_password(password, self.instance)
            except forms.ValidationError as error:
                self.add_error("password2", error)

    def save(self, commit: bool = True) -> CustomUser:  # noqa: FBT001, FBT002
        """Save the superuser with password."""
        user = super().save(commit=False)

        # A superuser without is_staff cannot open the admin site, so set both
        user.is_superuser = True
        user.is_staff = True

        # Set the password
        user.set_password(self.cleaned_data["password1"])

        if commit:
            user.save()
        return user


class RegularUserCreationForm(_VerifiedEmailIsFreeMixin, forms.ModelForm[CustomUser]):
    """A form for creating new regular users with no password fields."""

    class Meta:
        """Meta class for RegularUserCreationForm."""

        model = CustomUser
        fields: tuple[str, ...] = ("email", "first_name", "last_name", "is_active")

    def save(self, commit: bool = True) -> CustomUser:  # noqa: FBT001, FBT002
        """Save the user with an unusable password."""
        user = super().save(commit=False)

        # The creation form owns the role flags, so the choice made on the selection page cannot be
        # undone by a stray checkbox.
        user.is_superuser = False
        user.is_staff = False

        # Always set an unusable password for regular users
        user.set_unusable_password()

        if commit:
            user.save()
            # save(commit=False) above deferred the many-to-many fields (the staff form's events).
            self.save_m2m()
        return user


class StaffUserCreationForm(RegularUserCreationForm):
    """
    A form for creating team members: volunteers, Q&A moderators and talk editors of some events.

    They log in the same passwordless way as regular users and are never superusers. Each right
    counts for the chosen events only. The admin adds those to the user's events as well when it
    saves.
    """

    class Meta(RegularUserCreationForm.Meta):
        """Meta class for StaffUserCreationForm."""

        fields = (
            "email",
            "first_name",
            "last_name",
            "is_active",
            *RIGHT_RELATIONS.values(),
        )


class CustomUserChangeForm(
    KeepConcurrentChangesMixin,
    _VerifiedEmailIsFreeMixin,
    forms.ModelForm[CustomUser],
):
    """
    A form for updating users.

    Includes all fields, but replaces the password field with a password hash display field for
    superusers only.
    """

    guarded_relations = ("events", *RIGHT_RELATIONS.values())

    password = ReadOnlyPasswordHashField(
        label=_("Password"),
        help_text=_(
            "Raw passwords are not stored, so there is no way to see this "
            "user's password, but you can change the password using "
            '<a href="../password/">this form</a>.',
        ),
        required=False,
    )

    class Meta:
        """Meta class for CustomUserChangeForm."""

        model = CustomUser
        fields = (
            "email",
            "password",
            "first_name",
            "last_name",
            "is_active",
            "is_staff",
            "is_superuser",
        )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize form and remove password field for non-superusers."""
        super().__init__(*args, **kwargs)

        # If this is not a superuser, remove the password field entirely
        if self.instance and not self.instance.is_superuser and "password" in self.fields:
            del self.fields["password"]

    def clean_password(self) -> str:
        """Return the initial value regardless of user input."""
        # Password field is not meant to be changed here
        return str(self.initial.get("password", ""))


class ProfileForm(forms.ModelForm[CustomUser]):
    """Form for users to edit their profile (name and display name)."""

    class Meta:
        """Metadata for ProfileForm."""

        model = CustomUser
        fields = ("first_name", "last_name", "display_name")
        help_texts: ClassVar[dict[str, StrOrPromise]] = {
            "display_name": _(
                "Name shown publicly when asking questions. "
                "If empty, we'll use your full name or email (masked).",
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Hold the full name to the display name's rule, since it can take its place."""
        super().__init__(*args, **kwargs)
        for name in ("first_name", "last_name"):
            self.fields[name].validators.append(validate_visible_characters)


class DeleteAccountForm(forms.Form):
    """Confirmation form for account deletion."""

    confirm = forms.BooleanField(
        required=True,
        label=_("I understand this action is permanent and cannot be undone"),
    )


class PasswordlessDisconnectForm(DisconnectForm):  # type: ignore[misc]
    """
    Custom disconnect form for passwordless apps.

    allauth's default DisconnectForm blocks disconnect when the user has no usable password. In this
    app all regular users are passwordless, so the default logic would always block disconnect.

    This form replaces that check with two requirements:
    1. The user must have a verified email address (so they have a fallback
       login method after removing Discord).
    2. That email must be recognized by the validation API (i.e. associated
       with a ticket purchase). Without this check, a Discord-only staff user
       could disconnect, change their Discord email, and reconnect to create
       unlimited accounts.
    """

    def clean(self) -> dict[str, Any]:
        """Block disconnect unless the user has an API-authorized email."""
        cleaned_data = forms.Form.clean(self) or {}
        account = cleaned_data.get("account")
        if account:
            self._validate_disconnect_safe(account)
        return cleaned_data

    def _validate_disconnect_safe(self, account: SocialAccount) -> None:
        """Raise a validation error if removing *account* would lock the user out."""
        has_other_accounts = (
            SocialAccount.objects.filter(user_id=account.user_id).exclude(pk=account.pk).exists()
        )
        if has_other_accounts:
            return

        # Last social account: verify the user can still log in without it.
        social_adapter = get_adapter()  # type: ignore[no-untyped-call]
        verified_email = (
            EmailAddress.objects.filter(user=account.user, verified=True)
            .order_by("-primary")
            .values_list("email", flat=True)
            .first()
        )
        if not verified_email:
            error_key = "no_password"
            raise social_adapter.validation_error(error_key)

        # The email exists but must also pass the validation API when any ticket-gated event is
        # active (an archived public event does not prove a ticket for the running conference).
        adapter = cast("AccountAdapter", get_account_adapter())
        if not may_ask_ticket_apis(account.user_id) or not adapter.can_login_by_email(
            verified_email, allow_public=public_access_suffices()
        ):
            self._show_disconnect_refused(account, verified_email)
            error_key = "email_not_authorized"
            raise social_adapter.validation_error(error_key)

    def _show_disconnect_refused(self, account: SocialAccount, email: str) -> None:
        """
        Make the page this refusal renders agree with it, and forget the page's kept yes.

        The connections view sets its flags from a cached yes before this form runs, so without this
        the re-rendered page still offered the disconnect it had just refused, and kept offering it
        until the cached yes expired.
        """
        forget_authorized(email)
        self.request.can_disconnect = False
        self.request.disconnect_blocked_reason = "email_not_authorized"
        self.request.needs_ticket_email = account.provider == DISCORD_PROVIDER
