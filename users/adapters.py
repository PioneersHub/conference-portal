"""
Custom account adapter for django-allauth (e-mail validation).

The Discord social-login adapter lives in ``users.adapters_social``.
"""

from dataclasses import dataclass, field, replace
from http import HTTPStatus
from json.decoder import JSONDecodeError
from typing import TYPE_CHECKING, Any, TypeGuard, cast, override
from urllib.parse import urlparse

import httpx2
import structlog
from allauth.account.adapter import (
    DefaultAccountAdapter,
)
from allauth.core.context import request_context
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import translation
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from events.models import Event
from users.models import EventAccessGrant, access_source_for
from users.pending_access import PendingAccess
from users.ticket_details import VALIDATION_API_INCLUDE, TicketDetails
from users.ticket_recheck import proven_addresses, recheck_tickets
from utils.durations import minutes_for_display
from utils.email_utils import MAIL_ERRORS, email_for_log


if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.http import HttpRequest, HttpResponse

    from users.models import CustomUser


logger = structlog.get_logger(__name__)


def _user_model() -> type[CustomUser]:
    """Return the active user model, narrowed to ``CustomUser`` for type-checkers."""
    return cast("type[CustomUser]", get_user_model())


# Safety margin (seconds) subtracted from the token's expires_in so we refresh before expiry.
_TOKEN_EXPIRY_MARGIN = 30
# Default TTL when the token endpoint omits ``expires_in`` (5 min, matching most OIDC defaults).
_TOKEN_DEFAULT_TTL = 300
# Versioned cache key so a future change to the stored payload format does not collide with stale
# values that may still be in Redis from the previous deploy.
OAUTH_BEARER_CACHE_KEY = "users.adapters.oauth_bearer:v1"
# Request attribute that carries the login page's event between adapter instances.
_REQUEST_EVENT_ATTR = "_login_selected_event"


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type((httpx2.TimeoutException, httpx2.ConnectError)),
    reraise=True,
)
def _fetch_oauth_token(client_id: str, client_secret: str, token_url: str) -> tuple[str, int]:
    """
    Exchange client credentials for an access token, returning ``(token, ttl_seconds)``.

    The TTL is ``expires_in`` minus a safety margin so callers refresh before real expiry.
    """
    response = httpx2.post(
        token_url,
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
        timeout=getattr(settings, "EMAIL_VALIDATION_API_TIMEOUT", 10),
    )
    response.raise_for_status()
    data = response.json()
    access_token: str = data["access_token"]
    # Some token endpoints send the number as a string.
    expires_in = int(data.get("expires_in") or _TOKEN_DEFAULT_TTL)
    ttl = max(expires_in - _TOKEN_EXPIRY_MARGIN, 0)
    return access_token, ttl


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type((httpx2.TimeoutException, httpx2.ConnectError)),
    reraise=True,
)
def _post_validation_request(email: str, api_url: str, headers: dict[str, str]) -> dict[str, Any]:
    """Send one validation request, retried on transient network errors only."""
    response = httpx2.post(
        api_url,
        json={"email": email, "include": VALIDATION_API_INCLUDE},
        headers=headers,
        timeout=getattr(settings, "EMAIL_VALIDATION_API_TIMEOUT", 5),
    )
    # 404 means the email is not registered. Return early so tenacity does not retry.
    if response.status_code == HTTPStatus.NOT_FOUND:
        return {"valid": False}
    response.raise_for_status()
    return dict(response.json())


def _holds_ticket(data: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
    """
    Return whether the ticket API said yes, which only a JSON ``true`` does.

    Any other text is true in Python as well, ``"false"`` included. The warning helps with an API
    that answers with ``1`` or ``"true"``: its ticket holders are refused until it is corrected.
    """
    valid = (data or {}).get("valid")
    if valid and valid is not True:
        logger.warning(
            "Validation API must answer with true or false", valid_type=type(valid).__name__
        )
    return valid is True


def _whitelisted_emails() -> frozenset[str]:
    """
    Return ``AUTHORIZED_EMAILS_WHITELIST`` normalized for comparison.

    Read per call, not captured at import, so a test (or a shell) that overrides the setting is
    honored. Addresses are lowercased and stripped because the values on both sides of the
    comparison come from humans: the caller has already lowercased the submitted address, while the
    setting is a comma-separated env var, which ``env.list`` splits without trimming. Without this,
    ``ADMIN_EMAILS=Alice@Example.com, bob@example.com`` whitelists neither of them, and does so
    silently, since a failed whitelist match just falls through to the ticket API.
    """
    configured: list[str] = getattr(settings, "AUTHORIZED_EMAILS_WHITELIST", [])
    return frozenset(entry.strip().lower() for entry in configured if entry.strip())


def _is_whitelisted(email: str, email_hash: str) -> bool:
    """
    Return whether *email* is on the whitelist, logging the hit.

    Touches no database.
    """
    if email in _whitelisted_emails():
        logger.info("Email found in whitelist", email=email_hash)
        return True
    return False


def _get_oauth_token() -> str | None:
    """
    Return a valid Bearer token, or ``None`` if OAuth2 is not configured.

    The token is stored in Django's cache (``django.core.cache``), so all worker processes share it
    - with Redis/memcached as the prod backend, one fetch per cluster-wide expiry instead of one per
    worker. The ``timeout`` parameter on ``cache.set`` handles eviction; no manual expiry tracking
    needed here.
    """
    client_id = getattr(settings, "EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID", "")
    client_secret = getattr(settings, "EMAIL_VALIDATION_API_OAUTH2_CLIENT_SECRET", "")
    token_url = getattr(settings, "EMAIL_VALIDATION_API_OAUTH2_TOKEN_URL", "")

    if not (client_id and client_secret and token_url):
        return None

    cached: str | None = cache.get(OAUTH_BEARER_CACHE_KEY)
    if cached:
        return cached

    # Two workers can race to fetch on cold start; both will receive valid tokens from the IdP
    # and the second cache.set just overwrites with an equivalent value. Acceptable.
    token, ttl = _fetch_oauth_token(client_id, client_secret, token_url)
    if ttl > 0:
        cache.set(OAUTH_BEARER_CACHE_KEY, token, timeout=ttl)
    return token


def _bearer(token: str | None) -> dict[str, str]:
    """Return the header that presents *token*, or no header without one."""
    return {"Authorization": f"Bearer {token}"} if token else {}


def _host(url: str) -> str:
    """Return the lowercased host name of *url*, or "" when it has none or cannot be parsed."""
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _may_receive_token(api_url: str) -> bool:
    """
    Return whether the OAuth2 bearer token may be sent to *api_url*.

    The token is global, but each event's validation URL is typed into the admin. Without a check,
    anyone allowed to edit an event could point its URL at their own server and collect the token.
    Only the hosts in ``EMAIL_VALIDATION_API_OAUTH2_HOSTS`` get it. When that list is empty, only
    the host of ``EMAIL_VALIDATION_API_URL_FALLBACK`` does, which comes from the deployment itself.
    """
    trusted = {host.strip().lower() for host in settings.EMAIL_VALIDATION_API_OAUTH2_HOSTS}
    trusted.discard("")
    if not trusted:
        trusted = {_host(settings.EMAIL_VALIDATION_API_URL_FALLBACK)} - {""}
    return _host(api_url) in trusted


def public_access_suffices() -> bool:
    """
    Return True when every active event is public, so the open code sign-in alone grants access.

    Callers that need proof of a ticket pass the result as ``allow_public`` to
    ``AccountAdapter.can_login_by_email``. A public archive from an earlier year must not count as
    that proof while a ticket-gated conference is running; otherwise a Discord-only user could pass
    the disconnect guard, or be sent away from the page that links their ticket email.
    """
    return (
        not Event.objects.filter(is_active=True)
        .exclude(visibility=Event.Visibility.PUBLIC)
        .exists()
    )


@dataclass(frozen=True)
class AuthorizationResult:
    """Immutable outcome of checking whether an email may log in to an event."""

    authorized: bool
    pending: PendingAccess = field(default_factory=PendingAccess)


class AccountAdapter(DefaultAccountAdapter):  # type: ignore[misc]
    """
    Custom adapter for django-allauth that validates emails using an external API.

    This adapter implements a multi-layered, event-aware authorization strategy:
    1. Superusers and whitelisted emails are always authorized.
    2. If the user already exists and is associated with the selected event, let them in.
    3. If the user exists but is NOT associated with the selected event, call the event's validation
       API. If valid, the user is associated with the event once they confirm their login code.
    4. If the user does not exist, call the event's validation API. If valid, the user will be
       created, and associated with the event once they confirm their login code.

    The selected event is passed via the login form's ``event`` field and stored on the adapter as
    ``self._selected_event``.
    """

    _selected_event: Event | None = None
    _last_pending: PendingAccess = PendingAccess()

    @override
    def respond_user_inactive(self, request: HttpRequest, user: AbstractBaseUser) -> HttpResponse:
        """
        Send a deactivated account back to the login page, with an explanation.

        allauth's default redirects to its "account inactive" page, which this project does not
        route, so a deactivated user signing in with Discord got a server error instead.
        """
        del request, user
        return redirect(f"{reverse('account_login')}?error=inactive")

    def set_selected_event(self, event: Event | None) -> None:
        """
        Store the event selected on the login page for use in authorization checks and mail.

        allauth builds a new adapter for each ``get_adapter()`` call, so an attribute on this
        instance is gone by the time allauth sends the login-code mail. Every adapter shares the
        request, so the event is kept there too.
        """
        self._selected_event = event
        if self.request is not None:
            setattr(self.request, _REQUEST_EVENT_ATTR, event)

    def _event_for_mail(self) -> Event | None:
        """
        Return the event whose branding the mail should carry, or None for neutral branding.

        This instance first, then the request, where a sibling adapter in the same request set it.
        Nothing else: the session's event slug outlives the login, so it could brand a mail for an
        event the user did not pick this time.
        """
        if self._selected_event is not None:
            return self._selected_event
        if self.request is None:
            return None
        event: Event | None = getattr(self.request, _REQUEST_EVENT_ATTR, None)
        return event

    def pending_access(self) -> PendingAccess:
        """
        Return what the email that ``is_email_authorized`` just accepted earns.

        Nothing is written by the check itself: the email is only typed, not yet proven, so the
        caller keeps this and applies it once the person confirms the code sent to that address.
        """
        return self._last_pending

    @staticmethod
    def _pending_for(
        event: Event | None,
        *,
        source: str = "",
        ticket: TicketDetails | None = None,
    ) -> PendingAccess:
        """Build a ``PendingAccess`` for *event*, defaulting source to the event's visibility."""
        resolved_ticket = ticket if ticket is not None else TicketDetails()
        if event is None:
            return PendingAccess(ticket=resolved_ticket)
        return PendingAccess(
            event_id=event.pk,
            source=source or access_source_for(event),
            ticket=resolved_ticket,
        )

    def authorize_email(
        self,
        email: str,
        event: Event | None = None,
    ) -> AuthorizationResult:
        """
        Evaluate whether *email* is authorized for *event* without mutating adapter state.

        Authorization order:
        1. Whitelist / superuser -> always allowed.
        2. Deactivated account -> always denied.
        3. Public event -> allowed with no ticket check (open registration).
        4. Existing active user already linked to the event -> allowed.
        5. Existing user NOT yet linked -> call event validation API.
        6. New user -> call event validation API (user will be created afterwards).
        """
        email = email.lower().strip()
        email_hash = email_for_log(email)

        # The whitelist needs no database, so it is answered before anything can fail.
        if _is_whitelisted(email, email_hash):
            return AuthorizationResult(
                authorized=True,
                pending=self._pending_for(event, source=EventAccessGrant.Source.PRIVILEGED),
            )

        # One lookup for the whole method. The superuser check below and every branch after it
        # ask about the same row, so fetching it once also settles what a failed fetch means:
        # a database error is a hard deny everywhere, rather than "not a superuser, carry on"
        # in one place and "deny" in the next.
        found, user = self._lookup_user(email, email_hash)
        if not found:
            # The lookup itself failed (database error), which is not a "no such user".
            return AuthorizationResult(authorized=False)

        # Above the is_active check, matching the documented order: an account that can reach the
        # admin site is not locked out of the site it administers by its own event configuration.
        if user is not None and user.is_superuser:
            logger.info("Admin authorized", email=email_hash)
            return AuthorizationResult(
                authorized=True,
                pending=self._pending_for(event, source=EventAccessGrant.Source.PRIVILEGED),
            )

        # A deactivated/banned account is never authorized. Deny up front so we neither call the
        # external validation API nor re-link the user to the event, instead of relying on a later
        # allauth layer to block the login.
        if user is not None and not user.is_active:
            logger.warning("Authorization denied for inactive user", email=email_hash)
            return AuthorizationResult(authorized=False)

        # A public event has no ticket check: its content is already open, so the only things a
        # login still buys are Q&A, ratings and saved talks. Refusing to create an account here
        # would not protect anything, it would just stop people using those. Deliberately below
        # the is_active check, so a banned account stays banned on a public event.
        if event and event.visibility == Event.Visibility.PUBLIC:
            logger.info(
                "Open registration for public event",
                email=email_hash,
                event_slug=event.slug,
            )
            return AuthorizationResult(
                authorized=True,
                pending=self._pending_for(event, source=EventAccessGrant.Source.OPEN_REGISTRATION),
            )

        return self._authorize_by_ticket(email, email_hash, user, event)

    def is_email_authorized(self, email: str) -> bool:
        """
        Validate if *email* is authorized for login to the selected event.

        Delegates to :meth:`authorize_email` and keeps the returned ``PendingAccess`` for callers
        that follow up with :meth:`pending_access`.
        """
        result = self.authorize_email(email, self._selected_event)
        self._last_pending = result.pending
        return result.authorized

    def _authorize_by_ticket(
        self,
        email: str,
        email_hash: str,
        user: CustomUser | None,
        event: Event | None,
    ) -> AuthorizationResult:
        """
        Authorize against the event's ticket-validation API.

        The path taken by every event that is not public: an existing link is proof enough,
        otherwise the external API decides, and a successful answer earns the membership that the
        caller grants once the email is proven.
        """
        if user and user.is_active and event and user.events.filter(pk=event.pk).exists():
            logger.info(
                "User already associated with event",
                email=email_hash,
                event_slug=event.slug,
            )
            # Nothing to earn: they have the access already, and no ticket was checked just now, so
            # there must be no record saying one was.
            return AuthorizationResult(authorized=True)

        ticket = self._validate_email_for_event(email, email_hash, event)
        if ticket is None:
            return AuthorizationResult(authorized=False)

        # The ticket earns access, granted by the caller once the email is proven.
        return AuthorizationResult(
            authorized=True,
            pending=self._pending_for(event, source=EventAccessGrant.Source.TICKET, ticket=ticket),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _lookup_user(email: str, email_hash: str) -> tuple[bool, CustomUser | None]:
        """
        Look up the account for *email*, returning ``(lookup_succeeded, user_or_none)``.

        The two failure modes have to stay distinguishable: "no such user yet" is normal and
        continues to the validation API, whereas a database error must deny rather than be mistaken
        for a new signup.
        """
        UserModel = _user_model()  # noqa: N806  # NOSONAR(S117)
        try:
            return True, UserModel.objects.for_login_email(email)
        except DatabaseError:  # pragma: no cover
            logger.exception("Database error looking up user", email=email_hash)
            return False, None

    @staticmethod
    def _is_privileged(email: str, email_hash: str) -> bool:
        """
        Check if email is whitelisted or belongs to a superuser.

        Kept for ``can_login_by_email``, which asks the question on its own and has no user row in
        hand. ``is_email_authorized`` answers the same two questions inline instead, because it
        already has to fetch the user for everything that follows.
        """
        if _is_whitelisted(email, email_hash):
            return True

        UserModel = _user_model()  # noqa: N806  # NOSONAR(S117)
        try:
            # ``for_login_email``, so an older verified address finds the account, as in the login.
            user = UserModel.objects.for_login_email(email)
        except DatabaseError:  # pragma: no cover
            logger.exception("Database error checking privileged status", email=email_hash)
            return False
        if user is not None and user.is_superuser:
            logger.info("Admin authorized", email=email_hash)
            return True
        return False

    def _safe_call_validation_api(
        self,
        email: str,
        api_url: str,
        email_hash: str,
        context_msg: str,
    ) -> dict[str, Any] | None:
        """Call the validation API, returning ``None`` (and logging) on any error."""
        # Do not keep a database connection while another server takes its time. Django opens a new
        # one for the next query. Inside a transaction the connection cannot be given back.
        if not connection.in_atomic_block:
            connection.close()
        try:
            return self._call_validation_api(email, api_url)
        except httpx2.TimeoutException:  # pragma: no cover
            logger.warning("Timeout %s", context_msg, email=email_hash)
        except httpx2.ConnectError:  # pragma: no cover
            logger.warning("Connection error %s", context_msg, email=email_hash)
        except JSONDecodeError, httpx2.HTTPError:  # pragma: no cover
            logger.warning("API error %s", context_msg, email=email_hash)
        except Exception:  # pragma: no cover
            logger.exception("Unexpected error %s", context_msg, email=email_hash)
        return None

    @staticmethod
    def _ticket_api_for(event: Event | None) -> str:
        """Return the address of the event's own ticket API, or else of the fallback."""
        if event and event.validation_api_url:
            return event.validation_api_url
        return str(getattr(settings, "EMAIL_VALIDATION_API_URL_FALLBACK", ""))

    def _still_has_ticket(self, email: str, event: Event) -> bool | None:
        """
        Return whether *email* has a ticket for *event*, or None when nobody can say.

        Only a literal ``false`` is a no here. A timeout or a broken answer must not cost anyone the
        access they already have.
        """
        api_url = self._ticket_api_for(event)
        if not api_url:
            return None
        email_hash = email_for_log(email)
        data = self._safe_call_validation_api(email, api_url, email_hash, "checking a ticket again")
        if _holds_ticket(data):
            return True
        return False if data and data.get("valid") is False else None

    def recheck_tickets(self, user: CustomUser) -> list[Event]:
        """
        Ask again about the tickets of *user* where events want it, and return the events lost.

        An account with a whitelisted address needs no ticket, whichever of its addresses was used.
        """
        if _whitelisted_emails().intersection(proven_addresses(user)):
            return []
        return recheck_tickets(user, self._still_has_ticket)

    def _validate_email_for_event(
        self,
        email: str,
        email_hash: str,
        event: Event | None,
    ) -> TicketDetails | None:
        """
        Validate *email* using the event's validation API URL (or the global fallback).

        Returns the parsed :class:`TicketDetails` when valid, or ``None`` when rejected.
        """
        own_api = bool(event and event.validation_api_url)
        api_url = self._ticket_api_for(event)
        if not api_url:
            logger.info(
                "No validation API configured; denying non-privileged auth",
                email=email_hash,
            )
            return None

        data = self._safe_call_validation_api(email, api_url, email_hash, "validating email")
        if _holds_ticket(data):
            details = TicketDetails.from_validation(data)
            # The fallback API answers for every event without an API of its own, so its organizer
            # and volunteer flags say nothing about the event picked here. Trusting them made a
            # volunteer of one conference staff of every such event. Staff rights stay per event:
            # granted by that event's own API, or by an administrator.
            logger.info("Successfully validated email", email=email_hash)
            return details if own_api else replace(details, volunteers=False, moderates=False)
        logger.warning("Email validation failed", email=email_hash)
        return None

    @staticmethod
    def _call_validation_api(email: str, api_url: str) -> dict[str, Any]:
        """
        Call the validation API with retry and optional OAuth2 Bearer token.

        Returns ``{"valid": False}`` immediately when ``api_url`` is empty or when the API responds
        with 404 (meaning the email is not registered in the system). Only transient network
        failures (timeouts, connection errors) trigger a retry.

        The token is fetched once, outside the retried request. The token fetch retries on its own,
        so retrying both nested the two: up to nine token attempts of ten seconds each, plus
        backoff, per login during an outage, all while holding a worker.

        A 401 means the API no longer accepts the cached token, for example after its keys were
        rotated. The token is then fetched again once, or every login would fail until it expired.
        """
        if not api_url:
            return {"valid": False}

        token = _get_oauth_token()
        if not token:
            return _post_validation_request(email, api_url, {})
        if not _may_receive_token(api_url):
            logger.warning(
                "Validation API host is not trusted with the OAuth2 token; calling without it",
                host=_host(api_url),
            )
            return _post_validation_request(email, api_url, {})
        try:
            return _post_validation_request(email, api_url, _bearer(token))
        except httpx2.HTTPStatusError as exc:
            if exc.response.status_code != HTTPStatus.UNAUTHORIZED:
                raise
        logger.warning("Validation API refused the OAuth2 token; fetching a new one")
        cache.delete(OAUTH_BEARER_CACHE_KEY)
        return _post_validation_request(email, api_url, _bearer(_get_oauth_token()))

    def can_login_by_email(self, email: str, *, allow_public: bool = True) -> bool:
        """
        Check if the email can be used for passwordless code-based login.

        Determines whether an email would pass authorization when the user attempts to log in via
        the email code flow. Used to decide whether disconnecting a social provider is safe (the
        user can still sign in).

        Unlike ``is_email_authorized()``, this method has no side effects and does not require an
        event selection. It checks the email against every active event validation API (deduplicated
        by URL) plus the fallback.

        Returns True for whitelisted emails, superuser accounts, emails recognized by any configured
        validation API, or (when *allow_public* is True) any email at all once some event is public.
        Pass ``allow_public=False`` when the caller needs proof of an API-validated or privileged
        email even while a past archive event remains public.
        """
        email = email.lower().strip()
        email_hash = email_for_log(email)

        if self._is_privileged(email, email_hash):
            return True

        # Any public event means anyone can sign in via the code flow, so disconnecting a
        # social account cannot lock this user out when no ticket-gated event is active.
        if (
            allow_public
            and Event.objects.filter(is_active=True, visibility=Event.Visibility.PUBLIC).exists()
        ):
            return True

        # Collect unique validation API URLs from active events + fallback.
        api_urls: set[str] = set(
            Event.objects.filter(is_active=True)
            .exclude(validation_api_url="")
            .values_list("validation_api_url", flat=True),
        )
        fallback_url = getattr(settings, "EMAIL_VALIDATION_API_URL_FALLBACK", "")
        if fallback_url:
            api_urls.add(fallback_url)

        if not api_urls:
            logger.info(
                "No validation API configured; email login not viable",
                email=email_hash,
            )
            return False

        for api_url in api_urls:
            data = self._safe_call_validation_api(
                email,
                api_url,
                email_hash,
                "checking email login viability",
            )
            if _holds_ticket(data):
                logger.info("Email validated for independent login", email=email_hash)
                return True

        return False

    @override
    def send_notification_mail(self, *args: Any, **kwargs: Any) -> None:
        """
        Tell the owner about a change to the account, once the change is saved.

        A mail server that is down must not undo the change. allauth sends these inside the request,
        where the error would end it.
        """
        send = super().send_notification_mail

        def notify() -> None:  # Not a partial: Django logs the arguments of one that fails.
            try:
                with request_context(cast("HttpRequest", self.request)):
                    send(*args, **kwargs)
            except MAIL_ERRORS as exc:
                # The class only: the text of these errors quotes the address.
                logger.error(  # noqa: TRY400
                    "Could not send an account notice", error_type=type(exc).__name__
                )

        transaction.on_commit(notify)

    @staticmethod
    def _preferred_language_for(email: str) -> str:
        """Return the recipient's saved language preference, or "" if none/unknown."""
        UserModel = _user_model()  # noqa: N806  # NOSONAR(S117)
        try:
            # The login code can go to an older verified address, which ``for_login_email`` finds.
            user = UserModel.objects.for_login_email(email)
        except DatabaseError:
            return ""
        return getattr(user, "preferred_language", "") or ""

    @override
    def send_mail(self, template_prefix: str, email: str, context: dict[str, Any]) -> None:
        """Add custom variables to the email context, then send in the recipient's language."""
        timeout_seconds = getattr(settings, "ACCOUNT_LOGIN_BY_CODE_TIMEOUT", 180)
        context["login_code_timeout_minutes"] = minutes_for_display(timeout_seconds)
        # Inject branding variables from the selected event
        event = self._event_for_mail()
        event_name = event.name if event else ""
        event_year = str(event.year) if event is not None and event.year is not None else ""
        prefix = f"{event_name} " if event_name else ""
        context.update(
            {
                "brand_event_name": event_name,
                "brand_event_year": event_year,
                # Lazy so "Talks" resolves at template-render time, i.e. inside the language
                # override below, instead of in the request's current language.
                "brand_title": format_lazy(
                    "{prefix}{talks}", prefix=prefix, talks=gettext_lazy("Talks")
                ),
            },
        )
        # Render the email in the recipient's saved language when they have one. New users with no
        # preference fall back to the language already active for the request (set on the login
        # page via the switcher), so ``override`` is only forced when a stored preference exists.
        language = self._preferred_language_for(email)
        if language:
            with translation.override(language):
                super().send_mail(template_prefix, email, context)
        else:
            super().send_mail(template_prefix, email, context)
