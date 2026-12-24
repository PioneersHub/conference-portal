"""
The right to manage the volunteers of one event, without a superuser account.

A manager does on the staffing pages what a superuser does there, but only for their events.
"""

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from staffing.access import is_volunteer_for, volunteers_of
from staffing.duties import Duty
from staffing.models import AllocationRun, Ask, Assignment, StaffRole, VolunteerProfile
from staffing.services import label_for
from talks.models import Room, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test import Client

    from staffing.tests._helpers import TalkFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def manager(event: Event) -> CustomUser:
    """Create someone who manages the volunteers of the shared event and has no other right."""
    user = baker.make(CustomUser, email="desk@example.com")
    user.events.add(event)
    user.managed_events.add(event)
    return user


@pytest.fixture
def elsewhere(manager: CustomUser) -> Event:
    """Return a second event, where the manager is only a volunteer."""
    other = Event.objects.create(slug="elsewhere", name="Elsewhere", year=2099)
    manager.events.add(other)
    manager.staff_events.add(other)
    return other


def _talk_at(event: Event, like: Talk) -> Talk:
    """Create a talk of *event* at the time of *like*."""
    return baker.make(
        Talk,
        title=f"Talk at {event.name}",
        event=event,
        room=baker.make(Room, name=f"{event.name} room", event=event),
        start_time=like.start_time,
        duration=like.duration,
    )


def _slot(name: str, talk: Talk) -> str:
    """Return the address *name* for the first chair slot of *talk*."""
    role = StaffRole.objects.get(event=talk.event, name="Session Chair")
    return reverse(name, args=["talk", talk.pk, role.pk, 0])


@pytest.mark.parametrize("name", ["staffing_allocation", "staffing_checkin"])
def test_the_desk_pages_open_for_their_event_only(
    client: Client, manager: CustomUser, event: Event, elsewhere: Event, name: str
) -> None:
    """At an event where they only volunteer, the page does not exist for them."""
    client.force_login(manager)

    assert client.get(reverse(name)).context["event"] == event
    assert client.get(reverse(name), {"event": event.pk}).status_code == HTTPStatus.OK
    other = client.get(reverse(name), {"event": elsewhere.pk})
    assert other.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("name", ["staffing_allocation", "staffing_checkin"])
def test_a_volunteer_still_may_not(client: Client, moderator: CustomUser, name: str) -> None:
    """Taking duties is a separate right."""
    client.force_login(moderator)
    assert client.get(reverse(name)).status_code == HTTPStatus.FORBIDDEN


def test_they_assign_people_at_their_event_only(
    client: Client, manager: CustomUser, moderator: CustomUser, talk: Talk, elsewhere: Event
) -> None:
    """The slot picker and the assignment follow the event of the talk."""
    other = _talk_at(elsewhere, talk)
    moderator.staff_events.add(elsewhere)
    client.force_login(manager)

    assert client.get(_slot("staffing_slot_editor", talk)).status_code == HTTPStatus.OK
    client.post(_slot("staffing_assign", talk), {"user_id": moderator.pk})
    assert Assignment.objects.get().user == moderator

    for answer in (
        client.get(_slot("staffing_slot_editor", other)),
        client.post(_slot("staffing_assign", other), {"user_id": moderator.pk}),
    ):
        assert answer.status_code == HTTPStatus.FORBIDDEN
    assert Assignment.objects.count() == 1


def test_check_in_lock_and_plans_follow_the_event(
    client: Client,
    manager: CustomUser,
    moderator: CustomUser,
    talk: Talk,
    elsewhere: Event,
    put: Callable[..., Assignment],
) -> None:
    """Each of these takes the id of a row, so an id from another event must not work."""
    auto = Assignment.Source.AUTO
    mine = put(moderator, talk, source=auto)
    role = StaffRole.objects.get(event=elsewhere, name="Session Chair")
    other = put(moderator, _talk_at(elsewhere, talk), role, source=auto)
    client.force_login(manager)

    for name, data in (("staffing_checkin_toggle", {"checked": "1"}), ("staffing_lock", {})):
        done = client.post(reverse(name, args=[mine.pk]), data)
        assert done.status_code == HTTPStatus.FOUND
        refused = client.post(reverse(name, args=[other.pk]), data)
        assert refused.status_code == HTTPStatus.NOT_FOUND
    mine.refresh_from_db()
    other.refresh_from_db()
    assert (mine.checked_in_by, mine.locked) == (manager, True)
    assert (other.checked_in_by, other.locked) == (None, False)

    run = AllocationRun.objects.create(event=elsewhere, status=AllocationRun.Status.PREVIEW)
    for name in ("staffing_allocation_apply", "staffing_allocation_discard"):
        assert client.post(reverse(name, args=[run.pk])).status_code == HTTPStatus.NOT_FOUND


def test_one_grid_shows_each_event_with_its_own_rights(
    client: Client, manager: CustomUser, talk: Talk, elsewhere: Event
) -> None:
    """The view over all events must not show them other people's asks where they only help."""
    other = _talk_at(elsewhere, talk)
    asker = baker.make(CustomUser, email="asker@example.com")
    for wanted in (talk, other):
        role = StaffRole.objects.get(event=wanted.event, name="Session Chair")
        profile = VolunteerProfile.objects.create(user=asker, event=wanted.event)
        Ask.objects.create(profile=profile, talk=wanted, role=role)
    client.force_login(manager)

    date = talk.start_time.date().isoformat()
    page = client.get(reverse("staffing_grid"), {"event": "all", "date": date})

    cards = {item.duty.pk: item for item in page.context["grid_items"]}
    assert (cards[talk.pk].is_admin, len(cards[talk.pk].asks)) == (True, 1)
    assert (cards[other.pk].is_admin, len(cards[other.pk].asks)) == (False, 0)
    html = page.content.decode()
    assert _slot("staffing_slot_editor", talk) in html
    assert _slot("staffing_slot_editor", other) not in html


def test_they_count_as_a_volunteer(event: Event, manager: CustomUser) -> None:
    """Whoever plans the duties can also take one."""
    assert is_volunteer_for(manager, event)
    assert manager in volunteers_of(event.pk)
    assert manager.volunteers_at_any_event


def test_they_do_not_learn_the_title_of_a_hidden_talk(
    manager: CustomUser, admin_user: CustomUser, make_talk: TalkFactory
) -> None:
    """The talk itself is closed to them, so a message must not name it."""
    talk = make_talk("Secret keynote")
    talk.hide = True
    talk.save(update_fields=["hide"])
    assert "Secret keynote" not in label_for(manager, Duty(talk))
    assert "Secret keynote" in label_for(admin_user, Duty(talk))


def test_the_allocation_pages_do_not_name_a_hidden_talk(
    client: Client,
    manager: CustomUser,
    admin_user: CustomUser,
    moderator: CustomUser,
    make_talk: TalkFactory,
    put: Callable[..., Assignment],
) -> None:
    """A talk can be hidden after somebody got a duty there, or after a plan was computed."""
    talk = make_talk("Secret keynote")
    held = put(moderator, talk)
    Assignment.objects.filter(pk=held.pk).update(flag=Assignment.Flag.AVAILABILITY)
    Talk.objects.filter(pk=talk.pk).update(hide=True)
    slot = {"duty": "talk", "id": talk.pk, "role": held.role_id}
    lost = {**slot, "user": moderator.pk, "winners": list[int]()}
    run = AllocationRun.objects.create(
        event=talk.event,
        created_by=admin_user,
        status=AllocationRun.Status.PREVIEW,
        proposal={"add": [{**slot, "user": moderator.pk}]},
        report={
            "unfilled": [{**slot, "missing": 1, "eligible": 0, "reasons": {}}],
            "lost": [
                {**lost, "reason": "full"},
                {**lost, "reason": "elsewhere", "blocking": {"duty": "talk", "id": talk.pk}},
            ],
        },
    )

    plan = reverse("staffing_allocation_detail", args=[run.pk])
    for page, mentions in ((reverse("staffing_allocation"), 1), (plan, 5)):
        client.force_login(manager)
        html = client.get(page).content.decode()
        assert "Secret keynote" not in html
        assert html.count("a duty that is not public") == mentions
        client.force_login(admin_user)
        assert client.get(page).content.decode().count("Secret keynote") == mentions


def test_they_cannot_look_people_up(
    client: Client, manager: CustomUser, talk: Talk, elsewhere: Event
) -> None:
    """
    An id gets the same answer whether it is unknown, an attendee, or a volunteer elsewhere.

    The explanation a superuser gets names the person, with the address when there is no name.
    """
    volunteer = baker.make(CustomUser, email="somebody@example.com")
    volunteer.staff_events.add(Event.objects.create(slug="secret", name="Secret"))
    attendee = baker.make(CustomUser, email="attendee@example.com")
    client.force_login(manager)

    for user_id in (volunteer.pk, attendee.pk, 999_999):
        answer = client.post(_slot("staffing_assign", talk), {"user_id": user_id})
        assert answer.status_code == HTTPStatus.NOT_FOUND


def test_duties_at_another_event_have_no_name(
    client: Client,
    manager: CustomUser,
    moderator: CustomUser,
    talk: Talk,
    put: Callable[..., Assignment],
) -> None:
    """A conflict still counts, but its title can belong to an event nobody knows about yet."""
    secret = Event.objects.create(slug="secret", name="Secret")
    moderator.staff_events.add(secret)
    other = _talk_at(secret, talk)
    put(moderator, other, StaffRole.objects.get(event=secret, name="Session Chair"))
    client.force_login(manager)

    answer = client.post(_slot("staffing_assign", talk), {"user_id": moderator.pk}, follow=True)
    page = answer.content.decode()
    assert "a duty at another event" in page
    assert other.title not in page
    assert not Assignment.objects.filter(talk=talk).exists()


def test_my_duties_offers_only_tabs_that_open(
    client: Client, manager: CustomUser, event: Event, elsewhere: Event
) -> None:
    """The desk pages answer 404 for an event where they only volunteer."""
    client.force_login(manager)
    for chosen, offered in ((event, True), (elsewhere, False)):
        page = client.get(reverse("staffing_mine"), {"event": chosen.pk}).content.decode()
        assert (reverse("staffing_checkin") in page) is offered


def test_the_tabs_stay_in_place_between_pages(client: Client, manager: CustomUser) -> None:
    """Every page puts the same boxes around and above the tabs, so switching does not move them."""
    client.force_login(manager)
    layouts = set()
    for name in ("mine", "grid", "availability", "allocation", "checkin"):
        page = client.get(reverse(f"staffing_{name}")).content.decode()
        above_tabs = page.partition('<main class="app-main">')[2].partition('class="day-pill"')[0]
        layouts.add(tuple(re.findall(r'<(?:div|h1|nav) class="([^"]*)"', above_tabs)))

    assert len(layouts) == 1
    assert layouts != {()}, "no boxes found above the tabs"
