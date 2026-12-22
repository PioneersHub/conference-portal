"""Tests for talks.views."""

# ruff: noqa: PLR2004

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from django.core.cache import cache
from django.db import IntegrityError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.models import FAR_FUTURE, Rating, Room, Speaker, Streaming, Talk
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from django.test.client import Client
    from pytest_django import Settings


@pytest.fixture
def event() -> Event:
    """Return a shared event most view tests put their talks in (talks are event-scoped)."""
    return Event.objects.create(slug="view", name="View", year=2099)


@pytest.fixture
def user(event: Event) -> CustomUser:
    """Create a regular user with access to the shared event."""
    user = baker.make(CustomUser, email="viewer@example.com")
    user.events.add(event)
    return user


@pytest.mark.django_db
class TestTalkDetailView:
    """Tests for TalkDetailView."""

    def test_authenticated_user_can_view_detail(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """Allow authenticated users to view a talk's detail page."""
        talk = baker.make(Talk, event=event, title="Detail Talk")
        client.force_login(user)
        url = reverse("talk_detail", args=[talk.pk])
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        assert "Detail Talk" in response.content.decode()

    @override_settings(MEDIA_URL="/media/")
    def test_open_graph_meta_tags_with_image(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Emit absolute og:image and summary_large_image card when a talk has a card image."""
        talk = baker.make(
            Talk,
            event=event,
            title="Async Python at Scale",
            abstract="Learn how to\nscale async services.",
            image="talk_images/test/card.png",
        )
        client.force_login(user)
        url = reverse("talk_detail", args=[talk.pk])
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        html = response.content.decode()
        expected_desc = (
            '<meta property="og:description" content="Learn how to scale async services." />'
        )
        expected_img = (
            '<meta property="og:image" '
            'content="http://testserver/media/talk_images/test/card.png" />'
        )
        assert '<meta property="og:type" content="article" />' in html
        assert '<meta property="og:title" content="Async Python at Scale" />' in html
        assert expected_desc in html
        assert f'<meta property="og:url" content="http://testserver{url}" />' in html
        assert expected_img in html
        assert '<meta name="twitter:card" content="summary_large_image" />' in html

    def test_open_graph_meta_tags_without_image_and_speaker_fallback(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        tmp_path: Path,
        settings: Settings,
    ) -> None:
        """Fall back to twitter:card=summary and speaker description when no image or abstract."""
        settings.MEDIA_ROOT = tmp_path
        speaker = baker.make(Speaker, name="Ada Lovelace")
        talk = baker.make(
            Talk,
            event=event,
            title="Analytical Engines",
            abstract="",
            description="",
            image="",
            external_image_url="",
        )
        talk.speakers.add(speaker)
        client.force_login(user)
        response = client.get(reverse("talk_detail", args=[talk.pk]))
        assert response.status_code == HTTPStatus.OK
        html = response.content.decode()
        assert 'property="og:image"' not in html
        assert '<meta name="twitter:card" content="summary" />' in html
        assert f'content="Ada Lovelace ({event.name})"' in html

    def test_open_graph_meta_tags_fall_back_to_title_without_speakers(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        tmp_path: Path,
        settings: Settings,
    ) -> None:
        """Fall back to the talk title when abstract, description, and speakers are empty."""
        settings.MEDIA_ROOT = tmp_path
        talk = baker.make(
            Talk,
            event=event,
            title="Lightning Talk",
            abstract="",
            description="",
            image="",
            external_image_url="",
        )
        client.force_login(user)
        response = client.get(reverse("talk_detail", args=[talk.pk]))
        assert response.status_code == HTTPStatus.OK
        html = response.content.decode()
        assert '<meta property="og:description" content="Lightning Talk" />' in html

    def test_unauthenticated_user_redirected(self, client: Client, event: Event) -> None:
        """Redirect unauthenticated users to the login page."""
        talk = baker.make(Talk, event=event)
        url = reverse("talk_detail", args=[talk.pk])
        response = client.get(url)
        assert response.status_code == HTTPStatus.FOUND

    def test_nonexistent_talk_404(self, client: Client, user: CustomUser) -> None:
        """Return 404 when the requested talk PK does not exist."""
        client.force_login(user)
        url = reverse("talk_detail", args=[99999])
        response = client.get(url)
        assert response.status_code == HTTPStatus.NOT_FOUND

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_vimeo_player_script_included_for_vimeo_talk(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Render the Vimeo Player API script when the talk has a Vimeo video link."""
        past = timezone.now() - timedelta(hours=2)
        talk = baker.make(
            Talk,
            event=event,
            video_link="https://vimeo.com/123456789",
            video_start_time=120,
            start_time=past,
            duration=timedelta(minutes=30),
        )
        client.force_login(user)
        response = client.get(reverse("talk_detail", args=[talk.pk]))
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        # The Vimeo Player API and external video-player helper must both be present.
        assert "player.vimeo.com/api/player.js" in content
        assert "js/video-player.js" in content
        assert 'data-video-provider="vimeo"' in content
        assert "jump-to-time" in content

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_vimeo_player_script_not_included_without_start_time(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Skip the jump-to-time button when the talk has no video_start_time."""
        past = timezone.now() - timedelta(hours=2)
        talk = baker.make(
            Talk,
            event=event,
            video_link="https://vimeo.com/123456789",
            video_start_time=None,
            start_time=past,
            duration=timedelta(minutes=30),
            room=None,
        )
        client.force_login(user)
        response = client.get(reverse("talk_detail", args=[talk.pk]))
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        # Player API is still loaded (needed for future Vimeo interactions)
        # but the jump button should not be rendered.
        assert 'id="jump-to-time"' not in content

    @pytest.mark.parametrize(
        ("link", "button"),
        [("https://vimeo.com/event/123/embed", False), ("https://www.youtube.com/embed/abc", True)],
    )
    def test_live_stream_jump(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        link: str,
        button: bool,  # noqa: FBT001
    ) -> None:
        """
        A live YouTube stream gets the jump button; a live Vimeo stream gets the hint instead.

        YouTube's player seeks in a live stream (checked on a real one). Vimeo reports a duration of
        0 for a live event and refuses every seek (checked on a real event: RangeError, "less than
        the duration of the video (0)"), so a button could only fail there.
        """
        now = timezone.now()
        room = baker.make(Room, event=event)
        baker.make(
            Streaming,
            room=room,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            video_link=link,
        )
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            video_link="",
            start_time=now - timedelta(minutes=10),
            duration=timedelta(minutes=30),
        )
        client.force_login(user)

        content = client.get(reverse("talk_detail", args=[talk.pk])).content.decode()

        assert ('id="jump-to-time"' in content) is button
        # Both live players load video-player.js; YouTube also loads iframe_api so the button seeks.
        assert "js/video-player.js" in content
        assert ("youtube.com/iframe_api" in content) is button
        hint = content[content.index('id="jump-to-time-hint"') :].split(">", 1)[0]
        assert ("hidden" in hint) is button
        # What the Vimeo script needs to show the moving position counted back from live.
        assert f'data-offset="{talk.get_video_start_time()}"' in hint
        assert "__POS__" in hint

    def test_recording_fallback_hint_does_not_say_live(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """
        The hint shown when a Vimeo recording refuses the jump must not call it a live stream.

        It is the same element the live case uses, and it used to carry the live wording only.
        """
        talk = baker.make(
            Talk,
            event=event,
            video_link="https://vimeo.com/123456789",
            video_start_time=90,
            start_time=timezone.now() - timedelta(hours=2),
            duration=timedelta(minutes=30),
            room=None,
        )
        client.force_login(user)

        content = client.get(reverse("talk_detail", args=[talk.pk])).content.decode()

        hint = content[content.index('id="jump-to-time-hint"') :].split("</div>", 1)[0]
        assert "Please skip manually to 1:30" in hint
        assert "live stream" not in hint.split(">", 1)[1]

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_youtube_player_script_included_for_youtube_talk(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Render the YouTube IFrame API script when the talk has a YouTube video link."""
        past = timezone.now() - timedelta(hours=2)
        talk = baker.make(
            Talk,
            event=event,
            video_link="https://youtube.com/embed/abc123",
            video_start_time=60,
            start_time=past,
            duration=timedelta(minutes=30),
        )
        client.force_login(user)
        response = client.get(reverse("talk_detail", args=[talk.pk]))
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "youtube.com/iframe_api" in content
        assert "js/video-player.js" in content
        assert 'data-video-provider="youtube"' in content
        assert 'data-offset="60"' in content
        # video-player.js defines onYouTubeIframeAPIReady before the API script loads so the
        # callback is registered in time and "Jump to" works without inline scripts.
        assert content.index("js/video-player.js") < content.index("youtube.com/iframe_api")

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_talk_detail_no_n_plus_one(self, client: Client, user: CustomUser) -> None:
        """The detail page calls streaming-dependent methods many times; one query each tops."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        room = baker.make(Room)
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            start_time=timezone.now() - timedelta(hours=1),
            duration=timedelta(minutes=30),
            video_link="",
        )
        for i in range(3):
            speaker = baker.make(Speaker, name=f"Speaker {i}")
            talk.speakers.add(speaker)

        client.force_login(user)
        with assert_no_n_plus_one():
            response = client.get(reverse("talk_detail", args=[talk.pk]))
        assert response.status_code == HTTPStatus.OK

    def test_youtube_short_url_loads_youtube_player(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Treat youtu.be links as YouTube so the IFrame API is loaded."""
        past = timezone.now() - timedelta(hours=2)
        talk = baker.make(
            Talk,
            event=event,
            video_link="https://youtu.be/abc123",
            video_start_time=60,
            start_time=past,
            duration=timedelta(minutes=30),
        )
        client.force_login(user)
        response = client.get(reverse("talk_detail", args=[talk.pk]))
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "youtube.com/iframe_api" in content

    def test_youtube_short_url_renders_a_framable_iframe(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """
        A stored youtu.be link reaches the iframe as an /embed/ URL.

        YouTube refuses to be framed on any other path, so rendering the stored URL as-is would
        leave an empty player. Short links are what organizers paste and what old rows hold.
        """
        past = timezone.now() - timedelta(hours=2)
        talk = baker.make(
            Talk,
            event=event,
            video_link="https://youtu.be/Z7Xlj2eG8sc",
            start_time=past,
            duration=timedelta(minutes=30),
        )
        client.force_login(user)
        response = client.get(reverse("talk_detail", args=[talk.pk]))
        content = response.content.decode()
        assert 'src="https://www.youtube.com/embed/Z7Xlj2eG8sc?enablejsapi=1"' in content
        assert "youtu.be" not in content


@pytest.mark.django_db
class TestTalkListView:
    """Verify TalkListView filtering by room, date, track, type, and HTMX fragments."""

    def test_filter_by_room(self, client: Client, user: CustomUser, event: Event) -> None:
        """Show only talks assigned to the selected room."""
        room = baker.make(Room, name="Room 1")
        baker.make(Talk, event=event, title="Talk In Room", room=room)
        baker.make(Talk, event=event, title="Talk No Room", room=None)
        client.force_login(user)
        # event=all isolates the room filter from default-event resolution.
        url = reverse("talk_list") + f"?room={room.pk}&event=all"
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "Talk In Room" in content
        assert "Talk No Room" not in content

    def test_filter_by_room_ignores_non_numeric(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A non-numeric ?room= must not raise ValueError and is simply ignored."""
        baker.make(Talk, title="Some Talk", room=None, event=event)
        client.force_login(user)
        response = client.get(reverse("talk_list") + "?room=not-a-number")
        assert response.status_code == HTTPStatus.OK
        assert "Some Talk" in response.content.decode()

    def test_filter_by_date(self, client: Client, user: CustomUser, event: Event) -> None:
        """Show only talks scheduled on the selected date."""
        now = timezone.now()
        local_date = timezone.localdate(now)
        baker.make(Talk, title="Today Talk", start_time=now, event=event)
        client.force_login(user)
        url = reverse("talk_list") + f"?date={local_date}"
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        assert "Today Talk" in response.content.decode()

    def test_filter_by_invalid_date(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A malformed ?date= value is ignored instead of reaching the ORM (no 500)."""
        baker.make(Talk, title="Some Talk", start_time=timezone.now(), event=event)
        client.force_login(user)
        response = client.get(reverse("talk_list") + "?date=not-a-date")
        assert response.status_code == HTTPStatus.OK
        # The bad filter is dropped, so the talk is still listed.
        assert "Some Talk" in response.content.decode()

    def test_filter_by_track(self, client: Client, user: CustomUser, event: Event) -> None:
        """Show only talks in the selected track."""
        baker.make(Talk, event=event, title="PyData Talk", track="PyData")
        baker.make(Talk, event=event, title="Other Talk", track="Other")
        client.force_login(user)
        url = reverse("talk_list") + "?track=PyData"
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "PyData Talk" in content
        assert "Other Talk" not in content

    def test_filter_by_presentation_type(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """Show only talks matching the selected presentation type."""
        baker.make(
            Talk, event=event, title="A Tutorial", presentation_type=Talk.PresentationType.TUTORIAL
        )
        baker.make(
            Talk, event=event, title="A Keynote", presentation_type=Talk.PresentationType.KEYNOTE
        )
        client.force_login(user)
        url = reverse("talk_list") + "?presentation_type=Tutorial"
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "A Tutorial" in content
        assert "A Keynote" not in content

    def test_htmx_request_returns_fragment(self, client: Client, user: CustomUser) -> None:
        """Return an HTML fragment without <html> wrapper for HTMX requests."""
        client.force_login(user)
        url = reverse("talk_list")
        response = client.get(url, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "<html>" not in content.lower()
        assert 'id="talks-count"' in content
        assert 'id="filters-active-badge"' in content
        assert 'hx-swap-oob="outerHTML"' in content

    def test_context_has_filter_options(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """Include rooms, dates, tracks, and types in the template context."""
        baker.make(Talk, event=event, presentation_type=Talk.PresentationType.TALK)
        client.force_login(user)
        url = reverse("talk_list")
        response = client.get(url)
        context = response.context
        assert "rooms" in context
        assert "dates" in context
        assert "tracks" in context
        assert "presentation_types" in context

    def test_search_in_scopes(self, client: Client, user: CustomUser, event: Event) -> None:
        """Each scope finds the term only in its own field; without a scope it is found in all."""
        baker.make(Talk, event=event, title="Needle in the title")
        baker.make(Talk, event=event, title="Described", description="needle")
        baker.make(Talk, event=event, title="Summarized", abstract="needle")
        by_author = baker.make(Talk, event=event, title="Presented")
        by_author.speakers.add(baker.make(Speaker, name="Ann Needle"))
        baker.make(Talk, event=event, title="Unrelated")
        client.force_login(user)

        def found(*scopes: str) -> set[str]:
            query = {"q": "needle", "search_in": list(scopes)}
            return {talk.title for talk in client.get(reverse("talk_list"), query).context["talks"]}

        assert found("title") == {"Needle in the title"}
        assert found("description") == {"Described", "Summarized"}
        assert found("author") == {"Presented"}
        assert found("title", "author") == {"Needle in the title", "Presented"}
        everything = {"Needle in the title", "Described", "Summarized", "Presented"}
        assert found("all") == found() == everything

    def test_search_in_author_scope(self, client: Client, user: CustomUser, event: Event) -> None:
        """Scope search to the author field when search_in=author is specified."""
        talk = baker.make(Talk, event=event, title="Speaker Test")
        speaker = baker.make(Speaker, name="SpecialSpeakerName")
        talk.speakers.add(speaker)
        client.force_login(user)
        url = reverse("talk_list") + "?q=SpecialSpeakerName&search_in=author"
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        assert "Speaker Test" in response.content.decode()

    def test_event_switch_refreshes_all_dropdowns_via_htmx(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """
        Switching events via HTMX should OOB-swap all filter dropdowns.

        When a user selects a different event, stale filter values from the previous event (room,
        date, track, type) must be cleared and the dropdown options must reflect the newly selected
        event.
        """
        event_a = baker.make(Event, is_active=True)
        event_b = baker.make(Event, is_active=True)
        user.events.add(event_a, event_b)

        room_a = baker.make(Room, name="Room A")
        room_b = baker.make(Room, name="Room B")

        now = timezone.now()
        tomorrow = now + timedelta(days=1)

        baker.make(
            Talk,
            title="Event A Talk",
            event=event_a,
            room=room_a,
            start_time=now,
            track="Track A",
            presentation_type=Talk.PresentationType.TALK,
        )
        baker.make(
            Talk,
            title="Event B Talk",
            event=event_b,
            room=room_b,
            start_time=tomorrow,
            track="Track B",
            presentation_type=Talk.PresentationType.TUTORIAL,
        )

        # Request Event B while keeping stale filter values from Event A
        client.force_login(user)
        response = client.get(
            reverse("talk_list"),
            {
                "event": str(event_b.pk),
                "room": str(room_a.pk),
                "date": timezone.localdate(now).isoformat(),
                "track": "Track A",
                "presentation_type": Talk.PresentationType.TALK,
            },
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        ctx = response.context

        # All stale selections must be cleared
        assert ctx["selected_room"] == ""
        assert ctx["selected_date"] == ""
        assert ctx["selected_track"] == ""
        assert ctx["selected_type"] == ""

        # OOB swap elements for every dropdown must be present
        oob_attr = 'hx-swap-oob="true"'
        for filter_id in (
            "room-filter",
            "date-filter",
            "track-filter",
            "type-filter",
            "status-filter",
        ):
            assert f'id="{filter_id}"' in content
        assert content.count(oob_attr) == len(("room", "date", "track", "type", "status"))

        # Only Event B data should appear
        assert "Room B" in content
        assert "Track B" in content
        assert "Event B Talk" in content
        assert "Event A Talk" not in content

    def test_all_events_shows_combined_filter_options(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Selecting "All Events" should show filter options from all events."""
        event_a = baker.make(Event, is_active=True)
        event_b = baker.make(Event, is_active=True)
        user.events.add(event_a, event_b)

        room_a = baker.make(Room, name="Alpha Room")
        room_b = baker.make(Room, name="Beta Room")

        baker.make(Talk, event=event_a, room=room_a, track="ML")
        baker.make(Talk, event=event_b, room=room_b, track="Web")

        client.force_login(user)
        response = client.get(reverse("talk_list"), {"event": "all"})

        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "Alpha Room" in content
        assert "Beta Room" in content
        assert "ML" in content
        assert "Web" in content

    def test_combined_filters_with_no_matching_talks(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """Combining valid filters that have no intersection should show no talks."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)

        room_a = baker.make(Room, name="Room A")
        room_b = baker.make(Room, name="Room B")

        now = timezone.now()
        tomorrow = now + timedelta(days=1)

        # Room A has talks only today; Room B has talks only tomorrow.
        baker.make(Talk, title="Room A Today", event=event, room=room_a, start_time=now)
        baker.make(Talk, title="Room B Tomorrow", event=event, room=room_b, start_time=tomorrow)

        # Select Room A + tomorrow's date: valid individually, empty together.
        client.force_login(user)
        response = client.get(
            reverse("talk_list"),
            {
                "event": str(event.pk),
                "room": str(room_a.pk),
                "date": timezone.localdate(tomorrow).isoformat(),
            },
        )

        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "Room A Today" not in content
        assert "Room B Tomorrow" not in content
        assert "No talks found" in content

    def test_talk_list_no_n_plus_one(self, client: Client, user: CustomUser) -> None:
        """
        Rendering a busy talk_list page must not fan out to per-row queries.

        Covers the speakers prefetch, the rating-stats annotation, and the per-row
        ``get_video_link`` / ``get_transcription_url`` template calls.
        """
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        room = baker.make(Room)
        speaker = baker.make(Speaker, name="Some Speaker")
        for i in range(8):
            talk = baker.make(
                Talk,
                title=f"Listed Talk {i}",
                event=event,
                room=room,
                start_time=timezone.now() + timedelta(hours=i),
                duration=timedelta(minutes=30),
                video_link="",
            )
            talk.speakers.add(speaker)

        client.force_login(user)
        with assert_no_n_plus_one():
            response = client.get(reverse("talk_list"))
        assert response.status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestDashboardStats:
    """Tests for dashboard_stats view."""

    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> Generator[None]:
        """Clear Django cache around tests to avoid @cache_page interference."""
        cache.clear()
        yield
        cache.clear()

    def test_dashboard_stats(self, client: Client, user: CustomUser) -> None:
        """Return aggregated statistics scoped to the user's events."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        baker.make(Talk, event=event, _quantity=3)
        client.force_login(user)
        url = reverse("dashboard_stats")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "3" in content

    def test_home_dashboard_widgets_pause_polling_in_hidden_tabs(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """Home page dashboard widgets opt into data-poll-when-visible for background tabs."""
        client.force_login(user)
        html = client.get(reverse("home")).content.decode()
        assert html.count('hx-trigger="load, every 300s, poll-now"') == 2
        assert html.count("data-poll-when-visible") == 2

    @override_settings(TIME_ZONE="Europe/Berlin")
    def test_today_uses_the_local_date(
        self, client: Client, user: CustomUser, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Just after local midnight, "today" is the new local day, not the UTC one."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        # 23:30 UTC on 1 May is 01:30 on 2 May in Berlin (CEST, UTC+2).
        now = datetime(2026, 5, 1, 23, 30, tzinfo=UTC)
        # Two talks on the local day 2 May, one on 1 May: the UTC date would count 1, not 2.
        baker.make(Talk, event=event, start_time=datetime(2026, 5, 2, 8, 0, tzinfo=UTC))
        baker.make(Talk, event=event, start_time=datetime(2026, 5, 2, 12, 0, tzinfo=UTC))
        baker.make(Talk, event=event, start_time=datetime(2026, 5, 1, 18, 0, tzinfo=UTC))
        # Before the login: the session is dated by ``timezone.now`` too, and dated by the real
        # clock it counted as expired whenever the real date was a session lifetime away.
        monkeypatch.setattr(timezone, "now", lambda: now)
        client.force_login(user)

        response = client.get(reverse("dashboard_stats"))

        assert response.context["totals"]["today"] == 2

    def test_dashboard_stats_excludes_other_events(self, client: Client, user: CustomUser) -> None:
        """Stats should not include talks from events the user has no access to."""
        my_event = baker.make(Event, is_active=True)
        other_event = baker.make(Event, is_active=True)
        user.events.add(my_event)
        baker.make(Talk, event=my_event, _quantity=2)
        baker.make(Talk, event=other_event, _quantity=5)
        client.force_login(user)
        url = reverse("dashboard_stats")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        # Should show 2 (my_event), not 7 (total)
        assert "2" in content

    def test_dashboard_stats_superuser_sees_all(self, client: Client, event: Event) -> None:
        """Superusers should see stats from all active events."""
        superuser = baker.make(CustomUser, is_superuser=True, email="admin@example.com")
        event_a = baker.make(Event, is_active=True)
        event_b = baker.make(Event, is_active=True)
        baker.make(Talk, event=event_a, _quantity=3)
        baker.make(Talk, event=event_b, _quantity=4)
        client.force_login(superuser)
        url = reverse("dashboard_stats")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "7" in content

    def test_dashboard_stats_cache_varies_by_user(self, client: Client, event: Event) -> None:
        """Different users must get different cached responses."""
        event_a = baker.make(Event, name="Alpha Conf", is_active=True)
        event_b = baker.make(Event, name="Beta Conf", is_active=True)
        baker.make(Talk, event=event_a, _quantity=2)
        baker.make(Talk, event=event_b, _quantity=5)

        user_a = baker.make(CustomUser, email="a@example.com")
        user_a.events.add(event_a)
        user_b = baker.make(CustomUser, email="b@example.com")
        user_b.events.add(event_b)

        client.force_login(user_a)
        resp_a = client.get(reverse("dashboard_stats"))
        content_a = resp_a.content.decode()
        assert "2" in content_a

        client.force_login(user_b)
        resp_b = client.get(reverse("dashboard_stats"))
        content_b = resp_b.content.decode()
        assert "5" in content_b


@pytest.mark.django_db
class TestUpcomingTalks:
    """Tests for upcoming_talks view."""

    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> Generator[None]:
        """Clear Django cache around tests to avoid @cache_page interference."""
        cache.clear()
        yield
        cache.clear()

    def test_upcoming_talks(self, client: Client, user: CustomUser) -> None:
        """Return only talks scheduled in the future for the user's events."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        future = timezone.now() + timedelta(hours=2)
        baker.make(Talk, title="Upcoming Test", start_time=future, event=event)
        client.force_login(user)
        url = reverse("upcoming_talks")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        assert "Upcoming Test" in response.content.decode()

    def test_upcoming_talks_renders_tomorrow_badge(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """A talk scheduled tomorrow shows the Tomorrow badge (it never rendered before)."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        tomorrow = timezone.now() + timedelta(days=1)
        baker.make(Talk, title="Tomorrow Talk", start_time=tomorrow, event=event)
        client.force_login(user)
        response = client.get(reverse("upcoming_talks"))
        content = response.content.decode()
        assert response.status_code == HTTPStatus.OK
        assert "Tomorrow Talk" in content
        assert "Tomorrow" in content

    def test_upcoming_talks_excludes_other_events(self, client: Client, user: CustomUser) -> None:
        """Upcoming talks should not include talks from events the user cannot access."""
        my_event = baker.make(Event, is_active=True)
        other_event = baker.make(Event, is_active=True)
        user.events.add(my_event)
        future = timezone.now() + timedelta(hours=2)
        baker.make(Talk, title="My Talk", start_time=future, event=my_event)
        baker.make(Talk, title="Hidden Talk", start_time=future, event=other_event)
        client.force_login(user)
        url = reverse("upcoming_talks")
        response = client.get(url)
        content = response.content.decode()
        assert "My Talk" in content
        assert "Hidden Talk" not in content

    def test_upcoming_talks_no_n_plus_one(self, client: Client, user: CustomUser) -> None:
        """Eight upcoming talks must not trigger a query per row in the template."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        room = baker.make(Room)
        future = timezone.now() + timedelta(hours=2)
        for i in range(8):
            baker.make(
                Talk,
                title=f"Future Talk {i}",
                start_time=future + timedelta(minutes=30 * i),
                duration=timedelta(minutes=30),
                event=event,
                room=room,
                video_link="",
            )

        client.force_login(user)
        with assert_no_n_plus_one():
            response = client.get(reverse("upcoming_talks"))
        assert response.status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestMissingTalkDetails:
    """A talk without a room or a Pretalx page leaves those parts out."""

    @pytest.mark.parametrize("page", ["upcoming_talks", "talk_list", "talk_detail"])
    @pytest.mark.parametrize("link", ["", "https://pretalx.com/conf/talk/ABC123/"])
    def test_pretalx_button_needs_a_link(
        self, client: Client, user: CustomUser, event: Event, page: str, link: str
    ) -> None:
        """An empty link target would open the current page again in a new tab."""
        start = timezone.now() + timedelta(hours=2)
        talk = baker.make(Talk, event=event, start_time=start, pretalx_link=link)
        client.force_login(user)

        args = [talk.pk] if page == "talk_detail" else []
        content = client.get(reverse(page, args=args)).content.decode()

        assert talk.title in content
        assert 'href=""' not in content
        assert (f'href="{link}"' in content) is bool(link)

    def test_upcoming_card_without_a_room_has_no_room_badge(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """The badge used to read "None"."""
        start = timezone.now() + timedelta(hours=2)
        baker.make(Talk, event=event, title="No room yet", start_time=start, room=None)
        client.force_login(user)

        content = client.get(reverse("upcoming_talks")).content.decode()

        assert "No room yet" in content
        assert "None" not in content


@pytest.mark.django_db
class TestTalkRedirectView:
    """Tests for talk_redirect_view."""

    def test_redirect_by_pk(self, client: Client, user: CustomUser, event: Event) -> None:
        # Note: numeric talk IDs match <int:pk>/ (TalkDetailView) first,
        # so talk_redirect_view only handles non-numeric (pretalx) IDs.
        # We test with a pretalx-style ID that resolves via pk fallback.
        """Redirect to the talk detail page when found by pretalx ID."""
        talk = baker.make(Talk, event=event, pretalx_link="https://pretalx.com/event/talk/DEMO1")
        client.force_login(user)
        url = reverse("talk_redirect", args=["DEMO1"])
        response = client.get(url)
        assert response.status_code == HTTPStatus.FOUND
        assert str(talk.pk) in response.headers["Location"]

    def test_redirect_by_pretalx_id(self, client: Client, user: CustomUser, event: Event) -> None:
        """Redirect when the talk is found by its pretalx link slug."""
        baker.make(
            Talk,
            event=event,
            pretalx_link="https://pretalx.com/event/talk/TEST1",
        )
        client.force_login(user)
        url = reverse("talk_redirect", args=["TEST1"])
        response = client.get(url)
        assert response.status_code == HTTPStatus.FOUND

    def test_redirect_not_found(self, client: Client, user: CustomUser) -> None:
        """Return 404 when no talk matches the given slug."""
        client.force_login(user)
        url = reverse("talk_redirect", args=["NONEXISTENT"])
        response = client.get(url)
        assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.django_db
class TestStatusFilter:
    """Verify the ?status= filter splits talks into current/upcoming/completed."""

    def _make_talks(self, event: Event) -> dict[str, Talk]:
        """Build one talk for each timing bucket, all within the same event."""
        now = timezone.now()
        return {
            "current": baker.make(
                Talk,
                title="LiveTimingTalk",
                event=event,
                start_time=now - timedelta(minutes=10),
                duration=timedelta(minutes=30),
            ),
            "upcoming": baker.make(
                Talk,
                title="FutureTimingTalk",
                event=event,
                start_time=now + timedelta(hours=2),
                duration=timedelta(minutes=30),
            ),
            "completed": baker.make(
                Talk,
                title="PastTimingTalk",
                event=event,
                start_time=now - timedelta(hours=3),
                duration=timedelta(minutes=30),
            ),
        }

    @pytest.mark.parametrize(
        ("status", "visible", "hidden"),
        [
            ("current", "LiveTimingTalk", ("FutureTimingTalk", "PastTimingTalk")),
            ("upcoming", "FutureTimingTalk", ("LiveTimingTalk", "PastTimingTalk")),
            ("completed", "PastTimingTalk", ("LiveTimingTalk", "FutureTimingTalk")),
        ],
    )
    def test_status_filter(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        status: str,
        visible: str,
        hidden: tuple[str, ...],
    ) -> None:
        """Each status keyword shows only talks in that bucket."""
        self._make_talks(event)
        client.force_login(user)
        response = client.get(reverse("talk_list"), {"status": status})
        content = response.content.decode()
        assert visible in content
        for title in hidden:
            assert title not in content

    def test_unknown_status_shows_all(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """An unrecognized status string leaves the queryset unfiltered."""
        self._make_talks(event)
        client.force_login(user)
        response = client.get(reverse("talk_list"), {"status": "weird"})
        content = response.content.decode()
        for title in ("LiveTimingTalk", "FutureTimingTalk", "PastTimingTalk"):
            assert title in content


@pytest.mark.django_db
class TestDashboardStatsRecorded:
    """The 'recorded' column counts talks that resolve to a video link."""

    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> Generator[None]:
        """Clear Django cache around tests to avoid @cache_page interference."""
        cache.clear()
        yield
        cache.clear()

    @override_settings(SHOW_UPCOMING_TALKS_LINKS=True)
    def test_recorded_counts_only_talks_with_video(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """Only talks whose ``get_video_link`` resolves non-empty count as recorded."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        past = timezone.now() - timedelta(hours=2)
        baker.make(
            Talk,
            event=event,
            start_time=past,
            video_link="https://vimeo.com/1",
            room=None,
        )
        baker.make(Talk, event=event, start_time=past, video_link="", room=None)
        client.force_login(user)
        response = client.get(reverse("dashboard_stats"))
        assert response.status_code == HTTPStatus.OK
        # One recorded out of two talks.
        content = response.content.decode()
        assert "1" in content

    @pytest.mark.parametrize(("show_upcoming", "expected"), [(False, 2), (True, 3)])
    def test_recorded_matches_has_recording(
        self,
        client: Client,
        user: CustomUser,
        settings: Settings,
        show_upcoming: bool,  # noqa: FBT001
        expected: int,
    ) -> None:
        """
        The count agrees with ``Talk.has_recording`` for every kind of talk.

        Own links are counted in the database and borrowed stream links in Python, so the two halves
        must add up to the same number the per-talk rule gives.
        """
        settings.SHOW_UPCOMING_TALKS_LINKS = show_upcoming
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        room = baker.make(Room, event=event)
        now = timezone.now()
        past = now - timedelta(hours=2)
        baker.make(
            Streaming,
            room=room,
            start_time=past - timedelta(hours=1),
            end_time=now,
            video_link="https://youtube.com/live",
        )
        hour = timedelta(minutes=60)
        baker.make(Talk, event=event, start_time=past, video_link="https://v/1", room=None)
        baker.make(Talk, event=event, start_time=past, video_link="", room=room, duration=hour)
        baker.make(Talk, event=event, start_time=now + hour, video_link="https://v/2", room=None)
        baker.make(Talk, event=event, start_time=past, video_link="", room=None)
        client.force_login(user)

        response = client.get(reverse("dashboard_stats"))

        assert response.context["totals"]["recorded"] == expected
        assert expected == sum(t.has_recording() for t in Talk.objects.filter(event=event))

    def test_dashboard_stats_no_n_plus_one(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """Dashboard stats must not fan out to one Streaming query per Talk."""
        event = baker.make(Event, is_active=True)
        user.events.add(event)
        room = baker.make(Room)
        now = timezone.now()
        for i in range(10):
            baker.make(
                Talk,
                event=event,
                room=room,
                start_time=now + timedelta(hours=i),
                duration=timedelta(minutes=30),
                video_link="",
            )

        client.force_login(user)
        with assert_no_n_plus_one():
            response = client.get(reverse("dashboard_stats"))
        assert response.status_code == HTTPStatus.OK


@pytest.mark.django_db
class TestRateTalkHTMX:
    """HTMX paths through rate_talk return fragments, not redirects."""

    def test_htmx_rating_returns_widget(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """A successful HTMX rating returns both the widget and the OOB title stars."""
        talk = _started_talk(event, title="HTMX Talk")
        client.force_login(user)
        response = client.post(
            reverse("rate_talk", args=[talk.pk]),
            {"score": "5"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        # Widget + out-of-band stars both render.
        assert "rating-widget" in content
        assert "hx-swap-oob" in content

    def test_htmx_invalid_score_returns_422(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """Non-numeric scores on the HTMX path come back as a plain 422."""
        talk = _started_talk(event)
        client.force_login(user)
        response = client.post(
            reverse("rate_talk", args=[talk.pk]),
            {"score": "abc"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_htmx_score_out_of_range_returns_422(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """HTMX score=6 triggers the range branch of the validator."""
        talk = _started_talk(event)
        client.force_login(user)
        response = client.post(
            reverse("rate_talk", args=[talk.pk]),
            {"score": "42"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_htmx_comment_save_persists_and_keeps_score(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Saving a comment via HTMX stores the stripped comment without replaying defaults."""
        talk = _started_talk(event)
        client.force_login(user)
        # First, star-only click (no comment change).
        client.post(
            reverse("rate_talk", args=[talk.pk]),
            {"score": "3", "comment": "Typed but not saved"},
            HTTP_HX_REQUEST="true",
        )
        # Then explicitly save the comment.
        response = client.post(
            reverse("rate_talk", args=[talk.pk]),
            {"score": "3", "comment": "  Final comment  ", "save_comment": "1"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.OK

        rating = Rating.objects.get(talk=talk, user=user)
        assert rating.score == 3
        assert rating.comment == "Final comment"

    def test_htmx_integrity_error_returns_500(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A DB-level integrity violation during save becomes a 500 for HTMX clients."""
        talk = _started_talk(event)

        def boom(**_kwargs: object) -> None:
            msg = "unique constraint"
            raise IntegrityError(msg)

        monkeypatch.setattr(Rating.objects, "update_or_create", boom)
        client.force_login(user)
        response = client.post(
            reverse("rate_talk", args=[talk.pk]),
            {"score": "4"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR


def _started_talk(event: Event, **kwargs: Any) -> Talk:
    """Return a talk that began an hour ago, so it may be rated."""
    talk: Talk = baker.make(
        Talk, event=event, start_time=timezone.now() - timedelta(hours=1), **kwargs
    )
    return talk


@pytest.mark.django_db
class TestWhoMayRate:
    """A rating needs a started talk and a relationship with the event, besides a login."""

    def _rate(self, client: Client, talk: Talk) -> int:
        response = client.post(
            reverse("rate_talk", args=[talk.pk]), {"score": "4"}, HTTP_HX_REQUEST="true"
        )
        return response.status_code

    def test_member_may_rate_started_talk(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """A ticket holder rates a talk that has begun."""
        talk = _started_talk(event)
        client.force_login(user)
        assert self._rate(client, talk) == HTTPStatus.OK
        assert Rating.objects.filter(talk=talk, user=user).exists()

    @pytest.mark.parametrize(
        "start", [timedelta(hours=1), None], ids=["later today", "unscheduled"]
    )
    def test_talk_not_started_is_refused(
        self, client: Client, user: CustomUser, event: Event, start: timedelta | None
    ) -> None:
        """Nobody can judge a talk before it starts, including one with no slot yet."""
        start_time = timezone.now() + start if start else FAR_FUTURE
        talk = baker.make(Talk, event=event, start_time=start_time)
        client.force_login(user)
        assert self._rate(client, talk) == HTTPStatus.FORBIDDEN
        assert not Rating.objects.filter(talk=talk).exists()

    def test_non_member_of_ticketed_event_is_refused(self, client: Client, event: Event) -> None:
        """Seeing a listed talk is not enough: rating needs a ticket for a non-public event."""
        event.visibility = Event.Visibility.SCHEDULE_ONLY
        event.save()
        talk = _started_talk(event)
        stranger = baker.make(CustomUser, email="stranger@example.com")
        client.force_login(stranger)
        assert self._rate(client, talk) == HTTPStatus.FORBIDDEN

    def test_detail_page_hides_widget_until_talk_starts(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """The widget appears only when the rating would be accepted."""
        later = baker.make(Talk, event=event, start_time=timezone.now() + timedelta(hours=1))
        started = _started_talk(event)
        client.force_login(user)
        later_page = client.get(reverse("talk_detail", args=[later.pk])).content.decode()
        started_page = client.get(reverse("talk_detail", args=[started.pk])).content.decode()
        assert 'id="rating-widget"' not in later_page
        assert 'id="rating-widget"' in started_page

    def test_message_without_javascript_shows_on_talk_page(
        self, client: Client, user: CustomUser, event: Event
    ) -> None:
        """A plain form post redirects to the talk page, which shows the queued message."""
        talk = _started_talk(event)
        client.force_login(user)
        response = client.post(reverse("rate_talk", args=[talk.pk]), {"score": "4"}, follow=True)
        assert "Your rating has been submitted!" in response.content.decode()


@pytest.mark.django_db
class TestUnscheduledTalksAreNotUpcoming:
    """A talk with no slot yet sits at the 2050 sentinel and must not pass as an upcoming talk."""

    @pytest.fixture
    def talks(self, event: Event) -> tuple[Talk, Talk]:
        """One talk with a real slot tomorrow, one still at the ``FAR_FUTURE`` sentinel."""
        scheduled = baker.make(
            Talk, title="ScheduledTalk", event=event, start_time=timezone.now() + timedelta(days=1)
        )
        unscheduled = baker.make(Talk, title="UnscheduledTalk", event=event, start_time=FAR_FUTURE)
        return scheduled, unscheduled

    def test_upcoming_widget_skips_unscheduled(
        self, client: Client, user: CustomUser, talks: tuple[Talk, Talk]
    ) -> None:
        """The home page widget lists only talks that have a real slot."""
        client.force_login(user)
        content = client.get(reverse("upcoming_talks")).content.decode()
        assert "ScheduledTalk" in content
        assert "UnscheduledTalk" not in content

    def test_upcoming_status_filter_skips_unscheduled(
        self, client: Client, user: CustomUser, talks: tuple[Talk, Talk]
    ) -> None:
        """``?status=upcoming`` on the talk list leaves out talks with no slot."""
        client.force_login(user)
        content = client.get(reverse("talk_list"), {"status": "upcoming"}).content.decode()
        assert "ScheduledTalk" in content
        assert "UnscheduledTalk" not in content

    def test_unfiltered_list_still_shows_unscheduled(
        self, client: Client, user: CustomUser, talks: tuple[Talk, Talk]
    ) -> None:
        """Before the schedule is out, the plain list is the only place to see accepted talks."""
        client.force_login(user)
        content = client.get(reverse("talk_list")).content.decode()
        assert "UnscheduledTalk" in content

    def test_date_dropdown_skips_sentinel(
        self, client: Client, user: CustomUser, talks: tuple[Talk, Talk]
    ) -> None:
        """The sentinel is not a day to offer, and must not make the event look multi-year."""
        client.force_login(user)
        context = client.get(reverse("talk_list")).context
        assert FAR_FUTURE.year not in {d.year for d in context["dates"]}
        assert context["has_multiple_years"] is False

    def test_unscheduled_talk_hides_sentinel_in_list_and_detail(
        self, client: Client, user: CustomUser, event: Event, talks: tuple[Talk, Talk]
    ) -> None:
        """Unscheduled talks show an unscheduled label instead of 2050, None, or a grid link."""
        _scheduled, unscheduled = talks
        assert not unscheduled.is_scheduled
        assert not unscheduled.is_upcoming()

        user.staff_events.add(event)
        client.force_login(user)

        list_html = client.get(reverse("talk_list")).content.decode()
        assert "UNSCHEDULED" in list_html

        detail_response = client.get(reverse("talk_detail", args=[unscheduled.pk]))
        detail_html = detail_response.content.decode()
        assert detail_response.status_code == HTTPStatus.OK
        assert "2050" not in detail_html
        assert "Unscheduled" in detail_html
        assert detail_response.context["staff_grid_url"] == ""
