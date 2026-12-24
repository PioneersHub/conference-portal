"""Admin interface for users."""

from typing import TYPE_CHECKING, Any, ClassVar, cast

from allauth.account.admin import EmailAddressAdmin
from allauth.account.models import EmailAddress
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Prefetch
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import URLPattern, path, reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from events.models import Event
from utils.admin import LIST_AND_FORM, log_changes
from utils.email_utils import is_same_address

from .emails import promote_primary_email
from .forms import (
    CustomUserChangeForm,
    RegularUserCreationForm,
    StaffUserCreationForm,
    SuperUserCreationForm,
)
from .models import RIGHT_RELATIONS, CustomUser, EventAccessGrant, EventRight, Ticket


if TYPE_CHECKING:
    from django.db.models.query import QuerySet
    from django.forms import ModelForm
    from django_stubs_ext import StrOrPromise


class EmailVerificationListFilter(admin.SimpleListFilter):
    """
    Filter users by whether they hold at least one verified email address.

    The question is about the account, not about any one address, so both options are the two halves
    of one ``Exists`` subquery. Joining to ``emailaddress`` instead would get all three edge cases
    wrong, and an account can genuinely have several addresses: the "add a ticket email" flow gives
    a Discord-only user a second one.
    """

    title = _("Email verification")
    parameter_name = "verified"

    def lookups(
        self,
        request: HttpRequest,  # noqa: ARG002
        model_admin: Any,  # noqa: ARG002
    ) -> list[tuple[str, StrOrPromise]]:
        """Return filter options."""
        return [
            ("yes", _("Verified")),
            ("no", _("Not verified")),
        ]

    def queryset(
        self,
        request: HttpRequest,  # noqa: ARG002
        queryset: QuerySet[CustomUser],
    ) -> QuerySet[CustomUser]:
        """Keep only users who do (or do not) have a verified address."""
        has_verified = Exists(
            EmailAddress.objects.filter(user=OuterRef("pk"), verified=True),
        )
        if self.value() == "yes":
            # A join would emit one changelist row per verified address, so an account with two
            # of them was listed twice and counted twice.
            return queryset.filter(has_verified)
        if self.value() == "no":
            # "No verified address", not "has an unverified one". The old join said the latter,
            # which listed accounts that were in fact verified (a verified primary plus a pending
            # second address) and hid the ones an admin is actually looking for: accounts with no
            # EmailAddress row at all, which an inner join drops.
            return queryset.filter(~has_verified)
        return queryset


class TicketInline(admin.TabularInline[Ticket, CustomUser]):
    """Inline admin interface for Ticket objects."""

    model = Ticket
    extra = 1
    fields: ClassVar[tuple[str, ...]] = ("ticket_id", "event", "created_at")
    readonly_fields: ClassVar[list[str]] = ["created_at"]
    autocomplete_fields: ClassVar[tuple[str, ...]] = ("event",)


class EventAccessGrantInline(admin.TabularInline[EventAccessGrant, CustomUser]):
    """
    Read-only inline showing how this user got access to each of their events.

    The point is to answer "who is here without a ticket check" before an event is taken back off
    public visibility. Read-only because the record describes something that already happened;
    editing it would only make it lie. A membership with no row here was added straight through the
    ``events`` widget above, or predates this record.
    """

    model = EventAccessGrant
    extra = 0
    can_delete = False
    fields: ClassVar[tuple[str, ...]] = ("event", "source", "created_at")
    readonly_fields: ClassVar[tuple[str, ...]] = ("event", "source", "created_at")
    verbose_name = _("Event access grant")
    verbose_name_plural = _("How event access was granted")

    def has_add_permission(self, request: HttpRequest, obj: CustomUser | None = None) -> bool:  # noqa: ARG002
        """Grants are written by the login flows, never by hand."""
        return False

    def get_queryset(self, request: HttpRequest) -> QuerySet[EventAccessGrant]:
        """Fetch the event with the grant, which every row renders."""
        return super().get_queryset(request).select_related("event")


# allauth names no permission for its action, and Django then offers it to everybody who may open
# the list. A verified address signs in to its account.
EmailAddressAdmin.make_verified.allowed_permissions = ["change"]  # type: ignore[attr-defined]


class EmailAddressInline(admin.TabularInline[EmailAddress, CustomUser]):
    """Inline admin interface for EmailAddress objects."""

    model = EmailAddress
    extra = 0
    readonly_fields: ClassVar[list[str]] = ["email", "verified", "primary"]
    can_delete = False
    verbose_name = _("Email Address")
    verbose_name_plural = _("Email Addresses")
    fields = ("email", "verified", "primary")

    def has_add_permission(self, request: HttpRequest, obj: CustomUser | None = None) -> bool:  # noqa: ARG002
        """Prevent adding email addresses directly through admin."""
        return False


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin[CustomUser]):
    """Admin configuration for the CustomUser model using UserAdmin."""

    # Form configuration
    form = CustomUserChangeForm
    add_form: type[SuperUserCreationForm | RegularUserCreationForm] = SuperUserCreationForm

    # Override UserAdmin username handling
    username_field = "email"

    # Display configuration
    list_display = (
        "email",
        "full_name",
        "ticket_ids",
        "event_names",
        "event_rights",
        "is_active",
        "is_superuser",
        "email_verified",
        "last_login_display",
        "date_joined_display",
    )

    list_filter = (
        EmailVerificationListFilter,
        ("staff_events", admin.RelatedOnlyFieldListFilter),
        ("moderated_events", admin.RelatedOnlyFieldListFilter),
        ("edited_events", admin.RelatedOnlyFieldListFilter),
        ("managed_events", admin.RelatedOnlyFieldListFilter),
        "is_superuser",
        "is_active",
        "groups",
        "date_joined",
        "last_login",
    )

    search_fields = ("email", "first_name", "last_name")
    ordering = ("-date_joined",)
    actions = ("verify_email", "activate_users", "deactivate_users")

    # Sections shared by superuser and regular-user edit layouts. The only difference between the
    # two is whether the top section includes the password field, so keep everything below
    # ("Personal info" through "Important dates") in one tuple and prepend the right header
    # section below.
    _shared_edit_sections: ClassVar[tuple[tuple[Any, dict[str, Any]], ...]] = (
        (_("Personal info"), {"fields": ("first_name", "last_name")}),
        (
            _("Events"),
            {
                "fields": ("events", *RIGHT_RELATIONS.values()),
                "description": _(
                    "Events this user has access to, and what they may do there beyond attending. "
                    "A Discord role can give these rights too: see the event's own page.",
                ),
            },
        ),
        (
            _("Permissions"),
            {
                "fields": ("is_active", "is_superuser"),
                "description": _(
                    "A superuser may do everything, at every event. Volunteers, moderators, talk "
                    "editors and volunteer managers do not need it.",
                ),
            },
        ),
        (
            _("Other access to the admin site"),
            {
                "classes": ("collapse",),
                "fields": ("is_staff", "groups", "user_permissions"),
                "description": _(
                    "Rarely needed. Staff status only opens the admin site, which stays empty "
                    "without a group or permissions, and those count for every event.",
                ),
            },
        ),
        (
            _("Important dates"),
            {
                "fields": ("last_login", "date_joined"),
                "description": _("Shows when the user first registered and last logged in."),
            },
        ),
    )

    # Override UserAdmin fieldsets to use email instead of username (superuser edit view)
    fieldsets: ClassVar[list[Any]] = [
        (None, {"fields": ("email", "password")}),
        *_shared_edit_sections,
    ]

    # Field layout for regular users in edit mode (no password)
    regular_user_fieldsets: ClassVar[tuple[Any, ...]] = (
        (None, {"fields": ("email",)}),
        *_shared_edit_sections,
    )

    # Override UserAdmin add_fieldsets to use email instead of username
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "password1",
                    "password2",
                    "first_name",
                    "last_name",
                    "is_active",
                    "is_staff",
                    "is_superuser",
                ),
            },
        ),
    )

    # Define add fieldsets for superusers (with password)
    superuser_add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "password1",
                    "password2",
                    "first_name",
                    "last_name",
                    "is_active",
                ),
                "description": _(
                    "Creating a superuser account with full access to the admin site. Superusers "
                    "sign in with a code sent by email too: the password only counts in an "
                    "emergency.",
                ),
            },
        ),
    )

    # Define add fieldsets for regular users (no password)
    regular_user_add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "first_name", "last_name", "is_active"),
                "description": _("Creating a regular user with passwordless authentication."),
            },
        ),
    )

    # Define add fieldsets for staff users (passwordless, never superusers)
    staff_user_add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "first_name",
                    "last_name",
                    "is_active",
                    *RIGHT_RELATIONS.values(),
                ),
                "description": _(
                    "Creating a team member (volunteer, Q&A moderator, talk editor or manager of "
                    "the volunteers of the chosen events) with passwordless authentication. Team "
                    "members are not superusers.",
                ),
            },
        ),
    )

    readonly_fields = ("date_joined", "last_login")
    filter_horizontal = ("events", *RIGHT_RELATIONS.values())
    inlines = (EmailAddressInline, TicketInline, EventAccessGrantInline)
    list_per_page = 25

    @staticmethod
    def _is_superuser(request: HttpRequest) -> bool:
        return cast("CustomUser", request.user).is_superuser

    def get_readonly_fields(self, request: HttpRequest, obj: CustomUser | None = None) -> Any:
        """
        Let only superusers hand out admin rights.

        With Django's own rules, whoever may change users can make themselves a superuser.
        """
        fields = super().get_readonly_fields(request, obj)
        if self._is_superuser(request):
            return fields
        return (*fields, "is_superuser", "is_staff", "groups", "user_permissions")

    def has_change_permission(self, request: HttpRequest, obj: CustomUser | None = None) -> bool:
        """Let only superusers change a superuser, which includes setting their password."""
        if obj is not None and obj.is_superuser and not self._is_superuser(request):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request: HttpRequest, obj: CustomUser | None = None) -> bool:
        """Let only superusers delete a superuser."""
        if obj is not None and obj.is_superuser and not self._is_superuser(request):
            return False
        return super().has_delete_permission(request, obj)

    def get_urls(self) -> list[URLPattern]:
        """Add custom URLs without recursion issues."""
        urls = super().get_urls()

        # Define custom URLs for user type selection and creation
        custom_urls = [
            path(
                "add/select/",
                self.admin_site.admin_view(self.select_user_type),
                name="users_customuser_select",
            ),
            path(
                "add/regularuser/",
                self.admin_site.admin_view(self.add_regular_user),
                name="users_customuser_add_regularuser",
            ),
            path(
                "add/staffuser/",
                self.admin_site.admin_view(self.add_staff_user),
                name="users_customuser_add_staffuser",
            ),
            path(
                "add/superuser/",
                self.admin_site.admin_view(self.add_superuser),
                name="users_customuser_add_superuser",
            ),
        ]
        return custom_urls + urls

    def add_view(
        self,
        request: HttpRequest,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Override add view to redirect to selection page."""
        # If accessing /add/ directly, redirect to selection page
        if not form_url and "user_type" not in request.GET:
            return HttpResponseRedirect(
                reverse("admin:users_customuser_select"),
            )

        user_type = request.GET.get("user_type")
        # Every other value gives the form for a superuser.
        if user_type not in {"regular", "staff"} and not self._is_superuser(request):
            raise PermissionDenied

        # Handle POST data for superusers
        if request.method == "POST" and user_type == "super":
            post_data = request.POST.copy()
            post_data["is_superuser"] = "on"
            request.POST = post_data  # type: ignore[assignment]

        return super().add_view(request, form_url, extra_context)

    def get_form(  # type: ignore[override]
        self,
        request: HttpRequest,
        obj: CustomUser | None = None,
        change: bool = False,  # noqa: FBT001, FBT002
        **kwargs: Any,
    ) -> type[ModelForm[CustomUser]]:
        """Return the appropriate form class based on user type."""
        if obj is None:
            # Creating a new user: pick the form based on the query parameter
            match request.GET.get("user_type"):
                case "regular":
                    kwargs["form"] = RegularUserCreationForm
                case "staff":
                    kwargs["form"] = StaffUserCreationForm
                case _:
                    kwargs["form"] = SuperUserCreationForm
        return super().get_form(request, obj, change=change, **kwargs)

    def select_user_type(self, request: HttpRequest) -> HttpResponse:
        """Display user type selection page."""
        # ``admin_view`` lets in anyone who may open the admin, talk editors included.
        if not self.has_add_permission(request):
            raise PermissionDenied
        context = self.admin_site.each_context(request)
        context["title"] = _("Select user type")
        context["superuser_url"] = f"{reverse('admin:users_customuser_add')}?user_type=super"
        context["regularuser_url"] = f"{reverse('admin:users_customuser_add')}?user_type=regular"
        context["can_add_superuser"] = self._is_superuser(request)
        context["staffuser_url"] = f"{reverse('admin:users_customuser_add')}?user_type=staff"

        return render(request, "admin/users/customuser/add_selection.html", context)

    def add_regular_user(self, _: HttpRequest) -> HttpResponseRedirect:
        """Redirect to add view with regular user type."""
        return HttpResponseRedirect(
            f"{reverse('admin:users_customuser_add')}?user_type=regular",
        )

    def add_staff_user(self, _: HttpRequest) -> HttpResponseRedirect:
        """Redirect to add view with staff user type."""
        return HttpResponseRedirect(
            f"{reverse('admin:users_customuser_add')}?user_type=staff",
        )

    def add_superuser(self, _: HttpRequest) -> HttpResponseRedirect:
        """Redirect to add view with superuser type."""
        return HttpResponseRedirect(
            f"{reverse('admin:users_customuser_add')}?user_type=super",
        )

    def get_queryset(self, request: HttpRequest) -> QuerySet[CustomUser]:
        """Optimize query by prefetching relations used in the changelist."""
        queryset = super().get_queryset(request)
        # ``events`` is hit per-row by the ``event_names`` column. Without the prefetch
        # the changelist runs one query per user.
        return queryset.prefetch_related(
            "emailaddress_set",
            "groups",
            "events",
            *RIGHT_RELATIONS.values(),
            Prefetch(
                "tickets",
                queryset=Ticket.objects.select_related("event").order_by("ticket_id"),
            ),
        )

    @admin.display(description=_("Full Name"))
    def full_name(self, obj: CustomUser) -> str:
        """Display the user's full name."""
        return f"{obj.first_name} {obj.last_name}".strip() or "-"

    @admin.display(description=_("Tickets"))
    def ticket_ids(self, obj: CustomUser) -> str:
        """Display ticket IDs assigned to the user."""
        ticket_ids = sorted(ticket.ticket_id for ticket in obj.tickets.all())
        return ", ".join(ticket_ids) if ticket_ids else "-"

    @admin.display(description=_("Events"))
    def event_names(self, obj: CustomUser) -> str:
        """
        Display the events the user has access to.

        Reads from the prefetched ``events`` cache to keep the changelist O(1) per row.
        """
        names = sorted(e.name for e in obj.events.all())
        return ", ".join(names) if names else "-"

    @admin.display(description=_("Team"))
    def event_rights(self, obj: CustomUser) -> str:
        """
        Display what the user may do at which event, from the prefetched relations.

        Being staff used to show as "Staff status", which has nothing to do with it.
        """
        by_event: dict[str, list[str]] = {}
        for right, relation in RIGHT_RELATIONS.items():
            for event in getattr(obj, relation).all():
                by_event.setdefault(event.name, []).append(str(EventRight(right).label))
        return "; ".join(f"{name}: {', '.join(by_event[name])}" for name in sorted(by_event)) or "-"

    @admin.display(boolean=True, description=_("Email Verified"))
    def email_verified(self, obj: CustomUser) -> bool:
        """
        Return True when the user has at least one verified email address.

        The list view prefetches ``emailaddress_set``; walk the cache instead of re-querying so the
        column does not add a query per row.
        """
        return any(ea.verified for ea in obj.emailaddress_set.all())

    @admin.display(description=_("Joined"), ordering="-date_joined")
    def date_joined_display(self, obj: CustomUser) -> str:
        """Format date joined for better readability."""
        return timezone.localtime(obj.date_joined).strftime("%Y-%m-%d %H:%M")

    @admin.display(description=_("Last Login"), ordering="-last_login")
    def last_login_display(self, obj: CustomUser) -> StrOrPromise:
        """Format last login date for better readability."""
        if obj.last_login:
            return timezone.localtime(obj.last_login).strftime("%Y-%m-%d %H:%M")
        return _("Never")

    def get_fieldsets(
        self,
        request: HttpRequest,
        obj: Any | None = None,
    ) -> Any:
        """Use different fieldsets for regular users vs superusers."""
        if not obj:
            # Creating a new user: pick the fieldsets based on the query parameter
            match request.GET.get("user_type"):
                case "regular":
                    return self.regular_user_add_fieldsets
                case "staff":
                    return self.staff_user_add_fieldsets
                case _:
                    return self.superuser_add_fieldsets

        # For existing users, use appropriate fieldset based on type
        if obj.is_superuser:
            return self.fieldsets
        return self.regular_user_fieldsets

    @admin.action(
        description=_("Mark this user's emails as verified"),
        description_plural=_("Mark selected users' emails as verified"),
        location=LIST_AND_FORM,
        permissions=["change"],
    )
    def verify_email(self, request: HttpRequest, queryset: QuerySet[CustomUser]) -> None:
        """Mark selected user emails as verified in one UPDATE, falling back per row on conflict."""
        queryset = self._changeable(request, queryset)
        unverified = EmailAddress.objects.filter(user__in=queryset, verified=False)
        # Read before the update, which empties the queryset.
        addresses = list(unverified.select_related("user"))
        verified = addresses
        verified_count = 0
        skipped_count = 0
        try:
            with transaction.atomic():
                verified_count = unverified.update(verified=True)
        except IntegrityError:
            verified = []
            for address in addresses:
                try:
                    with transaction.atomic():
                        address.verified = True
                        address.save(update_fields=["verified"])
                except IntegrityError:
                    skipped_count += 1
                else:
                    verified_count += 1
                    verified.append(address)

        if verified_count:
            owners = list({address.user_id: address.user for address in verified}.values())
            log_changes(request, owners, "Email addresses marked as verified by an admin action.")
            messages.success(
                request,
                _("Successfully verified %(count)d email addresses.") % {"count": verified_count},
            )
        if skipped_count:
            messages.warning(
                request,
                _(
                    "Skipped %(count)d email address(es) already verified on another account.",
                )
                % {"count": skipped_count},
            )
        if not verified_count and not skipped_count:
            messages.info(request, _("No unverified email addresses found."))

    @staticmethod
    def _changeable(request: HttpRequest, queryset: QuerySet[CustomUser]) -> QuerySet[CustomUser]:
        """
        Leave out the accounts this person may not change.

        Django asks for the permission once per action, not per account, so
        ``has_change_permission`` never sees which accounts were selected.
        """
        if CustomUserAdmin._is_superuser(request):
            return queryset
        return queryset.filter(is_superuser=False)

    def _set_active(
        self,
        request: HttpRequest,
        queryset: QuerySet[CustomUser],
        *,
        active: bool,
    ) -> int:
        """Switch the accounts on or off, and record each change in the admin history."""
        with transaction.atomic():
            users = list(self._changeable(request, queryset).filter(is_active=not active))
            CustomUser.objects.filter(pk__in=[user.pk for user in users]).update(is_active=active)
            state = "Activated" if active else "Deactivated"
            log_changes(request, users, f"{state} by an admin action.")
        return len(users)

    @admin.action(description=_("Activate selected users"), permissions=["change"])
    def activate_users(self, request: HttpRequest, queryset: QuerySet[CustomUser]) -> None:
        """Activate selected users."""
        count = self._set_active(request, queryset, active=True)
        if count:
            messages.success(
                request,
                _("Successfully activated %(count)d users.") % {"count": count},
            )
        else:
            messages.info(request, _("All selected users were already active."))

    @admin.action(description=_("Deactivate selected users"), permissions=["change"])
    def deactivate_users(
        self,
        request: HttpRequest,
        queryset: QuerySet[CustomUser],
    ) -> None:
        """Deactivate selected users."""
        # Don't allow deactivating your own account
        if request.user.pk in queryset.values_list("pk", flat=True):
            messages.error(request, _("You cannot deactivate your own account."))
            return

        count = self._set_active(request, queryset, active=False)
        if count:
            messages.success(
                request,
                _("Successfully deactivated %(count)d users.") % {"count": count},
            )
        else:
            messages.info(request, _("All selected users were already inactive."))

    def save_related(
        self,
        request: HttpRequest,
        form: Any,
        formsets: Any,
        change: bool,  # noqa: FBT001
    ) -> None:
        """
        Make every event the user has rights at one of the user's events too.

        A right at an event only helps if the user can open it. A hidden event lists its talks to
        members only, so a moderator without membership would moderate a Q&A they cannot reach.
        Adding the membership here means the admin picks the event once, not in two widgets.
        """
        super().save_related(request, form, formsets, change)
        user: CustomUser = form.instance
        missing = Event.objects.filter(user.own_events_q()).exclude(users=user)
        if missing:
            user.events.add(*missing)
            messages.info(
                request,
                _("Added to the user's events, because the team needs access: %(events)s.")
                % {"events": ", ".join(sorted(event.name for event in missing))},
            )

    def save_model(self, request: HttpRequest, obj: CustomUser, form: Any, change: bool) -> None:  # noqa: FBT001
        """Save user and handle email verification and password logic."""
        creating_new_user = not change

        # Double-check that non-superusers don't have usable passwords
        if not obj.is_superuser and obj.has_usable_password():
            obj.set_unusable_password()
            messages.info(request, _("Password removed as user is not a superuser."))

        # An admin flag decided on here no longer comes from a Discord role, so it stays.
        if change and form is not None:
            obj.discord_admin_flags = [
                flag for flag in obj.discord_admin_flags if flag not in form.changed_data
            ]

        super().save_model(request, obj, form, change)

        # Create verified email address for new users, or keep EmailAddress in sync on email edit.
        if creating_new_user:
            EmailAddress.objects.get_or_create(
                user=obj,
                email=obj.email,
                defaults={"primary": True, "verified": True},
            )
        elif form is not None and "email" in form.changed_data:
            self._sync_primary_email_address(request, obj, form.initial.get("email") or "")

    @staticmethod
    def _sync_primary_email_address(
        request: HttpRequest,
        user: CustomUser,
        replaced: str,
    ) -> None:
        """
        Keep allauth's primary EmailAddress aligned when an admin edits ``user.email``.

        The *replaced* address goes. An admin edits it because it was wrong or belongs to somebody
        else, and a verified address that stays behind can still log in to the account.
        """
        if not user.email:
            return
        try:
            kept = promote_primary_email(user, user.email, sync_user_email=False)
            # Compared here and not with iexact: PostgreSQL would also delete a look-alike.
            others = EmailAddress.objects.filter(user=user).exclude(pk=kept.pk)
            old = [row.pk for row in others if is_same_address(row.email, replaced)]
            EmailAddress.objects.filter(pk__in=old).delete()
        except IntegrityError:
            messages.warning(
                request,
                _(
                    "The user's email was saved, but its allauth EmailAddress could not be "
                    "verified because another account already owns it.",
                ),
            )


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin[Ticket]):
    """Admin configuration for the Ticket model."""

    list_display = ("ticket_id", "user", "event", "created_at")
    list_filter = ("event",)
    search_fields = ("ticket_id", "user__email")
    readonly_fields: ClassVar[list[str]] = ["created_at"]
    # The ``user`` and ``event`` columns dereference related rows;
    # without this the changelist runs an extra SELECT per row.
    list_select_related = ("user", "event")
    autocomplete_fields: ClassVar[tuple[str, ...]] = ("user", "event")
    list_per_page = 25
