"""
Connection management views for Discord/social accounts.

Split out from ``users.views`` so the wrapper around allauth's ConnectionsView and the "Discord-only
user adds a ticket email" two-step flow live together. The core login, profile, and account-deletion
views stay in ``users.views``.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import structlog
from allauth.account.adapter import get_adapter
from allauth.account.models import EmailAddress
from allauth.core.internal.cryptokit import (  # cspell:words cryptokit
    compare_user_code,
    generate_user_code,
)
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.views import ConnectionsView
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import (
    gettext as _,
    ngettext,
)
from django.views.decorators.http import require_http_methods

from events.models import Event
from users.adapters import public_access_suffices
from users.adapters_social import DISCORD_PROVIDER
from users.display_auth_cache import may_ask_ticket_apis, remember_authorized, was_authorized
from users.emails import promote_primary_email
from users.merge import absorb_unclaimed, is_unclaimed
from users.pending_access import PendingAccess
from utils.durations import minutes_for_display
from utils.email_utils import MAIL_ERRORS, email_for_log, is_same_address, obfuscate_email
from utils.ratelimit import RateLimit, account_identities, claim, seconds_until_reset


if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from .adapters import AccountAdapter
    from .models import CustomUser


logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class _ConnectionStatus:
    """Snapshot of a user's Discord / email-authorization state."""

    has_discord: bool
    verified_email: str | None
    email_authorized: bool

    @property
    def has_verified_email(self) -> bool:
        return self.verified_email is not None

    @property
    def needs_ticket_email(self) -> bool:
        """A Discord-only user whose email is not in the validation API."""
        return self.has_discord and self.has_verified_email and not self.email_authorized


def _email_authorized_for_display(request: HttpRequest, email: str) -> bool:
    """
    Return whether *email* can sign in on its own, reusing a recent answer.

    ``can_login_by_email`` calls every active event's ticket API with retries, and the page used to
    do that on every load. The page only displays the answer: the disconnect form asks the API again
    before it removes anything, and clears the kept answer when it says no (users.forms).

    Only a yes is kept. ``can_login_by_email`` also answers no when the ticket API times out, and a
    cached no would hide the disconnect option for the whole period after one bad moment.
    """
    allow_public = public_access_suffices()
    if was_authorized(email, allow_public=allow_public):
        return True
    if not may_ask_ticket_apis(cast("CustomUser", request.user).pk):
        return False  # Shown like a no. A minute later the page asks again.
    adapter = cast("AccountAdapter", get_adapter(request))
    authorized = adapter.can_login_by_email(email, allow_public=allow_public)
    if authorized:
        remember_authorized(email, allow_public=allow_public)
    return authorized


def _connection_status(request: HttpRequest, user: CustomUser) -> _ConnectionStatus:
    """Look up Discord membership, primary verified email, and API authorization."""
    has_discord = SocialAccount.objects.filter(user=user, provider=DISCORD_PROVIDER).exists()
    verified_email = (
        EmailAddress.objects.filter(user=user, verified=True)
        .order_by("-primary")
        .values_list("email", flat=True)
        .first()
    )
    email_authorized = (
        _email_authorized_for_display(request, verified_email) if verified_email else False
    )
    return _ConnectionStatus(
        has_discord=has_discord,
        verified_email=verified_email,
        email_authorized=email_authorized,
    )


# ---------------------------------------------------------------------------
# Connected accounts (wraps allauth's ConnectionsView with extra context)
# ---------------------------------------------------------------------------


@transaction.non_atomic_requests
@require_http_methods(["GET", "POST"])
def connections_view(request: HttpRequest) -> HttpResponse:
    """
    Show connected social accounts with awareness of whether disconnect is safe.

    Disconnect is only allowed when the user has a verified email that is also recognized by the
    validation API (i.e. associated with a ticket purchase). This prevents Discord-only staff users
    from disconnecting, changing their Discord email, and reconnecting to create unlimited accounts.

    Opts out of ``ATOMIC_REQUESTS``, or a slow ticket API would keep a database transaction open.
    Django still deletes a connection and what hangs on it in one transaction.
    """
    view = ConnectionsView.as_view()
    status = _connection_status(request, cast("CustomUser", request.user))

    # can_disconnect requires both a verified email AND validation API approval.
    can_disconnect = status.email_authorized
    if not status.has_verified_email:
        disconnect_blocked_reason = "no_verified_email"
    elif not status.email_authorized:
        disconnect_blocked_reason = "email_not_authorized"
    else:
        disconnect_blocked_reason = ""

    request.can_disconnect = can_disconnect  # type: ignore[attr-defined]
    request.has_discord = status.has_discord  # type: ignore[attr-defined]
    request.has_verified_email = status.has_verified_email  # type: ignore[attr-defined]
    request.disconnect_blocked_reason = disconnect_blocked_reason  # type: ignore[attr-defined]
    request.needs_ticket_email = status.needs_ticket_email  # type: ignore[attr-defined]
    request.verified_email = status.verified_email or ""  # type: ignore[attr-defined]
    return cast("HttpResponse", view(request))


# ---------------------------------------------------------------------------
# Add email address (for Discord-only users)
# ---------------------------------------------------------------------------

_ADD_EMAIL_SESSION_KEY = "_add_email"
_ADD_EMAIL_CODE_TIMEOUT = 300  # 5 minutes
_ADD_EMAIL_MAX_ATTEMPTS = 3
_ADD_EMAIL_TEMPLATE = "users/add_email.html"

# Scope name for the add-email allowance.
_ADD_EMAIL_SCOPE = "add_email_code"


def _add_email_limit() -> RateLimit:
    """
    Return how many add-email codes one account may request.

    Read from settings per call, like ``question_limits``, so an organizer can loosen it during the
    conference without a redeploy.
    """
    return RateLimit(
        limit=settings.ADD_EMAIL_RATE_LIMIT,
        window_seconds=settings.ADD_EMAIL_RATE_WINDOW,
    )


@transaction.non_atomic_requests
@require_http_methods(["GET", "POST"])
def add_email_view(request: HttpRequest) -> HttpResponse:
    """
    Let a Discord-only user add and verify an email address.

    Step 1: accept an email, validate it against the authorization API, and send a code. The code,
    email, and expiry are stored in the session. On success the user is redirected to the
    confirmation page.

    Opts out of ``ATOMIC_REQUESTS`` because this view performs no database writes and calls the
    external ticket-validation API.
    """
    user = cast("CustomUser", request.user)

    # Allow through if the user needs to connect a ticket email (Discord user
    # whose current email is not recognized by the validation API).
    status = _connection_status(request, user)

    # Redirect unless this user actually needs to connect a ticket email
    if status.has_verified_email and not status.needs_ticket_email:
        return redirect("socialaccount_connections")

    events = Event.objects.filter(is_active=True).order_by("name")
    default_event_slug = getattr(settings, "DEFAULT_EVENT", "")
    error = ""

    def _render_form(email_value: str = "") -> HttpResponse:
        return render(
            request,
            _ADD_EMAIL_TEMPLATE,
            {
                "error": error,
                "events": events,
                "default_event_slug": default_event_slug,
                "email_value": email_value,
            },
        )

    if request.method == "POST":
        email = request.POST.get("email", "").lower().strip()
        error = _start_email_verification(request, user, email, request.POST.get("event", ""))
        if error:
            return _render_form(email)
        return redirect("confirm_add_email")

    return _render_form()


def _start_email_verification(
    request: HttpRequest,
    user: CustomUser,
    email: str,
    event_slug: str,
) -> str:
    """
    Check *email*, then mail *user* a code for it.

    Returns "" on success, or the reason it failed. Split out of ``add_email_view`` so the view
    stays a form/redirect shell and the checks that decide whether a code goes out read top to
    bottom in one place.
    """
    try:
        validate_email(email)
    except ValidationError:
        return str(_("Please enter a valid email address."))

    limited = _rate_limit_reason(user, email)
    if limited:
        return limited

    UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
    # Also an older verified address of another account: it still logs into that account.
    owner = UserModel.objects.for_login_email(email)
    if owner is not None and owner.pk != user.pk and not is_unclaimed(owner):
        return str(_("This email address is already in use by another account."))

    # Validate via the authorization API (same as login)
    adapter = cast("AccountAdapter", get_adapter(request))
    event = Event.objects.filter(slug=event_slug, is_active=True).first() if event_slug else None
    adapter.set_selected_event(event)
    if not adapter.is_email_authorized(email):
        return str(_("This email is not authorized for access."))

    code = generate_user_code()
    try:
        _send_add_email_code(email, code, event.name if event else "")
    except MAIL_ERRORS as exc:
        # The class only, as in the login form: the text of these errors quotes the address.
        logger.error(  # noqa: TRY400
            "Could not send the add-email code",
            email=email_for_log(email),
            error_type=type(exc).__name__,
        )
        return str(_("We could not send the verification code. Please try again later."))
    expires_at = (timezone.now() + timedelta(seconds=_ADD_EMAIL_CODE_TIMEOUT)).isoformat()
    request.session[_ADD_EMAIL_SESSION_KEY] = {
        "email": email,
        "code": code,
        "expires": expires_at,
        "attempts": 0,
        # What the ticket answer earns, applied once the code proves the address belongs to them.
        "access": adapter.pending_access().to_session(),
    }
    logger.info("Add-email verification code sent", email=email_for_log(email))
    return ""


def _rate_limit_reason(user: CustomUser, email: str) -> str:
    """
    Claim one code request against this account's allowance; return "" when it is within it.

    Everything after this point costs something on the account's behalf: a call to the ticket API,
    and then an email to whatever address was submitted. Neither was bounded. Once any event is
    public, ``is_email_authorized`` says yes to any well-formed address (open registration), and the
    event is whichever active one the form names, so a signed-in visitor could loop this and have
    the site mail a code to any address they liked, from the conference's own From: address.

    Claimed ahead of every check that answers a question about the address, not just before the
    send. "Already in use by another account" says whether an address has an account here, and "not
    authorized" says whether it holds a ticket, so both are probes, and the same allowance bounds
    how fast either can be asked, as well as the outbound validation calls. Only the format check
    comes first: a typo reveals nothing and should not cost part of the allowance.

    Keyed per account, never per IP: the venue shares one NAT address, the same reason recorded for
    ``ACCOUNT_RATE_LIMITS``. Q&A already limits this way, so this reuses that limiter.
    """
    rule = _add_email_limit()
    if all(claim(_ADD_EMAIL_SCOPE, identity, rule) for identity in account_identities(user)):
        return ""

    minutes = max(round(seconds_until_reset(rule) / 60), 1)
    logger.warning(
        "Add-email code request rate limited",
        user_pk=user.pk,
        email=email_for_log(email),
    )
    return ngettext(
        "You have requested several verification codes recently. Please wait about "
        "%(minutes)d minute and try again.",
        "You have requested several verification codes recently. Please wait about "
        "%(minutes)d minutes and try again.",
        minutes,
    ) % {"minutes": minutes}


@require_http_methods(["GET", "POST"])
def confirm_add_email_view(request: HttpRequest) -> HttpResponse:
    """
    Step 2: verify the code the user received by email.

    On success, create a verified ``EmailAddress`` record and update the user's primary email if it
    differs. Associate the user with the selected event.
    """
    user = cast("CustomUser", request.user)
    session_data: dict[str, Any] | None = request.session.get(_ADD_EMAIL_SESSION_KEY)

    if not session_data:
        return redirect("add_email")

    email = session_data["email"]
    error = ""

    if request.method == "POST":
        entered_code = request.POST.get("code", "").strip()

        # Check expiry
        expires = datetime.fromisoformat(session_data["expires"])
        if timezone.now() > expires:
            del request.session[_ADD_EMAIL_SESSION_KEY]
            messages.error(
                request,
                _("The verification code has expired. Please request a new one."),
                extra_tags="connections",
            )
            return redirect("add_email")

        # Check attempts
        session_data["attempts"] = session_data.get("attempts", 0) + 1
        request.session.modified = True

        # The number in the session misses parallel requests, which all read the same old one. The
        # expiry is part of the key, so a new code starts with new attempts.
        within = claim(
            "add_email_attempt",
            f"{user.pk}:{session_data['expires']}",
            RateLimit(_ADD_EMAIL_MAX_ATTEMPTS, _ADD_EMAIL_CODE_TIMEOUT),
        )
        if not within or session_data["attempts"] > _ADD_EMAIL_MAX_ATTEMPTS:
            del request.session[_ADD_EMAIL_SESSION_KEY]
            messages.error(
                request,
                _("Too many incorrect attempts. Please request a new code."),
                extra_tags="connections",
            )
            return redirect("add_email")

        # allauth's own comparison, as in the login: constant time, and the dash and the case that
        # only make the code easier to read may be left out.
        if not compare_user_code(actual=entered_code, expected=session_data["code"]):
            error = _("The code you entered is incorrect. Please try again.")
            return render(
                request,
                "users/confirm_add_email.html",
                {
                    "email": obfuscate_email(email),
                    "error": error,
                },
            )

        # Code is valid: create the verified EmailAddress
        del request.session[_ADD_EMAIL_SESSION_KEY]
        return _complete_add_email(request, user, email, session_data)

    return render(
        request,
        "users/confirm_add_email.html",
        {
            "email": obfuscate_email(email),
            "error": error,
        },
    )


def _complete_add_email(
    request: HttpRequest,
    user: CustomUser,
    email: str,
    session_data: dict[str, Any],
) -> HttpResponse:
    """Save the confirmed address and say how it went, then redirect."""
    proven = EmailAddress.objects.filter(user=user, verified=True).values_list("email", flat=True)
    earlier = [address for address in proven if not is_same_address(address, email)]
    try:
        _finalize_add_email(user, email, PendingAccess.from_session(session_data.get("access")))
    except IntegrityError:
        # Another account took the address after step one checked it was free, for example through
        # the login form while this code was in the mail. The atomic block rolled this account
        # back, so all that is left is to say why.
        logger.warning("Add-email address taken meanwhile", email=email_for_log(email))
        messages.error(
            request,
            _("This email address is already in use by another account."),
            extra_tags="connections",
        )
        return redirect("add_email")

    # Tell every address the account had before: only the new one got the code, so its owner would
    # not notice what somebody else did in an open session.
    for address in earlier:
        get_adapter(request).send_notification_mail(
            "users/email/address_added", user, {"new_address": email}, email=address
        )
    messages.success(
        request,
        _("Your email address has been verified successfully."),
        extra_tags="connections",
    )
    return redirect("socialaccount_connections")


def _send_add_email_code(email: str, code: str, event_name: str) -> None:
    """Send the verification code to the given email address."""
    prefix = f"{event_name} " if event_name else ""
    subject = _("%sEmail Verification Code") % prefix
    context = {
        "code": code,
        "brand_event_name": event_name,
        "timeout_minutes": minutes_for_display(_ADD_EMAIL_CODE_TIMEOUT),
    }
    body = render_to_string("users/email/add_email_code.txt", context)
    html_body = render_to_string("users/email/add_email_code.html", context)
    send_mail(
        subject,
        body,
        settings.DEFAULT_FROM_EMAIL,
        [email],
        html_message=html_body,
    )


@transaction.atomic
def _finalize_add_email(
    user: Any,
    email: str,
    access: PendingAccess | None,
) -> None:
    """
    Create verified EmailAddress, update user email if needed, apply what the ticket earned.

    The ticket answer carries more than access to the event: the name, the ticket id, and staff
    rights. Only the event link used to be applied here, so connecting a ticket email gave none of
    the rest, unlike logging in with that email.

    Atomic because the destructive step comes first: the account's existing primary address is
    demoted before either of the two writes that can fail on a uniqueness constraint. allauth has a
    partial unique index on a verified address, and ``CustomUser.email`` is unique, so another
    account claiming this address between step one (which checked it was free) and here would raise
    and leave this account with no primary address at all.
    """
    UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
    owner = UserModel.objects.for_login_email(email)
    # Someone, most likely this person, once typed the address into the login form and never entered
    # the code. The code confirmed now proves whose it is, so the empty account makes way.
    if owner is not None and owner.pk != user.pk and is_unclaimed(owner):
        absorb_unclaimed(owner, user)

    promote_primary_email(user, email, sync_user_email=True)

    if access is not None:
        access.apply(user)

    logger.info("Email address verified and added", user_pk=user.pk, email=email_for_log(email))
