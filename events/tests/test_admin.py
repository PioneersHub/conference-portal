"""Tests for the Event admin interface."""

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.contrib.admin import AdminSite
from django.contrib.auth.models import Permission
from django.urls import reverse
from model_bakery import baker

from events.admin import DiscordRoleRightsForm, EventAdmin, EventAdminForm
from events.models import DEFAULT_THEME_COLOR, DiscordRoleRights, Event
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test.client import Client
    from pytest_django import Settings


@pytest.fixture
def superuser() -> CustomUser:
    """Create a superuser for admin access."""
    return CustomUser.objects.create_superuser(
        email="admin@example.com",
        password="password",
    )


@pytest.mark.django_db
class TestEventAdmin:
    """Tests for the EventAdmin configuration and views."""

    def test_list_display_fields(self) -> None:
        """Verify list_display fields are correctly configured."""
        expected = (
            "name",
            "slug",
            "year",
            "is_active",
            "visibility",
            "qa_mode",
            "show_rating_summary",
            "validation_api_url_set",
        )
        assert EventAdmin.list_display == expected

    def test_search_fields(self) -> None:
        """Verify search_fields are correctly configured."""
        assert EventAdmin.search_fields == ("name", "slug")

    def test_prepopulated_fields(self) -> None:
        """Verify slug is prepopulated from name."""
        assert EventAdmin.prepopulated_fields == {"slug": ("name",)}

    def test_branding_fieldset_includes_legal_links(self) -> None:
        """Branding fieldset exposes legal link fields in admin."""
        branding_fieldset = next(
            fields["fields"] for name, fields in EventAdmin.fieldsets if name == "Branding"
        )
        assert "imprint_url" in branding_fieldset
        assert "code_of_conduct_url" in branding_fieldset
        assert "privacy_policy_url" in branding_fieldset

    def test_validation_api_url_set_true(self) -> None:
        """validation_api_url_set returns True when URL is configured."""
        event = baker.make(Event, validation_api_url="https://example.com/api")
        admin_instance = EventAdmin(Event, AdminSite())
        assert admin_instance.validation_api_url_set(event) is True

    def test_validation_api_url_set_false(self) -> None:
        """validation_api_url_set returns False when URL is empty."""
        event = baker.make(Event, validation_api_url="")
        admin_instance = EventAdmin(Event, AdminSite())
        assert admin_instance.validation_api_url_set(event) is False

    def test_changelist_view(self, client: Client, superuser: CustomUser) -> None:
        """Verify the event changelist page loads successfully."""
        client.force_login(superuser)
        baker.make(Event, name="Test Event", slug="test-event", year=2025)
        url = reverse("admin:events_event_changelist")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        assert "Test Event" in response.content.decode()

    def test_add_view(self, client: Client, superuser: CustomUser) -> None:
        """Verify the event add page loads successfully."""
        client.force_login(superuser)
        url = reverse("admin:events_event_add")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK

    def test_add_event_post(self, client: Client, superuser: CustomUser) -> None:
        """Verify creating a new event via admin POST works."""
        client.force_login(superuser)
        url = reverse("admin:events_event_add")
        response = client.post(
            url,
            {
                "name": "New Event 2026",
                "slug": "new-event-2026",
                "year": 2026,
                "validation_api_url": "",
                "is_active": True,
                "visibility": Event.Visibility.HIDDEN,
                "qa_mode": Event.QAMode.OPEN,
                "theme_color": DEFAULT_THEME_COLOR,
            },
        )
        assert response.status_code == HTTPStatus.FOUND
        assert Event.objects.filter(slug="new-event-2026").exists()

    def test_change_view(self, client: Client, superuser: CustomUser) -> None:
        """Verify the event change page loads successfully."""
        client.force_login(superuser)
        event = baker.make(Event, name="Edit Me", slug="edit-me", year=2025)
        url = reverse("admin:events_event_change", args=[event.pk])
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        assert "Edit Me" in response.content.decode()

    def test_change_view_shows_users_widget(
        self,
        client: Client,
        superuser: CustomUser,
    ) -> None:
        """Event change page exposes a users multi-select populated with existing access."""
        client.force_login(superuser)
        event = baker.make(Event, name="Access Event", slug="access-event", year=2025)
        with_access = CustomUser.objects.create_user(email="in@example.com")
        CustomUser.objects.create_user(email="out@example.com")
        event.users.add(with_access)

        url = reverse("admin:events_event_change", args=[event.pk])
        response = client.get(url)
        content = response.content.decode()

        assert response.status_code == HTTPStatus.OK
        assert 'name="users"' in content
        assert f'value="{with_access.pk}" selected' in content

    def test_saving_keeps_access_granted_while_the_page_was_open(
        self, client: Client, superuser: CustomUser
    ) -> None:
        """
        People log in during the conference while an organizer edits the event.

        Saving the selection as posted took the access of everyone who had logged in since.
        """
        client.force_login(superuser)
        event = baker.make(Event, slug="busy", year=2026, theme_color=DEFAULT_THEME_COLOR)
        stays, dropped, left_meanwhile, added, newcomer = (
            CustomUser.objects.create_user(email=f"{name}@example.com")
            for name in ("stays", "dropped", "left", "added", "newcomer")
        )
        event.users.set([stays, dropped, left_meanwhile])
        url = reverse("admin:events_event_change", args=[event.pk])
        page = client.get(url)
        hidden = re.search(r'name="initial-users" value="([\d,]*)"', page.content.decode())
        assert hidden is not None

        event.users.add(newcomer)
        event.users.remove(left_meanwhile)
        form = EventAdminForm(
            {
                **{
                    name: value
                    for name, value in page.context["adminform"].form.initial.items()
                    if value
                },
                "users": [stays.pk, left_meanwhile.pk, added.pk],
                "initial-users": hidden[1],
            },
            instance=event,
        )
        assert form.is_valid(), form.errors
        form.save()

        assert set(event.users.all()) == {stays, added, newcomer}

    def test_change_view_saves_users(self, client: Client, superuser: CustomUser) -> None:
        """Submitting the change form batch-updates which users have access."""
        client.force_login(superuser)
        event = baker.make(
            Event,
            name="Batch Event",
            slug="batch-event",
            year=2026,
            validation_api_url="",
        )
        keep = CustomUser.objects.create_user(email="keep@example.com")
        add = CustomUser.objects.create_user(email="add@example.com")
        drop = CustomUser.objects.create_user(email="drop@example.com")
        event.users.set([keep, drop])

        url = reverse("admin:events_event_change", args=[event.pk])
        response = client.post(
            url,
            {
                "name": event.name,
                "slug": event.slug,
                "year": event.year,
                "validation_api_url": "",
                "is_active": "on",
                "visibility": Event.Visibility.HIDDEN,
                "qa_mode": Event.QAMode.OPEN,
                "theme_color": DEFAULT_THEME_COLOR,
                "show_rating_summary": "on",
                "users": [str(keep.pk), str(add.pk)],
                # The event and staffing inlines, submitted unchanged.
                "discord_role_rights-TOTAL_FORMS": "0",
                "discord_role_rights-INITIAL_FORMS": "0",
                "announcements-TOTAL_FORMS": "0",
                "announcements-INITIAL_FORMS": "0",
                "social_card_templates-TOTAL_FORMS": "0",
                "social_card_templates-INITIAL_FORMS": "0",
                "staff_roles-TOTAL_FORMS": "0",
                "staff_roles-INITIAL_FORMS": "0",
                "staff_stations-TOTAL_FORMS": "0",
                "staff_stations-INITIAL_FORMS": "0",
                "staffing_settings-TOTAL_FORMS": "0",
                "staffing_settings-INITIAL_FORMS": "0",
            },
        )

        assert response.status_code == HTTPStatus.FOUND
        assert set(event.users.values_list("pk", flat=True)) == {keep.pk, add.pk}
        assert drop.events.filter(pk=event.pk).count() == 0


@pytest.mark.django_db
class TestDiscordRoleRights:
    """The table that says what each Discord role may do at the event."""

    @pytest.fixture(autouse=True)
    def _roles(self, settings: Settings) -> None:
        settings.DISCORD_ROLES = {"video": "1", "moderator": "2", "everyone": "3"}
        settings.DISCORD_ALLOWED_ROLES = ["video", "moderator", "typo"]

    @staticmethod
    def _offered(form: DiscordRoleRightsForm) -> list[str]:
        return [value for value, _label in form.fields["role"].choices]  # type: ignore[attr-defined]

    def test_offers_the_roles_that_can_sign_in(self) -> None:
        """A role nobody can sign in with, or one without an id, would have no effect."""
        assert self._offered(DiscordRoleRightsForm()) == ["", "moderator", "video"]

    def test_keeps_a_role_that_is_no_longer_configured(self) -> None:
        """Saving the event must not fail because of a row from an earlier configuration."""
        row = baker.make(DiscordRoleRights, role="retired", moderate=True)

        assert "retired" in self._offered(DiscordRoleRightsForm(instance=row))

    def test_a_role_may_mean_something_else_at_each_event(self) -> None:
        """One row per role and event."""
        first, second = baker.make(Event, slug="a"), baker.make(Event, slug="b")
        DiscordRoleRights.objects.create(event=first, role="video", edit_talks=True)
        DiscordRoleRights.objects.create(event=second, role="video", moderate=True)

        assert DiscordRoleRights.objects.get(event=first).rights() == {"edit_talks"}
        assert DiscordRoleRights.objects.get(event=second).rights() == {"moderate"}

    def test_the_event_page_saves_the_table(self, client: Client, superuser: CustomUser) -> None:
        """An administrator fills it in on the event's own page."""
        event = baker.make(Event, name="Conf", slug="conf", year=2026, validation_api_url="")
        client.force_login(superuser)
        url = reverse("admin:events_event_change", args=[event.pk])
        page = client.get(url)
        data: dict[str, object] = {
            f"{item.formset.prefix}-{name}": "0"
            for item in page.context["inline_admin_formsets"]
            for name in ("TOTAL_FORMS", "INITIAL_FORMS")
        }
        data |= {
            "name": event.name,
            "slug": event.slug,
            "year": event.year,
            "is_active": "on",
            "visibility": Event.Visibility.HIDDEN,
            "qa_mode": Event.QAMode.OPEN,
            "theme_color": DEFAULT_THEME_COLOR,
            "discord_role_rights-TOTAL_FORMS": "1",
            "discord_role_rights-0-role": "video",
            "discord_role_rights-0-edit_talks": "on",
        }

        response = client.post(url, data)

        assert response.status_code == HTTPStatus.FOUND, response.context["errors"]
        row = DiscordRoleRights.objects.get(event=event)
        assert (row.role, row.rights()) == ("video", {"edit_talks"})


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("fallback", "own", "warned"),
    [("https://api.test/", "", 1), ("https://api.test/", "https://own.test/", 0), ("", "", 0)],
)
def test_warns_when_the_fallback_api_opens_the_event(
    client: Client, superuser: CustomUser, settings: Settings, fallback: str, own: str, warned: int
) -> None:
    """An empty address does not close the event while a fallback is configured."""
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = fallback
    client.force_login(superuser)
    data = {"name": "Next", "slug": "next", "year": 2027, "is_active": True}
    data |= {"visibility": "hidden", "qa_mode": "open", "theme_color": DEFAULT_THEME_COLOR}
    data |= {"validation_api_url": own}
    page = client.post(reverse("admin:events_event_add"), data, follow=True)

    assert Event.objects.filter(slug="next").exists()
    texts = [str(message) for message in page.context["messages"]]
    assert sum("fallback ticket API" in text for text in texts) == warned


@pytest.mark.django_db
@pytest.mark.parametrize("right", ["add_event", "change_event", "view_event"])
def test_the_picker_is_only_for_those_who_may_see_users(client: Client, right: str) -> None:
    """Event staff read no address of other people, and saving keeps the event's members."""
    staff = CustomUser.objects.create_user(email="staff@example.com", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename=right))
    event = baker.make(Event, slug="branding", year=2026, theme_color=DEFAULT_THEME_COLOR)
    member = CustomUser.objects.create_user(email="member@example.com")
    event.users.add(member)
    client.force_login(staff)
    change = reverse("admin:events_event_change", args=[event.pk])
    page = client.get(reverse("admin:events_event_add") if right == "add_event" else change)

    assert page.status_code == HTTPStatus.OK
    assert "member@example.com" not in page.content.decode()
    if right == "change_event":
        data = {"name": "Renamed", "slug": event.slug, "year": 2026, "visibility": "hidden"}
        client.post(change, data | {"qa_mode": "open", "theme_color": DEFAULT_THEME_COLOR})
        assert Event.objects.get(pk=event.pk).name == "Renamed"
        assert list(event.users.all()) == [member]
