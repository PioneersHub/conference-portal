"""
Discord social-account adapter for django-allauth.

Split out from ``users.adapters`` so the Discord-specific role-check / merge logic is separate from
the email-validation adapter.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast, override

import httpx2
import structlog
from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.base.constants import AuthProcess
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _

from events.models import Event
from users.discord_rights import sync_discord_rights
from users.merge import absorb_account
from users.models import EventAccessGrant, grant_event_access
from users.pending_access import clear_login_access
from utils.email_utils import is_same_address


# Provider key used by django-allauth's Discord integration. Centralized here so the
# string literal isn't scattered across views and adapter code.
DISCORD_PROVIDER = "discord"


if TYPE_CHECKING:
    from allauth.socialaccount.models import SocialLogin
    from django.http import HttpRequest

    from users.models import CustomUser

    from .adapters import AccountAdapter


logger = structlog.get_logger(__name__)

_DISCORD_API = "https://discord.com/api/v10"


class _DiscordNotInGuildError(Exception):
    """Raised when the Discord user is not a member of the required guild."""


class SocialAccountAdapter(DefaultSocialAccountAdapter):  # type: ignore[misc]
    """
    Enforce Discord role-based access control and prevent duplicate accounts.

    Links Discord logins to existing email-based accounts. Login is granted only to users who hold
    at least one role listed in ``settings.DISCORD_ALLOWED_ROLES``. If the list is empty, all
    Discord logins are rejected.

    Role-to-Django permission mapping, applied when a Discord account is connected (on brand-new
    signups via ``save_user``, when linking to an existing email-based account, when a signed-in
    user connects a new Discord account via ``on_account_added``, and when merging an orphan Discord
    account into an authenticated user):

    - ``DISCORD_ADMIN_ROLES``: grants ``is_superuser = True`` and ``is_staff = True``
    - all others / empty lists: no elevated permissions

    This is additive: it only ever promotes. Existing ``is_superuser``/``is_staff`` flags are never
    cleared by Discord roles, so admin rights granted manually (or by a prior login) are preserved.
    Subsequent logins of an already-linked Discord account do not re-apply them.

    Rights at one event (volunteer, moderate, edit talks) are different: they follow the roles at
    every login, as set on the event's admin page. See ``users.discord_rights``.

    Required settings::

        DISCORD_GUILD_ID       str        Your server's numeric ID
        DISCORD_ROLES          dict       Full {role_name: role_id} map
        DISCORD_ALLOWED_ROLES  list[str]  Role names permitted to log in (empty = no access)

    Optional settings::

        DISCORD_ADMIN_ROLES  list[str]  Role names that grant is_superuser + is_staff on signup
        DISCORD_API_TIMEOUT  int        Seconds before Discord API calls time out (default 5)
    """

    error_messages = DefaultSocialAccountAdapter.error_messages | {
        "no_password": _(
            "You cannot remove Discord without a verified email address. "
            "Please add and verify an email first.",
        ),
        "email_not_authorized": _(
            "Your email is not authorized for independent login. "
            "You can only remove Discord if your email is associated "
            "with a ticket purchase.",
        ),
    }

    # ------------------------------------------------------------------
    # allauth hooks
    # ------------------------------------------------------------------

    @override
    def pre_social_login(self, request: HttpRequest, sociallogin: SocialLogin) -> None:
        """
        Run after Discord authenticates the user but before the session is created.

        Order of operations:
        1. Only applies to Discord logins (other providers pass through).
        2. Check the user holds at least one allowed Discord role; reject if not.
        3. For already-connected social accounts: just return (permissions are not touched).
        4. For brand-new social logins: try to connect to an existing email-based account
           with the same address (requires a verified Discord email).
           If no existing account is found, allauth proceeds to ``save_user`` (new signup).
        """
        # A social login never completes a pending email-code challenge, so clear any stashed
        # login-code access before proceeding.
        clear_login_access(request)

        if sociallogin.account.provider != DISCORD_PROVIDER:
            return

        # Step 1: role check
        try:
            member_role_ids = self._fetch_member_role_ids(
                token=sociallogin.token.token,  # type: ignore[union-attr]
                guild_id=settings.DISCORD_GUILD_ID,
            )
        except _DiscordNotInGuildError:
            logger.warning("Discord login rejected: user not in guild")
            self._take_back_event_rights(request, sociallogin)
            raise ImmediateHttpResponse(
                redirect("/accounts/login/?error=not_in_server"),
            ) from None
        except (httpx2.HTTPError, ValueError, TypeError) as exc:
            logger.warning("Discord API error during role check", error=str(exc))
            raise ImmediateHttpResponse(
                redirect("/accounts/login/?error=discord_error"),
            ) from exc

        matched_names = self._match_allowed_roles(member_role_ids)
        if not matched_names:
            logger.warning("Discord login rejected: no allowed roles")
            self._take_back_event_rights(request, sociallogin)
            raise ImmediateHttpResponse(redirect("/accounts/login/?error=missing_role"))

        logger.info("Discord login authorised", matched_roles=sorted(matched_names))
        sociallogin.account.extra_data["matched_roles"] = sorted(matched_names)

        # Step 2: existing social account
        if sociallogin.is_existing:
            # Never flip permissions or add event links for a deactivated account. allauth
            # rejects the login itself in its pre_login hook; this mirrors the is_active guard
            # in AccountAdapter.is_email_authorized so deactivation is honored on both paths.
            if not cast("CustomUser", sociallogin.user).is_active:
                logger.warning("Discord login for inactive user; skipping side effects")
                return
            # Auto-merge: if the authenticated user differs from the social account owner and has
            # an API-validated email, absorb the orphan. Only when they asked to connect Discord to
            # the account they are in. A plain Discord sign-in in a browser where someone else is
            # still logged in would otherwise delete the Discord owner's account and hand its
            # rights to whoever happened to be logged in.
            current_user = getattr(request, "user", None)
            if (
                current_user is not None
                and current_user.is_authenticated
                and sociallogin.user != current_user
                and sociallogin.state.get("process") == AuthProcess.CONNECT
            ):
                # A merge that goes through redirects. One that is declined leaves the Discord
                # account with its owner, who is not the user making this request, so nothing
                # here may change that owner's account.
                self._try_merge_accounts(request, sociallogin)
                return
            owner = cast("CustomUser", sociallogin.user)
            self._add_default_event(owner)
            sync_discord_rights(owner, matched_names)
            return

        # Step 3: new social login, connect to an existing email account if possible. Not when a
        # logged-in user is connecting Discord: allauth attaches it to that user, and a match on
        # the Discord email would attach it to a different account behind their back.
        if sociallogin.state.get("process") != AuthProcess.CONNECT:
            self._require_verified_email(sociallogin)
            self._connect_to_existing_account(request, sociallogin)

    @staticmethod
    def _take_back_event_rights(request: HttpRequest, sociallogin: SocialLogin) -> None:
        """
        Take back what the Discord roles gave to someone who no longer has any of them.

        Their Discord login is refused, but they can still sign in with an email code, and would
        moderate or edit talks for as long as the account exists.
        """
        if not sociallogin.is_existing:
            return
        owner = cast("CustomUser", sociallogin.user)
        # As in ``pre_social_login``: connecting someone else's Discord account must not change the
        # account of its owner.
        is_connecting = sociallogin.state.get("process") == AuthProcess.CONNECT
        if is_connecting and getattr(request, "user", None) != owner:
            return
        sync_discord_rights(owner, set())

    @override
    def save_user(
        self,
        request: HttpRequest,
        sociallogin: SocialLogin,
        form: Any = None,
    ) -> CustomUser:
        """Persist a brand-new user and set initial permissions based on Discord roles."""
        user = cast("CustomUser", super().save_user(request, sociallogin, form))
        self._grant_role_permissions(user, self._matched_roles(sociallogin))
        self._add_default_event(user)
        return user

    def on_account_added(self, sociallogin: SocialLogin) -> None:
        """
        Apply the Discord roles and the default event when a signed-in user connects Discord.

        Called on allauth's ``social_account_added`` signal. The connect flow attaches a new Discord
        account to the signed-in user without calling ``save_user``, so without this the user got
        neither. Sign-ins that reach ``connect`` (linking by email) grant on their own path, so only
        the connect flow is handled here.
        """
        if sociallogin.account.provider != DISCORD_PROVIDER:
            return
        if sociallogin.state.get("process") != AuthProcess.CONNECT:
            return
        user = cast("CustomUser", sociallogin.user)
        self._grant_role_permissions(user, self._matched_roles(sociallogin))
        self._add_default_event(user)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _try_merge_accounts(
        self,
        request: HttpRequest,
        sociallogin: SocialLogin,
    ) -> None:
        """
        Merge an orphan social-only account into the authenticated user.

        When a user with an API-validated email tries to link Discord but the Discord account
        already belongs to a different (orphan) user, this method:
        1. Verifies the current user has a validated email.
        2. Verifies the other account is a Discord-only orphan (see ``_is_mergeable_orphan``).
        3. Transfers event associations and every row the orphan owns.
        4. Reassigns the SocialAccount to the current user.
        5. Deletes the orphan user.

        A declined merge returns without changing anything, and allauth then reports that the
        Discord account is connected to a different account.
        """
        current_user = cast("CustomUser", request.user)
        orphan_user = cast("CustomUser", sociallogin.user)

        # The current user must have an API-validated email.
        verified_email = (
            EmailAddress.objects.filter(user=current_user, verified=True)
            .order_by("-primary")
            .values_list("email", flat=True)
            .first()
        )
        if not verified_email:
            return

        adapter = cast("AccountAdapter", get_account_adapter(request))
        if not adapter.can_login_by_email(verified_email, allow_public=False):
            return

        if not self._is_mergeable_orphan(current_user, orphan_user, sociallogin):
            logger.warning(
                "Discord merge declined: the other account is not a Discord-only orphan",
                orphan_pk=orphan_user.pk,
                target_pk=current_user.pk,
            )
            return

        # Closed before the redirect below is raised: an exception leaving the block would roll the
        # merge back while the user is told it succeeded.
        with transaction.atomic():
            orphan_pk = self._absorb_orphan(current_user, orphan_user, sociallogin)

        logger.info(
            "Merged orphan Discord account into authenticated user",
            orphan_pk=orphan_pk,
            target_pk=current_user.pk,
        )

        # allauth sends this from SocialLogin.connect(), which a merge never reaches. Without it,
        # the owner would not learn what somebody else did in their open session.
        account = sociallogin.account
        adapter.send_notification_mail(
            "socialaccount/email/account_connected",
            current_user,
            context={"account": account, "provider": account.get_provider()},
        )
        messages.success(
            request,
            _("Your Discord account has been linked and the duplicate account removed."),
            extra_tags="connections",
        )
        raise ImmediateHttpResponse(redirect("socialaccount_connections"))

    def _is_mergeable_orphan(
        self,
        current_user: CustomUser,
        orphan_user: CustomUser,
        sociallogin: SocialLogin,
    ) -> bool:
        """
        Return whether *orphan_user* is an account the merge may delete.

        The merge deletes the other account, so it has to be one that exists only because of this
        Discord login. An account with a password was set up on purpose by an admin, and one with
        another social login would lose that login. Admin rights an admin granted by hand would be
        lost too, unless the kept account already has them or the Discord roles grant them again.
        Those accounts stay, and an admin merges them by hand if needed.
        """
        if orphan_user.has_usable_password():
            return False
        matched = self._matched_roles(sociallogin)
        grants_superuser = current_user.is_superuser or bool(matched & self._admin_roles)
        grants_staff = grants_superuser or current_user.is_staff
        if (orphan_user.is_superuser and not grants_superuser) or (
            orphan_user.is_staff and not grants_staff
        ):
            return False
        other_logins = SocialAccount.objects.filter(user=orphan_user).exclude(
            pk=sociallogin.account.pk,
        )
        return not other_logins.exists()

    def _absorb_orphan(
        self,
        current_user: CustomUser,
        orphan_user: CustomUser,
        sociallogin: SocialLogin,
    ) -> int:
        """Move everything *orphan_user* holds to *current_user*, delete it, and return its pk."""
        absorb_account(orphan_user, current_user)

        # Move the SocialAccount to the current user.
        sociallogin.account.user = current_user
        sociallogin.account.save(update_fields=["user_id"])
        sociallogin.user = current_user

        # Grant Discord-role permissions to the current user (additive only).
        self._grant_role_permissions(current_user, self._matched_roles(sociallogin))

        # Delete the orphan user. What cascades now is only what ``move_owned_rows`` left behind:
        # rows the kept account already had, and email addresses nobody verified.
        orphan_pk: int = orphan_user.pk
        orphan_user.delete()
        return orphan_pk

    @staticmethod
    def _require_verified_email(sociallogin: SocialLogin) -> None:
        """
        Refuse a new Discord sign-in whose email Discord has not verified.

        Email verification is mandatory, so allauth would create the account anyway and then send it
        to its "verify your email" page, through a confirmation email linking to a page this project
        does not route. Both ended in a server error. A Discord user can verify the address in
        Discord, or sign in with an email code instead.

        The same goes for an address with a capital outside A to Z. allauth stores addresses in
        lower case, and the result can be the address of somebody else, whom Discord never asked.
        """
        email = (sociallogin.account.extra_data.get("email") or "").strip()
        verified = sociallogin.account.extra_data.get("verified", False)
        if not email or not verified or not is_same_address(email, email.lower()):
            logger.warning("Discord sign-in refused: email missing or not verified by Discord")
            raise ImmediateHttpResponse(redirect("/accounts/login/?error=email_unverified"))

    def _connect_to_existing_account(
        self,
        request: HttpRequest,
        sociallogin: SocialLogin,
    ) -> None:
        """
        Connect the social account to an existing email-based account.

        If the Discord account has a verified email and an ``EmailAddress`` record already exists
        for it, connect the social account to that user. This prevents a second User from being
        created when someone has already registered via the passwordless e-mail flow.

        A verified Discord email is required for this step because we need to trust that the Discord
        user actually owns that address before linking accounts.

        ``sociallogin.connect()`` saves the social account on *existing_user* and returns; allauth
        then logs that user in. Only used for a sign-in, never while a logged-in user connects
        Discord.
        """
        if not sociallogin.account.extra_data.get("verified", False):
            return  # Cannot trust unverified email for account linking

        # ``or ""``: Discord sends the key with a null value for an account that has no email. Not
        # lowercased here: that would turn a look-alike letter into the ASCII one before the check.
        email: str = (sociallogin.account.extra_data.get("email") or "").strip()
        if not email:
            return

        existing_email = self._address_to_connect(email)
        if existing_email is None:
            # allauth signs up nobody whose address is on another account, verified or not. It then
            # sends people to a page this project does not route, which ended in a server error.
            UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
            rows = EmailAddress.objects.filter(email__iexact=email).values_list("email", flat=True)
            taken = any(is_same_address(address, email) for address in rows)
            if taken or UserModel.objects.for_login_email(email) is not None:
                logger.warning("Discord email is on another account that it cannot open; refused")
                raise ImmediateHttpResponse(redirect("/accounts/login/?error=email_unverified"))
            return  # No existing account, so allauth will call save_user for a new signup

        existing_user = existing_email.user

        # Do not link to (or grant permissions on) a deactivated account, so a banned user cannot
        # regain a Discord link or have is_staff/is_superuser flipped back on. Stop here rather
        # than return: allauth would go on to sign up a second account with the same email, which
        # the unique email refuses, and that ended in a server error.
        if not existing_user.is_active:
            logger.warning("Discord email matches an inactive account; not linking")
            raise ImmediateHttpResponse(redirect("/accounts/login/?error=inactive"))

        # An account the login form created whose code was never entered. Discord has verified the
        # address, which proves ownership as well as the code would. Left unverified, allauth's
        # mandatory verification sends the sign-in to pages this project does not route.
        if not existing_email.verified:
            existing_email.verified = True
            existing_email.save(update_fields=["verified"])

        logger.info(
            "Connected Discord social account to existing email account",
            user_pk=existing_user.pk,
        )
        self._add_default_event(existing_user)
        # Grant Discord-role permissions (additive) before ``connect`` raises and exits.
        self._grant_role_permissions(existing_user, self._matched_roles(sociallogin))
        sociallogin.connect(request, existing_user)

    @staticmethod
    def _address_to_connect(email: str) -> EmailAddress | None:
        """
        Return the address a Discord sign-in with *email* should connect to, or None.

        A verified address first. Only verified addresses are unique, so the same address can also
        sit unverified on other accounts. Failing that, an unverified address that is the account's
        own email: an account the login form created, whose code was never entered. Such an
        account has no access yet (that waits for the code), so claiming it hands over nothing. An
        unverified extra address of some other account is never matched, since its owner may not
        hold that address at all.

        Every row is compared again in Python, because the database also matches letters that only
        look alike, and somebody else can own the domain with the other letter.
        """
        addresses = [
            address
            for address in EmailAddress.objects.filter(email__iexact=email).select_related("user")
            if is_same_address(address.email, email)
        ]
        verified = next((address for address in addresses if address.verified), None)
        if verified is not None:
            return verified
        return next((a for a in addresses if is_same_address(a.user.email, email)), None)

    def _match_allowed_roles(self, member_role_ids: set[str]) -> set[str]:
        """Return the subset of allowed role names the member actually holds."""
        role_map: dict[str, str] = getattr(settings, "DISCORD_ROLES", {})
        allowed = self._allowed_roles
        return {
            name
            for name, role_id in role_map.items()
            # A role id written as a number in the JSON setting has to match Discord's string.
            if str(role_id) in member_role_ids and name in allowed
        }

    @staticmethod
    def _add_default_event(user: CustomUser) -> None:
        """Associate the user with the DEFAULT_EVENT if configured."""
        slug = getattr(settings, "DEFAULT_EVENT", "")
        if not slug:
            return
        try:
            event = Event.objects.get(slug=slug)
        except Event.DoesNotExist:
            logger.warning("DEFAULT_EVENT not found", slug=slug)
            return
        if not user.events.filter(pk=event.pk).exists():
            grant_event_access(user, event, EventAccessGrant.Source.DISCORD_ROLE)
            logger.info("Associated user with default event", user_pk=user.pk, event_slug=slug)

    @staticmethod
    def _matched_roles(sociallogin: SocialLogin) -> set[str]:
        """Return the set of allowed Discord role names stored by ``pre_social_login``."""
        return set(sociallogin.account.extra_data.get("matched_roles", []))

    def _grant_role_permissions(self, user: CustomUser, matched_names: set[str]) -> None:
        """
        Apply what the Discord roles give: superuser for an admin role, and the event rights.

        Never demotes: admin rights already set on the user (whether granted manually or by a
        previous Discord login) are preserved. Only flips flags from ``False`` to ``True``.
        """
        sync_discord_rights(user, matched_names)
        grant_superuser = bool(matched_names & self._admin_roles)

        updated_fields: list[str] = []
        if grant_superuser and not user.is_superuser:
            user.is_superuser = True
            updated_fields.append("is_superuser")
        if grant_superuser and not user.is_staff:
            user.is_staff = True
            updated_fields.append("is_staff")

        if updated_fields:
            user.save(update_fields=updated_fields)
            logger.info(
                "Granted Discord role permissions",
                user_pk=user.pk,
                granted=updated_fields,
            )

    @staticmethod
    def _fetch_member_role_ids(token: str, guild_id: str) -> set[str]:
        """
        Return the set of role IDs the authenticated user holds in the guild.

        Calls ``GET /users/@me/guilds/{guild_id}/member`` with the OAuth Bearer token (requires the
        ``guilds.members.read`` scope).

        Raises:
            _DiscordNotInGuildError: if the user is not a member of the guild.
            httpx2.HTTPError: on any other non-2xx response or network failure.
            ValueError: when the body is not JSON, as an error page from a proxy is not.
            TypeError: when the body is JSON but not an object.
        """
        response = httpx2.get(
            f"{_DISCORD_API}/users/@me/guilds/{guild_id}/member",
            headers={"Authorization": f"Bearer {token}"},
            timeout=getattr(settings, "DISCORD_API_TIMEOUT", 5),
        )
        if response.status_code == HTTPStatus.NOT_FOUND:
            raise _DiscordNotInGuildError
        response.raise_for_status()
        payload = response.json()  # ValueError (JSONDecodeError) when the body is not JSON
        if not isinstance(payload, dict):
            msg = "Discord member response is not a JSON object"
            raise TypeError(msg)
        return {str(role) for role in payload.get("roles", [])}

    # ------------------------------------------------------------------
    # Role name sets from settings (empty when not configured)
    # ------------------------------------------------------------------

    @property
    def _allowed_roles(self) -> frozenset[str]:
        return frozenset(getattr(settings, "DISCORD_ALLOWED_ROLES", []))

    @property
    def _admin_roles(self) -> frozenset[str]:
        return frozenset(getattr(settings, "DISCORD_ADMIN_ROLES", []))
