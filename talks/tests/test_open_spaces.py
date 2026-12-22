"""Tests for the opt-in Open Spaces / BoF / Lightning Talk signup board."""

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.forms_open_spaces import session_window
from talks.models import OpenSpaceSession, Talk
from talks.views_open_spaces import _OPEN_SPACE_BURST_LIMIT
from users.merge import move_owned_rows
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test import Client


@pytest.mark.django_db
class TestOpenSpacesBoard:
    """Attendees propose, join, and cancel hallway-track sessions on opt-in events."""

    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> None:
        cache.clear()

    def test_propose_join_and_cancel_workflow(self, client: Client) -> None:
        """Full attendee + moderator flow on an event with open_spaces_enabled=True."""
        event = Event.objects.create(
            name="Hallway Conf",
            slug="hallway-conf",
            is_active=True,
            open_spaces_enabled=True,
        )
        alice = CustomUser.objects.create_user(email="alice-os@example.com")
        alice.first_name = "Alice"
        alice.last_name = "Lovelace"
        alice.save(update_fields=["first_name", "last_name"])
        bob = CustomUser.objects.create_user(email="bob-os@example.com")
        mod = CustomUser.objects.create_user(email="mod-os@example.com")
        alice.events.add(event)
        bob.events.add(event)
        mod.events.add(event)
        mod.moderated_events.add(event)

        client.force_login(alice)
        board_url = reverse("open_spaces_board")
        assert client.get(board_url).status_code == HTTPStatus.OK

        # Propose a BoF session
        create_resp = client.post(
            reverse("open_space_create"),
            {
                "event": event.pk,
                "kind": OpenSpaceSession.Kind.BOF,
                "title": "Django 6 Migration Stories",
                "description": "Share tips on upgrading.",
                "room_or_location": "Lounge Table 3",
            },
        )
        assert create_resp.status_code == HTTPStatus.FOUND
        session = OpenSpaceSession.objects.get(event=event)
        assert str(session) == "hallway-conf: Django 6 Migration Stories"
        assert session.interested_users.filter(pk=alice.pk).exists()

        # Bob sees it (including Alice's full name) and toggles interest via HTMX
        client.force_login(bob)
        board_html = client.get(board_url).content.decode()
        assert "Django 6 Migration Stories" in board_html
        assert "Alice Lovelace" in board_html
        interest_url = reverse("open_space_toggle_interest", kwargs={"session_id": session.pk})
        join_resp = client.post(interest_url, HTTP_HX_REQUEST="true")
        assert join_resp.status_code == HTTPStatus.OK
        assert "(2)" in join_resp.content.decode()

        # Bob cannot cancel Alice's session
        cancel_url = reverse("open_space_cancel", kwargs={"session_id": session.pk})
        assert client.post(cancel_url).status_code == HTTPStatus.FORBIDDEN

        # Event moderator CAN cancel it
        client.force_login(mod)
        mod_cancel = client.post(cancel_url, HTTP_HX_REQUEST="true")
        assert mod_cancel.status_code == HTTPStatus.OK
        session.refresh_from_db()
        assert session.is_cancelled is True

        # Cancelled session rejects new interest toggles
        assert client.post(interest_url).status_code == HTTPStatus.BAD_REQUEST

    def test_disabled_event_returns_empty_board_and_404_on_create(self, client: Client) -> None:
        """Events with open_spaces_enabled=False cannot create sessions."""
        disabled = Event.objects.create(
            name="Closed OS Conf",
            slug="closed-os-conf",
            is_active=True,
            open_spaces_enabled=False,
        )
        user = CustomUser.objects.create_user(email="u-os@example.com")
        user.events.add(disabled)
        client.force_login(user)

        board = client.get(reverse("open_spaces_board"))
        assert board.status_code == HTTPStatus.OK
        assert "not enabled" in board.content.decode()

        create = client.post(
            reverse("open_space_create"),
            {"event": disabled.pk, "title": "Should fail"},
        )
        assert create.status_code == HTTPStatus.NOT_FOUND

    def test_account_merge_transfers_proposals_and_interests(self) -> None:
        """Merging accounts moves both proposed Open Spaces and M2M interests to the target."""
        event = Event.objects.create(
            name="Merge OS Conf",
            slug="merge-os-conf",
            open_spaces_enabled=True,
        )
        orphan = CustomUser.objects.create_user(email="orphan-os@example.com")
        target = CustomUser.objects.create_user(email="target-os@example.com")
        session = OpenSpaceSession.objects.create(
            event=event,
            proposer=orphan,
            title="Orphan BoF",
        )
        session.interested_users.add(orphan)

        move_owned_rows(orphan, target)

        session.refresh_from_db()
        assert session.proposer_id == target.pk
        assert session.interested_users.filter(pk=target.pk).exists()

    def test_schedule_only_non_member_cannot_participate(self, client: Client) -> None:
        """Non-ticket holders on a SCHEDULE_ONLY event cannot view, propose, or join sessions."""
        event = Event.objects.create(
            name="Schedule Only Conf",
            slug="schedule-only-os",
            is_active=True,
            visibility=Event.Visibility.SCHEDULE_ONLY,
            open_spaces_enabled=True,
        )
        member = CustomUser.objects.create_user(email="member-so@example.com")
        member.events.add(event)
        outsider = CustomUser.objects.create_user(email="outsider-so@example.com")

        existing = OpenSpaceSession.objects.create(
            event=event,
            proposer=member,
            title="Member BoF",
        )

        client.force_login(outsider)
        board = client.get(f"{reverse('open_spaces_board')}?event={event.pk}")
        assert board.status_code == HTTPStatus.OK
        assert "Member BoF" not in board.content.decode()
        assert "not enabled" in board.content.decode()

        assert (
            client.post(
                reverse("open_space_create"),
                {"event": event.pk, "title": "Outsider BoF"},
            ).status_code
            == HTTPStatus.NOT_FOUND
        )
        assert (
            client.post(
                reverse("open_space_toggle_interest", kwargs={"session_id": existing.pk}),
            ).status_code
            == HTTPStatus.NOT_FOUND
        )

    def test_invalid_starts_at_and_blank_title_flash_messages_and_refund_limit(
        self,
        client: Client,
    ) -> None:
        """Impossible dates and blank titles redirect with an alert instead of 500."""
        event = Event.objects.create(
            name="Date Validation Conf",
            slug="date-val-os",
            is_active=True,
            visibility=Event.Visibility.PUBLIC,
            open_spaces_enabled=True,
        )
        user = CustomUser.objects.create_user(email="date-os@example.com")
        client.force_login(user)

        bad_date = client.post(
            reverse("open_space_create"),
            {"event": event.pk, "title": "Bad Date BoF", "starts_at": "2026-02-31T10:00"},
            follow=True,
        )
        assert bad_date.status_code == HTTPStatus.OK
        assert "valid start date" in bad_date.content.decode()
        assert not OpenSpaceSession.objects.filter(event=event).exists()

        blank = client.post(
            reverse("open_space_create"),
            {"event": event.pk, "title": "   "},
            follow=True,
        )
        assert blank.status_code == HTTPStatus.OK
        assert "Please enter a title" in blank.content.decode()

    @pytest.mark.parametrize(
        "starts_at",
        [
            "9999-12-31T23:59",
            "9999-12-31T23:59-12:00",
            "0001-01-01T00:00",
            "0001-01-01T00:00+12:00",
            "2026-06-01T10:00",
        ],
    )
    def test_start_time_far_from_the_event_is_refused(self, client: Client, starts_at: str) -> None:
        """A start time outside the event's dates is an error message, never a 500."""
        event = self._event_with_a_talk()
        client.force_login(CustomUser.objects.create_user(email="far-os@example.com"))

        response = client.post(
            reverse("open_space_create"),
            {"event": event.pk, "title": "Far away", "starts_at": starts_at},
            follow=True,
        )

        assert response.status_code == HTTPStatus.OK
        assert "valid start date" in response.content.decode()
        assert not OpenSpaceSession.objects.exists()

    def test_start_time_near_the_event_is_stored(self, client: Client) -> None:
        """A sprint the day after the last talk is fine, and is read in the site's time zone."""
        event = self._event_with_a_talk()
        client.force_login(CustomUser.objects.create_user(email="near-os@example.com"))

        client.post(
            reverse("open_space_create"),
            {"event": event.pk, "title": "Sprint", "starts_at": "2026-04-15T10:00"},
        )

        session = OpenSpaceSession.objects.get()
        assert session.starts_at == timezone.make_aware(datetime(2026, 4, 15, 10, 0))  # noqa: DTZ001

    @staticmethod
    def _event_with_a_talk() -> Event:
        """Return a public event whose only scheduled talk is on 14 April 2026."""
        event = Event.objects.create(
            name="Window Conf",
            slug="window-os",
            visibility=Event.Visibility.PUBLIC,
            open_spaces_enabled=True,
        )
        baker.make(Talk, event=event, start_time=datetime(2026, 4, 14, 10, 0, tzinfo=UTC))
        # The sentinel slot must not stretch the window to 2050.
        baker.make(Talk, event=event)
        return event

    @pytest.mark.parametrize("year", [2030, None])
    def test_window_without_scheduled_talks(self, year: int | None) -> None:
        """Before the programme exists, the event's year or today sets the window."""
        event = Event.objects.create(name="Empty Conf", slug="empty-os", year=year)

        earliest, latest = session_window(event)

        middle = datetime(year, 6, 1, tzinfo=UTC) if year else timezone.now()
        assert earliest < middle < latest
        assert latest - earliest < timedelta(days=800)

    def test_create_rate_limit_enforced_and_moderators_exempt(self, client: Client) -> None:
        """Regular attendees hit the burst rate limit; event moderators are exempt."""
        event = Event.objects.create(
            name="Rate Limit Conf",
            slug="rl-os",
            is_active=True,
            open_spaces_enabled=True,
        )
        attendee = CustomUser.objects.create_user(email="rl-attendee@example.com")
        mod = CustomUser.objects.create_user(email="rl-mod@example.com")
        attendee.events.add(event)
        mod.moderated_events.add(event)

        client.force_login(attendee)
        for i in range(_OPEN_SPACE_BURST_LIMIT.limit):
            resp = client.post(
                reverse("open_space_create"),
                {"event": event.pk, "title": f"Session {i}"},
            )
            assert resp.status_code == HTTPStatus.FOUND

        blocked = client.post(
            reverse("open_space_create"),
            {"event": event.pk, "title": "Over limit"},
            follow=True,
        )
        assert blocked.status_code == HTTPStatus.OK
        assert "too many sessions" in blocked.content.decode()
        assert OpenSpaceSession.objects.filter(event=event).count() == _OPEN_SPACE_BURST_LIMIT.limit

        client.force_login(mod)
        for i in range(_OPEN_SPACE_BURST_LIMIT.limit + 1):
            resp = client.post(
                reverse("open_space_create"),
                {"event": event.pk, "title": f"Mod Session {i}"},
            )
            assert resp.status_code == HTTPStatus.FOUND
        assert (
            OpenSpaceSession.objects.filter(event=event, proposer=mod).count()
            == _OPEN_SPACE_BURST_LIMIT.limit + 1
        )

    def test_nav_and_profile_discoverability_links(self, client: Client) -> None:
        """Open Spaces link shows only when enabled for the attendee; profile links notes export."""
        event = Event.objects.create(
            name="Nav Conf",
            slug="nav-os",
            is_active=True,
            open_spaces_enabled=True,
        )
        member = CustomUser.objects.create_user(email="nav-member@example.com")
        member.events.add(event)
        client.force_login(member)

        home_html = client.get(reverse("home")).content.decode()
        assert reverse("open_spaces_board") in home_html
        assert reverse("speaker_list") in home_html

        profile_html = client.get(reverse("user_profile")).content.decode()
        assert reverse("export_notes_markdown") in profile_html
        assert 'id="saved-calendar-feed"' in profile_html

        event.open_spaces_enabled = False
        event.save(update_fields=["open_spaces_enabled"])
        cache.clear()
        home_disabled = client.get(reverse("home")).content.decode()
        assert reverse("open_spaces_board") not in home_disabled
