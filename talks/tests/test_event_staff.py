"""
Tests for per-event staff: someone who moderates one event and is a plain attendee at another.

Every test uses the same person, a member of two events and staff for only the first. Each feature
that used to ask "is this user staff?" now has to give them one answer per event.
"""

from datetime import datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.contrib.auth.models import AnonymousUser
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing.access import event_volunteers
from staffing.models import Assignment, StaffRole
from talks.models import Room, Talk, is_qa_moderator, user_can_join_qa
from talks.models_qa import Question
from talks.models_rating import Rating
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test import Client
    from pytest_django import Settings


def _morning() -> datetime:
    """Return today at 10:00 so the chair grid's date resolution never straddles midnight."""
    return timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)


@pytest.fixture
def staffed_event() -> Event:
    """Return the event the event-staff user moderates."""
    return Event.objects.create(slug="staffed", name="Staffed", year=2099)


@pytest.fixture
def other_event() -> Event:
    """Return a second event, where the same user is only an attendee."""
    return Event.objects.create(slug="other", name="Other", year=2098)


def _chair_role(talk: Talk) -> StaffRole:
    """Return the "Session Chair" role that the talk's event got when it was created."""
    return StaffRole.objects.get(event_id=talk.event_id)


def _chair_url(action: str, talk: Talk) -> str:
    """Return the URL to assign slot 0 of the chair role of *talk*."""
    return reverse(f"staffing_{action}", args=["talk", talk.pk, _chair_role(talk).pk, 0])


def _chairs(talk: Talk) -> list[CustomUser]:
    """Return who chairs *talk*."""
    return [a.user for a in Assignment.objects.filter(talk=talk).select_related("user")]


def _talk(event: Event, title: str) -> Talk:
    """Create a scheduled talk with a room, so it shows up on the staffing grid."""
    return baker.make(
        Talk,
        title=title,
        event=event,
        room=baker.make(Room, name=f"{title} room", event=event),
        start_time=_morning(),
        duration=timedelta(minutes=30),
    )


@pytest.fixture
def staffed_talk(staffed_event: Event) -> Talk:
    """Return a talk on the event the user moderates."""
    return _talk(staffed_event, "Staffed talk")


@pytest.fixture
def other_talk(other_event: Event) -> Talk:
    """Return a talk on the event where the user is only an attendee."""
    return _talk(other_event, "Other talk")


@pytest.fixture
def event_staff(staffed_event: Event, other_event: Event) -> CustomUser:
    """Return a member of both events who is staff for the first one only, without staff status."""
    user = baker.make(CustomUser, email="eventstaff@example.com", is_staff=False)
    user.events.add(staffed_event, other_event)
    user.staff_events.add(staffed_event)
    user.moderated_events.add(staffed_event)
    return user


@pytest.fixture
def admin_user() -> CustomUser:
    """Return a superuser, who may assign any moderator as chair."""
    return CustomUser.objects.create_superuser(
        email="admin@example.com",
        password="event-staff-2099!",
    )


def _pending_question(talk: Talk) -> Question:
    """Create a held question by some other attendee, visible only to the talk's moderators."""
    asker = baker.make(CustomUser, email=f"asker-{talk.pk}@example.com")
    asker.events.add(talk.event)
    return baker.make(
        Question,
        talk=talk,
        user=asker,
        content=f"Held question on {talk.title}",
        status=Question.Status.PENDING,
    )


@pytest.mark.django_db
class TestModeratorPredicate:
    """The one rule everything else asks: does this user moderate this event."""

    def test_event_staff_moderates_only_their_event(
        self,
        event_staff: CustomUser,
        staffed_event: Event,
        other_event: Event,
    ) -> None:
        """Staff for one event is a moderator there and nowhere else."""
        assert is_qa_moderator(event_staff, staffed_event) is True
        assert is_qa_moderator(event_staff, other_event) is False

    def test_event_staff_is_not_a_moderator_without_an_event(self, event_staff: CustomUser) -> None:
        """With no event in play, only site-wide moderators count."""
        assert is_qa_moderator(event_staff, None) is False

    def test_staff_status_moderates_nothing(self, other_event: Event) -> None:
        """Staff status opens the admin site; moderating an event takes being its staff."""
        staff = baker.make(CustomUser, email="staff@example.com", is_staff=True)
        staff.events.add(other_event)
        assert is_qa_moderator(staff, other_event) is False
        assert is_qa_moderator(staff, None) is False
        assert staff.moderates_any_event is False

    def test_anonymous_moderates_nothing(self, staffed_event: Event) -> None:
        """An anonymous visitor is never a moderator."""
        assert is_qa_moderator(AnonymousUser(), staffed_event) is False

    def test_moderates_any_event(self, event_staff: CustomUser) -> None:
        """Event staff count as moderators for the pages that are not about one event."""
        attendee = baker.make(CustomUser, email="attendee@example.com")
        assert event_staff.moderates_any_event is True
        assert attendee.moderates_any_event is False

    def test_event_staff_may_join_the_qa_of_an_inactive_event(
        self,
        event_staff: CustomUser,
        staffed_event: Event,
    ) -> None:
        """Like site-wide staff, an event's own staff are let in ahead of the attendee checks."""
        staffed_event.is_active = False
        assert user_can_join_qa(event_staff, staffed_event) is True


@pytest.mark.django_db
class TestQuestionModeration:
    """The Q&A queue and its actions follow the per-event role."""

    def test_sees_held_questions_only_on_their_event(
        self,
        client: Client,
        event_staff: CustomUser,
        staffed_talk: Talk,
        other_talk: Talk,
    ) -> None:
        """Held questions show on the staffed event and stay hidden on the other one."""
        staffed_question = _pending_question(staffed_talk)
        other_question = _pending_question(other_talk)
        client.force_login(event_staff)

        staffed = client.get(reverse("talk_questions", kwargs={"talk_id": staffed_talk.pk}))
        other = client.get(reverse("talk_questions", kwargs={"talk_id": other_talk.pk}))

        assert staffed.context["user_can_moderate"] is True
        assert staffed_question.content.encode() in staffed.content
        assert other.context["user_can_moderate"] is False
        assert other_question.content.encode() not in other.content

    def test_can_approve_on_their_event(
        self,
        client: Client,
        event_staff: CustomUser,
        staffed_talk: Talk,
    ) -> None:
        """Approving a held question works on the event they are staff for."""
        question = _pending_question(staffed_talk)
        client.force_login(event_staff)

        response = client.post(
            reverse("question_approve", kwargs={"question_id": question.pk}),
            {"seen": question.content_digest},
        )

        assert response.status_code == HTTPStatus.FOUND
        question.refresh_from_db()
        assert question.status == Question.Status.APPROVED

    @pytest.mark.parametrize(
        "url_name",
        ["question_approve", "question_reject", "question_mark_answered"],
    )
    def test_cannot_moderate_another_event(
        self,
        client: Client,
        event_staff: CustomUser,
        other_talk: Talk,
        url_name: str,
    ) -> None:
        """
        Moderating a question of another event is refused, and the question is left untouched.

        A 404 rather than a 403, so the response does not confirm that a held question exists.
        """
        question = _pending_question(other_talk)
        client.force_login(event_staff)

        response = client.post(reverse(url_name, kwargs={"question_id": question.pk}))

        assert response.status_code == HTTPStatus.NOT_FOUND
        question.refresh_from_db()
        assert question.status == Question.Status.PENDING

    def test_cannot_delete_someone_elses_question_on_another_event(
        self,
        client: Client,
        event_staff: CustomUser,
        other_talk: Talk,
    ) -> None:
        """
        Deleting another attendee's question needs the moderator role on that event.

        The question is held, so without that role it is not even visible: 404, as for a missing id,
        rather than a 403 that would confirm it exists.
        """
        question = _pending_question(other_talk)
        client.force_login(event_staff)

        response = client.post(reverse("question_delete", kwargs={"question_id": question.pk}))

        assert response.status_code == HTTPStatus.NOT_FOUND
        assert Question.objects.filter(pk=question.pk).exists()

    def test_can_delete_a_question_on_their_event(
        self,
        client: Client,
        event_staff: CustomUser,
        staffed_talk: Talk,
    ) -> None:
        """On their own event they can remove a question, like any moderator."""
        question = _pending_question(staffed_talk)
        client.force_login(event_staff)

        client.post(reverse("question_delete", kwargs={"question_id": question.pk}))

        assert not Question.objects.filter(pk=question.pk).exists()

    def test_attendee_gets_a_plain_refusal(self, client: Client, other_talk: Talk) -> None:
        """Someone who moderates nothing is refused before the question is even looked up."""
        attendee = baker.make(CustomUser, email="attendee@example.com")
        attendee.events.add(other_talk.event)
        question = _pending_question(other_talk)
        client.force_login(attendee)

        existing = client.post(reverse("question_approve", kwargs={"question_id": question.pk}))
        missing = client.post(reverse("question_approve", kwargs={"question_id": 999_999}))

        assert existing.status_code == HTTPStatus.FORBIDDEN
        assert missing.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.django_db
class TestTalkDetail:
    """The moderator-only parts of the talk page follow the per-event role."""

    def test_rating_summary_and_chair_only_on_their_event(
        self,
        client: Client,
        event_staff: CustomUser,
        staffed_talk: Talk,
        other_talk: Talk,
    ) -> None:
        """A hidden rating summary is shown to the event's staff, not to staff of another event."""
        Event.objects.update(show_rating_summary=False)
        client.force_login(event_staff)

        staffed = client.get(reverse("talk_detail", kwargs={"pk": staffed_talk.pk}))
        other = client.get(reverse("talk_detail", kwargs={"pk": other_talk.pk}))

        assert staffed.context["show_rating_summary"] is True
        assert staffed.context["user_can_moderate"] is True
        assert other.context["show_rating_summary"] is False
        assert other.context["user_can_moderate"] is False


@pytest.mark.django_db
class TestUpcomingTalks:
    """The upcoming-talks list mixes events, so the rating summary is decided per row."""

    @staticmethod
    def _rated_upcoming_talk(event: Event, title: str) -> Talk:
        """Create a talk starting soon that has one rating, so a summary would have stars."""
        talk = baker.make(
            Talk,
            title=title,
            event=event,
            start_time=timezone.now() + timedelta(hours=1),
            duration=timedelta(minutes=30),
        )
        baker.make(Rating, talk=talk, score=5)
        return talk

    def test_hidden_summary_shows_only_for_the_staffed_event(
        self,
        client: Client,
        settings: Settings,
        event_staff: CustomUser,
        staffed_event: Event,
        other_event: Event,
    ) -> None:
        """
        Being staff for the default event does not reveal another event's hidden ratings.

        The list used to take one answer from the default event and apply it to every row.
        """
        Event.objects.update(show_rating_summary=False)
        settings.DEFAULT_EVENT = staffed_event.slug
        self._rated_upcoming_talk(staffed_event, "Staffed upcoming")
        self._rated_upcoming_talk(other_event, "Other upcoming")
        client.force_login(event_staff)

        response = client.get(reverse("upcoming_talks"))

        shown = {
            talk.title: talk.show_rating_summary for talk in response.context["upcoming_talks"]
        }
        assert shown == {"Staffed upcoming": True, "Other upcoming": False}


@pytest.mark.django_db
@pytest.mark.usefixtures("early_in_the_day")
class TestChairGrid:
    """The staffing grid shows and accepts only the events the user is staff for."""

    def test_grid_lists_only_their_event(
        self,
        client: Client,
        event_staff: CustomUser,
        staffed_event: Event,
        staffed_talk: Talk,
        other_talk: Talk,
    ) -> None:
        """Both the talks and the event picker are limited to the staffed event."""
        client.force_login(event_staff)

        response = client.get(reverse("staffing_grid"))

        assert response.status_code == HTTPStatus.OK
        assert [item.duty.obj for item in response.context["grid_items"]] == [staffed_talk]
        assert list(response.context["events"]) == [staffed_event]
        assert other_talk.title.encode() not in response.content

    def test_default_event_they_do_not_moderate_is_not_preselected(
        self,
        client: Client,
        settings: Settings,
        event_staff: CustomUser,
        staffed_talk: Talk,
        other_event: Event,
    ) -> None:
        """
        The grid falls back to the cross-event view when the default event is not theirs.

        Otherwise they would open the page onto an empty grid for an event they cannot chair.
        """
        settings.DEFAULT_EVENT = other_event.slug
        client.force_login(event_staff)

        response = client.get(reverse("staffing_grid"))

        assert response.context["selected_event"] == "all"
        assert [item.duty.obj for item in response.context["grid_items"]] == [staffed_talk]

    def test_all_events_can_be_chosen_over_the_default(
        self,
        client: Client,
        settings: Settings,
        event_staff: CustomUser,
        staffed_event: Event,
        staffed_talk: Talk,
    ) -> None:
        """
        "All Events" in the filter shows every event, even when the default one is theirs.

        The filter sends "all" for it. An empty value is what a plain link sends, so it cannot also
        mean "every event".
        """
        settings.DEFAULT_EVENT = staffed_event.slug
        # The filter shows only for someone with more than one event to choose from.
        event_staff.staff_events.add(baker.make("events.Event", slug="second", name="Second"))
        client.force_login(event_staff)

        chosen = client.get(reverse("staffing_grid"), {"event": "all"})
        availability = client.get(reverse("staffing_availability"), {"event": "all"})

        assert chosen.context["selected_event"] == "all"
        assert b'<option value="all">' in chosen.content
        assert availability.status_code == HTTPStatus.OK

    def test_default_event_they_moderate_is_preselected(
        self,
        client: Client,
        settings: Settings,
        event_staff: CustomUser,
        staffed_event: Event,
    ) -> None:
        """Their own event is still picked by default, as it is for any moderator."""
        settings.DEFAULT_EVENT = staffed_event.slug
        client.force_login(event_staff)

        response = client.get(reverse("staffing_grid"))

        assert response.context["selected_event"] == str(staffed_event.pk)

    def test_asking_for_another_event_shows_nothing(
        self,
        client: Client,
        event_staff: CustomUser,
        other_event: Event,
        other_talk: Talk,
    ) -> None:
        """Naming the other event in the URL does not reveal its staff roster."""
        client.force_login(event_staff)

        response = client.get(reverse("staffing_grid"), {"event": other_event.pk})

        assert response.context["grid_items"] == []
        assert other_talk.title.encode() not in response.content

    def test_their_duties_are_listed(
        self,
        client: Client,
        event_staff: CustomUser,
        staffed_talk: Talk,
    ) -> None:
        """A duty on the staffed event shows on their own page."""
        # Tomorrow, so it is still to come whatever time the suite runs at.
        staffed_talk.start_time += timedelta(days=1)
        staffed_talk.save()
        Assignment.objects.create(
            talk=staffed_talk, role=_chair_role(staffed_talk), user=event_staff
        )
        client.force_login(event_staff)

        response = client.get(reverse("staffing_mine"))

        assert [item.duty.obj for item in response.context["my_duties"]] == [staffed_talk]

    def test_a_duty_left_on_another_event_does_not_block(
        self,
        client: Client,
        admin_user: CustomUser,
        event_staff: CustomUser,
        staffed_talk: Talk,
        other_talk: Talk,
    ) -> None:
        """
        A talk they still staff on an event they no longer moderate is not a conflict.

        They cannot open that talk, so blocking on it would leave them stuck, and the message would
        name a talk outside their events.
        """
        Assignment.objects.create(talk=other_talk, role=_chair_role(other_talk), user=event_staff)
        client.force_login(admin_user)

        client.post(_chair_url("assign", staffed_talk), {"user_id": event_staff.pk})

        assert _chairs(staffed_talk) == [event_staff]

    def test_cannot_ask_for_or_rank_a_talk_on_another_event(
        self,
        client: Client,
        event_staff: CustomUser,
        other_talk: Talk,
    ) -> None:
        """A talk of an event they only attend is not theirs to help in."""
        client.force_login(event_staff)
        role = StaffRole.objects.get(event=other_talk.event, name="Session Chair")

        asked = client.post(reverse("staffing_ask", args=["talk", other_talk.pk, role.pk]))
        ranked = client.post(
            reverse("staffing_choice", args=["talk", other_talk.pk]), {"choice": "1"}
        )

        assert asked.status_code == HTTPStatus.NOT_FOUND
        assert ranked.status_code == HTTPStatus.NOT_FOUND

    def test_attendee_cannot_open_the_grid(self, client: Client, staffed_event: Event) -> None:
        """Someone who moderates nothing is still turned away."""
        attendee = baker.make(CustomUser, email="attendee@example.com")
        attendee.events.add(staffed_event)
        client.force_login(attendee)

        assert client.get(reverse("staffing_grid")).status_code == HTTPStatus.FORBIDDEN


@pytest.mark.django_db
class TestAdminAssignment:
    """A superuser can assign event staff as chair, but only within their event."""

    def test_event_staff_are_offered_for_their_event_only(
        self,
        admin_user: CustomUser,
        event_staff: CustomUser,
        staffed_event: Event,
        other_event: Event,
    ) -> None:
        """The slot picker offers event staff on the staffed event and not on the other one."""
        assert event_staff in event_volunteers(admin_user, staffed_event.pk)
        assert event_staff not in event_volunteers(admin_user, other_event.pk)
        assert event_staff in event_volunteers(admin_user, None)

    def test_admin_can_assign_event_staff_on_their_event(
        self,
        client: Client,
        admin_user: CustomUser,
        event_staff: CustomUser,
        staffed_talk: Talk,
    ) -> None:
        """Assigning event staff to a talk of their event succeeds."""
        client.force_login(admin_user)

        client.post(_chair_url("assign", staffed_talk), {"user_id": event_staff.pk})

        assert _chairs(staffed_talk) == [event_staff]

    def test_admin_cannot_assign_event_staff_on_another_event(
        self,
        client: Client,
        admin_user: CustomUser,
        event_staff: CustomUser,
        other_talk: Talk,
    ) -> None:
        """
        Assigning them to a talk outside their event is refused with an explanation.

        Not a bare 403: the cross-event grid offers every moderator for every talk, so a superuser
        can get here with an ordinary click.
        """
        client.force_login(admin_user)

        response = client.post(
            _chair_url("assign", other_talk),
            {"user_id": event_staff.pk},
            follow=True,
        )

        errors = [str(message) for message in response.context["messages"]]
        assert errors == ["eventstaff@example.com is not staff for this event."]
        assert _chairs(other_talk) == []

    def test_admin_cannot_assign_a_plain_attendee(
        self,
        client: Client,
        admin_user: CustomUser,
        staffed_talk: Talk,
    ) -> None:
        """Someone who moderates nothing is never in the dropdown, so naming them is forged."""
        attendee = baker.make(CustomUser, email="attendee@example.com")
        attendee.events.add(staffed_talk.event)
        client.force_login(admin_user)

        response = client.post(_chair_url("assign", staffed_talk), {"user_id": attendee.pk})

        assert response.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.django_db
class TestChairLinks:
    """The links to the staffing grid are offered to event staff too."""

    def test_header_and_profile_link_to_their_duties(
        self,
        client: Client,
        event_staff: CustomUser,
    ) -> None:
        """Event staff find their duties in the header, the tab bar, and on the profile page."""
        client.force_login(event_staff)

        response = client.get(reverse("user_profile"))

        assert response.content.count(reverse("staffing_mine").encode()) == 3  # noqa: PLR2004

    def test_administrator_is_sent_to_the_grid(self, client: Client, staffed_event: Event) -> None:
        """They look after every spot, and have few duties of their own."""
        client.force_login(
            CustomUser.objects.create_superuser(email="boss@example.com", password="grid-2099!"),
        )

        content = client.get(reverse("user_profile")).content

        assert content.count(f'href="{reverse("staffing_grid")}"'.encode()) == 3  # noqa: PLR2004
        assert reverse("staffing_mine").encode() not in content

    def test_attendee_gets_no_link(self, client: Client) -> None:
        """A plain attendee is not shown a link that would only refuse them."""
        client.force_login(baker.make(CustomUser, email="attendee@example.com"))

        response = client.get(reverse("user_profile"))

        assert reverse("staffing_mine").encode() not in response.content


@pytest.mark.django_db
class TestHiddenEventWithoutMembership:
    """Staff of a hidden event see its talks even when nobody made them a member of it."""

    @pytest.fixture
    def staff(self) -> CustomUser:
        """Return a user who is staff, and not a member, of no event yet."""
        return CustomUser.objects.create_user(email="hidden-staff@example.com")

    @pytest.mark.parametrize(("is_active", "visible"), [(True, True), (False, False)])
    def test_lists_the_talks_of_an_active_event(
        self,
        staff: CustomUser,
        is_active: bool,  # noqa: FBT001
        visible: bool,  # noqa: FBT001
    ) -> None:
        """An inactive event is off the site for staff too, as it is for members."""
        event = Event.objects.create(
            slug="hidden", name="Hidden", visibility=Event.Visibility.HIDDEN, is_active=is_active
        )
        talk = baker.make(Talk, event=event)
        staff.moderated_events.add(event)

        assert Talk.objects.accessible_to(staff).filter(pk=talk.pk).exists() is visible
        assert staff.visible_events().filter(pk=event.pk).exists() is visible

    def test_opens_the_talk_and_its_questions(self, client: Client, staff: CustomUser) -> None:
        """The event picker offers the event, so its talk and Q&A pages must not 404."""
        event = Event.objects.create(
            slug="hidden", name="Hidden", visibility=Event.Visibility.HIDDEN
        )
        talk = baker.make(Talk, event=event)
        staff.moderated_events.add(event)
        client.force_login(staff)

        assert client.get(reverse("talk_detail", args=[talk.pk])).status_code == HTTPStatus.OK
        assert client.get(reverse("talk_questions", args=[talk.pk])).status_code == HTTPStatus.OK
