"""Tests for the subscribable signed saved-talks iCalendar feed."""

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.models import Room, SavedTalk, Talk
from talks.models_rating import AttendeeCalendarToken
from talks.views_ical import sign_saved_calendar_token
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test import Client


@pytest.mark.django_db
class TestSavedTalksCalendarFeed:
    """Create, subscribe, rotate, and revoke signed saved-talks calendar feeds."""

    def test_create_subscribe_rotate_and_revoke_lifecycle(self, client: Client) -> None:
        """Full lifecycle: create link, fetch feed anonymously, rotate breaks old link, revoke."""
        event = Event.objects.create(name="Feed Conf", slug="feed-conf", is_active=True)
        other_event = Event.objects.create(name="Other Conf", slug="other-conf", is_active=True)
        user = CustomUser.objects.create_user(email="feeduser@example.com")
        user.events.add(event)

        room = baker.make(Room, name="Main Hall", event=event)
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            title="Subscribed Talk",
            start_time=datetime(2026, 4, 15, 10, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
        )
        inaccessible_talk = baker.make(
            Talk,
            event=other_event,
            title="Hidden Talk",
            start_time=datetime(2026, 4, 15, 11, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
        )
        only_saved = baker.make(
            Talk,
            event=event,
            title="Watch Later",
            start_time=talk.start_time,
            duration=talk.duration,
        )
        SavedTalk.objects.create(user=user, talk=talk, going=True)
        SavedTalk.objects.create(user=user, talk=inaccessible_talk, going=True)
        SavedTalk.objects.create(user=user, talk=only_saved)

        # Profile initially has no feed link
        client.force_login(user)
        profile_before = client.get(reverse("user_profile"))
        assert profile_before.status_code == HTTPStatus.OK
        assert profile_before.context["saved_feed_url"] == ""

        # Create feed token
        resp_create = client.post(reverse("saved_talks_feed_rotate"))
        assert resp_create.status_code == HTTPStatus.FOUND

        token_row = AttendeeCalendarToken.objects.get(user=user)
        assert str(token_row) == f"Saved-talks calendar token for {user}"
        first_signed = sign_saved_calendar_token(token_row)

        # Profile now displays webcal:// and https:// URLs
        profile_after = client.get(reverse("user_profile"))
        assert first_signed in profile_after.context["saved_feed_url"]
        assert profile_after.context["saved_webcal_url"].startswith("webcal://")

        # Anonymous calendar client fetches feed using signed token
        client.logout()
        feed_url = reverse("saved_talks_feed", kwargs={"signed_token": first_signed})
        feed_resp = client.get(feed_url)
        assert feed_resp.status_code == HTTPStatus.OK
        assert feed_resp["Content-Type"] == "text/calendar; charset=utf-8"
        assert "inline" in feed_resp["Content-Disposition"]
        assert "private" in feed_resp["Cache-Control"]
        assert "no-cache" in feed_resp["Cache-Control"]
        body = feed_resp.content.decode()
        assert "Subscribed Talk" in body
        assert "Hidden Talk" not in body
        assert "Watch Later" not in body

        # Rotate token -> old link immediately returns 404, new link works
        client.force_login(user)
        assert client.post(reverse("saved_talks_feed_rotate")).status_code == HTTPStatus.FOUND
        token_row.refresh_from_db()
        second_signed = sign_saved_calendar_token(token_row)
        assert second_signed != first_signed

        client.logout()
        assert client.get(feed_url).status_code == HTTPStatus.NOT_FOUND
        second_url = reverse("saved_talks_feed", kwargs={"signed_token": second_signed})
        assert client.get(second_url).status_code == HTTPStatus.OK

        # Revoke token -> link returns 404
        client.force_login(user)
        assert client.post(reverse("saved_talks_feed_revoke")).status_code == HTTPStatus.FOUND
        client.logout()
        assert client.get(second_url).status_code == HTTPStatus.NOT_FOUND

    def test_invalid_tampered_or_inactive_user_tokens_return_404(self, client: Client) -> None:
        """Bad signatures, malformed payloads, and deactivated users all answer 404."""
        user = CustomUser.objects.create_user(email="inactive@example.com")
        token_row = AttendeeCalendarToken.objects.create(user=user)
        signed = sign_saved_calendar_token(token_row)

        # Tampered token
        bad_url = reverse("saved_talks_feed", kwargs={"signed_token": f"{signed}tampered"})
        assert client.get(bad_url).status_code == HTTPStatus.NOT_FOUND

        # Deactivated user
        user.is_active = False
        user.save(update_fields=["is_active"])
        url = reverse("saved_talks_feed", kwargs={"signed_token": signed})
        assert client.get(url).status_code == HTTPStatus.NOT_FOUND
