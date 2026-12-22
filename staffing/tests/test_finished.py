"""Tests for leaving what is over out of today's grid."""

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
import time_machine
from django.urls import reverse

from staffing.tests._helpers import morning


if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.test import Client

    from staffing.models import StaffRole
    from staffing.tests._helpers import ShiftFactory, TalkFactory
    from talks.models import Room, Talk
    from users.models import CustomUser


pytestmark = pytest.mark.django_db
SHOW, HIDE = "Show what is over", "Hide what is over"


@pytest.fixture
def day(make_talk: TalkFactory, make_shift: ShiftFactory, other_room: Room) -> dict[str, Talk]:
    """Fill today: two things that end by 11:00, a talk running at noon, and one after it."""
    make_shift(offset=-60, minutes=120)
    return {
        "over": make_talk("Over", room=other_room),
        "running": make_talk("Running", offset=90, minutes=60),
        "coming": make_talk("Coming", offset=240),
    }


@pytest.fixture
def _at_noon() -> Iterator[None]:
    """Set the clock to 12:00."""
    with time_machine.travel(morning() + timedelta(hours=2)):
        yield


def _titles(response: object) -> list[str]:
    """Return the titles on the grid, in order."""
    return [item.duty.title for item in response.context["grid_items"]]  # type: ignore[attr-defined]


@pytest.mark.usefixtures("_at_noon", "day")
def test_today_starts_with_what_is_running(client: Client, moderator: CustomUser) -> None:
    """The room and the station with nothing left today get no column either."""
    client.force_login(moderator)

    response = client.get(reverse("staffing_grid"))

    assert _titles(response) == ["Running", "Coming"]
    assert [column.name for column in response.context["columns"]] == ["Main Hall"]
    assert f"{SHOW} (2)" in response.content.decode()


@pytest.mark.usefixtures("_at_noon", "day")
def test_the_link_shows_it_and_leads_back(client: Client, moderator: CustomUser) -> None:
    """Both links keep the other choices, such as the layout."""
    client.force_login(moderator)
    page = client.get(reverse("staffing_grid"), {"view": "grid"})

    shown = client.get(reverse("staffing_grid") + page.context["finished"].url)
    hidden = client.get(reverse("staffing_grid") + shown.context["finished"].url)

    assert _titles(shown) == ["Reception", "Over", "Running", "Coming"]
    assert HIDE in shown.content.decode()
    assert shown.context["schedule_layout"] == "grid"
    assert _titles(hidden) == ["Running", "Coming"]


@pytest.mark.usefixtures("_at_noon")
@pytest.mark.parametrize(
    ("page", "titles"),
    [
        ("", ["Running", "Coming"]),
        ("?past=0", ["Running", "Coming"]),
        ("?past=1", ["Reception", "Over", "Running", "Coming"]),
    ],
)
def test_a_change_over_htmx_keeps_the_choice(
    client: Client,
    moderator: CustomUser,
    day: dict[str, Talk],
    chair_role: StaffRole,
    page: str,
    titles: list[str],
) -> None:
    """The change goes to another address, so the choice is read from the page it came from."""
    client.force_login(moderator)

    response = client.post(
        reverse("staffing_ask", args=["talk", day["coming"].pk, chair_role.pk]),
        {"date": morning().date().isoformat()},
        headers={
            "HX-Request": "true",
            "HX-Current-URL": f"http://testserver{reverse('staffing_grid')}{page}",
        },
    )

    assert _titles(response) == titles


@pytest.mark.usefixtures("day")
def test_when_all_of_today_is_over_the_page_says_so(client: Client, moderator: CustomUser) -> None:
    """An empty page would look like nothing had been planned."""
    client.force_login(moderator)

    with time_machine.travel(morning() + timedelta(hours=8)):
        content = client.get(reverse("staffing_grid")).content.decode()

    assert "Everything today is over." in content
    assert f"{SHOW} (4)" in content
    assert "No sessions scheduled" not in content


@pytest.mark.usefixtures("day")
def test_a_past_day_that_was_chosen_is_shown_whole(client: Client, moderator: CustomUser) -> None:
    """Someone who picks yesterday wants to see yesterday."""
    chosen = morning().date().isoformat()

    with time_machine.travel(morning() + timedelta(days=1)):
        client.force_login(moderator)
        response = client.get(reverse("staffing_grid"), {"date": chosen})

    assert response.context["selected_date"] is not None
    assert len(_titles(response)) == 4  # noqa: PLR2004
    assert response.context["finished"] is None


@pytest.mark.usefixtures("day")
def test_nothing_is_said_before_anything_is_over(client: Client, moderator: CustomUser) -> None:
    """In the morning there is nothing to hide."""
    client.force_login(moderator)

    content = client.get(reverse("staffing_grid")).content.decode()

    assert SHOW not in content
    assert HIDE not in content
