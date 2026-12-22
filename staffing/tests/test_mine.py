"""Tests for "My duties", the page volunteers land on, and for how changes made there answer."""

from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from staffing import preferences, services
from staffing.duties import Duty
from staffing.models import Assignment, Level, VolunteerCalendarToken
from staffing.tests._helpers import rate
from staffing.views_ical import sign_calendar_token
from talks.models import Talk


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test import Client
    from pytest_django import DjangoAssertNumQueries

    from staffing.models import StaffRole
    from staffing.tests._helpers import TalkFactory
    from staffing.tests.conftest import Declare
    from users.models import CustomUser


pytestmark = pytest.mark.django_db
TOMORROW = 24 * 60


def test_only_volunteers_may_open_it(client: Client, regular_user: CustomUser) -> None:
    """An attendee has no duties to look at."""
    client.force_login(regular_user)

    assert client.get(reverse("staffing_mine")).status_code == HTTPStatus.FORBIDDEN


def test_someone_who_never_said_when_they_can_help_is_asked_to(
    client: Client,
    moderator: CustomUser,
    make_talk: TalkFactory,
    chair_role: StaffRole,
    declare: Declare,
) -> None:
    """Asking for a talk is no answer to that, so the request stays until they give their times."""
    talk = make_talk("Wanted", offset=TOMORROW)
    services.ask(moderator, Duty(talk), chair_role)
    client.force_login(moderator)

    before = client.get(reverse("staffing_mine")).content.decode()
    declare(moderator, talk)
    after = client.get(reverse("staffing_mine")).content.decode()

    assert "Enter my free times" in before
    assert "Enter my free times" not in after


def test_an_administrator_is_not_asked(client: Client, admin_user: CustomUser) -> None:
    """They may open the page too, and have usually nothing on it."""
    client.force_login(admin_user)

    content = client.get(reverse("staffing_mine")).content.decode()

    assert "Enter my free times" not in content
    assert "You have no coming duties." in content


@pytest.fixture
def open_soon(make_talk: TalkFactory, moderator: CustomUser, declare: Declare) -> Talk:
    """Return an open talk in 20 minutes that the volunteer could take."""
    talk = make_talk("Soon")
    talk.start_time = timezone.now() + timedelta(minutes=20)
    talk.save()
    declare(moderator, talk)
    return talk


def test_taking_a_spot_here_refreshes_the_list(
    client: Client,
    moderator: CustomUser,
    open_soon: Talk,
    chair_role: StaffRole,
) -> None:
    """HTMX gets the list back, not the grid, with the outcome on top."""
    client.force_login(moderator)

    response = client.post(
        reverse("staffing_take", args=["talk", open_soon.pk, chair_role.pk, 0]),
        {"page": "mine", "event": str(open_soon.event_id)},
        HTTP_HX_REQUEST="true",
    )

    content = response.content.decode()
    assert "The spot is yours." in content
    assert 'id="my-staffing"' in content
    assert "staffing-grid-table" not in content
    assert [item.duty.obj for item in response.context["my_duties"]] == [open_soon]


@pytest.mark.parametrize(("chosen", "kept"), [("all", "?event=all"), ("7", "?event=7"), ("x", "")])
def test_without_htmx_a_change_leads_back_here(
    client: Client,
    moderator: CustomUser,
    make_talk: TalkFactory,
    put: Callable[..., Assignment],
    chosen: str,
    kept: str,
) -> None:
    """The filter is kept when it is a valid one."""
    spot = put(moderator, make_talk(offset=TOMORROW))
    client.force_login(moderator)

    response = client.post(
        reverse("staffing_give_up", args=[spot.pk]), {"page": "mine", "event": chosen}
    )

    assert response.headers["Location"] == reverse("staffing_mine") + kept


def test_a_refusal_is_shown_after_the_redirect(
    client: Client,
    moderator: CustomUser,
    make_talk: TalkFactory,
    put: Callable[..., Assignment],
) -> None:
    """Coming back to an unchanged page without a reason would look like a broken button."""
    spot = put(moderator, make_talk(offset=-TOMORROW))
    client.force_login(moderator)

    response = client.post(
        reverse("staffing_give_up", args=[spot.pk]), {"page": "mine"}, follow=True
    )

    assert b"This is over already." in response.content
    assert Assignment.objects.exists()


def test_the_page_costs_the_same_for_more_duties(
    client: Client,
    moderator: CustomUser,
    make_talk: TalkFactory,
    put: Callable[..., Assignment],
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    """No query repeats per duty."""
    put(moderator, make_talk("First", offset=TOMORROW))
    client.force_login(moderator)
    client.get(reverse("staffing_mine"))
    with CaptureQueriesContext(connection) as before:
        client.get(reverse("staffing_mine"))
    for index in range(1, 5):
        put(moderator, make_talk(f"More {index}", offset=TOMORROW + index * 60))

    with django_assert_num_queries(len(before)):
        client.get(reverse("staffing_mine"))


def test_a_hidden_talk_is_nowhere_to_be_seen(
    client: Client,
    moderator: CustomUser,
    make_talk: TalkFactory,
    chair_role: StaffRole,
    put: Callable[..., Assignment],
) -> None:
    """
    Volunteers cannot open it, and the emails call it gone.

    The other asks close the gap.
    """
    duty = make_talk("Hidden duty", offset=TOMORROW)
    watched = make_talk("Hidden to watch", offset=TOMORROW + 60)
    asked = make_talk("Hidden ask", offset=TOMORROW + 120)
    rated = make_talk("Hidden rated", offset=TOMORROW + 180)
    wanted = make_talk("Wanted", offset=TOMORROW + 240)
    put(moderator, duty)
    services.watch(moderator, Duty(watched))
    services.ask(moderator, Duty(asked), chair_role)
    services.ask(moderator, Duty(wanted), chair_role)
    profile = preferences.get_or_create_profile(moderator, duty.event)
    rate(profile, Duty(rated), Level.FAVORITE)
    Talk.objects.filter(title__startswith="Hidden").update(hide=True)
    client.force_login(moderator)

    page = client.get(reverse("staffing_mine"))
    availability = client.get(reverse("staffing_availability"))
    client.post(reverse("staffing_calendar_rotate"))
    token = VolunteerCalendarToken.objects.get(user=moderator)
    signed = sign_calendar_token(token)
    feed = client.get(reverse("staffing_calendar_feed", kwargs={"signed_token": signed}))

    (day,) = page.context["my_ask_days"]
    assert [(item.duty.title, item.number) for item in day.asks] == [("Wanted", 1)]
    for answer in (page, availability, feed):
        assert answer.status_code == HTTPStatus.OK
        assert "Hidden" not in answer.content.decode()
