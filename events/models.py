"""Event management module for multi-event support."""

from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from django.core.validators import (
    FileExtensionValidator,
    MaxValueValidator,
    MinValueValidator,
    RegexValidator,
)
from django.db import models, transaction
from django.utils.translation import gettext_lazy as _

from .branding import event_media_icons, generate_event_icons, remove_event_icons
from .branding_cache import invalidate_branding_cache


if TYPE_CHECKING:
    from django_stubs_ext.db.models.manager import RelatedManager

    from talks.models import Talk
    from users.models import CustomUser

MAX_EVENT_NAME_LENGTH = 200
MAX_EVENT_SLUG_LENGTH = 100
MAX_FIELD_LENGTH = 200
DEFAULT_THEME_COLOR = "#3778be"

HEX_COLOR_VALIDATOR = RegexValidator(
    regex=r"^#[0-9a-fA-F]{6}$",
    message=_("Enter a 6-digit hex color like #3778be."),
)


def event_logo_upload_to(instance: Event, filename: str) -> str:
    """Store uploaded event header logos under ``event_branding/<slug>/``."""
    ext = Path(filename).suffix.lower() or ".svg"
    return f"event_branding/{instance.slug}/logo{ext}"


def event_icon_upload_to(instance: Event, filename: str) -> str:
    """Store the uploaded square source icon under ``event_branding/<slug>/``."""
    ext = Path(filename).suffix.lower() or ".png"
    return f"event_branding/{instance.slug}/icon{ext}"


def event_default_talk_image_upload_to(instance: Event, filename: str) -> str:
    """Store the uploaded fallback talk image under ``talk_images/<slug>/``."""
    ext = Path(filename).suffix.lower() or ".jpg"
    return f"talk_images/{instance.slug}/default{ext}"


def social_card_template_upload_to(instance: SocialCardTemplate, filename: str) -> str:
    """Store uploaded social-card template PNGs under ``social_card_templates/<slug>/``."""
    return f"social_card_templates/{instance.event.slug}/{Path(filename).name}"


# Visibility values an anonymous visitor may browse. Defined at module level rather than as a
# classmethod on the enum so it can be dropped straight into a queryset filter, and because a
# classmethod inside a TextChoices body reads as the raw member tuples to type checkers.
PUBLICLY_LISTED_VISIBILITIES = ("schedule_only", "public")


class Event(models.Model):
    """Represents a conference event (e.g., PyConDE & PyData 2026)."""

    class Visibility(models.TextChoices):
        """How much of an event is reachable without logging in."""

        HIDDEN = "hidden", _("Hidden (login required for everything)")
        SCHEDULE_ONLY = "schedule_only", _("Schedule only (recordings require login)")
        PUBLIC = "public", _("Public (everything, including recordings)")

    class QAMode(models.TextChoices):
        """How the Q&A behaves for the talks in an event."""

        OPEN = "open", _("Open (questions appear immediately)")
        MODERATED = "moderated", _("Moderated (questions wait for approval)")
        FROZEN = "frozen", _("Frozen (existing questions stay, no new ones)")
        DISABLED = "disabled", _("Disabled (Q&A hidden entirely)")

    name = models.CharField(
        unique=True,
        max_length=MAX_EVENT_NAME_LENGTH,
        help_text=_("Display name of the event. Include the year if applicable."),
    )

    slug = models.SlugField(
        max_length=MAX_EVENT_SLUG_LENGTH,
        unique=True,
        null=False,
        blank=False,
        help_text=_(
            "Event slug. Name used in URLs and for assets/media organization. "
            "Not necessarily the same as the Pretalx slug.",
        ),
    )

    year = models.PositiveSmallIntegerField(
        _("Event year"),
        null=True,
        blank=True,
        validators=[
            MinValueValidator(2000),
            MaxValueValidator(2100),
        ],
    )

    validation_api_url = models.URLField(
        blank=True,
        default="",
        help_text=_(
            "URL of the external API used to validate if a user bought a ticket for this event. "
            "Leave blank to use the fallback ticket API of the server, if it has one. Every ticket "
            "that the fallback knows then opens this event. Without one, no ticket opens it.",
        ),
    )

    # The default is also in the database, so the previous release can still add an event after this
    # column is there.
    recheck_tickets = models.BooleanField(
        _("Check tickets again"),
        default=False,
        db_default=False,
        help_text=_(
            "Ask the ticket API again each time a ticket holder signs in, and take the access away "
            "when the ticket is no longer valid. Normally off: one successful check is enough, and "
            "the API gets fewer requests.",
        ),
    )

    is_active = models.BooleanField(
        default=True,
        help_text=_("Whether this event is currently active and visible on the site"),
    )

    # No ``db_index``: this is a three-value column on a table with one row per conference, so an
    # index on it can never help. The planner reads the whole table faster either way, and the
    # ``event__visibility`` filters in ``accessible_to`` join from Talk on the already-indexed
    # foreign key.
    visibility = models.CharField(
        max_length=20,
        choices=Visibility.choices,
        default=Visibility.HIDDEN,
        help_text=_(
            "What visitors can see without logging in. Hidden keeps the whole event behind the "
            "login wall. Schedule only publishes titles, abstracts and speakers but keeps "
            "recordings for ticket holders. Public opens recordings too, and lets anyone "
            "register without a ticket check. Q&A and ratings always require a login.",
        ),
    )

    qa_mode = models.CharField(
        max_length=10,
        choices=QAMode.choices,
        default=QAMode.OPEN,
        verbose_name=_("Q&A mode"),
        help_text=_(
            "Whether attendees can post questions, and whether new ones appear immediately or "
            "wait for a moderator. Freeze or disable the Q&A once an event is over and nobody "
            "is watching the queue any more.",
        ),
    )

    show_rating_summary = models.BooleanField(
        default=True,
        help_text=_(
            "Show average rating and rating count to regular users. "
            "Staff and superusers always see rating summaries.",
        ),
    )

    open_spaces_enabled: models.BooleanField[bool, bool] = models.BooleanField(
        default=False,
        db_default=False,
        help_text=_(
            "Enable the attendee Open Spaces, BoF, and Lightning Talk signup board for this event.",
        ),
    )

    # ------------------------------------------------------------------
    # Branding / display fields
    # ------------------------------------------------------------------

    main_website_url = models.URLField(
        blank=True,
        default="",
        help_text=_("Main website URL for the event"),
    )

    imprint_url = models.URLField(
        blank=True,
        default="",
        help_text=_("URL to the event's Imprint page"),
    )

    code_of_conduct_url = models.URLField(
        blank=True,
        default="",
        help_text=_("URL to the event's Code of Conduct page"),
    )

    privacy_policy_url = models.URLField(
        blank=True,
        default="",
        help_text=_("URL to the event's Privacy Policy page"),
    )

    venue_url = models.URLField(
        blank=True,
        default="",
        help_text=_("Venue information URL"),
    )

    transcriptions_url = models.URLField(
        blank=True,
        default="",
        help_text=_(
            "URL to the transcriptions overview page. Everyone sees this link, also without a "
            "login and for a hidden event. Restrict the page itself if it is not for everyone.",
        ),
    )

    logo_svg_name = models.CharField(
        max_length=MAX_FIELD_LENGTH,
        blank=True,
        default="",
        help_text=_("Name of the bundled SVG logo file (without extension); fallback if no logo"),
    )

    logo = models.FileField(
        upload_to=event_logo_upload_to,
        blank=True,
        default="",
        db_default="",
        validators=[FileExtensionValidator(["svg", "png", "webp"])],
        help_text=_(
            "Uploaded header logo (SVG, PNG, or WebP). Overrides logo_svg_name when set.",
        ),
    )

    icon = models.ImageField(
        upload_to=event_icon_upload_to,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "Square source icon (recommended 512x512 PNG). Saving generates favicon files, "
            "Apple touch icon, and PWA icons automatically.",
        ),
    )

    theme_color: models.CharField[str, str] = models.CharField(
        max_length=7,
        default=DEFAULT_THEME_COLOR,
        db_default=DEFAULT_THEME_COLOR,
        validators=[HEX_COLOR_VALIDATOR],
        help_text=_("Browser chrome and PWA theme color as a 6-digit hex code (e.g. #3778be)."),
    )

    default_talk_image = models.ImageField(
        upload_to=event_default_talk_image_upload_to,
        blank=True,
        default="",
        db_default="",
        help_text=_("Fallback social card image used for talks that have no image of their own."),
    )

    made_by_name = models.CharField(
        max_length=MAX_FIELD_LENGTH,
        blank=True,
        default="",
        help_text=_("Name of the organizing team or community"),
    )

    made_by_url = models.URLField(
        blank=True,
        default="",
        help_text=_("URL linking to the organizer or community page"),
    )

    # ------------------------------------------------------------------
    # Pretalx
    # ------------------------------------------------------------------
    pretalx_url = models.URLField(
        blank=True,
        default="",
        help_text=_("Pretalx event base URL (e.g., 'https://pretalx.com/my-event')"),
    )

    talks: RelatedManager[Talk]
    users: RelatedManager[CustomUser]
    social_card_templates: RelatedManager[SocialCardTemplate]
    announcements: RelatedManager[Announcement]

    class Meta:
        """Metadata for the Event model."""

        verbose_name = _("Event")
        verbose_name_plural = _("Events")
        ordering: ClassVar[list[str]] = ["name"]

    def __str__(self) -> str:
        """Return the event name."""
        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Persist the event and keep generated favicon derivatives in sync with ``icon``."""
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and not ({"icon", "slug"} & set(update_fields)):
            super().save(*args, **kwargs)
            return

        previous_icon_name = ""
        previous_slug = ""
        if self.pk:
            prev = Event.objects.filter(pk=self.pk).values_list("icon", "slug").first()
            if prev is not None:
                previous_icon_name = prev[0] or ""
                previous_slug = prev[1] or ""
        super().save(*args, **kwargs)
        if self._sync_icons(previous_icon_name, previous_slug):
            # The post_save signal dropped the branding cache before the icon files changed. Outside
            # a transaction that runs at once, and a render in between would cache the old icons
            # again, so drop it once more now that the files are in place.
            transaction.on_commit(invalidate_branding_cache)

    def _sync_icons(self, previous_icon_name: str, previous_slug: str) -> bool:
        """Bring the generated favicon files in line with ``icon``; return whether any changed."""
        current_icon_name = self.icon.name or ""
        slug_changed = bool(previous_slug and previous_slug != self.slug)
        if slug_changed:
            remove_event_icons(previous_slug)
        if current_icon_name:
            # Regenerate on new upload, slug rename, or missing derivatives (e.g. fresh volume).
            if (
                current_icon_name != previous_icon_name
                or slug_changed
                or not self.has_generated_icons
            ):
                generate_event_icons(self.slug, current_icon_name)
                return True
        elif previous_icon_name:
            remove_event_icons(self.slug)
            return True
        return slug_changed

    @property
    def has_generated_icons(self) -> bool:
        """Return whether every derived favicon file exists in default storage for this event."""
        return bool(event_media_icons(self.slug))

    # ------------------------------------------------------------------
    # Derived helpers
    # ------------------------------------------------------------------

    @property
    def qa_visible(self) -> bool:
        """Return whether the Q&A should be rendered at all."""
        return self.qa_mode != self.QAMode.DISABLED

    @property
    def qa_accepts_questions(self) -> bool:
        """Return whether new questions may be submitted."""
        return self.qa_mode in (self.QAMode.OPEN, self.QAMode.MODERATED)

    @property
    def qa_holds_for_review(self) -> bool:
        """Return whether new questions start held for review instead of published."""
        return self.qa_mode == self.QAMode.MODERATED

    @property
    def pretalx_schedule_url(self) -> str:
        """Return the Pretalx schedule URL for this event."""
        event_base = self.pretalx_url.rstrip("/")
        return f"{event_base}/schedule/" if event_base else ""

    @property
    def pretalx_speakers_url(self) -> str:
        """Return the Pretalx speakers URL for this event."""
        event_base = self.pretalx_url.rstrip("/")
        return f"{event_base}/speaker/" if event_base else ""


class SocialCardTemplate(models.Model):
    """Per-event background PNG template and optional text palette for generated talk cards."""

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="social_card_templates",
    )
    name = models.CharField(
        max_length=MAX_FIELD_LENGTH,
        help_text=_("Short label for this background variant (for example, Dark Blue)."),
    )
    image = models.ImageField(
        upload_to=social_card_template_upload_to,
        help_text=_("Background PNG template (recommended 1920x1080)."),
    )
    title_color = models.CharField(
        max_length=7,
        blank=True,
        default="",
        validators=[HEX_COLOR_VALIDATOR],
        help_text=_("Hex color for the talk title (leave blank to use filename/default palette)."),
    )
    speaker_color = models.CharField(
        max_length=7,
        blank=True,
        default="",
        validators=[HEX_COLOR_VALIDATOR],
        help_text=_("Hex color for speaker names (leave blank to use filename/default palette)."),
    )
    code_color = models.CharField(
        max_length=7,
        blank=True,
        default="",
        validators=[HEX_COLOR_VALIDATOR],
        help_text=_(
            "Hex color for the Pretalx code (leave blank to use filename/default palette)."
        ),
    )
    is_active = models.BooleanField(
        default=True,
        help_text=_("Only active templates are chosen when generating new social cards."),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Metadata for the SocialCardTemplate model."""

        verbose_name = _("Social card template")
        verbose_name_plural = _("Social card templates")
        ordering: ClassVar[list[str]] = ["name", "pk"]

    def __str__(self) -> str:
        """Return a readable event-scoped template label."""
        return f"{self.event.slug}: {self.name}"


class Announcement(models.Model):
    """Short event-scoped banner for live conference updates (room moves, schedule shifts)."""

    class Level(models.TextChoices):
        """Visual severity of the banner."""

        INFO = "info", _("Info")
        WARNING = "warning", _("Warning")
        URGENT = "urgent", _("Urgent")

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="announcements",
    )
    message = models.CharField(
        max_length=500,
        help_text=_("Banner message shown to attendees of this event."),
    )
    link_url = models.URLField(
        blank=True,
        default="",
        help_text=_("Optional link for more details."),
    )
    link_label = models.CharField(
        max_length=80,
        blank=True,
        default="",
        help_text=_("Optional button or link text (defaults to 'More info')."),
    )
    level = models.CharField(
        max_length=16,
        choices=Level.choices,
        default=Level.INFO,
    )
    starts_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Optional start time; leave blank to show immediately."),
    )
    ends_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Optional end time; leave blank to show until deactivated."),
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Metadata for Announcement."""

        verbose_name = _("Announcement")
        verbose_name_plural = _("Announcements")
        ordering: ClassVar[list[str]] = ["-created_at", "-pk"]

    def __str__(self) -> str:
        """Return a compact preview of the announcement."""
        return f"{self.event.slug}: {self.message[:60]}"


class DiscordRoleRights(models.Model):
    """
    What the holders of one Discord role may do at one event.

    Per event, because teams work differently every year: who is called a session chair, and whether
    every volunteer moderates, is not the same at two conferences.
    """

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="discord_role_rights")
    # The name from the ``DISCORD_ROLES`` setting, which knows the role's id at Discord.
    role = models.CharField(_("Discord role"), max_length=100)
    volunteer = models.BooleanField(
        _("volunteer"),
        default=False,
        help_text=_("Can take duties, sees the staffing pages, updates how full a room is."),
    )
    moderate = models.BooleanField(
        _("moderate the Q&A"),
        default=False,
        help_text=_("Approves and rejects questions, sees rating summaries."),
    )
    edit_talks = models.BooleanField(
        _("edit talks"),
        default=False,
        help_text=_("Edits this event's talks in the admin site, video links included."),
    )
    # The default also lives in the database, so that the previous release can still add rows after
    # a rollback.
    manage_staffing = models.BooleanField(
        _("manage the volunteers"),
        default=False,
        db_default=False,
        help_text=_("Assigns the volunteers, runs the allocation, uses the check-in board."),
    )

    class Meta:
        """Metadata for the DiscordRoleRights model."""

        verbose_name = _("Rights of a Discord role")
        verbose_name_plural = _("Rights of Discord roles")
        ordering: ClassVar[list[str]] = ["role"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=["event", "role"], name="one_row_per_discord_role"),
        ]

    def __str__(self) -> str:
        """Return the role and the event."""
        return f"{self.role} @ {self.event}"

    def rights(self) -> set[str]:
        """Return the rights that are checked, by the names of ``users.models.EventRight``."""
        names = ("volunteer", "moderate", "edit_talks", "manage_staffing")
        return {name for name in names if getattr(self, name)}
