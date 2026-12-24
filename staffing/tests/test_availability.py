"""Tests for the volunteer's availability page: free time, levels, wishes, limits."""

from datetime import datetime, time, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing import preferences
from staffing.duties import Duty
from staffing.models import Assignment, Level, StaffRole, VolunteerProfile
from staffing.tests._helpers import morning
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test.client import Client

    from staffing.models import Shift, Station
    from staffing.tests._helpers import ShiftFactory, TalkFactory
    from talks.models import Room, Talk


def _url(name: str, event: Event) -> str:
    """Return a staffing availability URL scoped to the event."""
    return f"{reverse(name)}?event={event.pk}"


def _local(talk: Talk) -> tuple[str, str]:
    """Return a talk's day as YYYY-MM-DD and its start time as HH:MM, in the site's time zone."""
    start = timezone.localtime(talk.start_time)
    return start.date().isoformat(), start.strftime("%H:%M")


def _day(client: Client, event: Event, day: str, *, htmx: bool = True, **data: Any) -> Any:
    """Post one day's free time: typed ranges (start, end lists) or a preset."""
    url = _url("staffing_availability_day", event)
    if htmx:
        return client.post(url, {"date": day, **data}, HTTP_HX_REQUEST="true")
    return client.post(url, {"date": day, **data})


def _free(user: CustomUser, talk: Talk | Shift) -> bool:
    """Return whether the user's free time covers the duty."""
    profile = preferences.get_profile(user, Duty(talk).event)
    if profile is None:
        return False
    return preferences.covers(
        preferences.ranges_of([profile.pk]).get(profile.pk, []),
        Duty(talk).start,
        Duty(talk).end,
    )


@pytest.mark.django_db
class TestPage:
    """The page shows one event, and only to volunteers of that event."""

    def test_attendee_forbidden(self, client: Client, regular_user: CustomUser) -> None:
        """An attendee has no availability page."""
        client.force_login(regular_user)

        assert client.get(reverse("staffing_availability")).status_code == HTTPStatus.FORBIDDEN

    def test_asks_for_free_times_first_and_ratings_last(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
        make_shift: ShiftFactory,
        timekeeper_role: StaffRole,
    ) -> None:
        """What everyone has to answer comes first; the ratings wait in a box that is closed."""
        make_shift(offset=24 * 60)
        client.force_login(moderator)

        response = client.get(reverse("staffing_availability"))

        assert response.status_code == HTTPStatus.OK
        context = response.context
        assert len(context["days"]) == 2  # noqa: PLR2004
        assert [(p.kind, p.name) for p in context["places"]] == [
            ("room", "Main Hall"),
            ("station", "Reception"),
        ]
        assert [r.name for r in context["roles"]] == ["Session Chair", "Timekeeper", "Badge check"]
        assert all(item.level == Level.HAPPY for item in [*context["places"], *context["roles"]])
        assert "shift_choices" not in context
        content = response.content.decode()
        required, optional = content.split("<details class=", 1)
        assert required.index("When are you free?") < required.index("How much can you help?")
        assert "Favorite" not in required
        assert "Where would you like to be?" in optional
        assert "What would you like to do?" in optional
        assert reverse("staffing_grid") in optional
        assert not VolunteerProfile.objects.exists()

    def test_availability_page_no_n_plus_one(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        make_talk: TalkFactory,
        make_shift: ShiftFactory,
    ) -> None:
        """Rendering availability across several days, talks, and shifts has no N+1 queries."""
        for day_offset in range(4):
            make_talk(offset=day_offset * 24 * 60, title=f"Talk Day {day_offset}")
            make_shift(offset=day_offset * 24 * 60 + 60)

        client.force_login(moderator)
        with assert_no_n_plus_one():
            response = client.get(_url("staffing_availability", event))
        assert response.status_code == HTTPStatus.OK

    def test_event_they_do_not_staff_is_404(
        self,
        client: Client,
        moderator: CustomUser,
        talk: Talk,
    ) -> None:
        """An event the volunteer has no access to reveals nothing; a malformed one is no choice."""
        other_event = baker.make(Event, is_active=True)
        client.force_login(moderator)

        response = client.get(reverse("staffing_availability"), {"event": other_event.pk})
        malformed = client.get(reverse("staffing_availability"), {"event": "abc"})

        assert response.status_code == HTTPStatus.NOT_FOUND
        assert malformed.context["event"] == talk.event

    def test_falls_back_to_their_first_event(self, client: Client, talk: Talk) -> None:
        """Staff of an event that is not the site default still land on their own event."""
        default_event = Event.objects.create(slug="aaa-default", name="AAA Default")
        volunteer = baker.make(CustomUser, email="event-staff@example.com")
        volunteer.events.add(talk.event, default_event)
        volunteer.staff_events.add(talk.event)
        client.force_login(volunteer)

        response = client.get(reverse("staffing_availability"))

        assert response.context["event"] == talk.event

    def test_volunteer_without_any_visible_event_gets_404(self, client: Client) -> None:
        """A superuser with no event to staff has no page to show."""
        Event.objects.all().delete()
        client.force_login(baker.make(CustomUser, email="s@example.com", is_superuser=True))

        assert client.get(reverse("staffing_availability")).status_code == HTTPStatus.NOT_FOUND


@pytest.mark.django_db
class TestWhen:
    """Free time is entered per day, as ranges or with a shortcut."""

    def test_typed_ranges(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
    ) -> None:
        """Two typed ranges are stored; an empty row is ignored; the page shows them back."""
        day, start = _local(talk)
        client.force_login(moderator)

        response = _day(
            client,
            event,
            day,
            start=["07:00", start, ""],
            end=["08:00", "23:59", ""],
        )

        assert response.status_code == HTTPStatus.OK
        assert b'id="when"' in response.content
        assert b"<html" not in response.content
        assert _free(moderator, talk)
        assert response.context["days"][0].ranges == [
            ("07:00", "08:00", False),
            (start, "23:59", False),
        ]
        assert VolunteerProfile.objects.get().submitted_at is not None

    def test_a_bad_range_is_refused(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
    ) -> None:
        """
        An end long before the start, a malformed time, or no length stores nothing and says why.

        An end before the start runs into the next day, but only until 06:00: "12:00 to 11:00" is a
        typo, not a 23-hour stretch.
        """
        day, _start = _local(talk)
        client.force_login(moderator)

        backwards = _day(client, event, day, start=["12:00"], end=["11:00"])
        malformed = _day(client, event, day, start=["noon"], end=["13:00"])
        empty = _day(client, event, day, start=["12:00"], end=["12:00"])

        assert "run past midnight only until 06:00" in backwards.context["message"]
        assert backwards.context["message_is_error"] is True
        assert "start before its end" in malformed.context["message"]
        assert "start before its end" in empty.context["message"]
        assert not VolunteerProfile.objects.exists()

    def test_a_day_can_run_past_midnight(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        make_talk: TalkFactory,
    ) -> None:
        """
        A talk that ends after midnight belongs to its starting day, and so can free time.

        "Whole day" reaches to the talk's end, and a range typed as "22:00 to 00:30" does too. Both
        say "(next day)", and the talk is covered.
        """
        late = make_talk("Late", minutes=56)
        tomorrow = timezone.localdate() + timedelta(days=1)
        late.start_time = timezone.make_aware(datetime.combine(tomorrow, time(23, 30)))
        late.save()  # 23:30 to 00:26 the day after, in the site's time zone
        day = tomorrow.isoformat()
        client.force_login(moderator)

        whole = _day(client, event, day, preset="all")
        whole_day = whole.context["days"][0]
        covered_whole = _free(moderator, late)
        typed = _day(client, event, day, start=["22:00"], end=["00:30"])

        assert whole_day.closes == "00:26 (next day)"
        assert whole_day.ranges == [("23:30", "00:26", True)]
        assert covered_whole
        assert typed.context["days"][0].ranges == [("22:00", "00:30", True)]
        assert _free(moderator, late)
        assert "(next day)" in typed.content.decode()

    def test_times_are_24_hour_however_typed(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
    ) -> None:
        """Colon, dot, "h", digits only, or a bare hour: all are read as 24-hour times."""
        day, _start = _local(talk)
        client.force_login(moderator)

        response = _day(
            client,
            event,
            day,
            start=["7", "9.30", "1620"],
            end=["8:15", "12h05", "23:59"],
        )

        assert response.context["days"][0].ranges == [
            ("07:00", "08:15", False),
            ("09:30", "12:05", False),
            ("16:20", "23:59", False),
        ]

    @pytest.mark.parametrize("typed", ["24:00", "12:60", "2400", "4 pm", "12:3"])
    def test_what_is_not_a_time_of_day_is_refused(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
        typed: str,
    ) -> None:
        """Hours past 23, minutes past 59, and anything else is a bad range."""
        day, _start = _local(talk)
        client.force_login(moderator)

        response = _day(client, event, day, start=["10:00"], end=[typed])

        assert response.context["message_is_error"] is True
        assert not VolunteerProfile.objects.exists()

    def test_a_half_typed_row_waits_for_its_other_end(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
    ) -> None:
        """
        Leaving the start field of a new range neither saves nor redraws the day.

        Without JavaScript there is no "next field", so the same post is a bad range.
        """
        day, _start = _local(talk)
        client.force_login(moderator)

        waiting = _day(client, event, day, start=["09:00"], end=[""])
        plain = _day(client, event, day, htmx=False, start=["09:00"], end=[""])

        assert waiting.status_code == HTTPStatus.NO_CONTENT
        assert plain.status_code == HTTPStatus.FOUND
        assert not VolunteerProfile.objects.exists()

    def test_remove_drops_one_range_and_every_change_says_saved(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
    ) -> None:
        """A row's Remove button takes that range out in one tap; the answer says it is saved."""
        day, _start = _local(talk)
        client.force_login(moderator)

        response = _day(
            client,
            event,
            day,
            start=["07:00", "09:00", ""],
            end=["08:00", "12:00", ""],
            remove="0",
        )

        assert response.context["days"][0].ranges == [("09:00", "12:00", False)]
        assert response.context["message"] == "Saved."
        assert response.context["message_is_error"] is False
        assert 'name="remove"' in response.content.decode()

    def test_presets(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        make_talk: TalkFactory,
    ) -> None:
        """Whole day covers everything; "not this day" clears it; halves split at 13:00."""
        early = make_talk("Early", offset=-60)
        late = make_talk("Late", offset=6 * 60)
        day, _start = _local(early)
        client.force_login(moderator)

        _day(client, event, day, preset="all")
        whole = (_free(moderator, early), _free(moderator, late))
        _day(client, event, day, preset="none")
        cleared = (_free(moderator, early), _free(moderator, late))
        morning_ranges = _day(client, event, day, preset="morning").context["days"][0].ranges
        afternoon = _day(client, event, day, preset="afternoon").context["days"][0].ranges

        assert whole == (True, True)
        assert cleared == (False, False)
        assert morning_ranges[0][1] == "13:00"
        assert afternoon[0][0] == "13:00"

    def test_unknown_day_is_404(self, client: Client, moderator: CustomUser, event: Event) -> None:
        """A day with nothing on it, or no day at all, is not a day of the event."""
        client.force_login(moderator)

        assert _day(client, event, "1999-01-01", preset="all").status_code == HTTPStatus.NOT_FOUND
        assert _day(client, event, "bogus", preset="all").status_code == HTTPStatus.NOT_FOUND

    def test_without_htmx_redirects(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
    ) -> None:
        """A plain form post saves and returns to the section."""
        day, _start = _local(talk)
        client.force_login(moderator)

        response = _day(client, event, day, htmx=False, preset="all")

        assert response.status_code == HTTPStatus.FOUND
        assert response.headers["Location"] == _url("staffing_availability", event) + "#when"

    def test_removing_time_of_a_duty_flags_it(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        make_talk: TalkFactory,
        put: Callable[..., Assignment],
    ) -> None:
        """The duty stays, is flagged for the organizers, and the volunteer is told which."""
        talk = make_talk("Tomorrow", offset=24 * 60)
        day, _start = _local(talk)
        assignment = put(moderator, talk)
        client.force_login(moderator)

        response = _day(client, event, day, preset="none")
        _day(client, event, day, preset="all")

        assert (
            "You have a duty outside your free time: Tomorrow (Main Hall)"
            in (response.context["message"])
        )
        assignment.refresh_from_db()
        assert assignment.flag == ""
        assert Assignment.objects.filter(pk=assignment.pk).exists()


@pytest.mark.django_db
class TestLevels:
    """One tap gives a room, station or role its level."""

    def _level(self, client: Client, event: Event, kind: str, pk: object, level: object) -> Any:
        return client.post(
            _url("staffing_availability_level", event),
            {"kind": kind, "id": str(pk), "level": str(level)},
            HTTP_HX_REQUEST="true",
        )

    def test_rooms_stations_and_roles(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        room: Room,
        station: Station,
        chair_role: StaffRole,
        talk: Talk,
    ) -> None:
        """Each answer refreshes its own section with the new level marked."""
        client.force_login(moderator)

        places = self._level(client, event, "room", room.pk, Level.FAVORITE)
        self._level(client, event, "station", station.pk, Level.NEVER)
        roles = self._level(client, event, "role", chair_role.pk, Level.IF_NEEDED)

        assert b'id="places"' in places.content
        assert b'id="roles"' in roles.content
        levels = {(p.kind, p.name): p.level for p in roles.context["places"]}
        assert levels == {
            ("room", "Main Hall"): Level.FAVORITE,
            ("station", "Reception"): Level.NEVER,
        }
        assert [r.level for r in roles.context["roles"]] == [Level.IF_NEEDED]
        assert b'aria-pressed="true"' in roles.content

    def test_bad_input_is_404(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
        room: Room,
        talk: Talk,
    ) -> None:
        """An unknown kind, level, or a place or role of another event is refused."""
        other = baker.make(Event, is_active=True)
        foreign_room: Room = baker.make("talks.Room", event=other)
        foreign_role = StaffRole.objects.get(event=other)
        client.force_login(moderator)

        for kind, pk, level in (
            ("room", room.pk, 9),
            ("room", "abc", 1),
            # isdigit() is True for "²" and an id past bigint, which used to answer 500.
            ("room", "²", 1),
            ("room", "9" * 30, 1),
            ("room", room.pk, "²"),
            ("planet", room.pk, 1),
            ("room", foreign_room.pk, 1),
            ("role", foreign_role.pk, 1),
            ("station", 999, 1),
        ):
            response = self._level(client, event, kind, pk, level)
            assert response.status_code == HTTPStatus.NOT_FOUND, (kind, pk, level)


@pytest.mark.django_db
class TestLimits:
    """The daily limit and the note are saved through an ordinary form."""

    def test_saves_limit_and_note(
        self, client: Client, moderator: CustomUser, event: Event
    ) -> None:
        """Hours are stored as minutes, and the page shows them as hours again."""
        client.force_login(moderator)

        response = client.post(
            _url("staffing_availability_profile", event),
            {"max_hours_per_day": "2.5", "note": "Leaving early on Friday"},
            follow=True,
        )

        profile = VolunteerProfile.objects.get(user=moderator, event=event)
        assert profile.max_minutes_per_day == 150  # noqa: PLR2004
        assert profile.note == "Leaving early on Friday"
        assert profile.submitted_at is not None
        assert b"Your wishes are saved." in response.content
        assert response.context["profile_form"]["max_hours_per_day"].value() == 2.5  # noqa: PLR2004

    def test_empty_form_means_no_limit(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
    ) -> None:
        """Leaving the limit empty is valid and clears an earlier limit."""
        profile = preferences.get_or_create_profile(moderator, event)
        profile.max_minutes_per_day = 60
        profile.save()
        client.force_login(moderator)

        client.post(_url("staffing_availability_profile", event), {})

        profile.refresh_from_db()
        assert profile.max_minutes_per_day is None

    def test_invalid_form_saves_nothing(
        self,
        client: Client,
        moderator: CustomUser,
        event: Event,
    ) -> None:
        """A limit outside the allowed range is reported, and no profile is created for it."""
        client.force_login(moderator)

        response = client.post(
            _url("staffing_availability_profile", event), {"max_hours_per_day": "99"}
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert set(response.context["profile_form"].errors) == {"max_hours_per_day"}
        assert not VolunteerProfile.objects.exists()


@pytest.mark.django_db
def test_tab_reaches_every_day_of_the_event(
    client: Client,
    moderator: CustomUser,
    talk: Talk,
    make_shift: ShiftFactory,
) -> None:
    """A day with only reception shifts is a day to give free time for, too."""
    make_shift(offset=-24 * 60)
    client.force_login(moderator)

    days = client.get(reverse("staffing_availability")).context["days"]

    assert [d.day for d in days] == sorted(
        {talk.start_time.date() - timedelta(days=1), talk.start_time.date()},
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("talk")
def test_free_time_is_saved_under_the_event_lock(
    client: Client, monkeypatch: pytest.MonkeyPatch, event: Event, moderator: CustomUser
) -> None:
    """Without the lock, a plan applied at the same moment gives a duty for the time just taken."""
    calls: list[str] = []
    monkeypatch.setattr("staffing.services.lock_staffing", lambda _pk: calls.append("lock"))
    monkeypatch.setattr("staffing.preferences.set_day_ranges", lambda *_args: calls.append("write"))
    client.force_login(moderator)

    _day(client, event, morning().date().isoformat(), preset="none")

    assert calls == ["lock", "write"]
