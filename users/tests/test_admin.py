"""Tests for users.admin covering admin views & actions."""

# ruff: noqa: PLC0415, PLR2004

from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.admin.models import LogEntry
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Permission
from django.test import RequestFactory
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from users.admin import CustomUserAdmin, EmailVerificationListFilter, TicketInline
from users.models import CustomUser, Ticket


if TYPE_CHECKING:
    from django.test.client import Client


site = AdminSite()
ADMIN_LOGIN_SECRET = "admin" + "123!"
SUPERUSER_FORM_SECRET = "securePass" + "456!"


@pytest.fixture
def rf() -> RequestFactory:
    """Return a Django RequestFactory for building test requests."""
    return RequestFactory()


@pytest.fixture
def superuser() -> CustomUser:
    """Return a superuser required to access admin views."""
    return CustomUser.objects.create_superuser(
        email="superadmin@example.com",
        password=ADMIN_LOGIN_SECRET,
    )


# ---------------------------------------------------------------------------
# EmailVerificationListFilter
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestEmailVerificationListFilter:
    """Verify the email verification list filter lookups and queryset filtering."""

    def test_lookups(self, rf: RequestFactory) -> None:
        """Return two choices: verified=yes and verified=no."""
        admin = CustomUserAdmin(CustomUser, site)
        request = rf.get("/")
        f = EmailVerificationListFilter(request, {}, CustomUser, admin)
        lookups = f.lookups(request, admin)
        assert len(lookups) == 2

    def test_filter_verified(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """List only users whose email is verified when filtering by verified=yes."""
        user = baker.make(CustomUser, email="verified@example.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        from django.test import Client as DjangoClient

        c = DjangoClient()
        c.force_login(superuser)
        url = reverse("admin:users_customuser_changelist") + "?verified=yes"
        response = c.get(url)
        assert response.status_code == HTTPStatus.OK

    def test_filter_not_verified(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """List only users whose email is not verified when filtering by verified=no."""
        user = baker.make(CustomUser, email="unverified@example.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=False, primary=True)
        from django.test import Client as DjangoClient

        c = DjangoClient()
        c.force_login(superuser)
        url = reverse("admin:users_customuser_changelist") + "?verified=no"
        response = c.get(url)
        assert response.status_code == HTTPStatus.OK

    def test_filter_no_value(self, rf: RequestFactory) -> None:
        """Return all users when no verification filter value is selected."""
        admin = CustomUserAdmin(CustomUser, site)
        request = rf.get("/")
        f = EmailVerificationListFilter(request, {}, CustomUser, admin)
        qs = f.queryset(request, CustomUser.objects.all())
        # Should return all users
        assert qs.count() == CustomUser.objects.count()

    @staticmethod
    def _filtered(rf: RequestFactory, value: str) -> set[str]:
        """Return the emails the filter keeps for the given lookup value."""
        admin = CustomUserAdmin(CustomUser, site)
        request = rf.get("/")
        f = EmailVerificationListFilter(request, {"verified": [value]}, CustomUser, admin)
        return set(f.queryset(request, CustomUser.objects.all()).values_list("email", flat=True))

    def test_verified_lists_a_multi_address_user_once(self, rf: RequestFactory) -> None:
        """Count an account once however many verified addresses it holds."""
        user = baker.make(CustomUser, email="two@example.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        EmailAddress.objects.create(user=user, email="alt@example.com", verified=True)

        admin = CustomUserAdmin(CustomUser, site)
        request = rf.get("/")
        f = EmailVerificationListFilter(request, {"verified": ["yes"]}, CustomUser, admin)
        rows = list(f.queryset(request, CustomUser.objects.all()).values_list("pk", flat=True))

        assert rows == [user.pk]

    def test_not_verified_excludes_a_partly_verified_user(self, rf: RequestFactory) -> None:
        """Treat an account with one verified address as verified, whatever else it has."""
        user = baker.make(CustomUser, email="mixed@example.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        EmailAddress.objects.create(user=user, email="pending@example.com", verified=False)

        assert self._filtered(rf, "yes") == {"mixed@example.com"}
        assert self._filtered(rf, "no") == set()

    def test_not_verified_includes_a_user_with_no_address(self, rf: RequestFactory) -> None:
        """Surface accounts that have no email address at all, which is the point of the filter."""
        baker.make(CustomUser, email="noaddress@example.com")

        assert self._filtered(rf, "no") == {"noaddress@example.com"}
        assert self._filtered(rf, "yes") == set()


# ---------------------------------------------------------------------------
# CustomUserAdmin display methods
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestCustomUserAdminDisplayMethods:
    """Verify CustomUserAdmin display helpers for name, email, and dates."""

    def test_full_name(self) -> None:
        """Return the user's full name as 'first last'."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, first_name="Jane", last_name="Doe")
        assert admin.full_name(user) == "Jane Doe"

    def test_full_name_empty(self) -> None:
        """Return a dash placeholder when both first and last name are empty."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, first_name="", last_name="")
        assert admin.full_name(user) == "-"

    def test_event_rights(self) -> None:
        """The list says what someone may do where, which "Staff status" never did."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, email="team@example.com")
        assert admin.event_rights(user) == "-"
        first, second = baker.make(Event, name="A Conf"), baker.make(Event, name="B Conf")
        user.staff_events.add(first, second)
        user.moderated_events.add(first)

        assert admin.event_rights(user) == (
            "A Conf: Volunteer, Moderate the Q&A; B Conf: Volunteer"
        )

    def test_ticket_ids(self) -> None:
        """Return a comma-separated list of ticket IDs for the user."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser)
        first_event: Event = baker.make(Event)
        second_event: Event = baker.make(Event)
        baker.make(Ticket, user=user, event=second_event, ticket_id="B-200")
        baker.make(Ticket, user=user, event=first_event, ticket_id="A-100")

        user = CustomUser.objects.prefetch_related("tickets").get(pk=user.pk)

        assert admin.ticket_ids(user) == "A-100, B-200"

    def test_ticket_ids_empty(self) -> None:
        """Return a dash placeholder when the user has no tickets."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser)
        user = CustomUser.objects.prefetch_related("tickets").get(pk=user.pk)

        assert admin.ticket_ids(user) == "-"

    def test_email_verified_true(self) -> None:
        """Return True when the user has a verified EmailAddress."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, email="ev@example.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        # Prefetch for the admin
        user = CustomUser.objects.prefetch_related("emailaddress_set").get(pk=user.pk)
        assert admin.email_verified(user) is True

    def test_email_verified_false(self) -> None:
        """Return False when the user's EmailAddress is not verified."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, email="nv@example.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=False, primary=True)
        user = CustomUser.objects.prefetch_related("emailaddress_set").get(pk=user.pk)
        assert admin.email_verified(user) is False

    def test_email_verified_no_email(self) -> None:
        """Return False when the user has no EmailAddress record at all."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, email="noea@example.com")
        user = CustomUser.objects.prefetch_related("emailaddress_set").get(pk=user.pk)
        assert admin.email_verified(user) is False

    def test_email_verified_picks_any_verified_address(self) -> None:
        """Return True when any of the user's emails is verified, not just first()."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, email="multi@example.com")
        # An unverified address that may sort first in arbitrary first() order...
        EmailAddress.objects.create(
            user=user,
            email="aaa-unverified@example.com",
            verified=False,
            primary=False,
        )
        # ...and a verified primary one.
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        user = CustomUser.objects.prefetch_related("emailaddress_set").get(pk=user.pk)
        assert admin.email_verified(user) is True

    def test_date_joined_display(self) -> None:
        """Format the date_joined field as a human-readable string."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser)
        result = admin.date_joined_display(user)
        assert "-" in result  # date format

    def test_times_are_shown_in_the_site_time_zone(self, settings: Any) -> None:
        """Stored in UTC, shown in TIME_ZONE: 10:30 UTC in June is 12:30 in Berlin."""
        settings.TIME_ZONE = "Europe/Berlin"
        admin = CustomUserAdmin(CustomUser, site)
        moment = datetime(2026, 6, 1, 10, 30, tzinfo=UTC)
        user = baker.make(CustomUser, date_joined=moment, last_login=moment)

        assert admin.date_joined_display(user) == "2026-06-01 12:30"
        assert admin.last_login_display(user) == "2026-06-01 12:30"

    def test_last_login_display_never(self) -> None:
        """Display 'Never' when the user has not logged in before."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, last_login=None)
        result = str(admin.last_login_display(user))
        assert result == "Never"

    def test_last_login_display_with_date(self) -> None:
        """Format the last_login as a date string when the user has logged in."""
        from django.utils import timezone

        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, last_login=timezone.now())
        result = admin.last_login_display(user)
        assert "-" in result


# ---------------------------------------------------------------------------
# CustomUserAdmin actions
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestCustomUserAdminActions:
    """Verify CustomUserAdmin bulk actions: verify email, activate, deactivate."""

    def _make_request(self, rf: RequestFactory, user: CustomUser) -> object:
        request = rf.post("/")
        request.user = user
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]
        return request

    def test_verify_email(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Mark an unverified email as verified via the admin action."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, email="toverify@example.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=False, primary=True)
        request = self._make_request(rf, superuser)
        admin.verify_email(request, CustomUser.objects.filter(pk=user.pk))  # type: ignore[arg-type]
        assert EmailAddress.objects.get(user=user).verified is True

    def test_verify_email_already_verified(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Do nothing when the email is already verified."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, email="alreadyv@example.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        request = self._make_request(rf, superuser)
        admin.verify_email(request, CustomUser.objects.filter(pk=user.pk))  # type: ignore[arg-type]

    def test_verify_email_bulk_uses_single_update(
        self,
        rf: RequestFactory,
        superuser: CustomUser,
    ) -> None:
        """Verifying many users must execute one UPDATE, not one per user."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        admin = CustomUserAdmin(CustomUser, site)
        users = []
        for i in range(5):
            u = baker.make(CustomUser, email=f"bulk-verify-{i}@example.com")
            EmailAddress.objects.create(user=u, email=u.email, verified=False, primary=True)
            users.append(u)

        request = self._make_request(rf, superuser)
        qs = CustomUser.objects.filter(pk__in=[u.pk for u in users])
        with CaptureQueriesContext(connection) as ctx:
            admin.verify_email(request, qs)  # type: ignore[arg-type]

        updates = [q for q in ctx.captured_queries if q["sql"].startswith("UPDATE")]
        assert len(updates) == 1, updates
        assert EmailAddress.objects.filter(verified=False).count() == 0

    def test_activate_users(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Set is_active=True on selected inactive users."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, is_active=False)
        request = self._make_request(rf, superuser)
        admin.activate_users(request, CustomUser.objects.filter(pk=user.pk))  # type: ignore[arg-type]
        user.refresh_from_db()
        assert user.is_active is True

    def test_activate_already_active(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Do nothing when the user is already active."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, is_active=True)
        request = self._make_request(rf, superuser)
        admin.activate_users(request, CustomUser.objects.filter(pk=user.pk))  # type: ignore[arg-type]

    def test_deactivate_users(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Set is_active=False on selected active users."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, is_active=True)
        request = self._make_request(rf, superuser)
        admin.deactivate_users(request, CustomUser.objects.filter(pk=user.pk))  # type: ignore[arg-type]
        user.refresh_from_db()
        assert user.is_active is False

    def test_deactivate_self_prevented(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Prevent the admin from deactivating their own account."""
        admin = CustomUserAdmin(CustomUser, site)
        request = self._make_request(rf, superuser)
        admin.deactivate_users(request, CustomUser.objects.filter(pk=superuser.pk))  # type: ignore[arg-type]
        superuser.refresh_from_db()
        assert superuser.is_active is True  # Should not deactivate own account

    def test_deactivate_already_inactive(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Do nothing when the user is already inactive."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, is_active=False)
        request = self._make_request(rf, superuser)
        admin.deactivate_users(request, CustomUser.objects.filter(pk=user.pk))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# CustomUserAdmin fieldsets & views
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestCustomUserAdminViews:
    """Verify CustomUserAdmin fieldsets, save logic, and custom add/select views."""

    def test_ticket_inline_is_editable(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Allow adding and editing tickets directly from the user change page."""
        inline = TicketInline(CustomUser, site)
        request = rf.get("/")
        request.user = superuser
        user = baker.make(CustomUser)

        assert inline.get_readonly_fields(request) == ["created_at"]
        assert inline.has_add_permission(request, user) is True

    def test_get_fieldsets_new_user(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Return the add-user fieldsets when creating a new user (obj=None)."""
        admin = CustomUserAdmin(CustomUser, site)
        request = rf.get("/")
        request.user = superuser
        fieldsets = admin.get_fieldsets(request, obj=None)
        assert fieldsets is not None

    def test_get_fieldsets_existing_superuser(
        self,
        rf: RequestFactory,
        superuser: CustomUser,
    ) -> None:
        """Return the full fieldsets when editing an existing superuser."""
        admin = CustomUserAdmin(CustomUser, site)
        request = rf.get("/")
        request.user = superuser
        fieldsets = admin.get_fieldsets(request, obj=superuser)
        # Should use full fieldsets for superuser
        assert fieldsets == admin.fieldsets

    def test_get_fieldsets_existing_regular_user(
        self,
        rf: RequestFactory,
        superuser: CustomUser,
    ) -> None:
        """Return the limited regular_user_fieldsets for non-superuser editing."""
        admin = CustomUserAdmin(CustomUser, site)
        request = rf.get("/")
        request.user = superuser
        regular = baker.make(CustomUser, is_superuser=False)
        fieldsets = admin.get_fieldsets(request, obj=regular)
        assert fieldsets == admin.regular_user_fieldsets

    def test_save_model_new_user(self, rf: RequestFactory, superuser: CustomUser) -> None:
        """Create an EmailAddress when saving a new user for the first time."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, email="newuser@example.com", is_superuser=False)
        request = rf.post("/")
        request.user = superuser
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]
        admin.save_model(request, user, form=None, change=False)
        assert EmailAddress.objects.filter(user=user, email=user.email).exists()

    def test_save_model_removes_password_for_non_superuser(
        self,
        rf: RequestFactory,
        superuser: CustomUser,
    ) -> None:
        """Set an unusable password for non-superusers on save to enforce passwordless login."""
        admin = CustomUserAdmin(CustomUser, site)
        user = baker.make(CustomUser, is_superuser=False)
        user.set_password("temp-test-password")
        request = rf.post("/")
        request.user = superuser
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]
        admin.save_model(request, user, form=None, change=True)
        user.refresh_from_db()
        assert not user.has_usable_password()

    def test_add_view_redirects_to_select(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """Redirect to the user type selection page instead of showing the add form."""
        client.force_login(superuser)
        url = reverse("admin:users_customuser_add")
        response = client.get(url)
        assert response.status_code == HTTPStatus.FOUND
        assert "select" in response.headers["Location"]

    def test_select_user_type_view(self, client: Client, superuser: CustomUser) -> None:
        """Display the user type selection page with regular and superuser options."""
        client.force_login(superuser)
        url = reverse("admin:users_customuser_select")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK

    def test_add_regular_user_redirects(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """Redirect to the add form with user_type=regular query parameter."""
        client.force_login(superuser)
        url = reverse("admin:users_customuser_add_regularuser")
        response = client.get(url)
        assert response.status_code == HTTPStatus.FOUND
        assert "user_type=regular" in response.headers["Location"]

    def test_add_superuser_redirects(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """Redirect to the add form with user_type=super query parameter."""
        client.force_login(superuser)
        url = reverse("admin:users_customuser_add_superuser")
        response = client.get(url)
        assert response.status_code == HTTPStatus.FOUND
        assert "user_type=super" in response.headers["Location"]

    def test_add_view_with_regular_user_type(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """Show the regular user creation form when user_type=regular is specified."""
        client.force_login(superuser)
        url = reverse("admin:users_customuser_add") + "?user_type=regular"
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK

    def test_add_view_with_super_user_type(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """Show the superuser creation form when user_type=super is specified."""
        client.force_login(superuser)
        url = reverse("admin:users_customuser_add") + "?user_type=super"
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK

    def test_select_user_type_offers_staff(self, client: Client, superuser: CustomUser) -> None:
        """Offer a separate staff option so staff are not confused with superusers."""
        client.force_login(superuser)
        response = client.get(reverse("admin:users_customuser_select"))
        assert "user_type=staff" in response.content.decode()

    def test_add_staff_user_redirects(self, client: Client, superuser: CustomUser) -> None:
        """Redirect to the add form with user_type=staff query parameter."""
        client.force_login(superuser)
        response = client.get(reverse("admin:users_customuser_add_staffuser"))
        assert response.status_code == HTTPStatus.FOUND
        assert "user_type=staff" in response.headers["Location"]

    def test_add_view_post_staff_user(self, client: Client, superuser: CustomUser) -> None:
        """Create passwordless event staff, not a superuser, staff for and member of the events."""
        event = baker.make(Event)
        client.force_login(superuser)
        url = reverse("admin:users_customuser_add") + "?user_type=staff"
        data = {
            "email": "newchair@example.com",
            "is_active": "on",
            "staff_events": [event.pk],
            "is_superuser": "on",
            # Inline management forms the add view expects
            "emailaddress_set-TOTAL_FORMS": "0",
            "emailaddress_set-INITIAL_FORMS": "0",
            "tickets-TOTAL_FORMS": "0",
            "tickets-INITIAL_FORMS": "0",
            "event_access_grants-TOTAL_FORMS": "0",
            "event_access_grants-INITIAL_FORMS": "0",
        }
        response = client.post(url, data)
        assert response.status_code == HTTPStatus.FOUND
        user = CustomUser.objects.get(email="newchair@example.com")
        assert user.is_staff is False
        assert user.is_superuser is False
        assert not user.has_usable_password()
        assert list(user.staff_events.all()) == [event]
        assert list(user.events.all()) == [event]

    @staticmethod
    def _change_form_data(user: CustomUser, **overrides: Any) -> dict[str, Any]:
        """Return the POST body the change view needs to save *user* with nothing else edited."""
        return {
            "email": user.email,
            "is_active": "on",
            # Inline management forms the change view expects
            "emailaddress_set-TOTAL_FORMS": "0",
            "emailaddress_set-INITIAL_FORMS": "0",
            "tickets-TOTAL_FORMS": "0",
            "tickets-INITIAL_FORMS": "0",
            "event_access_grants-TOTAL_FORMS": "0",
            "event_access_grants-INITIAL_FORMS": "0",
            **overrides,
        }

    def test_change_view_makes_event_staff_a_member(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """
        Picking a staff event also grants access to it, and the admin is told so.

        Staff for a hidden event who is not a member could not open the Q&A they moderate.
        """
        event = baker.make(Event, name="PyCon")
        user = baker.make(CustomUser, email="eventstaff@example.com")
        client.force_login(superuser)
        url = reverse("admin:users_customuser_change", args=[user.pk])

        response = client.post(
            url,
            self._change_form_data(user, staff_events=[event.pk]),
            follow=True,
        )

        assert response.status_code == HTTPStatus.OK
        assert list(user.staff_events.all()) == [event]
        assert list(user.events.all()) == [event]
        assert user.is_staff is False
        assert any("PyCon" in str(message) for message in response.context["messages"])

    @pytest.mark.parametrize("right", ["moderated_events", "edited_events", "managed_events"])
    def test_every_right_comes_with_the_membership(
        self, client: Client, superuser: CustomUser, right: str
    ) -> None:
        """Without it, no code is sent to them for an event that needs a ticket."""
        event = baker.make(Event, name="PyCon")
        user = baker.make(CustomUser, email="team@example.com")
        client.force_login(superuser)
        url = reverse("admin:users_customuser_change", args=[user.pk])

        client.post(url, self._change_form_data(user, **{right: [event.pk]}))

        assert list(getattr(user, right).all()) == [event]
        assert list(user.events.all()) == [event]

    def test_change_view_is_quiet_when_staff_are_already_members(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """No membership is added, and no message shown, when there is nothing to fix."""
        event = baker.make(Event, name="PyCon")
        user = baker.make(CustomUser, email="eventstaff@example.com")
        client.force_login(superuser)
        url = reverse("admin:users_customuser_change", args=[user.pk])

        response = client.post(
            url,
            self._change_form_data(user, events=[event.pk], staff_events=[event.pk]),
            follow=True,
        )

        assert list(user.events.all()) == [event]
        assert not any("PyCon" in str(message) for message in response.context["messages"])

    def test_add_view_post_super_user(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """POST to create superuser sets is_superuser=on in POST data."""
        client.force_login(superuser)
        url = reverse("admin:users_customuser_add") + "?user_type=super"
        data = {
            "email": "newsuperadmin@example.com",
            "password1": SUPERUSER_FORM_SECRET,
            "password2": SUPERUSER_FORM_SECRET,
            "is_active": "on",
            "is_staff": "on",
        }
        for inline in ("emailaddress_set", "tickets", "event_access_grants"):
            data |= {f"{inline}-TOTAL_FORMS": "0", f"{inline}-INITIAL_FORMS": "0"}
        response = client.post(url, data)
        assert response.status_code == HTTPStatus.FOUND, response.context["errors"]
        created = CustomUser.objects.get(email="newsuperadmin@example.com")
        assert created.is_superuser
        assert created.check_password(SUPERUSER_FORM_SECRET)

    def test_changelist_uses_queryset(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """Prefetch email addresses in the changelist queryset for efficient display."""
        client.force_login(superuser)
        url = reverse("admin:users_customuser_changelist")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK

    def test_changelist_displays_ticket_ids(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """Show ticket IDs in the user changelist."""
        client.force_login(superuser)
        user = baker.make(CustomUser, email="ticket-holder@example.com")
        event: Event = baker.make(Event)
        baker.make(Ticket, user=user, event=event, ticket_id="TEST-42")

        url = reverse("admin:users_customuser_changelist")
        response = client.get(url)

        assert response.status_code == HTTPStatus.OK
        assert "TEST-42" in response.content.decode()

    def test_changelist_does_not_n_plus_one_on_events(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """``events`` column must read from the prefetch cache, not query per row."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client.force_login(superuser)
        event_a = baker.make(Event, name="Event A", slug="evt-a")
        event_b = baker.make(Event, name="Event B", slug="evt-b")
        for i in range(5):
            u = baker.make(CustomUser, email=f"changelist-{i}@example.com")
            u.events.add(event_a, event_b)

        url = reverse("admin:users_customuser_changelist")
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        # An N+1 on five users would mean five row-level queries against events_event
        # in addition to the prefetch and the branding context processor's lookups.
        # Allow a generous constant budget (prefetch + context processor + admin helpers)
        # while catching linear scaling. Double the users to confirm no linear growth.
        event_queries = [q for q in ctx.captured_queries if '"events_event"' in q["sql"]]
        n_queries_with_5 = len(event_queries)

        # Now test with 10 users: the query count should NOT grow proportionally
        for i in range(5, 10):
            u = baker.make(CustomUser, email=f"changelist-{i}@example.com")
            u.events.add(event_a, event_b)

        with CaptureQueriesContext(connection) as ctx2:
            response2 = client.get(url)
        assert response2.status_code == HTTPStatus.OK
        event_queries_2 = [q for q in ctx2.captured_queries if '"events_event"' in q["sql"]]
        n_queries_with_10 = len(event_queries_2)

        # With proper prefetching, doubling users should NOT double event queries.
        # Allow at most 2 extra queries (not 5 extra = N+1).
        assert n_queries_with_10 <= n_queries_with_5 + 2, (
            f"Event queries scaled from {n_queries_with_5} to {n_queries_with_10} "
            f"when users doubled - likely N+1"
        )

    def test_save_model_syncs_primary_email_on_edit(
        self,
        rf: RequestFactory,
        superuser: CustomUser,
    ) -> None:
        """Changing user.email in admin promotes a matching verified EmailAddress."""
        from types import SimpleNamespace

        from django.contrib.messages.storage.fallback import FallbackStorage

        user = baker.make(CustomUser, email="old@example.com")
        old_ea = EmailAddress.objects.create(
            user=user,
            email="old@example.com",
            verified=True,
            primary=True,
        )
        user.email = "new@example.com"
        request = rf.post("/")
        request.user = superuser
        request.session = "session"  # type: ignore[assignment]
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]

        admin = CustomUserAdmin(CustomUser, site)
        form = SimpleNamespace(changed_data=["email"], initial={"email": "old@example.com"})
        kept = EmailAddress.objects.create(user=user, email="ticket@example.com", verified=True)
        admin.save_model(request, user, form=form, change=True)

        # The corrected address may belong to somebody else, who could otherwise still log in.
        assert not EmailAddress.objects.filter(pk=old_ea.pk).exists()
        assert CustomUser.objects.for_login_email("old@example.com") is None
        assert EmailAddress.objects.filter(pk=kept.pk).exists()
        new_ea = EmailAddress.objects.get(user=user, email="new@example.com")
        assert new_ea.primary is True
        assert new_ea.verified is True


@pytest.mark.django_db
class TestHelpdeskAccount:
    """Staff who may change users, but are no superusers themselves."""

    CHANGELIST = "admin:users_customuser_changelist"

    @pytest.fixture
    def clerk(self) -> CustomUser:
        """Return a staff account with every right on users and nothing else."""
        clerk = CustomUser.objects.create_user(email="clerk@example.com", is_staff=True)
        rights = Permission.objects.filter(content_type__app_label="users")
        clerk.user_permissions.set(rights.filter(codename__endswith="_customuser"))
        return clerk

    def test_cannot_make_itself_a_superuser(self, client: Client, clerk: CustomUser) -> None:
        """The fields that hand out admin rights can be read, not changed."""
        client.force_login(clerk)
        own = client.get(reverse("admin:users_customuser_change", args=[clerk.pk]))
        fields = own.context["adminform"].form.fields
        assert "first_name" in fields
        assert not {"is_superuser", "is_staff", "groups", "user_permissions"} & set(fields)

    def test_cannot_touch_a_superuser(
        self, client: Client, clerk: CustomUser, superuser: CustomUser
    ) -> None:
        """Neither the password nor the account itself."""
        client.force_login(clerk)
        password = client.get(reverse("admin:auth_user_password_change", args=[superuser.pk]))
        delete = client.post(
            reverse("admin:users_customuser_delete", args=[superuser.pk]), {"post": "yes"}
        )
        assert password.status_code == HTTPStatus.FORBIDDEN
        assert delete.status_code == HTTPStatus.FORBIDDEN

    def test_cannot_create_a_superuser(self, client: Client, clerk: CustomUser) -> None:
        """The other two kinds of account are fine."""
        client.force_login(clerk)
        add = reverse("admin:users_customuser_add")
        assert client.get(f"{add}?user_type=super").status_code == HTTPStatus.FORBIDDEN
        assert client.get(f"{add}?user_type=other").status_code == HTTPStatus.FORBIDDEN
        assert client.get(f"{add}?user_type=regular").status_code == HTTPStatus.OK
        choice = client.get(reverse("admin:users_customuser_select"))
        assert "user_type=super" not in choice.content.decode()

    def test_actions_skip_superusers(
        self, client: Client, clerk: CustomUser, superuser: CustomUser
    ) -> None:
        """Selected together, only the attendee is locked."""
        target = CustomUser.objects.create_user(email="target@example.com")
        client.force_login(clerk)
        client.post(
            reverse(self.CHANGELIST),
            {"action": "deactivate_users", "_selected_action": [target.pk, superuser.pk]},
        )
        target.refresh_from_db()
        superuser.refresh_from_db()
        assert not target.is_active
        assert superuser.is_active

    def test_who_may_only_look_cannot_deactivate(
        self, client: Client, clerk: CustomUser, superuser: CustomUser
    ) -> None:
        """The view permission opens the list, and that is all it does."""
        clerk.user_permissions.set(Permission.objects.filter(codename="view_customuser"))
        client.force_login(clerk)
        target = CustomUser.objects.create_user(email="target@example.com")
        client.post(
            reverse(self.CHANGELIST),
            {"action": "deactivate_users", "_selected_action": [target.pk, superuser.pk]},
        )
        assert CustomUser.objects.filter(is_active=False).count() == 0


@pytest.mark.django_db
class TestActionsLeaveATrace:
    """Django records what somebody saves in a form, but not what an action does."""

    @pytest.mark.parametrize(
        ("action", "message"),
        [
            ("activate_users", "Activated by an admin action."),
            ("deactivate_users", "Deactivated by an admin action."),
            ("verify_email", "Email addresses marked as verified by an admin action."),
        ],
    )
    def test_history_names_the_changed_accounts(
        self, client: Client, superuser: CustomUser, action: str, message: str
    ) -> None:
        """Only accounts that really changed get an entry."""
        changed = CustomUser.objects.create_user(
            email="changed@example.com", is_active=action != "activate_users"
        )
        EmailAddress.objects.filter(user=changed).update(verified=False)
        same = CustomUser.objects.create_user(
            email="same@example.com", is_active=action != "deactivate_users"
        )
        client.force_login(superuser)

        client.post(
            reverse("admin:users_customuser_changelist"),
            {"action": action, "_selected_action": [changed.pk, same.pk]},
        )

        entry = LogEntry.objects.get()
        assert (entry.user, entry.object_id) == (superuser, str(changed.pk))
        assert entry.change_message == message

    def test_history_leaves_out_a_skipped_address(
        self, client: Client, superuser: CustomUser
    ) -> None:
        """An address that is already verified on another account changes nothing here."""
        taken = "taken@example.com"
        owner, free, blocked = (
            baker.make(CustomUser, email=f"{name}@example.com") for name in ("owner", "free", "b")
        )
        EmailAddress.objects.create(user=owner, email=taken, verified=True)
        EmailAddress.objects.create(user=free, email=free.email, verified=False)
        EmailAddress.objects.create(user=blocked, email=taken, verified=False)
        client.force_login(superuser)

        client.post(
            reverse("admin:users_customuser_changelist"),
            {"action": "verify_email", "_selected_action": [free.pk, blocked.pk]},
        )

        assert EmailAddress.objects.get(user=free).verified
        assert not EmailAddress.objects.get(user=blocked).verified
        assert LogEntry.objects.get().object_id == str(free.pk)
