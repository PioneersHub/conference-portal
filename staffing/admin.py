"""
Admin configuration for staffing.

An event's roles, stations and settings are edited on the event's own admin page, and the number of
people a single talk needs on the talk's page. Those inlines are defined here and plugged into the
event and talk admins, so everything about staffing stays in this app. A station's page lists its
shifts and has a generator that creates a day's shifts in one go.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from talks.models import Talk

from .models import (
    AllocationRun,
    Ask,
    Assignment,
    Availability,
    GivenUp,
    PlacePreference,
    RolePreference,
    Shift,
    ShiftRoleSlots,
    StaffingSettings,
    StaffRole,
    Station,
    TalkRoleSlots,
    VolunteerProfile,
    Wish,
)


if TYPE_CHECKING:
    from django.db.models import ForeignKey, QuerySet
    from django.forms import ModelChoiceField, ModelForm
    from django.http import HttpRequest, HttpResponse
    from django.urls import URLPattern

    from users.models import CustomUser


def _object_id(request: HttpRequest) -> str | None:
    """Return the id of the object whose admin page is being shown, if any."""
    return request.resolver_match.kwargs.get("object_id") if request.resolver_match else None


class StaffRoleInline(admin.TabularInline[StaffRole, Any]):
    """Edit an event's staff roles on the event page."""

    model = StaffRole
    extra = 0
    fields = (
        "name",
        "description",
        "scope",
        "default_slots",
        "importance",
        "combinable",
        "order",
        "is_active",
    )
    verbose_name = _("Staff role")
    verbose_name_plural = _("Staff roles (in talks, or in shifts at a station)")


class StationInline(admin.TabularInline[Station, Any]):
    """List an event's stations on the event page, with a link to each one's shifts."""

    model = Station
    extra = 0
    fields = ("name", "description", "order")
    show_change_link = True
    verbose_name = _("Station")
    verbose_name_plural = _("Stations (places that are not talk rooms, such as the reception)")


class StaffingSettingsInline(admin.StackedInline[StaffingSettings, Any]):
    """Edit, on the event page, how the event wants its staffing planned."""

    model = StaffingSettings
    extra = 0
    max_num = 1
    can_delete = False
    verbose_name = _("Staffing settings")
    verbose_name_plural = _("Staffing settings (changes of place and fairness)")


class TalkRoleSlotsInline(admin.TabularInline[TalkRoleSlots, Talk]):
    """Set, on the talk page, how many people a role needs in this one talk."""

    model = TalkRoleSlots
    extra = 0
    verbose_name = _("Staff slots override")
    verbose_name_plural = _(
        "Staff slots (only for roles where this talk differs from the event's default)",
    )

    def formfield_for_foreignkey(
        self,
        db_field: ForeignKey[Any, Any],
        request: HttpRequest,
        **kwargs: Any,
    ) -> ModelChoiceField[Any] | None:
        """Offer only the talk roles of the talk's own event."""
        if db_field.name == "role":
            roles = StaffRole.objects.filter(scope=StaffRole.Scope.TALKS).select_related("event")
            object_id = _object_id(request)
            if object_id:
                roles = roles.filter(event__talks__pk=object_id)
            kwargs["queryset"] = roles
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(StaffRole)
class StaffRoleAdmin(admin.ModelAdmin[StaffRole]):
    """Admin configuration for staff roles across all events."""

    list_display = (
        "name",
        "event",
        "scope",
        "default_slots",
        "importance",
        "combinable",
        "order",
        "is_active",
    )
    list_filter = ("event", "scope", "is_active")
    list_editable = ("default_slots", "importance", "combinable", "order", "is_active")
    search_fields = ("name", "description")


# --------------------------------------------------------------------------------------------------
# Stations and shifts
# --------------------------------------------------------------------------------------------------
class ShiftInline(admin.TabularInline[Shift, Station]):
    """List a station's shifts on its page, with a link to each one's people."""

    model = Shift
    extra = 0
    fields = ("start", "end")
    show_change_link = True


class ShiftGeneratorForm(forms.Form):
    """
    Create a day's shifts at one station: blocks of a fixed length from a start to an end.

    One number field per shift role of the event says how many people each block needs in it.
    """

    date = forms.DateField(label=_("Day"), widget=forms.DateInput(attrs={"type": "date"}))
    start = forms.TimeField(label=_("From"), widget=forms.TimeInput(attrs={"type": "time"}))
    end = forms.TimeField(label=_("To"), widget=forms.TimeInput(attrs={"type": "time"}))
    block_minutes = forms.IntegerField(
        label=_("Length of each shift, in minutes"),
        initial=180,
        min_value=15,
        max_value=24 * 60,
        help_text=_("The last shift ends at the end time and may be shorter."),
    )

    def __init__(self, *args: Any, roles: list[StaffRole], **kwargs: Any) -> None:
        """Add one field per shift role of the station's event."""
        super().__init__(*args, **kwargs)
        self.roles = roles
        for role in roles:
            self.fields[f"role_{role.pk}"] = forms.IntegerField(
                label=_("People as %(role)s") % {"role": role.name},
                initial=0,
                min_value=0,
                max_value=50,
            )

    def clean(self) -> dict[str, Any]:
        """Require the end after the start, and at least one person in some role."""
        data = super().clean() or {}
        if data.get("start") and data.get("end") and data["start"] >= data["end"]:
            self.add_error("end", _("The end must be after the start."))
        if self.roles and not any(data.get(f"role_{role.pk}") for role in self.roles):
            raise forms.ValidationError(_("Each shift needs at least one person in some role."))
        return data

    def blocks(self) -> list[tuple[datetime, datetime]]:
        """Return the start and end of each shift to create, in the site's time zone."""
        data = self.cleaned_data
        start = timezone.make_aware(datetime.combine(data["date"], data["start"]))
        end = timezone.make_aware(datetime.combine(data["date"], data["end"]))
        step = timedelta(minutes=data["block_minutes"])
        blocks = []
        while start < end:
            blocks.append((start, min(start + step, end)))
            start += step
        return blocks


@admin.register(Station)
class StationAdmin(admin.ModelAdmin[Station]):
    """A station with its shifts, and a generator for a day's shifts."""

    list_display = ("name", "event", "order")
    list_filter = ("event",)
    search_fields = ("name",)
    fields = ("event", "name", "description", "order", "generate_link")
    readonly_fields = ("generate_link",)
    inlines = (ShiftInline,)

    @admin.display(description=_("Shifts"))
    def generate_link(self, obj: Station) -> str:
        """Link to the shift generator, once the station exists."""
        if not obj.pk:
            return str(_("Save the station first, then create its shifts."))
        url = reverse("admin:staffing_station_generate", args=[obj.pk])
        return format_html('<a href="{}">{}</a>', url, _("Generate a day of shifts"))

    def get_urls(self) -> list[URLPattern]:
        """Add the shift generator's page to the station admin."""
        generate = path(
            "<int:station_id>/generate-shifts/",
            self.admin_site.admin_view(self.generate_view),
            name="staffing_station_generate",
        )
        return [generate, *super().get_urls()]

    @staticmethod
    def _create_shifts(
        station: Station,
        form: ShiftGeneratorForm,
        roles: list[StaffRole],
    ) -> tuple[int, int]:
        """
        Create the form's shifts at *station* and return how many were new and how many existed.

        A shift with the same start and end at this station is skipped, so a double-clicked submit
        or a reload of the POST does not create every shift twice. The station row is locked first,
        so two submits at the same moment cannot both see the shifts as missing.
        """
        created = existing = 0
        with transaction.atomic():
            Station.objects.select_for_update().filter(pk=station.pk).first()
            for start, end in form.blocks():
                if Shift.objects.filter(station=station, start=start, end=end).exists():
                    existing += 1
                    continue
                shift = Shift.objects.create(station=station, start=start, end=end)
                ShiftRoleSlots.objects.bulk_create(
                    [
                        ShiftRoleSlots(shift=shift, role=role, slots=count)
                        for role in roles
                        if (count := form.cleaned_data[f"role_{role.pk}"])
                    ],
                )
                created += 1
        return created, existing

    def generate_view(self, request: HttpRequest, station_id: int) -> HttpResponse:
        """Show the generator, and create the shifts it describes."""
        station = get_object_or_404(Station.objects.select_related("event"), pk=station_id)
        # What this page creates is shifts, so it needs the right to add those, not only to edit
        # the station.
        if not (
            self.has_change_permission(request, station)
            and cast("CustomUser", request.user).has_perm("staffing.add_shift")
        ):
            return redirect("admin:staffing_station_changelist")
        roles = list(
            StaffRole.objects.filter(event=station.event, scope=StaffRole.Scope.SHIFTS),
        )
        form = ShiftGeneratorForm(request.POST or None, roles=roles)
        if request.method == "POST" and form.is_valid():
            created, existing = self._create_shifts(station, form, roles)
            self.message_user(
                request,
                _("%(count)s shifts created.") % {"count": created},
                messages.SUCCESS,
            )
            if existing:
                self.message_user(
                    request,
                    _("%(count)s shifts already existed and were left as they are.")
                    % {"count": existing},
                    messages.INFO,
                )
            return redirect("admin:staffing_station_change", station.pk)
        context = {
            **self.admin_site.each_context(request),
            "title": _("Generate shifts at %(station)s") % {"station": station.name},
            "station": station,
            "form": form,
            "has_roles": bool(roles),
            "opts": self.model._meta,  # noqa: SLF001
        }
        return render(request, "admin/staffing/station/generate_shifts.html", context)


class ShiftRoleSlotsInline(admin.TabularInline[ShiftRoleSlots, Shift]):
    """Set, on a shift's page, how many people it needs in each role."""

    model = ShiftRoleSlots
    extra = 1

    def formfield_for_foreignkey(
        self,
        db_field: ForeignKey[Any, Any],
        request: HttpRequest,
        **kwargs: Any,
    ) -> ModelChoiceField[Any] | None:
        """Offer only the shift roles of the shift's own event."""
        if db_field.name == "role":
            roles = StaffRole.objects.filter(scope=StaffRole.Scope.SHIFTS).select_related("event")
            object_id = _object_id(request)
            if object_id:
                roles = roles.filter(event__staff_stations__shifts__pk=object_id)
            kwargs["queryset"] = roles
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Shift)
class ShiftAdmin(admin.ModelAdmin[Shift]):
    """A shift with the people it needs."""

    list_display = ("station", "start", "end")
    list_filter = ("station__event", "station")
    list_select_related = ("station",)
    date_hierarchy = "start"
    inlines = (ShiftRoleSlotsInline,)


# --------------------------------------------------------------------------------------------------
# Assignments and declarations
# --------------------------------------------------------------------------------------------------
@admin.register(Assignment)
class AssignmentAdmin(admin.ModelAdmin[Assignment]):
    """
    A read-mostly list of who is assigned where, for looking things up and for clean-up.

    Day-to-day changes belong on the staffing grid, which checks for double bookings. This page does
    not, so it only lets an administrator lock, unlock or delete.
    """

    list_display = ("talk", "shift", "role", "user", "source", "locked", "flag", "created_at")
    list_filter = ("role__event", "role", "source", "locked", "flag")
    list_editable = ("locked",)
    search_fields = ("talk__title", "shift__station__name", "user__email", "user__display_name")
    list_select_related = ("talk", "shift__station", "role", "user")
    readonly_fields = (
        "talk",
        "shift",
        "role",
        "slot_index",
        "user",
        "source",
        "flag",
        "flagged_at",
        "run",
        "reminder_sent_at",
        "checked_in_at",
        # Editable, this would be a list of every account with its email address.
        "checked_in_by",
        "created_by",
        "created_at",
    )

    def has_add_permission(self, request: HttpRequest) -> bool:  # noqa: ARG002
        """Refuse: assignments are made on the staffing grid, never here."""
        return False

    def get_queryset(self, request: HttpRequest) -> QuerySet[Assignment]:
        """Load the talk's event with each row, which the talk's label needs."""
        return super().get_queryset(request).select_related("talk__event")

    def save_model(
        self,
        request: HttpRequest,  # noqa: ARG002
        obj: Assignment,
        form: ModelForm[Assignment],
        change: bool,  # noqa: ARG002, FBT001
    ) -> None:
        """
        Write only the lock.

        Django would write the whole row as it was read at the start of the request, and so undo a
        check-in, a reminder or a swap stored since then. Saving a long list takes a moment.
        """
        obj.save(update_fields=form.changed_data)


@admin.register(GivenUp)
class GivenUpAdmin(admin.ModelAdmin[GivenUp]):
    """
    A read-only record of the spots volunteers gave up, and why.

    Giving up happens on the grid and frees the spot at once; this page is for looking back.
    """

    list_display = ("created_at", "user", "role", "talk", "shift", "reason")
    list_filter = ("role__event", "role")
    search_fields = ("user__email", "user__display_name", "talk__title", "reason")
    list_select_related = ("user", "role", "talk", "shift__station")

    def has_add_permission(self, request: HttpRequest) -> bool:  # noqa: ARG002
        """Refuse: a spot is given up by the volunteer on the grid."""
        return False

    def has_change_permission(
        self,
        request: HttpRequest,  # noqa: ARG002
        obj: GivenUp | None = None,  # noqa: ARG002
    ) -> bool:
        """Refuse: the record says what the volunteer did, and stays that way."""
        return False


class AskInline(admin.TabularInline[Ask, VolunteerProfile]):
    """
    Show, on a volunteer's profile, the spots they asked for and their order.

    The rank orders asks that overlap in time; the grid renumbers them after every change.
    """

    model = Ask
    extra = 0
    raw_id_fields = ("talk", "shift")
    readonly_fields = ("created_at",)


class WishInline(admin.TabularInline[Wish, VolunteerProfile]):
    """Show, on a volunteer's profile, their level or audience plan for single talks and shifts."""

    model = Wish
    extra = 0
    raw_id_fields = ("talk", "shift")
    readonly_fields = ("created_at",)


class PlacePreferenceInline(admin.TabularInline[PlacePreference, VolunteerProfile]):
    """Show, on a volunteer's profile, how much they like each place."""

    model = PlacePreference
    extra = 0
    raw_id_fields = ("room", "station")


class RolePreferenceInline(admin.TabularInline[RolePreference, VolunteerProfile]):
    """Show, on a volunteer's profile, how much they like each role."""

    model = RolePreference
    extra = 0


class AvailabilityInline(admin.TabularInline[Availability, VolunteerProfile]):
    """Show, on a volunteer's profile, when they are free."""

    model = Availability
    extra = 0


@admin.register(VolunteerProfile)
class VolunteerProfileAdmin(admin.ModelAdmin[VolunteerProfile]):
    """
    What each volunteer declared, for organizers who need to look something up or step in.

    Volunteers fill this in themselves on the availability page.
    """

    list_display = ("user", "event", "max_minutes_per_day", "submitted_at")
    list_filter = ("event",)
    search_fields = ("user__email", "user__display_name", "note")
    list_select_related = ("user", "event")
    raw_id_fields = ("user",)
    inlines = (
        AvailabilityInline,
        PlacePreferenceInline,
        RolePreferenceInline,
        AskInline,
        WishInline,
    )


@admin.register(AllocationRun)
class AllocationRunAdmin(admin.ModelAdmin[AllocationRun]):
    """
    A read-only record of the automatic allocation runs.

    Runs are started, applied and discarded on the allocation page. This list is for looking back at
    what was applied when, and by whom.
    """

    list_display = ("created_at", "event", "mode", "status", "solver_status", "created_by")
    list_filter = ("event", "status", "mode")
    list_select_related = ("event", "created_by")

    def has_add_permission(self, request: HttpRequest) -> bool:  # noqa: ARG002
        """Refuse: a run is started on the allocation page."""
        return False

    def has_change_permission(
        self,
        request: HttpRequest,  # noqa: ARG002
        obj: AllocationRun | None = None,  # noqa: ARG002
    ) -> bool:
        """Refuse: a stored plan must stay what the administrator looked at."""
        return False
