"""Multi-actor Django Client acceptance user journeys for attendees, speakers, and organizers."""

import json
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx
import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from icalendar import Calendar
from model_bakery import baker

from events.models import Event
from talks.management.commands._pretalx.apply import apply_change
from talks.models import PendingPretalxChange, Rating, Room, SavedTalk, Speaker, Talk
from talks.models_qa import Answer, Question
from users.models import CustomUser
from users.pending_access import PendingAccess


if TYPE_CHECKING:
    import respx


@pytest.mark.django_db
class TestAttendeeAndOrganizerJourneys:
    """End-to-end HTTP journeys exercising multi-step conference flows."""

    def test_attendee_anonymous_to_signed_in_bookmark_qa_rate_and_ical(self) -> None:
        """Anonymous browse -> login grant -> bookmark merge -> Q&A -> rate -> iCal export."""
        event = Event.objects.create(
            name="Journey Conf",
            slug="journey-conf",
            year=2099,
            visibility=Event.Visibility.PUBLIC,
            qa_mode=Event.QAMode.OPEN,
        )
        room = Room.objects.create(event=event, name="Main Stage")
        now = timezone.now()
        talk = baker.make(
            Talk,
            event=event,
            room=room,
            title="Keynote Journey",
            start_time=now - timedelta(minutes=15),
            duration=timedelta(minutes=45),
        )

        # 1. Anonymous attendee browses the public schedule and talk detail.
        anon = Client()
        assert anon.get(reverse("schedule")).status_code == HTTPStatus.OK
        detail_resp = anon.get(reverse("talk_detail", args=[talk.pk]))
        assert "Keynote Journey" in detail_resp.content.decode()

        # 2. Attendee authenticates and receives PendingAccess event membership.
        user = baker.make(CustomUser, email="journey-attendee@example.com")
        PendingAccess(event_id=event.pk, source="open_registration").apply(user)
        assert user.events.filter(pk=event.pk).exists()

        attendee = Client()
        attendee.force_login(user)

        # 3. Client merges anonymous localStorage bookmarks on post-login load.
        merge_resp = attendee.post(
            reverse("merge_saved_talks"),
            data=json.dumps({"ids": [talk.pk]}),
            content_type="application/json",
        )
        assert merge_resp.status_code == HTTPStatus.OK
        assert SavedTalk.objects.filter(user=user, talk=talk).exists()

        # 4. Attendee submits a Q&A question and rates the started talk.
        qa_resp = attendee.post(
            reverse("question_create", args=[talk.pk]),
            {"content": "Will the slides be published after the talk?"},
            HTTP_HX_REQUEST="true",
        )
        assert qa_resp.status_code == HTTPStatus.OK
        question = Question.objects.get(talk=talk, user=user)

        rate_resp = attendee.post(
            reverse("rate_talk", args=[talk.pk]),
            {"score": "5", "comment": "Great keynote!"},
            HTTP_HX_REQUEST="true",
        )
        assert rate_resp.status_code == HTTPStatus.OK
        assert Rating.objects.get(talk=talk, user=user).score == 5  # noqa: PLR2004

        # 5. Attendee marks the bookmarked talk and exports their day as valid RFC 5545 iCalendar.
        assert (
            attendee.post(reverse("toggle_going", args=[talk.pk])).status_code == HTTPStatus.FOUND
        )
        ical_resp = attendee.get(reverse("saved_talks_ical"))
        assert ical_resp.status_code == HTTPStatus.OK
        cal = Calendar.from_ical(ical_resp.content)
        summaries = [str(ev["SUMMARY"]) for ev in cal.walk("VEVENT")]
        assert summaries == ["Keynote Journey"]
        assert question.status == Question.Status.APPROVED

    def test_moderated_qa_multi_actor_lifecycle(self) -> None:
        """Asker submits -> held pending -> moderator approves -> peer votes -> speaker answers."""
        event = Event.objects.create(
            name="Moderated Conf",
            slug="moderated-conf",
            year=2099,
            visibility=Event.Visibility.PUBLIC,
            qa_mode=Event.QAMode.MODERATED,
        )
        talk = baker.make(Talk, event=event, title="Deep Dive Talk")

        asker = baker.make(CustomUser, email="asker-j@example.com")
        peer = baker.make(CustomUser, email="peer-j@example.com")
        moderator = baker.make(CustomUser, email="mod-j@example.com")
        speaker_user = baker.make(CustomUser, email="speaker-j@example.com")
        for u in (asker, peer, moderator, speaker_user):
            u.events.add(event)
        moderator.moderated_events.add(event)
        speaker = Speaker.objects.create(name="Grace Speaker", user=speaker_user)
        talk.speakers.add(speaker)

        asker_client, peer_client, mod_client, speaker_client = (
            Client(),
            Client(),
            Client(),
            Client(),
        )
        asker_client.force_login(asker)
        peer_client.force_login(peer)
        mod_client.force_login(moderator)
        speaker_client.force_login(speaker_user)

        # 1. Asker submits a question; in MODERATED mode it is held pending and hidden from peers.
        body = "How does garbage collection handle cycles in Python 3.14?"
        create_resp = asker_client.post(
            reverse("question_create", args=[talk.pk]),
            {"content": body},
            HTTP_HX_REQUEST="true",
        )
        assert create_resp.status_code == HTTPStatus.OK
        question = Question.objects.get(talk=talk, user=asker)
        assert question.status == Question.Status.PENDING
        peer_before = peer_client.get(reverse("talk_questions", args=[talk.pk])).content.decode()
        assert body not in peer_before

        # 2. Event moderator approves the pending question.
        approve_resp = mod_client.post(
            reverse("question_approve", args=[question.pk]),
            {"seen": question.content_digest},
            HTTP_HX_REQUEST="true",
        )
        assert approve_resp.status_code == HTTPStatus.OK
        question.refresh_from_db()
        assert question.status == Question.Status.APPROVED

        # 3. Peer now sees the approved question and votes for it.
        peer_html = peer_client.get(reverse("talk_questions", args=[talk.pk])).content.decode()
        assert body in peer_html
        vote_resp = peer_client.post(
            reverse("question_vote", args=[question.pk]),
            HTTP_HX_REQUEST="true",
        )
        assert vote_resp.status_code == HTTPStatus.OK
        assert question.votes.count() == 2  # noqa: PLR2004

        # 4. Linked speaker posts an official answer; it renders on talk detail too.
        ans_text = "CPython uses incremental cyclic GC alongside reference counting."
        ans_resp = speaker_client.post(
            reverse("question_answer", args=[question.pk]),
            {"content": ans_text, "seen": question.content_digest},
            HTTP_HX_REQUEST="true",
        )
        assert ans_resp.status_code == HTTPStatus.OK
        assert Answer.objects.filter(question=question, is_official=True).exists()
        detail_html = peer_client.get(reverse("talk_detail", args=[talk.pk])).content.decode()
        assert ans_text in detail_html

    def test_organizer_pretalx_detect_apply_and_public_schedule_render(
        self,
        httpx2_mock: respx.Router,
    ) -> None:
        """Detect Pretalx submissions -> apply pending change -> verify talk on schedule/detail."""
        event = Event.objects.create(
            name="Pretalx Journey",
            slug="pretalx-journey",
            year=2099,
            visibility=Event.Visibility.PUBLIC,
        )
        start_dt = (timezone.now() + timedelta(days=1)).replace(
            hour=10,
            minute=0,
            second=0,
            microsecond=0,
        )
        end_dt = start_dt + timedelta(minutes=30)

        httpx2_mock.get(
            host="pretalx.com",
            path="/api/events/pretalx-journey/submissions/",
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "count": 1,
                    "next": None,
                    "results": [
                        {
                            "code": "JRN123",
                            "state": "confirmed",
                            "title": "Imported Journey Talk",
                            "abstract": "Imported abstract text.",
                            "description": "Imported description text.",
                            "duration": 30,
                            "submission_type": {"id": 1, "name": {"en": "Talk"}},
                            "track": {"id": 1, "name": {"en": "Python"}},
                            "speakers": [
                                {
                                    "code": "SPK1",
                                    "name": "Journey Speaker",
                                    "biography": "Writes Python.",
                                    "avatar_url": "",
                                },
                            ],
                            "slots": [
                                {
                                    "start": start_dt.isoformat(),
                                    "end": end_dt.isoformat(),
                                    "room": {"name": {"en": "Room Alpha"}},
                                },
                            ],
                        },
                    ],
                },
            ),
        )

        # 1. Detect changes without touching Talk table yet.
        call_command(
            "import_pretalx_talks",
            "--event-slug",
            "pretalx-journey",
            "--detect-only",
            "--no-use-cache",
            "--skip-images",
        )
        pending = PendingPretalxChange.objects.get(event=event, pretalx_code="JRN123")
        assert not Talk.objects.filter(event=event, pretalx_code="JRN123").exists()

        # 2. Apply the pending change as an organizer.
        admin_user = baker.make(CustomUser, email="org-j@example.com", is_superuser=True)
        applied_talk = apply_change(pending, user=admin_user)
        assert applied_talk is not None
        assert applied_talk.title == "Imported Journey Talk"

        # 3. Public visitor sees the imported talk on both schedule and detail pages.
        anon = Client()
        sched_html = anon.get(
            reverse("schedule"),
            {"event": event.pk, "date": start_dt.date().isoformat()},
        ).content.decode()
        assert "Imported Journey Talk" in sched_html
        detail_html = anon.get(reverse("talk_detail", args=[applied_talk.pk])).content.decode()
        assert "Journey Speaker" in detail_html
        assert "Imported description text." in detail_html
