"""
Authentication-related signal handlers that log to the dedicated 'auth' logger.

This module listens to Django's auth signals and emits structured JSON logs to a dedicated log file
configured via the "auth" logger. It also applies the event access a login earned, once it
completes, and what the Discord roles earn when a signed-in user connects Discord. What they earned
goes away again with the Discord account. When an account is deleted, it removes what would stay.
"""

import ipaddress
from typing import TYPE_CHECKING, Any, cast

import structlog
from allauth.account.adapter import get_adapter
from allauth.account.models import EmailAddress
from allauth.socialaccount.adapter import get_adapter as get_social_adapter
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.signals import social_account_added
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.signals import (
    user_logged_in,
    user_logged_out,
    user_login_failed,
)
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.models import Session
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver

from users.adapters_social import DISCORD_PROVIDER
from users.discord_rights import sync_discord_rights, take_back_admin_flags
from users.models import CustomUser
from users.pending_access import apply_pending_login_access
from users.templatetags.access_tags import ENDED_ACCESS_KEY
from utils.email_utils import email_for_log


if TYPE_CHECKING:
    from users.adapters import AccountAdapter
    from users.adapters_social import SocialAccountAdapter


logger = structlog.get_logger("auth")


def _hash_or_plain(value: str | None) -> str | None:
    """Hash sensitive values if LOG_EMAIL_HASH is enabled, otherwise return as-is."""
    if not value:
        return value
    return email_for_log(value)


def _client_ip(request: Any | None) -> str | None:
    """
    Return the client IP the trusted proxies saw, the same one allauth rate-limits on.

    nginx appends to any ``X-Forwarded-For`` the client sent, so the first entry is whatever the
    client chose to write there. Only the entry ``ALLAUTH_TRUSTED_PROXY_COUNT`` places from the
    right was added by a proxy we run. With no trusted proxies, or a header shorter than that, the
    socket address is the only trustworthy value.
    """
    if request is None:
        return None
    trusted_proxies: int = getattr(settings, "ALLAUTH_TRUSTED_PROXY_COUNT", 0)
    forwarded = [ip.strip() for ip in str(request.META.get("HTTP_X_FORWARDED_FOR", "")).split(",")]
    if trusted_proxies > 0 and len(forwarded) >= trusted_proxies:
        candidate = _ip_without_port(forwarded[-trusted_proxies])
        if candidate is not None:
            return candidate
    return str(addr) if (addr := request.META.get("REMOTE_ADDR")) else None


def _ip_without_port(value: str) -> str | None:
    """
    Return the IP address in a forwarded entry, or None if it holds none.

    Some proxies write the client's port as well, as ``203.0.113.5:54321`` or ``[2001:db8::1]:443``.
    allauth strips it before rate-limiting, so the log has to as well, or such an entry would fall
    back to the proxy's own address.
    """
    host, separator, port = value.rpartition(":")
    # A bare IPv6 address has colons too, so only a bracketed host or a dotted IPv4 one has a port.
    if separator and port.isdigit() and (host.startswith("[") or "." in host):
        value = host
    value = value.removeprefix("[").removesuffix("]")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


@receiver(user_logged_in)
def on_user_logged_in(
    sender: type[Any],
    request: Any,
    user: Any,
    **_kwargs: Any,
) -> None:
    """Log successful user login."""
    del sender, _kwargs
    logger.info(
        "login",
        user_id=getattr(user, "pk", None),
        user_email=_hash_or_plain(getattr(user, "email", None)),
        ip=_client_ip(request),
    )


@receiver(user_logged_in)
def on_user_logged_in_grant_access(
    sender: type[Any],
    request: Any,
    user: Any,
    **_kwargs: Any,
) -> None:
    """Apply the event access the login form earned, now that the login code proved the email."""
    del sender, _kwargs
    apply_pending_login_access(request, user)


@receiver(user_logged_in)
def on_user_logged_in_check_tickets(
    sender: type[Any],
    request: Any,
    user: Any,
    **_kwargs: Any,
) -> None:
    """Ask the ticket API again, for the events that want it at every sign-in."""
    del sender, _kwargs

    def check() -> None:
        adapter = cast("AccountAdapter", get_adapter(request))
        if ended := adapter.recheck_tickets(user):
            # The next page tells them.
            request.session[ENDED_ACCESS_KEY] = [event.name for event in ended]

    # After the commit, so that a slow API does not keep a transaction open. Robust, because the
    # sign-in is done by then: an error here must not turn it into an error page.
    transaction.on_commit(check, robust=True)


@receiver(social_account_added)
def on_social_account_added(
    sender: type[Any],
    request: Any,
    sociallogin: Any,
    **_kwargs: Any,
) -> None:
    """Let the social adapter grant what a newly connected Discord account earns."""
    del sender, _kwargs
    adapter = cast("SocialAccountAdapter", get_social_adapter(request))
    adapter.on_account_added(sociallogin)


@receiver(post_delete, sender=SocialAccount)
def on_discord_account_removed(instance: SocialAccount, **_kwargs: Any) -> None:
    """
    Take back what the Discord roles gave once the Discord account is no longer connected.

    Without it the rights would stay for good, as only a Discord login updates them. The same
    Discord account could then hand them to a second portal account. Listens to the deletion and not
    to allauth's own signal, so removing the row on the admin site counts as well.
    """
    if instance.provider != DISCORD_PROVIDER:
        return
    user = CustomUser.objects.filter(pk=instance.user_id).first()
    # Deleting a user deletes this row too, and leaves nothing to update.
    if user and not SocialAccount.objects.filter(user=user, provider=DISCORD_PROVIDER).exists():
        sync_discord_rights(user, set())
        take_back_admin_flags(user)


@receiver(user_logged_out)
def on_user_logged_out(
    sender: type[Any],
    request: Any,
    user: Any | None,
    **_kwargs: Any,
) -> None:
    """Log user logout."""
    del sender, _kwargs
    logger.info(
        "logout",
        user_id=getattr(user, "pk", None) if user else None,
        ip=_client_ip(request),
    )


@receiver(user_login_failed)
def on_user_login_failed(
    sender: type[Any],
    credentials: dict[str, Any],
    request: Any | None = None,
    **_kwargs: Any,
) -> None:  # type: ignore[override]
    """Log failed login attempts without sensitive data."""
    del sender, _kwargs
    # Make a safe copy of credentials without password
    safe_credentials: dict[str, Any] = {}
    for key, value in (credentials or {}).items():
        if key.lower() == "password":
            continue
        if key.lower() in {"email", "username"}:
            # Hash potentially sensitive identifiers
            safe_credentials[key] = _hash_or_plain(str(value))
        else:
            safe_credentials[key] = value

    logger.warning(
        "login_failed",
        provided=safe_credentials,
        ip=_client_ip(request),
    )


@receiver(pre_delete, sender=CustomUser)
def forget_deleted_user(instance: CustomUser, **_kwargs: Any) -> None:
    """
    Remove what the cascade does not reach: the user's sessions and address in the admin history.

    Listens to the deletion, so an account deleted on the admin site is covered as well. The history
    keeps who changed the account and when. What they changed goes, because that text can quote the
    address or a ticket id.
    """
    # Expired ones too: they hold the address as well, and stay until ``clearsessions`` runs.
    rows = Session.objects.iterator()
    own = [row.pk for row in rows if row.get_decoded().get(SESSION_KEY) == str(instance.pk)]
    Session.objects.filter(pk__in=own).delete()

    addresses = set(EmailAddress.objects.filter(user=instance).values_list("email", flat=True))
    addresses.add(instance.email)
    user_type = ContentType.objects.get_for_model(CustomUser)
    LogEntry.objects.filter(
        Q(content_type=user_type, object_id=str(instance.pk))
        | Q(object_repr__in=addresses - {None, ""})
    ).update(object_repr=f"deleted user {instance.pk}", change_message="")
