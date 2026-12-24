"""Admin interface for events."""

from typing import TYPE_CHECKING, Any, ClassVar, cast

from django import forms
from django.conf import settings
from django.contrib import admin, messages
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
            "recheck_tickets",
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
        if self.instance.pk and "users" in self.fields:
            self.fields["users"].initial = self.instance.users.all()

    def _save_m2m(self) -> None:
        """Persist the reverse users relation alongside the standard M2M save."""
        super()._save_m2m()  # type: ignore[misc]
        # Someone who may not see the users has no such field. Their save must keep every member.
        if "users" in self.cleaned_data:
            self.instance.users.set(self.cleaned_data["users"])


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
        fields = ("role", "volunteer", "moderate", "edit_talks", "manage_staffing")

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
                    "recheck_tickets",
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

    def _may_pick_users(self, request: HttpRequest, obj: Event | None) -> bool:
        """Return whether this person may see the users and change who has access."""
        may_save = self.has_change_permission(request, obj) if obj else True
        return may_save and cast("CustomUser", request.user).has_perm("users.view_customuser")

    def get_fieldsets(self, request: HttpRequest, obj: Event | None = None) -> Any:
        """Leave out the user picker for those who may not see users: it lists every address."""
        fieldsets = super().get_fieldsets(request, obj)
        if self._may_pick_users(request, obj):
            return fieldsets
        return [entry for entry in fieldsets if "users" not in entry[1]["fields"]]

    def get_form(  # type: ignore[override]
        self, request: HttpRequest, obj: Event | None = None, **kwargs: Any
    ) -> Any:
        """Remove the field as well: left in, it would arrive empty and remove every member."""
        form = super().get_form(request, obj, **kwargs)
        if not self._may_pick_users(request, obj):
            del form.base_fields["users"]
        return form

    def save_model(self, request: HttpRequest, obj: Event, form: Any, change: Any) -> None:
        """Say so when tickets of other events open this one."""
        super().save_model(request, obj, form, change)
        if (
            settings.EMAIL_VALIDATION_API_URL_FALLBACK
            and obj.is_active
            and obj.visibility != Event.Visibility.PUBLIC
            and not obj.validation_api_url
        ):
            text = _(
                "This event has no ticket API of its own, so every ticket that the fallback ticket "
                "API knows opens it. Enter an address, or keep the event inactive until it has one."
            )
            messages.warning(request, text)

    @admin.display(boolean=True, description=_("API configured"))
    def validation_api_url_set(self, obj: Event) -> bool:
        """Show whether the validation API URL is configured."""
        return bool(obj.validation_api_url)
