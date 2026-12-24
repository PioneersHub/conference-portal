"""
User management module for authentication and authorization.

This module provides:
- CustomUserManager: Manager class for user operations
- CustomUser: User model with email-based authentication
- InvalidEmailError: Exception for email validation errors
"""

from functools import cached_property, reduce
from operator import or_
from typing import TYPE_CHECKING, Any, ClassVar, TypedDict, Unpack, cast

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils.translation import gettext_lazy as _

from events.models import PUBLICLY_LISTED_VISIBILITIES
from users.validators import validate_display_name
from utils.email_utils import obfuscate_email


if TYPE_CHECKING:
    from django_stubs_ext.db.models.manager import RelatedManager

    from events.models import Event
    from talks.models_open_spaces import OpenSpaceSession


# Lazy model reference, so this module does not import events.models for the relations and can
# stay importable from it.
_EVENT_MODEL = "events.Event"


class InvalidEmailError(Exception):
    """Exception raised when an invalid email is provided."""

    def __init__(self, email: str) -> None:
        """
        Initialize the InvalidEmailError.

        Args:
            email: The invalid email that caused the error
        """
        self.email = email
        super().__init__(f"Invalid email address: {obfuscate_email(email)}")


class CreateUserExtraFields(TypedDict, total=False):
    """Extra fields for create_user (excludes email/password)."""

    is_active: bool
    is_staff: bool
    is_superuser: bool


class CustomUserManager(BaseUserManager["CustomUser"]):
    """Manage user operations with email-based authentication."""

    def for_login_email(self, email: str) -> CustomUser | None:
        """
        Return the account a login with *email* belongs to, or None when there is none yet.

        The account's own email first, then any other verified address it holds. Adding an email
        replaces ``CustomUser.email`` and keeps the old address as a verified ``EmailAddress``, and
        allauth sends the login code to whoever owns that address. Looking only at
        ``CustomUser.email`` took such a login for a new signup, and creating that user then broke
        allauth's unique verified email constraint.
        """
        email = email.strip().lower()
        if user := self.filter(email=email).first():
            return user
        # Compared again in Python, because PostgreSQL also folds letters that only look alike. To
        # it, "gmail.com" with a dotless i is the real one, but somebody else can own that domain.
        for address in EmailAddress.objects.filter(
            email__iexact=email, verified=True
        ).select_related("user"):
            if address.email.lower() == email:
                return cast("CustomUser", address.user)
        return None

    def create_user(
        self,
        email: str,
        password: str | None = None,
        *,
        email_verified: bool = True,
        **extra_fields: Unpack[CreateUserExtraFields],
    ) -> CustomUser:
        """
        Create and save a new user, with a verified email address unless told otherwise.

        Args:
            email: The email address for the new user
            password: Optional password for the new user
            email_verified: False when the address is not proven yet, as in the login flow, where
                allauth marks it verified once the login code is confirmed
            **extra_fields: Additional fields to be saved on the user model

        Returns:
            CustomUser: The newly created user instance

        Raises:
            InvalidEmailError: If the email is invalid or not provided
        """
        if not email:
            raise InvalidEmailError(email) from None

        try:
            email = self.normalize_email(email).lower()
            user = self.model(email=email, **extra_fields)

            if extra_fields.get("is_superuser"):
                if not password:  # pragma: no cover
                    msg = "Superuser must have a password"
                    raise ValueError(msg)
                user.set_password(password)
            else:
                user.set_unusable_password()

            user.full_clean()
        except ValidationError as exc:
            raise InvalidEmailError(email) from exc
        else:
            # Together, or an address that is taken would leave an account without one behind.
            with transaction.atomic(using=self._db):
                user.save(using=self._db)
                EmailAddress.objects.using(self._db).create(
                    user=user,
                    email=email,
                    primary=True,
                    verified=email_verified,
                )
            return user

    def create_superuser(
        self,
        email: str,
        password: str,
        **extra_fields: Unpack[CreateUserExtraFields],
    ) -> CustomUser:
        """
        Create and save a new superuser with a verified email address.

        Args:
            email: The email address for the new superuser
            password: Password for the new superuser
            **extra_fields: Additional fields to be saved on the user model

        Returns:
            CustomUser: The newly created superuser instance

        Raises:
            InvalidEmailError: If the email is invalid or not provided
            ValidationError: If superuser flags are not properly set
        """
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)

        if not extra_fields.get("is_staff"):
            msg = "Superuser must have is_staff=True"
            raise ValidationError(msg)

        if not extra_fields.get("is_superuser"):
            msg = "Superuser must have is_superuser=True"
            raise ValidationError(msg)

        if not password:
            msg = "Superuser must have a password"
            raise ValueError(msg)

        try:
            return self.create_user(email, password, **extra_fields)
        except ValidationError as exc:  # pragma: no cover
            msg = "Error creating superuser"
            raise ValidationError(msg) from exc


MAX_DISPLAY_NAME_LENGTH = 100


class CustomUser(AbstractUser):
    """Custom user model using email-based authentication instead of username."""

    username = None  # type: ignore[assignment]
    email = models.EmailField(
        _("email address"),
        unique=True,
        error_messages={
            "unique": _("A user with that email already exists."),
        },
    )
    display_name = models.CharField(
        max_length=MAX_DISPLAY_NAME_LENGTH,
        blank=True,
        validators=[validate_display_name],
        help_text=_(
            "Public name shown when asking questions (optional). "
            "If blank, we'll use your full name or email.",
        ),
    )

    events: models.ManyToManyField[Event, Event] = models.ManyToManyField(
        _EVENT_MODEL,
        related_name="users",
        blank=True,
        help_text=_("Events the user has access to"),
    )

    # A separate relation, not a role on a ``through`` model for ``events``, for the reasons spelled
    # out on ``EventAccessGrant``: ``through`` forbids the admin's ``filter_horizontal`` widget and
    # means migrating the live membership table.
    staff_events: models.ManyToManyField[Event, Event] = models.ManyToManyField(
        _EVENT_MODEL,
        related_name="staff_users",
        blank=True,
        verbose_name=_("volunteer at"),
        help_text=_(
            "Events where this user can take duties, sees the staffing pages and updates how full "
            "a room is.",
        ),
    )
    # Apart from ``staff_events``: many volunteers only keep time or work at the reception, and not
    # everyone who moderates takes duties.
    moderated_events: models.ManyToManyField[Event, Event] = models.ManyToManyField(
        _EVENT_MODEL,
        related_name="moderators",
        blank=True,
        verbose_name=_("moderates the Q&A of"),
        help_text=_(
            "Events where this user approves and rejects questions and sees rating summaries.",
        ),
    )
    edited_events: models.ManyToManyField[Event, Event] = models.ManyToManyField(
        _EVENT_MODEL,
        related_name="talk_editors",
        blank=True,
        verbose_name=_("edits the talks of"),
        help_text=_(
            "Events whose talks this user can edit in the admin site, video links included. They "
            "see nothing else there.",
        ),
    )
    # Includes being a volunteer there, so that whoever plans the duties can take one as well.
    managed_events: models.ManyToManyField[Event, Event] = models.ManyToManyField(
        _EVENT_MODEL,
        related_name="staffing_managers",
        blank=True,
        verbose_name=_("manages the volunteers of"),
        help_text=_(
            "Events where this user assigns the volunteers, runs the automatic allocation and uses "
            "the check-in board. They count as a volunteer there too.",
        ),
    )

    preferred_language = models.CharField(
        _("preferred language"),
        max_length=10,
        choices=settings.LANGUAGES,
        blank=True,
        help_text=_(
            "Language for the interface and emails. Leave blank to follow the browser or site "
            "default.",
        ),
    )

    # Which admin flags a Discord role switched on, so that only those go away with the role.
    # The default also lives in the database, so that the previous release can still add accounts
    # after a rollback.
    discord_admin_flags = models.JSONField(default=list, db_default=[], blank=True, editable=False)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS: ClassVar[list[str]] = []

    objects: ClassVar[CustomUserManager] = CustomUserManager()  # type: ignore[assignment]

    emailaddress_set: RelatedManager[EmailAddress]
    interested_open_spaces: RelatedManager[OpenSpaceSession]
    tickets: RelatedManager[Ticket]

    class Meta:
        """Metadata for CustomUser model."""

        verbose_name = _("user")
        verbose_name_plural = _("users")

    def __str__(self) -> str:
        """Return string representation of the user."""
        return str(self.email)

    def clean(self) -> None:
        """
        Validate the user model.

        Ensures email is lowercase before saving.
        """
        super().clean()
        self.email = self.email.lower()

    def label(self, *, obfuscate: bool = False) -> str:
        """
        Return the most human-readable name for this user.

        Prefers the chosen display name, then the full name, then the email. Pass ``obfuscate=True``
        to mask the email fallback for public contexts (e.g. the Q&A author line); moderator-facing
        callers show it verbatim. Returns an empty string only when all three are empty, so callers
        that want an "Anonymous" fallback should coalesce.
        """
        email = obfuscate_email(self.email) if obfuscate else self.email
        return self.display_name.strip() or self.get_full_name().strip() or email

    @cached_property
    def staff_event_ids(self) -> frozenset[int]:
        """
        Return the ids of the active events this user is staff for, fetched once per instance.

        Cached because one request asks several times (the header link, the Q&A queue, each
        moderation check), and a query per question would add up on a page polled every ten seconds.
        The cache lives as long as the instance, which for ``request.user`` is one request. Code
        that changes ``staff_events`` and then checks again on the same instance has to reload it.
        """
        return frozenset(self.staff_events.filter(is_active=True).values_list("pk", flat=True))

    @cached_property
    def moderated_event_ids(self) -> frozenset[int]:
        """Return the ids of the active events this user moderates, cached like the staff ones."""
        return frozenset(self.moderated_events.filter(is_active=True).values_list("pk", flat=True))

    @cached_property
    def edited_event_ids(self) -> frozenset[int]:
        """Return the ids of the active events whose talks this user edits, cached as well."""
        return frozenset(self.edited_events.filter(is_active=True).values_list("pk", flat=True))

    @cached_property
    def managed_event_ids(self) -> frozenset[int]:
        """Return the ids of the active events whose volunteers this user manages, cached too."""
        return frozenset(self.managed_events.filter(is_active=True).values_list("pk", flat=True))

    @property
    def volunteer_event_ids(self) -> frozenset[int]:
        """Return the ids of the active events where this user volunteers or manages volunteers."""
        return self.staff_event_ids | self.managed_event_ids

    @property
    def team_event_ids(self) -> frozenset[int]:
        """Return the ids of the active events where this user has any right beyond attending."""
        return self.volunteer_event_ids | self.moderated_event_ids | self.edited_event_ids

    def own_events_q(self, field: str = "pk") -> models.Q:
        """
        Match the events this user attends or has a right at, through *field* of the queried model.

        Someone with a right but no ticket still has to open the event, hidden or not. Every place
        that asks "which events are theirs" uses this, so that those places agree.
        """
        relations = (self.events, *(getattr(self, name) for name in RIGHT_RELATIONS.values()))
        matches = [models.Q(**{f"{field}__in": relation.values("pk")}) for relation in relations]
        return reduce(or_, matches)

    def forget_event_rights(self) -> None:
        """Drop the cached ids above, after changing the relations behind them."""
        for name in (
            "staff_event_ids",
            "moderated_event_ids",
            "edited_event_ids",
            "managed_event_ids",
        ):
            self.__dict__.pop(name, None)

    @property
    def volunteers_at_any_event(self) -> bool:
        """
        Return whether this user is a volunteer of at least one event.

        Decides whether the staffing pages are offered at all. Which events those pages then show is
        a separate, per-event question.
        """
        return self.is_superuser or bool(self.volunteer_event_ids)

    @property
    def moderates_any_event(self) -> bool:
        """Return whether this user moderates the Q&A of at least one event."""
        return self.is_superuser or bool(self.moderated_event_ids)

    def visible_events(self) -> models.QuerySet[Event]:
        """
        Return active events visible to this user, ordered by name.

        Superusers see all active events. Everyone else sees their own events plus every event that
        is not hidden, mirroring ``TalkQuerySet.accessible_to`` so the event picker never offers an
        event whose talk list would then come back empty.
        """
        event_model = self.events.model
        if self.is_superuser:
            base = event_model.objects.all()
        else:
            base = event_model.objects.filter(
                self.own_events_q() | models.Q(visibility__in=PUBLICLY_LISTED_VISIBILITIES),
            )
        return base.filter(is_active=True).order_by("name")

    def save(self, *args: Any, **kwargs: Any) -> None:
        """
        Save superuser with a password and non-superusers without a password.

        When the password is cleared here it is added to ``update_fields``, or a partial save would
        drop the change: ``set_unusable_password`` only touches the instance, and an
        ``update_fields`` naming ``preferred_language`` writes just that column. The account would
        then keep a working password while this method reports having removed it, which is the one
        outcome the check exists to prevent.

        Only added when it was actually cleared, so an ordinary partial save still writes only what
        its caller asked for.
        """
        if self.is_superuser and not self.password:
            msg = "Superusers must have a password"
            raise ValidationError(msg)
        if not self.is_superuser and self.has_usable_password():
            self.set_unusable_password()
            update_fields = kwargs.get("update_fields")
            if update_fields:
                kwargs["update_fields"] = {*update_fields, "password"}
        super().save(*args, **kwargs)


class EventRight(models.TextChoices):
    """What someone can be allowed to do at one event, beyond attending it."""

    VOLUNTEER = "volunteer", _("Volunteer")
    MODERATE = "moderate", _("Moderate the Q&A")
    EDIT_TALKS = "edit_talks", _("Edit talks")
    MANAGE_STAFFING = "manage_staffing", _("Manage the volunteers")


# The relation of ``CustomUser`` that holds the events each right counts for.
RIGHT_RELATIONS: dict[str, str] = {
    EventRight.VOLUNTEER: "staff_events",
    EventRight.MODERATE: "moderated_events",
    EventRight.EDIT_TALKS: "edited_events",
    EventRight.MANAGE_STAFFING: "managed_events",
}


class DiscordRightGrant(models.Model):
    """
    Remembers that someone's Discord roles offer a right, and whether that is how they got it.

    With it a right goes away once the Discord role is gone, while one they had before stays. It
    also keeps a right an administrator took away from coming back with the next Discord login.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="discord_right_grants"
    )
    event = models.ForeignKey(
        _EVENT_MODEL, on_delete=models.CASCADE, related_name="discord_right_grants"
    )
    right = models.CharField(max_length=20, choices=EventRight.choices)
    # False when they had the right already, by hand or from the ticket. The role is then recorded
    # only so that it does not bring the right back after an administrator took it away.
    was_given = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Metadata for the DiscordRightGrant model."""

        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(
                fields=["user", "event", "right"], name="unique_discord_right_grant"
            ),
        ]

    def __str__(self) -> str:
        """Return who got which right where."""
        return f"{self.user} @ {self.event}: {self.right}"


class EventAccessGrant(models.Model):
    """
    Records how a user came to have access to an event.

    ``CustomUser.events`` records *that* someone has access. It does not record why, and once public
    events opened registration those two cases stopped being equivalent: an account let in with no
    ticket check looks exactly like a ticket holder. Flipping a public event back to schedule-only
    would then silently leave behind members who were never checked, with no way to find them again.

    A companion table rather than a ``through`` model on the M2M. ``through`` would be the tidier
    data model, but it forbids the admin's ``filter_horizontal`` widget that organizers use to
    assign events in bulk, and it means migrating the live membership table. Membership stays the
    M2M's business; this annotates it. A membership with no row here was either made directly in the
    admin or predates this record, which is why there is no "unknown" choice pretending otherwise.
    """

    class Source(models.TextChoices):
        """How the access was granted."""

        TICKET = "ticket", _("Ticket validated by the event API")
        OPEN_REGISTRATION = "open_registration", _("Open registration (public event, no check)")
        DISCORD_ROLE = "discord_role", _("Discord role")
        TRANSFER = "transfer", _("Transferred from a merged account")
        PRIVILEGED = "privileged", _("Privileged access (superuser or whitelist)")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="event_access_grants",
    )
    event = models.ForeignKey(
        _EVENT_MODEL,
        on_delete=models.CASCADE,
        related_name="access_grants",
    )
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        help_text=_("How this user got access to this event."),
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        """Metadata for the EventAccessGrant model."""

        verbose_name = _("Event access grant")
        verbose_name_plural = _("Event access grants")
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(
                fields=["user", "event"],
                name="unique_event_access_grant_per_user",
            ),
        ]

    def __str__(self) -> str:
        """Return the user, event and how access was granted."""
        return f"{self.user} @ {self.event} ({self.Source(self.source).label})"

    @property
    def was_ticket_checked(self) -> bool:
        """Return whether a ticket was actually verified for this grant."""
        return self.source in (self.Source.TICKET, self.Source.DISCORD_ROLE)


def grant_event_access(
    user: CustomUser,
    event: Event,
    source: str,
) -> None:
    """
    Give *user* access to *event* and record why.

    The one place membership is handed out, so the record cannot drift from the membership it
    describes. An existing grant keeps its original source: someone who was ticket-checked last year
    does not become an open-registration member because they signed in again. The one exception is
    the other way round. Organizers use the record to find who is in without a ticket check, so an
    open registration that is checked later must not stay on that list.
    """
    user.events.add(event)
    grant, created = EventAccessGrant.objects.get_or_create(
        user=user,
        event=event,
        defaults={"source": source},
    )
    if (
        not created
        and grant.source == EventAccessGrant.Source.OPEN_REGISTRATION
        and EventAccessGrant(source=source).was_ticket_checked
    ):
        grant.source = source
        grant.save(update_fields=["source"])


def access_source_for(event: Event) -> str:
    """
    Return the source that applies when *event* authorizes someone through the login flow.

    A public event short-circuits the ticket API entirely (see ``AccountAdapter``), so the only
    thing that decides which of the two happened is the event's visibility at the time.
    """
    if event.visibility == event.Visibility.PUBLIC:
        return EventAccessGrant.Source.OPEN_REGISTRATION
    return EventAccessGrant.Source.TICKET


MAX_TICKET_ID_LENGTH = 10


class Ticket(models.Model):
    """Links a user to an event via a unique ticket identifier."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tickets",
    )
    event = models.ForeignKey(
        _EVENT_MODEL,
        on_delete=models.CASCADE,
        related_name="tickets",
    )
    ticket_id = models.CharField(
        max_length=MAX_TICKET_ID_LENGTH,
        help_text=_("Unique ticket identifier for this event."),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Metadata for the Ticket model."""

        verbose_name = _("Ticket")
        verbose_name_plural = _("Tickets")
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(
                fields=["event", "ticket_id"],
                name="unique_ticket_per_event",
            ),
        ]

    def __str__(self) -> str:
        """Return the ticket ID and event."""
        return f"{self.ticket_id} ({self.event})"
