"""Tests for event_talks.context_processors."""

from typing import TYPE_CHECKING, Any

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.staticfiles.storage import ManifestStaticFilesStorage
from django.core.cache import cache
from django.test import RequestFactory, override_settings
from django.utils import translation

from event_talks import context_processors
from event_talks.context_processors import branding
from events import branding_cache
from events.models import Event
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_django import DjangoAssertNumQueries, DjangoCaptureOnCommitCallbacks, Settings
    from pytest_mock import MockerFixture


@pytest.mark.django_db
class TestBrandingContextProcessor:
    """Tests for the branding context processor."""

    def _make_request(self) -> Any:
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        return request

    @override_settings(DEFAULT_EVENT="")
    def test_branding_full(self) -> None:
        """Event with full branding fields produces correct context values."""
        Event.objects.create(
            name="PyCon 2099",
            slug="pycon-2099",
            year=2099,
            main_website_url="https://pycon.de",
            imprint_url="https://pycon.de/imprint",
            code_of_conduct_url="https://pycon.de/code-of-conduct",
            privacy_policy_url="https://pycon.de/privacy-policy",
            venue_url="https://venue.example.com",
            logo_svg_name="pycon_logo",
            made_by_name="The PyCon Team",
            made_by_url="https://pycon.de/team",
            pretalx_url="https://pretalx.com/pycon2099",
            is_active=True,
        )
        ctx = branding(self._make_request())
        assert ctx["brand_event_name"] == "PyCon 2099"
        assert ctx["brand_event_year"] == "2099"
        assert ctx["brand_title"] == "PyCon 2099 Talks"
        assert ctx["brand_meta_description"] == "PyCon 2099 Talks and Schedule"
        assert ctx["pretalx_schedule_url"] == "https://pretalx.com/pycon2099/schedule/"
        assert ctx["pretalx_speakers_url"] == "https://pretalx.com/pycon2099/speaker/"
        assert ctx["brand_main_website_url"] == "https://pycon.de"
        assert ctx["brand_imprint_url"] == "https://pycon.de/imprint"
        assert ctx["brand_code_of_conduct_url"] == "https://pycon.de/code-of-conduct"
        assert ctx["brand_privacy_policy_url"] == "https://pycon.de/privacy-policy"

    @override_settings(DEFAULT_EVENT="")
    def test_branding_empty(self) -> None:
        """No events produce safe defaults."""
        ctx = branding(self._make_request())
        assert ctx["brand_title"] == "Talks"
        assert ctx["brand_meta_description"] == "Talks and Schedule"
        assert ctx["brand_imprint_url"] == ""
        assert ctx["brand_code_of_conduct_url"] == ""
        assert ctx["brand_privacy_policy_url"] == ""
        assert ctx["pretalx_schedule_url"] == ""
        assert ctx["pretalx_speakers_url"] == ""

    @override_settings(DEFAULT_EVENT="specific-event")
    def test_branding_uses_default_event(self) -> None:
        """Context processor uses DEFAULT_EVENT setting to find the event."""
        Event.objects.create(
            name="Other Event",
            slug="other",
            year=2025,
            is_active=True,
        )
        evt = Event.objects.create(
            name="Specific Event",
            slug="specific-event",
            year=2025,
            is_active=True,
        )
        ctx = branding(self._make_request())
        assert ctx["brand_event_name"] == evt.name
        assert ctx["brand_event_year"] == "2025"


@pytest.mark.django_db
class TestBrandingEventResolution:
    """Tests for event resolution priority in the branding context processor."""

    @staticmethod
    def _make_authenticated_request(
        user: CustomUser,
        session_data: dict[str, str] | None = None,
    ) -> Any:
        request = RequestFactory().get("/")
        request.user = user
        request.session = session_data or {}  # type: ignore[assignment]
        return request

    @override_settings(DEFAULT_EVENT="event-2026")
    def test_session_event_preferred_over_default(self) -> None:
        """Session-selected event takes priority over DEFAULT_EVENT."""
        event_2025 = Event.objects.create(
            name="Event 2025",
            slug="event-2025",
            year=2025,
            is_active=True,
        )
        event_2026 = Event.objects.create(
            name="Event 2026",
            slug="event-2026",
            year=2026,
            is_active=True,
        )
        user = CustomUser.objects.create_user(email="test@example.com")
        user.events.add(event_2025, event_2026)

        request = self._make_authenticated_request(
            user,
            session_data={"selected_event_slug": "event-2025"},
        )
        ctx = branding(request)
        assert ctx["brand_event_name"] == "Event 2025"

    @override_settings(DEFAULT_EVENT="event-2026")
    def test_default_event_used_when_no_session(self) -> None:
        """DEFAULT_EVENT is used when no session event slug is set."""
        event_2025 = Event.objects.create(
            name="Event 2025",
            slug="event-2025",
            year=2025,
            is_active=True,
        )
        event_2026 = Event.objects.create(
            name="Event 2026",
            slug="event-2026",
            year=2026,
            is_active=True,
        )
        user = CustomUser.objects.create_user(email="test@example.com")
        user.events.add(event_2025, event_2026)

        request = self._make_authenticated_request(user)
        ctx = branding(request)
        assert ctx["brand_event_name"] == "Event 2026"

    @override_settings(DEFAULT_EVENT="event-2026")
    def test_session_slug_not_in_user_events_falls_back_to_default(self) -> None:
        """If session event is not linked to user, fall back to DEFAULT_EVENT."""
        Event.objects.create(
            name="Event 2025",
            slug="event-2025",
            year=2025,
            is_active=True,
        )
        event_2026 = Event.objects.create(
            name="Event 2026",
            slug="event-2026",
            year=2026,
            is_active=True,
        )
        user = CustomUser.objects.create_user(email="test@example.com")
        user.events.add(event_2026)  # only 2026

        request = self._make_authenticated_request(
            user,
            session_data={"selected_event_slug": "event-2025"},
        )
        ctx = branding(request)
        assert ctx["brand_event_name"] == "Event 2026"

    @override_settings(DEFAULT_EVENT="")
    def test_falls_back_to_any_user_event(self) -> None:
        """With no session slug and no DEFAULT_EVENT, any user event is returned."""
        event = Event.objects.create(
            name="Sole Event",
            slug="sole-event",
            year=2025,
            is_active=True,
        )
        user = CustomUser.objects.create_user(email="test@example.com")
        user.events.add(event)

        request = self._make_authenticated_request(user)
        ctx = branding(request)
        assert ctx["brand_event_name"] == "Sole Event"

    @override_settings(DEFAULT_EVENT="other-event")
    def test_a_staff_only_volunteer_gets_the_event_they_staff(self) -> None:
        """A volunteer with no ticket is only in staff_events, and still gets their own event."""
        Event.objects.create(name="Other", slug="other-event", year=2026, is_active=True)
        staffed = Event.objects.create(name="Staffed", slug="staffed", year=2026, is_active=True)
        user = CustomUser.objects.create_user(email="volunteer@example.com")
        user.staff_events.add(staffed)

        ctx = branding(self._make_authenticated_request(user))

        assert ctx["brand_event_name"] == "Staffed"

    @override_settings(DEFAULT_EVENT="current")
    def test_anonymous_visitor_gets_a_hidden_default_events_branding(self) -> None:
        """The login page shows the conference it logs into, even before its talks are public."""
        Event.objects.create(name="Public", slug="public", year=2025, is_active=True)
        Event.objects.create(
            name="Current",
            slug="current",
            year=2026,
            is_active=True,
            visibility=Event.Visibility.HIDDEN,
        )
        request = RequestFactory().get("/")
        request.user = AnonymousUser()

        ctx = branding(request)

        assert ctx["brand_event_name"] == "Current"

    @override_settings(DEFAULT_EVENT="inactive-event")
    def test_anonymous_request_skips_inactive_default_event(self) -> None:
        """An inactive event matching DEFAULT_EVENT must not surface as branding."""
        Event.objects.create(
            name="Inactive",
            slug="inactive-event",
            year=2025,
            is_active=False,
        )
        active = Event.objects.create(
            name="Active",
            slug="active-event",
            year=2026,
            is_active=True,
        )

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        ctx = branding(request)
        assert ctx["brand_event_name"] == active.name

    def test_has_public_event_is_false_when_everything_is_hidden(self) -> None:
        """
        With no browsable event, the flag is False.

        The anonymous home page uses it to drop the Browse Talks link and the stats widget, which
        would otherwise lead to an empty page and a panel of zeroes.
        """
        Event.objects.create(
            name="Hidden",
            slug="hidden-event",
            is_active=True,
            visibility=Event.Visibility.HIDDEN,
        )

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        assert branding(request)["has_public_event"] is False

    def test_has_public_event_is_true_once_an_event_opens(self) -> None:
        """A schedule-only event is enough: the programme is browsable even if videos are not."""
        Event.objects.create(
            name="Programme",
            slug="programme-event",
            is_active=True,
            visibility=Event.Visibility.SCHEDULE_ONLY,
        )

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        assert branding(request)["has_public_event"] is True

    def test_has_public_event_ignores_inactive_events(self) -> None:
        """Deactivating an event takes it off the site even if it was left public."""
        Event.objects.create(
            name="Retired",
            slug="retired-event",
            is_active=False,
            visibility=Event.Visibility.PUBLIC,
        )

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        assert branding(request)["has_public_event"] is False


@pytest.mark.django_db
class TestBrandingCache:
    """
    ``branding`` runs on every render, including HTMX polling, so it must not query each time.

    And since it caches, every change that affects its answer has to reach the next render.
    """

    @pytest.fixture(autouse=True)
    def _no_default_event(self, settings: Settings) -> None:
        settings.DEFAULT_EVENT = ""

    @staticmethod
    def _anonymous_request() -> Any:
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        return request

    @staticmethod
    def _member_request(user: CustomUser, session_slug: str = "") -> Any:
        request = RequestFactory().get("/")
        request.user = user
        session = {"selected_event_slug": session_slug} if session_slug else {}
        request.session = session  # type: ignore[assignment]
        return request

    def test_second_anonymous_render_does_not_query(
        self,
        django_assert_num_queries: DjangoAssertNumQueries,
    ) -> None:
        """The event lookup and the public-event check are both served from the cache."""
        Event.objects.create(name="Cached", slug="cached", is_active=True)
        first = branding(self._anonymous_request())

        with django_assert_num_queries(0):
            second = branding(self._anonymous_request())

        assert second == first
        assert second["brand_event_name"] == "Cached"

    def test_second_member_render_does_not_query(
        self,
        django_assert_num_queries: DjangoAssertNumQueries,
    ) -> None:
        """A logged-in user's event, found through their memberships, is cached as well."""
        event = Event.objects.create(name="Member Event", slug="member-event", is_active=True)
        user = CustomUser.objects.create_user(email="member@example.com")
        user.events.add(event)
        branding(self._member_request(user))

        with django_assert_num_queries(0):
            ctx = branding(self._member_request(user))

        assert ctx["brand_event_name"] == "Member Event"

    def test_no_event_is_cached_too(
        self,
        django_assert_num_queries: DjangoAssertNumQueries,
    ) -> None:
        """An empty site is a real answer, not a miss to look up again on every render."""
        branding(self._anonymous_request())

        with django_assert_num_queries(0):
            ctx = branding(self._anonymous_request())

        assert ctx["brand_event_name"] == ""

    def test_users_do_not_share_an_entry(self) -> None:
        """Which event a member sees depends on their own memberships, so the key holds the user."""
        first = Event.objects.create(name="First", slug="first", is_active=True)
        second = Event.objects.create(name="Second", slug="second", is_active=True)
        alice = CustomUser.objects.create_user(email="alice@example.com")
        alice.events.add(first)
        bob = CustomUser.objects.create_user(email="bob@example.com")
        bob.events.add(second)

        assert branding(self._member_request(alice))["brand_event_name"] == "First"
        assert branding(self._member_request(bob))["brand_event_name"] == "Second"

    def test_session_slugs_do_not_share_an_entry(self) -> None:
        """Switching the selected event in the session changes the branding at once."""
        first = Event.objects.create(name="First", slug="first", is_active=True)
        second = Event.objects.create(name="Second", slug="second", is_active=True)
        user = CustomUser.objects.create_user(email="both@example.com")
        user.events.add(first, second)

        assert branding(self._member_request(user, "first"))["brand_event_name"] == "First"
        assert branding(self._member_request(user, "second"))["brand_event_name"] == "Second"

    def test_anonymous_visitors_share_one_entry_whatever_the_session_says(
        self,
        django_assert_num_queries: DjangoAssertNumQueries,
    ) -> None:
        """The anonymous lookup ignores the session slug, so a different slug is still a hit."""
        Event.objects.create(name="Shared", slug="shared", is_active=True)
        branding(self._anonymous_request())
        request = self._anonymous_request()
        request.session = {"selected_event_slug": "something-else"}

        with django_assert_num_queries(0):
            ctx = branding(request)

        assert ctx["brand_event_name"] == "Shared"

    def test_saving_the_event_invalidates(
        self,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """An organizer's edit in the admin shows on the next render, not after the TTL."""
        event = Event.objects.create(name="Old Name", slug="renamed", is_active=True)
        assert branding(self._anonymous_request())["brand_event_name"] == "Old Name"

        event.name = "New Name"
        with django_capture_on_commit_callbacks(execute=True):
            event.save()

        assert branding(self._anonymous_request())["brand_event_name"] == "New Name"

    def test_cache_is_dropped_only_after_commit(
        self,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """
        Keep the cache until the edit commits.

        A request running alongside the uncommitted save still reads the old row. Dropping the cache
        before the commit let that request cache the old name again until the TTL ran out.
        """
        event = Event.objects.create(name="Old Name", slug="pending", is_active=True)
        assert branding(self._anonymous_request())["brand_event_name"] == "Old Name"

        event.name = "New Name"
        with django_capture_on_commit_callbacks() as callbacks:
            event.save()
            # Still cached: this transaction has not committed yet.
            assert branding(self._anonymous_request())["brand_event_name"] == "Old Name"
        for callback in callbacks:
            callback()

        assert branding(self._anonymous_request())["brand_event_name"] == "New Name"

    def test_saving_visibility_invalidates_the_public_flag(
        self,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Opening an event to the public shows the home page widgets right away."""
        event = Event.objects.create(
            name="Opening",
            slug="opening",
            is_active=True,
            visibility=Event.Visibility.HIDDEN,
        )
        assert branding(self._anonymous_request())["has_public_event"] is False

        event.visibility = Event.Visibility.PUBLIC
        with django_capture_on_commit_callbacks(execute=True):
            event.save()

        assert branding(self._anonymous_request())["has_public_event"] is True

    def test_deleting_the_event_invalidates(
        self,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """A deleted event must not keep branding the site from the cache."""
        event = Event.objects.create(name="Doomed", slug="doomed", is_active=True)
        assert branding(self._anonymous_request())["brand_event_name"] == "Doomed"

        with django_capture_on_commit_callbacks(execute=True):
            event.delete()

        assert branding(self._anonymous_request())["brand_event_name"] == ""

    def test_membership_change_invalidates(
        self,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Granting a user access to the event their session selected switches them to it."""
        first = Event.objects.create(name="First", slug="first", is_active=True)
        second = Event.objects.create(name="Second", slug="second", is_active=True)
        user = CustomUser.objects.create_user(email="joiner@example.com")
        user.events.add(first)
        assert branding(self._member_request(user, "second"))["brand_event_name"] == "First"

        with django_capture_on_commit_callbacks(execute=True):
            user.events.add(second)

        assert branding(self._member_request(user, "second"))["brand_event_name"] == "Second"

    def test_staff_duty_change_invalidates(
        self,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Making a user staff of the event their session selected switches them to it."""
        first = Event.objects.create(name="First", slug="first", is_active=True)
        second = Event.objects.create(name="Second", slug="second", is_active=True)
        user = CustomUser.objects.create_user(email="helper@example.com")
        user.events.add(first)
        assert branding(self._member_request(user, "second"))["brand_event_name"] == "First"

        with django_capture_on_commit_callbacks(execute=True):
            user.staff_events.add(second)

        assert branding(self._member_request(user, "second"))["brand_event_name"] == "Second"

    def test_membership_change_does_not_evict_other_users(
        self,
        django_assert_num_queries: DjangoAssertNumQueries,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Adding an event to one user must not flush another user's cached branding."""
        event = Event.objects.create(name="Conf", slug="conf", is_active=True)
        alice = CustomUser.objects.create_user(email="alice@example.com")
        bob = CustomUser.objects.create_user(email="bob@example.com")
        alice.events.add(event)
        assert branding(self._member_request(alice))["brand_event_name"] == "Conf"

        with django_capture_on_commit_callbacks(execute=True):
            bob.events.add(event)

        with django_assert_num_queries(0):
            assert branding(self._member_request(alice))["brand_event_name"] == "Conf"

    def test_per_user_version_keys_expire(self, mocker: MockerFixture) -> None:
        """A per-user version key gets a timeout, so one key per user ever seen cannot pile up."""
        spy = mocker.patch("events.branding_cache.cache", wraps=cache)
        event = Event.objects.create(name="Conf", slug="conf", is_active=True)
        user = CustomUser.objects.create_user(email="alice@example.com")
        user.events.add(event)

        branding(self._member_request(user))
        branding_cache.invalidate_user_branding_cache([user.pk])

        user_key = branding_cache.user_version_key(user.pk)
        timeouts = [
            c.kwargs["timeout"]
            for c in [*spy.get_or_set.call_args_list, *spy.set.call_args_list]
            if c.args[0] == user_key
        ]
        assert len(timeouts) == 2  # noqa: PLR2004
        assert all(t == branding_cache.USER_VERSION_TTL for t in timeouts)

    def test_translated_strings_are_not_cached(self) -> None:
        """The cache holds event fields only, so a German render after an English one is German."""
        Event.objects.create(name="", slug="nameless", is_active=True)
        with translation.override("en"):
            english = branding(self._anonymous_request())["brand_title"]
        with translation.override("de"):
            german = branding(self._anonymous_request())["brand_title"]
            expected = translation.gettext("Talks")

        assert english == "Talks"
        assert expected != "Talks", "needs the German translation to tell the two renders apart"
        assert german == expected

    def test_unreachable_cache_falls_back_to_the_database(self, mocker: MockerFixture) -> None:
        """A cache outage costs a few queries per render, not a 500 on every page."""
        Event.objects.create(name="Still Here", slug="still-here", is_active=True)
        mocker.patch(
            "events.branding_cache.cache.get_or_set",
            side_effect=ConnectionError("cache down"),
        )

        assert branding(self._anonymous_request())["brand_event_name"] == "Still Here"

    def test_failed_invalidation_does_not_break_the_save(
        self,
        mocker: MockerFixture,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Saving an event must succeed even when the cache cannot be told about it."""
        mocker.patch(
            "events.branding_cache.cache.set",
            side_effect=ConnectionError("cache down"),
        )

        with django_capture_on_commit_callbacks(execute=True):
            Event.objects.create(name="Saved Anyway", slug="saved-anyway", is_active=True)

        assert Event.objects.filter(slug="saved-anyway").exists()


class TestBrandAssets:
    """The favicon links only name an event's own directory when every file in it exists."""

    @pytest.fixture(autouse=True)
    def _forget_answers(self) -> Iterator[None]:
        context_processors.brand_assets_subdir.cache_clear()
        yield
        context_processors.brand_assets_subdir.cache_clear()

    @staticmethod
    def _manifest_with(mocker: MockerFixture, names: list[str]) -> None:
        storage = ManifestStaticFilesStorage()
        storage.hashed_files = {name: name.replace(".", ".abc123.") for name in names}
        mocker.patch.object(context_processors, "staticfiles_storage", storage)

    def test_an_event_with_its_icons_in_the_repository_uses_them(self) -> None:
        """The checked-in PyCon DE directory is found in the source tree during development."""
        assert context_processors.brand_assets_subdir("pyconde-pydata-2026") == (
            "pyconde-pydata-2026"
        )

    def test_an_event_without_icons_gets_the_default_favicon(self) -> None:
        """An event added in the admin has no directory yet; the default favicon stands in."""
        assert context_processors.brand_assets_subdir("added-in-the-admin") == ""

    def test_a_manifest_without_the_icons_falls_back(self, mocker: MockerFixture) -> None:
        """
        In production a missing manifest entry would raise in the template and fail every page.

        That is what happened to a new event in a test deployment: all of its pages answered 500.
        """
        self._manifest_with(mocker, ["images/favicon.ico"])

        assert context_processors.brand_assets_subdir("new-event") == ""

    def test_a_manifest_with_only_some_icons_falls_back(self, mocker: MockerFixture) -> None:
        """The template links every one of the files, so one missing file is as bad as all."""
        self._manifest_with(mocker, ["images/new-event/favicon.ico"])

        assert context_processors.brand_assets_subdir("new-event") == ""

    def test_a_manifest_with_all_icons_uses_them(self, mocker: MockerFixture) -> None:
        """Once the directory is committed and collected, the event gets its own icons."""
        names = [f"images/new-event/{name}" for name in context_processors.BRAND_ASSET_FILES]
        self._manifest_with(mocker, names)

        assert context_processors.brand_assets_subdir("new-event") == "new-event"

    @pytest.mark.django_db
    @override_settings(DEFAULT_EVENT="")
    def test_branding_passes_the_checked_directory_on(self) -> None:
        """The template variable follows the check, not the raw slug."""
        Event.objects.create(name="New", slug="added-in-the-admin", year=2099, is_active=True)
        request = RequestFactory().get("/")
        request.user = AnonymousUser()

        assert branding(request)["brand_assets_subdir"] == ""
