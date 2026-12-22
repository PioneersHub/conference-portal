"""Tests for volunteer-to-volunteer duty swaps."""

from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing import preferences, services, swaps
from staffing.duties import Duty
from staffing.models import Assignment, GivenUp, StaffRole, SwapOffer, Wish
from talks.models import Room, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test.client import Client


@pytest.fixture
def swap_setup() -> tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser]:
    """Create an event, role, room, upcoming talk, and two volunteers."""
    event = Event.objects.create(name="Swap Conf", slug="swap-conf", year=2099)
    role = StaffRole.objects.get(event=event)
    room = Room.objects.create(event=event, name="Hall A")
    talk = baker.make(
        Talk,
        event=event,
        room=room,
        title="Swappable Talk",
        start_time=timezone.now() + timedelta(hours=4),
        duration=timedelta(minutes=45),
    )
    alice = baker.make(CustomUser, email="alice-swap@example.com", display_name="Alice")
    bob = baker.make(CustomUser, email="bob-swap@example.com", display_name="Bob")
    alice.staff_events.add(event)
    bob.staff_events.add(event)
    return event, role, room, talk, alice, bob


@pytest.mark.django_db
class TestVolunteerSwaps:
    """Volunteers can offer, accept, and cancel swaps while respecting conflict and access rules."""

    def test_offer_and_accept_transfers_assignment_atomically(
        self,
        client: Client,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """Alice offers her spot, Bob sees it on My duties and accepts, assignment transfers."""
        event, role, _room, talk, alice, bob = swap_setup
        assignment = Assignment.objects.create(
            talk=talk,
            role=role,
            user=alice,
            source=Assignment.Source.AUTO,
            locked=True,
        )

        client.force_login(alice)
        offer_resp = client.post(
            reverse("staffing_swap_offer", kwargs={"assignment_id": assignment.pk}),
            {"note": "Train delayed"},
        )
        assert offer_resp.status_code == HTTPStatus.FOUND
        offer = SwapOffer.objects.get(assignment=assignment)
        assert offer.status == SwapOffer.Status.OPEN
        assert offer.note == "Train delayed"

        # Alice still holds the spot until someone accepts.
        assignment.refresh_from_db()
        assert assignment.user_id == alice.pk

        # Bob sees the open swap there and takes it via HTMX.
        client.force_login(bob)
        html = client.get(f"{reverse('staffing_mine')}?event={event.pk}").content.decode()
        assert "Train delayed" in html
        assert "Take swap" in html

        accept_resp = client.post(
            reverse("staffing_swap_accept", kwargs={"swap_id": offer.pk}),
            {"event": str(event.pk), "page": "mine"},
            headers={"HX-Request": "true"},
        )
        assert [item.duty.talk for item in accept_resp.context["my_duties"]] == [talk]

        assignment.refresh_from_db()
        offer.refresh_from_db()
        assert assignment.user_id == bob.pk
        assert assignment.source == Assignment.Source.SWAPPED
        assert assignment.locked is False
        assert offer.status == SwapOffer.Status.ACCEPTED
        assert offer.accepted_by_id == bob.pk

    def test_accept_blocked_when_taker_has_overlapping_duty(
        self,
        client: Client,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """Bob cannot accept a swap if he is already assigned to an overlapping duty."""
        event, role, _room, talk, alice, bob = swap_setup
        other_room = Room.objects.create(event=event, name="Hall B")
        overlapping_talk = baker.make(
            Talk,
            event=event,
            room=other_room,
            title="Concurrent Talk",
            start_time=talk.start_time,
            duration=talk.duration,
        )
        assignment = Assignment.objects.create(talk=talk, role=role, user=alice)
        Assignment.objects.create(talk=overlapping_talk, role=role, user=bob)
        offer = SwapOffer.objects.create(assignment=assignment, offered_by=alice)

        client.force_login(bob)
        resp = client.post(
            reverse("staffing_swap_accept", kwargs={"swap_id": offer.pk}),
            {"event": str(event.pk)},
            headers={"HX-Request": "true"},
        )
        assert resp.status_code == HTTPStatus.OK
        assert "already on duty" in resp.content.decode()

        assignment.refresh_from_db()
        offer.refresh_from_db()
        assert assignment.user_id == alice.pk
        assert offer.status == SwapOffer.Status.OPEN

    def test_targeted_swap_and_cancel_and_permissions(
        self,
        client: Client,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """Targeted swaps refuse other volunteers; owner can cancel; non-owner cannot offer."""
        event, role, _room, talk, alice, bob = swap_setup
        charlie = baker.make(CustomUser, email="charlie-swap@example.com")
        charlie.staff_events.add(event)
        assignment = Assignment.objects.create(talk=talk, role=role, user=alice)

        # Bob cannot offer Alice's assignment.
        client.force_login(bob)
        assert (
            client.post(
                reverse("staffing_swap_offer", kwargs={"assignment_id": assignment.pk}),
            ).status_code
            == HTTPStatus.FORBIDDEN
        )

        # Alice creates a swap targeted specifically to Bob.
        client.force_login(alice)
        client.post(
            reverse("staffing_swap_offer", kwargs={"assignment_id": assignment.pk}),
            {"target_user": str(bob.pk)},
        )
        offer = SwapOffer.objects.get(assignment=assignment)
        assert offer.target_user_id == bob.pk

        # Charlie cannot accept Bob's targeted offer (403) nor cancel Alice's offer (403).
        client.force_login(charlie)
        assert (
            client.post(
                reverse("staffing_swap_accept", kwargs={"swap_id": offer.pk}),
            ).status_code
            == HTTPStatus.FORBIDDEN
        )
        assert (
            client.post(
                reverse("staffing_swap_cancel", kwargs={"swap_id": offer.pk}),
            ).status_code
            == HTTPStatus.FORBIDDEN
        )

        # Alice cancels her own offer cleanly.
        client.force_login(alice)
        cancel_resp = client.post(
            reverse("staffing_swap_cancel", kwargs={"swap_id": offer.pk}),
            headers={"HX-Request": "true"},
        )
        assert cancel_resp.status_code == HTTPStatus.OK
        offer.refresh_from_db()
        assert offer.status == SwapOffer.Status.CANCELLED


@pytest.mark.django_db
class TestSwapTargetPrivacy:
    """The swap form must not reveal who owns an account outside the event."""

    def test_a_target_outside_the_event_gets_404_without_name_or_email(
        self,
        client: Client,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """A volunteer probing another account's id learns nothing about it."""
        _event, role, _room, talk, alice, _bob = swap_setup
        outsider = baker.make(
            CustomUser, email="outsider-secret@example.com", first_name="Olga", last_name="Hidden"
        )
        assignment = Assignment.objects.create(talk=talk, role=role, user=alice)

        client.force_login(alice)
        resp = client.post(
            reverse("staffing_swap_offer", kwargs={"assignment_id": assignment.pk}),
            {"target_user": str(outsider.pk)},
            headers={"HX-Request": "true"},
        )

        assert resp.status_code == HTTPStatus.NOT_FOUND
        body = resp.content.decode()
        assert "outsider-secret" not in body
        assert "Olga" not in body
        assert not SwapOffer.objects.exists()

    def test_an_unknown_target_id_gets_the_same_404(
        self,
        client: Client,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """An id with no account answers exactly like one outside the event."""
        _event, role, _room, talk, alice, _bob = swap_setup
        assignment = Assignment.objects.create(talk=talk, role=role, user=alice)

        client.force_login(alice)
        resp = client.post(
            reverse("staffing_swap_offer", kwargs={"assignment_id": assignment.pk}),
            {"target_user": "999999"},
        )

        assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_the_service_refuses_a_non_volunteer_without_naming_them(
        self,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """Callers of offer_swap other than the view also get no label back."""
        _event, role, _room, talk, alice, _bob = swap_setup
        outsider = baker.make(CustomUser, email="outsider2@example.com", display_name="Oscar")
        assignment = Assignment.objects.create(talk=talk, role=role, user=alice)

        outcome = swaps.offer_swap(alice, assignment, target_user=outsider)

        assert outcome.error
        assert "Oscar" not in outcome.error
        assert "outsider2" not in outcome.error


@pytest.mark.django_db
class TestAfterASwap:
    """Whoever accepted holds the duty, and nothing the previous holder left behind undoes that."""

    def test_a_late_give_up_leaves_the_new_holder_alone(
        self,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """Alice's "I can't make it" was sent before Bob accepted, but arrives after it."""
        _event, role, _room, talk, alice, bob = swap_setup
        assignment = Assignment.objects.create(talk=talk, role=role, user=alice)
        offer = SwapOffer.objects.create(assignment=assignment, offered_by=alice)
        read_before_the_swap = Assignment.objects.get(pk=assignment.pk)
        assert not swaps.accept_swap(bob, offer).error

        outcome = services.give_up(alice, read_before_the_swap, "Train delayed")

        assert outcome.error == "You no longer hold this spot."
        assert Assignment.objects.get(pk=assignment.pk).user_id == bob.pk
        assert not GivenUp.objects.exists()

    def test_the_planner_remembers_who_wanted_out_and_who_wanted_in(
        self,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """The offer counts as "could not do this", and accepting overrules an older one."""
        _event, role, _room, talk, alice, bob = swap_setup
        assignment = Assignment.objects.create(talk=talk, role=role, user=alice)
        offer = SwapOffer.objects.create(assignment=assignment, offered_by=alice)
        preferences.note_declined(bob, Duty(talk))

        swaps.accept_swap(bob, offer)

        declined = Wish.objects.filter(talk=talk, kind=Wish.Kind.DECLINED)
        assert [wish.profile.user_id for wish in declined] == [alice.pk]

    def test_an_accepted_duty_is_not_flagged_as_outside_free_time(
        self,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """Bob chose this duty and its time himself, which is newer than his free time."""
        event, role, _room, talk, _alice, bob = swap_setup
        assignment = Assignment.objects.create(
            talk=talk,
            role=role,
            user=bob,
            source=Assignment.Source.SWAPPED,
        )

        flagged = preferences.sync_duty_flags(preferences.get_or_create_profile(bob, event))

        assert flagged == []
        assignment.refresh_from_db()
        assert not assignment.flag


@pytest.mark.django_db
class TestSwapOfferVisibility:
    """The offers above the grid tell a volunteer nothing the rest of the grid keeps from them."""

    def test_an_offerer_without_a_name_is_shown_masked(
        self,
        client: Client,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """Being on the same rota is no reason to learn someone's address."""
        event, role, _room, talk, _alice, bob = swap_setup
        nameless = baker.make(CustomUser, email="nameless@example.com")
        nameless.staff_events.add(event)
        assignment = Assignment.objects.create(talk=talk, role=role, user=nameless)
        SwapOffer.objects.create(assignment=assignment, offered_by=nameless)

        client.force_login(bob)
        html = client.get(f"{reverse('staffing_mine')}?event={event.pk}").content.decode()

        assert "Take swap" in html
        assert "nameless@example.com" not in html

    def test_an_offer_in_a_hidden_talk_is_neither_shown_nor_accepted(
        self,
        client: Client,
        swap_setup: tuple[Event, StaffRole, Room, Talk, CustomUser, CustomUser],
    ) -> None:
        """A talk hidden after the offer was posted disappears for volunteers, offer included."""
        event, role, _room, talk, alice, bob = swap_setup
        assignment = Assignment.objects.create(talk=talk, role=role, user=alice)
        offer = SwapOffer.objects.create(assignment=assignment, offered_by=alice)
        Talk.objects.filter(pk=talk.pk).update(hide=True)

        client.force_login(bob)
        response = client.get(f"{reverse('staffing_mine')}?event={event.pk}")
        accept = client.post(reverse("staffing_swap_accept", kwargs={"swap_id": offer.pk}))

        assert response.context["open_swaps"] == []
        assert "Swappable Talk" not in response.content.decode()
        assert accept.status_code == HTTPStatus.NOT_FOUND
        assignment.refresh_from_db()
        assert assignment.user_id == alice.pk
