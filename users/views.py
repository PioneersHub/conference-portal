"""
Core views for user authentication, profile, and account deletion.

Connection-management views (social connections wrapper and the "add ticket email" flow for Discord-
only users) live in ``users.views_connections``.
"""

from typing import TYPE_CHECKING, Any, cast

import structlog
from allauth.account.adapter import get_adapter
from allauth.account.internal import flows
from allauth.account.views import RequestLoginCodeView
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, logout
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_POST
from django.views.i18n import set_language as django_set_language

from events.models import Event
from events.session import set_selected_event_slug
from talks.views_ical import signed_saved_feed_url
from users.adapters_social import DISCORD_PROVIDER
from users.models import InvalidEmailError
from users.pending_access import remember_login_access
from users.validators import validate_display_name
from utils import turnstile
from utils.durations import minutes_for_display
from utils.email_utils import email_for_log, obfuscate_email

from .forms import DeleteAccountForm, ProfileForm


if TYPE_CHECKING:
    from allauth.account.forms import LoginForm

    from .adapters import AccountAdapter
    from .models import CustomUser


logger = structlog.get_logger(__name__)


@login_not_required  # type: ignore[type-var]
class CustomRequestLoginCodeView(RequestLoginCodeView):  # type: ignore[misc]
    """
    Custom view that overrides the default login code request process.

    This view checks if the email is authorized (whitelist, superuser or via API) before proceeding.
    Supports event selection: the user picks which event they purchased a ticket for.
    """

    @classmethod
    def as_view(cls, **initkwargs: Any) -> Any:
        """
        Return the view wrapped in ``non_atomic_requests``.

        ``form_valid`` calls the external ticket-validation API before any database write. Under
        ``ATOMIC_REQUESTS=True``, Django would otherwise keep a transaction and database connection
        open for the entire HTTP call, including retries. The database writes that follow (new user
        creation and login-code initiation) each run inside their own ``transaction.atomic()``
        block.
        """
        return transaction.non_atomic_requests(super().as_view(**initkwargs))

    def _resolve_event(self) -> Event | None:
        """Resolve the selected event from POST data and persist it in the session."""
        event_slug = self.request.POST.get("event", "")
        event: Event | None = None
        if event_slug:
            event = Event.objects.filter(slug=event_slug, is_active=True).first()

        # Persist the selected event slug in the session so the context
        # processor can use it after login to resolve branding.
        if event:
            set_selected_event_slug(self.request, event.slug)

        return event

    def _create_new_user(self, email: str, email_hash: str) -> HttpResponse:
        """
        Create a new user and initiate the login-code flow.

        The account starts with an unverified email and no event access: anyone can type any
        address here. allauth marks the email verified when the code is confirmed, and the event
        access waits in the session for that moment too (see ``users.pending_access``).
        """
        UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
        logger.info("Creating new user account", email=email_hash)
        user = UserModel.objects.create_user(email=email, is_active=True, email_verified=False)
        logger.info("Successfully created user account", email=email_hash)
        flows.login_by_code.LoginCodeVerificationProcess.initiate(
            request=self.request,
            user=user,
            email=email,
        )
        success_url = self.get_success_url() or "/"  # type: ignore[no-untyped-call]
        return HttpResponseRedirect(success_url)

    def form_valid(self, form: LoginForm) -> HttpResponse:
        """
        Check if the email is authorized before proceeding.

        If authorized but user doesn't exist, create the user.
        """
        email = form.cleaned_data["email"].lower()

        email_hash = email_for_log(email)

        adapter = cast("AccountAdapter", get_adapter(self.request))

        event = self._resolve_event()
        adapter.set_selected_event(event)

        # Check if the email is authorized
        # OPEN QUESTION (account enumeration), left for the maintainers to decide:
        #
        # This answer differs by email. An authorized email gets "check your inbox", any other
        # email gets the error below. So anyone can type an address and learn whether it holds a
        # ticket for the selected event (or has an account there). That is an enumeration leak:
        # it confirms that a person attends, and gives a phishing mail a credible hook. allauth's
        # ACCOUNT_PREVENT_ENUMERATION does not cover this check, because it runs before allauth.
        # The rate limits slow it down but do not close it.
        #
        # The usual fix is one answer for every email: always say "If this email can sign in, we
        # sent it a code". An unauthorized email then gets a short mail ("this address has no
        # ticket for this event; buy one or use the address you bought it with") instead of an error
        # on the page. The cost: a person who typed the wrong address waits for a mail instead of
        # seeing the error at once, and every attempt sends a mail. For a public event the leak
        # is moot, since every address is accepted there.
        if not adapter.is_email_authorized(email):
            logger.warning("Unauthorized access attempt", email=email_hash)
            form.add_error("email", _("This email is not authorized for access."))
            return self.form_invalid(form)  # type: ignore[return-value]

        pending = adapter.pending_access()

        # If the email is authorized, create user if needed. ``for_login_email`` also finds an
        # account by an older verified address, which is the account allauth sends the code to.
        UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
        existing_user = UserModel.objects.for_login_email(email)
        if existing_user is None:
            try:
                # Explicit transaction: the view opts out of ATOMIC_REQUESTS so the ticket-API call
                # above does not hold a connection open, while user creation stays atomic.
                with transaction.atomic():
                    response = self._create_new_user(email, email_hash)
            except (IntegrityError, ValidationError, InvalidEmailError) as exc:
                # The class only: PostgreSQL quotes the address in the text of the error.
                logger.warning(
                    "Failed to create user", email=email_hash, error_type=type(exc).__name__
                )
                form.add_error(
                    "email",
                    _("Unable to create account. Please ensure your email is valid."),
                )
                return self.form_invalid(form)  # type: ignore[return-value]
            except DatabaseError:  # pragma: no cover
                logger.exception("Database error creating user", email=email_hash)
                form.add_error(
                    "email",
                    _("System error while creating account. Please try again later."),
                )
                return self.form_invalid(form)  # type: ignore[return-value]
            except Exception:  # pragma: no cover
                logger.exception("Unexpected error creating user", email=email_hash)
                form.add_error("email", _("Error creating user. Please try again later."))
                return self.form_invalid(form)  # type: ignore[return-value]
            # Granted when the login completes, not now: only stash once the code was initiated.
            remember_login_access(self.request, email, pending)
            return response

        # Granted when the login completes, not now: so far the email is only typed, not proven.
        remember_login_access(self.request, email, pending)

        # Proceed with standard login code process inside an explicit transaction.
        logger.info("Form is valid", email=email_hash)
        with transaction.atomic():
            return super().form_valid(form)  # type: ignore[return-value]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """
        Enhance the template context with login code timeout and available events.

        This method extends the parent context by adding the login code timeout value in minutes,
        calculated from settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT, and the list of active events.
        """
        context = cast("dict[str, Any]", super().get_context_data(**kwargs))
        timeout_seconds = getattr(settings, "ACCOUNT_LOGIN_BY_CODE_TIMEOUT", 180)
        context["login_code_timeout_minutes"] = minutes_for_display(timeout_seconds)
        # Provide available events and the default selection
        context["events"] = Event.objects.filter(is_active=True).order_by("name")
        context["default_event_slug"] = getattr(settings, "DEFAULT_EVENT", "")
        context["turnstile_site_key"] = turnstile.active_site_key()
        return context


@login_not_required
@require_POST
def set_language(request: HttpRequest) -> HttpResponse:
    """
    Switch the active language and remember the choice.

    Thin wrapper over Django's ``set_language`` view. Django handles the session, the language
    cookie, and the safe redirect; on top of that we persist the selection on the authenticated
    user's profile so it follows them across devices and drives the language of transactional
    emails. Anonymous visitors (e.g. on the login page) just get the session/cookie Django sets.
    """
    response = django_set_language(request)

    language = request.POST.get("language", "")
    user = request.user
    if language and language in dict(settings.LANGUAGES) and user.is_authenticated:
        user = cast("CustomUser", user)
        if user.preferred_language != language:
            user.preferred_language = language
            user.save(update_fields=["preferred_language"])

    return response


@require_http_methods(["GET", "POST"])
def profile_view(request: HttpRequest) -> HttpResponse:
    """Allow the authenticated user to edit their profile information."""
    user = cast("CustomUser", request.user)
    if request.method == "POST":
        form = ProfileForm(request.POST, instance=user)
        if form.is_valid():
            form.save()
            messages.success(request, _("Your profile has been updated."), extra_tags="profile")
            return redirect("user_profile")
    else:
        form = ProfileForm(instance=user)

    # Only use the display name in the preview if it passes validation.
    # On POST with invalid input, fall through to full name or masked email.
    display_name = (
        form.cleaned_data.get("display_name", "").strip()
        if form.is_bound and form.is_valid()
        else user.display_name.strip()
    )
    try:
        validate_display_name(display_name)
    except ValidationError:
        display_name = ""
    qa_display_name = (
        display_name
        or user.get_full_name().strip()
        or obfuscate_email(user.email)
        or _("Anonymous")
    )
    has_discord = SocialAccount.objects.filter(user=user, provider=DISCORD_PROVIDER).exists()
    saved_feed_url = signed_saved_feed_url(request, user)
    saved_webcal_url = (
        saved_feed_url.replace("https://", "webcal://", 1).replace("http://", "webcal://", 1)
        if saved_feed_url
        else ""
    )
    return render(
        request,
        "users/profile.html",
        {
            "form": form,
            "qa_display_name": qa_display_name,
            "has_discord": has_discord,
            "saved_feed_url": saved_feed_url,
            "saved_webcal_url": saved_webcal_url,
        },
    )


@require_http_methods(["GET", "POST"])
def delete_account_view(request: HttpRequest) -> HttpResponse:
    """Allow the authenticated user to permanently delete their account."""
    user = cast("CustomUser", request.user)

    if request.method == "POST":
        form = DeleteAccountForm(request.POST)
        if form.is_valid():
            user_pk = user.pk
            email_hash = email_for_log(user.email)
            # Log out first so the session is cleared before the user row vanishes.
            logout(request)
            # Delete cascades to EmailAddress, SocialAccount, Ticket, etc.
            # Question/Answer FKs are SET_NULL so content is preserved.
            get_user_model().objects.filter(pk=user_pk).delete()
            logger.info("User deleted their account", user_pk=user_pk, email=email_hash)
            messages.success(request, _("Your account has been deleted."))
            return redirect("account_login")
    else:
        form = DeleteAccountForm()

    return render(request, "users/delete_account.html", {"form": form})
