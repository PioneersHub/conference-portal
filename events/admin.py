"""Admin interface for events."""

from typing import TYPE_CHECKING, Any, ClassVar

from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.utils.translation import gettext_lazy as _

from staffing.admin import StaffingSettingsInline, StaffRoleInline, StationInline
from users.models import CustomUser
from utils.admin import KeepConcurrentChangesMixin

from .models import Announcement, DiscordRoleRights, Event, SocialCardTemplate


if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.contrib.admin.options import InlineModelAdmin
    from django.http import HttpRequest


class EventAdminForm(KeepConcurrentChangesMixin, forms.ModelForm[Event]):
    """Admin form for Event that exposes the reverse ``users`` relation."""

    # People log in and get access while an organizer has this page open.
    guarded_relations = ("users",)

    users = forms.ModelMultipleChoiceField(
        queryset=CustomUser.objects.order_by("email"),
        required=False,
        widget=FilteredSelectMultiple(verbose_name=_("users"), is_stacked=False),
        label=_("Users with access"),
        help_text=_(
            "Move users to the right to grant access, to the left to revoke it. "
            "Use the filter box to search.",
        ),
    )

    class Meta:
        """Meta class for EventAdminForm."""

        model = Event
        fields = (
            "name",
            "slug",
            "year",
            "is_active",
            "visibility",
            "qa_mode",
            "show_rating_summary",
            "open_spaces_enabled",
            "validation_api_url",
            "main_website_url",
            "imprint_url",
            "code_of_conduct_url",
            "privacy_policy_url",
            "venue_url",
            "transcriptions_url",
            "logo",
            "logo_svg_name",
            "icon",
            "theme_color",
            "default_talk_image",
            "made_by_name",
            "made_by_url",
            "pretalx_url",
        )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Pre-populate the users field with the event's current users."""
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["users"].initial = self.instance.users.all()

    def _save_m2m(self) -> None:
        """Persist the reverse users relation alongside the standard M2M save."""
        super()._save_m2m()  # type: ignore[misc]
        self.instance.users.set(self.cleaned_data.get("users", []))


class SocialCardTemplateInline(admin.TabularInline[SocialCardTemplate, Event]):
    """Upload and configure per-event social card background templates on the Event page."""

    model = SocialCardTemplate
    extra = 0
    fields = ("name", "image", "title_color", "speaker_color", "code_color", "is_active")


class AnnouncementInline(admin.TabularInline[Announcement, Event]):
    """Publish live conference announcement banners directly from the Event page."""

    model = Announcement
    extra = 0
    fields = ("level", "message", "link_url", "link_label", "starts_at", "ends_at", "is_active")


class DiscordRoleRightsForm(forms.ModelForm[DiscordRoleRights]):
    """Pick the role from the ones the portal knows, so a typo cannot leave a row without effect."""

    role = forms.ChoiceField(label=_("Discord role"))

    class Meta:
        """Metadata for the DiscordRoleRightsForm."""

        model = DiscordRoleRights
        fields = ("role", "volunteer", "moderate", "edit_talks")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Offer the roles that may sign in, plus the row's own when it is not one of them."""
        super().__init__(*args, **kwargs)
        roles = set(settings.DISCORD_ROLES) & set(settings.DISCORD_ALLOWED_ROLES)
        if self.instance.role:
            roles.add(self.instance.role)
        self.fields["role"].choices = [(role, role) for role in ["", *sorted(roles)]]  # type: ignore[attr-defined]


class DiscordRoleRightsInline(admin.TabularInline[DiscordRoleRights, Event]):
    """Set what each Discord role may do at the event, on the event's page."""

    model = DiscordRoleRights
    form = DiscordRoleRightsForm
    extra = 0
    verbose_name_plural = _(
        "Rights of Discord roles (applied each time someone signs in with Discord)"
    )


@admin.register(Announcement)
class AnnouncementAdmin(admin.ModelAdmin[Announcement]):
    """Admin list view for managing live conference announcements across events."""

    list_display = ("event", "level", "message", "is_active", "starts_at", "ends_at")
    list_filter = ("event", "level", "is_active")
    search_fields = ("message",)


@admin.register(Event)
class EventAdmin(admin.ModelAdmin[Event]):
    """Admin configuration for the Event model."""

    form = EventAdminForm
    list_display = (
        "name",
        "slug",
        "year",
        "is_active",
        "visibility",
        "qa_mode",
        "show_rating_summary",
        "validation_api_url_set",
    )
    list_filter = ("is_active", "visibility", "qa_mode", "show_rating_summary")
    search_fields = ("name", "slug")
    prepopulated_fields: ClassVar[dict[str, Sequence[str]]] = {"slug": ("name",)}
    fieldsets: ClassVar[list[Any]] = [
        (
            None,
            {
                "fields": (
                    "name",
                    "slug",
                    "year",
                    "is_active",
                    "visibility",
                    "qa_mode",
                    "show_rating_summary",
                    "open_spaces_enabled",
                    "validation_api_url",
                ),
            },
        ),
        (
            _("Users with access"),
            {
                "fields": ("users",),
                "description": _(
                    "Grant or revoke access for multiple users at once. "
                    "Changes are saved when the event is saved.",
                ),
            },
        ),
        (
            _("Branding"),
            {
                "fields": (
                    "main_website_url",
                    "imprint_url",
                    "code_of_conduct_url",
                    "privacy_policy_url",
                    "venue_url",
                    "transcriptions_url",
                    "logo",
                    "logo_svg_name",
                    "icon",
                    "theme_color",
                    "default_talk_image",
                    "made_by_name",
                    "made_by_url",
                ),
            },
        ),
        (
            _("Pretalx"),
            {"fields": ("pretalx_url",)},
        ),
    ]

    def get_inlines(
        self,
        request: HttpRequest,  # noqa: ARG002
        obj: Event | None,
    ) -> list[type[InlineModelAdmin[Any, Event]]]:
        """
        Offer the staff roles, stations and staffing settings once the event exists.

        A new event gets its "Session Chair" role when it is first saved. Showing the inline on the
        add page would let someone type that same role there and collide with it.
        """
        return (
            [
                DiscordRoleRightsInline,
                AnnouncementInline,
                SocialCardTemplateInline,
                StaffRoleInline,
                StationInline,
                StaffingSettingsInline,
            ]
            if obj
            else []
        )

    @admin.display(boolean=True, description=_("API configured"))
    def validation_api_url_set(self, obj: Event) -> bool:
        """Show whether the validation API URL is configured."""
        return bool(obj.validation_api_url)
