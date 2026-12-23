"""Tests for the "Attend" mark, the clashes between marked talks, and the saved filter."""

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import time_machine
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone
from hypothesis import (
    given,
    strategies as st,
)
from model_bakery import baker

from events.models import Event
from talks.attendance import clashes_for, clashes_on, clashing_talk_ids, find_clashes
from talks.models import FAR_FUTURE, TIMING_MARGIN, Room, SavedTalk, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test import Client


#: Tomorrow morning, so that nothing marked in these tests is over yet.
START = (timezone.now() + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)


def _fake_talk(pk: int, start_min: int, duration_min: int) -> SimpleNamespace:
    base = datetime(2026, 4, 15, 9, 0, tzinfo=UTC)
    return SimpleNamespace(
        pk=pk,
        start_time=base + timedelta(minutes=start_min),
        duration=timedelta(minutes=duration_min),
        is_scheduled=True,
    )


def _pairs(talks: list[SimpleNamespace]) -> set[tuple[int, int]]:
    """Return the ids of each clash among *talks*, lowest first."""
    clashes = find_clashes(talks)  # type: ignore[arg-type]
    pairs = [(min(a.pk, b.pk), max(a.pk, b.pk)) for a, b in clashes]
    assert len(pairs) == len(set(pairs)), "a pair was reported twice"
    return set(pairs)


class TestFindClashes:
    """Which pairs of talks overlap."""

    def test_back_to_back_talks_do_not_clash(self) -> None:
        """Adjacent half-open slots [10:00, 10:30) and [10:30, 11:00) do not overlap."""
        assert _pairs([_fake_talk(1, 0, 30), _fake_talk(2, 30, 30)]) == set()

    def test_unscheduled_and_zero_duration_talks_are_ignored(self) -> None:
        """Talks without a slot and zero-duration entries never clash."""
        unscheduled = SimpleNamespace(
            pk=1, start_time=FAR_FUTURE, duration=timedelta(minutes=30), is_scheduled=False
        )
        assert _pairs([unscheduled, _fake_talk(2, 0, 0), _fake_talk(3, 0, 30)]) == set()

    @given(
        st.lists(
            st.tuples(
                st.integers(min_value=0, max_value=480),
                st.integers(min_value=1, max_value=120),
            ),
            max_size=20,
        )
    )
    def test_matches_pairwise_overlap_oracle(self, slots: list[tuple[int, int]]) -> None:
        """The result always equals a plain comparison of every talk with every other."""
        talks = [_fake_talk(idx, start, dur) for idx, (start, dur) in enumerate(slots, start=1)]
        expected = {
            (i, j)
            for i, (s1, d1) in enumerate(slots, start=1)
            for j, (s2, d2) in enumerate(slots, start=1)
            if i < j and s1 < s2 + d2 and s2 < s1 + d1
        }
        assert _pairs(talks) == expected


@pytest.fixture
def event() -> Event:
    """Return the event of the test talks."""
    return Event.objects.create(
        name="Clash Conf",
        slug="clash-conf",
        year=2099,
        is_active=True,
        visibility=Event.Visibility.PUBLIC,
    )


@pytest.fixture
def user(event: Event) -> CustomUser:
    """Return an attendee of the event."""
    user = CustomUser.objects.create_user(email="attendee@example.com")
    user.events.add(event)
    return user


@pytest.fixture
def member_client(client: Client, user: CustomUser) -> Client:
    """Return a client signed in as the attendee."""
    client.force_login(user)
    return client


@pytest.fixture
def overlapping(event: Event) -> tuple[Talk, Talk]:
    """Return two talks in different rooms that overlap by half an hour tomorrow."""
    return (
        _talk(event, "Talk A", START, minutes=45),
        _talk(event, "Talk B", START + timedelta(minutes=15), minutes=30),
    )


def _talk(event: Event, title: str, start: datetime, *, minutes: int = 30) -> Talk:
    """Create a talk with a room of its own."""
    return baker.make(
        Talk,
        event=event,
        room=baker.make(Room, name=f"Room of {title}", event=event),
        title=title,
        start_time=start,
        duration=timedelta(minutes=minutes),
    )


def _go(user: CustomUser, *talks: Talk) -> None:
    """Mark *talks* as ones *user* attends."""
    for talk in talks:
        SavedTalk.objects.update_or_create(user=user, talk=talk, defaults={"going": True})


def _tap_going(client: Client, talk: Talk, target: str = "", **query: str) -> str:
    """Tap "Attend" the way htmx does and return the answer."""
    headers = {"HX-Request": "true", "HX-Target": target or f"div#save-btn-{talk.pk}"}
    response = client.post(
        reverse("toggle_going", args=[talk.pk]), query_params=query, headers=headers
    )
    assert response.status_code == HTTPStatus.OK
    return response.content.decode()


@pytest.mark.django_db
class TestClashesFor:
    """Which clashes a visitor is told about."""

    def test_bookmarks_alone_never_clash(
        self, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The feedback this came from: a watch-later list is not a plan for the day."""
        for talk in overlapping:
            SavedTalk.objects.create(user=user, talk=talk)
        assert clashes_for(user) == []

        # One of them marked is still no clash with a talk that is only bookmarked.
        _go(user, overlapping[0])
        assert clashes_for(user) == []

    def test_talks_the_user_is_going_to_clash(
        self, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Two marked talks that overlap are one clash, in the order they start."""
        _go(user, *overlapping)
        assert clashes_for(user) == [overlapping]
        assert clashing_talk_ids(clashes_for(user)) == {talk.pk for talk in overlapping}

    def test_other_peoples_marks_do_not_count(
        self, user: CustomUser, event: Event, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Another attendee's mark on a talk I only bookmarked is not mine."""
        other = CustomUser.objects.create_user(email="other@example.com")
        other.events.add(event)
        _go(other, *overlapping)
        _go(user, overlapping[0])
        SavedTalk.objects.create(user=user, talk=overlapping[1])
        assert clashes_for(user) == []

    def test_talks_that_are_over_do_not_clash(self, user: CustomUser, event: Event) -> None:
        """After the conference people only watch recordings, so nothing clashes any more."""
        yesterday = timezone.now() - timedelta(days=1)
        _go(user, _talk(event, "Old A", yesterday), _talk(event, "Old B", yesterday))
        assert clashes_for(user) == []

    def test_talks_running_now_still_clash(self, user: CustomUser, event: Event) -> None:
        """A talk that has started but not ended is still one to be at."""
        now = timezone.now()
        _go(
            user,
            _talk(event, "Now A", now - timedelta(minutes=10)),
            _talk(event, "Now B", now - timedelta(minutes=5)),
        )
        assert len(clashes_for(user)) == 1

    def test_a_clash_ends_when_the_talk_is_over(
        self, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Both follow the few minutes of margin that the timing badges use."""
        _go(user, *overlapping)
        for talk in overlapping:
            assert talk.end_time == overlapping[0].end_time
        assert overlapping[0].end_time is not None
        over = overlapping[0].end_time + TIMING_MARGIN
        with time_machine.travel(over - timedelta(seconds=30), tick=False):
            assert overlapping[0].can_be_attended()
            assert len(clashes_for(user)) == 1
        with time_machine.travel(over + timedelta(seconds=30), tick=False):
            assert not overlapping[0].can_be_attended()
            assert clashes_for(user) == []

    def test_a_clash_across_midnight_belongs_to_both_days(
        self, user: CustomUser, event: Event
    ) -> None:
        """Days are counted in local time, where the schedule draws them."""
        midnight = timezone.localtime(START).replace(hour=0) + timedelta(days=2)
        _go(
            user,
            _talk(event, "Late", midnight - timedelta(minutes=30), minutes=60),
            _talk(event, "Early", midnight + timedelta(minutes=10)),
        )
        clashes = clashes_for(user)
        assert len(clashes) == 1
        days = [midnight.date() + timedelta(days=offset) for offset in (-2, -1, 0, 1)]
        assert [bool(clashes_on(day, clashes)) for day in days] == [False, True, True, False]

    def test_talks_of_two_events_clash(
        self, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Nobody can be at two conferences at once."""
        elsewhere = Event.objects.create(
            name="Other Conf", slug="other-conf", visibility=Event.Visibility.PUBLIC
        )
        far_talk = _talk(elsewhere, "Elsewhere", START)
        _go(user, overlapping[0], far_talk)
        assert clashing_talk_ids(clashes_for(user)) == {overlapping[0].pk, far_talk.pk}

    def test_a_talk_the_user_can_no_longer_see_is_not_named(
        self, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """An embargoed talk must not leak its title through the banner."""
        _go(user, *overlapping)
        overlapping[1].hide = True
        overlapping[1].save()
        assert clashes_for(user) == []


@pytest.mark.django_db
class TestToggleGoing:
    """The "Attend" button."""

    def test_marking_a_talk_bookmarks_it(
        self, member_client: Client, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Going implies saved, so the talk also shows up in the saved list."""
        body = _tap_going(member_client, overlapping[0])
        marks = SavedTalk.marks_for(user)
        assert marks.saved == marks.going == {overlapping[0].pk}
        assert 'data-saved="1"' in body
        assert 'aria-pressed="true"' in body

    def test_a_bookmarked_talk_can_be_marked(
        self, member_client: Client, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The mark goes onto the existing bookmark."""
        SavedTalk.objects.create(user=user, talk=overlapping[0])
        _tap_going(member_client, overlapping[0])
        assert SavedTalk.objects.get(user=user, talk=overlapping[0]).going

    def test_taking_the_mark_back_keeps_the_bookmark(
        self, member_client: Client, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Somebody who will not make it may still want the recording."""
        _go(user, overlapping[0])
        body = _tap_going(member_client, overlapping[0])
        marks = SavedTalk.marks_for(user)
        assert marks.saved == {overlapping[0].pk}
        assert marks.going == set()
        assert 'data-saved="1"' in body
        assert 'aria-pressed="false"' in body

    def test_removing_the_bookmark_takes_the_mark_back(
        self, member_client: Client, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The answer redraws both buttons, so "going" does not stay lit."""
        _go(user, overlapping[0])
        response = member_client.post(
            reverse("toggle_save_talk", args=[overlapping[0].pk]),
            headers={"HX-Request": "true", "HX-Target": f"div#save-btn-{overlapping[0].pk}"},
        )
        assert SavedTalk.marks_for(user).going == set()
        assert 'aria-pressed="false"' in response.content.decode()

    def test_a_talk_without_a_slot_is_not_marked(
        self, member_client: Client, user: CustomUser, event: Event
    ) -> None:
        """A page left open can offer the button for a talk that lost its slot since."""
        talk = _talk(event, "No slot", FAR_FUTURE)
        body = _tap_going(member_client, talk)
        assert not SavedTalk.objects.filter(user=user).exists()
        assert reverse("toggle_going", args=[talk.pk]) not in body

    @pytest.mark.parametrize(("wanted", "going"), [("1", True), ("0", False)])
    def test_a_repeated_tap_does_not_flip_the_mark(
        self,
        member_client: Client,
        user: CustomUser,
        overlapping: tuple[Talk, Talk],
        wanted: str,
        going: bool,  # noqa: FBT001
    ) -> None:
        """An outdated button, or a retry after a lost answer, asks for the same state again."""
        SavedTalk.objects.create(user=user, talk=overlapping[0], going=not going)
        for _tap in range(2):
            _tap_going(member_client, overlapping[0], going=wanted)
            assert SavedTalk.objects.get(user=user).going is going

    def test_taking_back_a_mark_that_is_gone_saves_nothing(
        self, member_client: Client, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The bookmark was removed in another tab, and the answer says so."""
        body = _tap_going(member_client, overlapping[0], going="0")
        assert not SavedTalk.objects.filter(user=user).exists()
        assert 'data-saved="0"' in body

    @pytest.mark.parametrize("target", ["save-btn-", "sched-save-", "sched-save-agenda-"])
    def test_a_past_talk_can_be_corrected_both_ways(
        self, member_client: Client, user: CustomUser, event: Event, target: str
    ) -> None:
        """Plans change, and a slip on a card must not need the talk's own page to undo."""
        talk = _talk(event, "Missed", timezone.now() - timedelta(days=1))
        _go(user, talk)
        body = _tap_going(member_client, talk, target=f"div#{target}{talk.pk}")
        assert SavedTalk.marks_for(user).going == set()
        assert "I attended" in body
        assert "going=1" in body
        body = _tap_going(member_client, talk, target=f"div#{target}{talk.pk}")
        assert SavedTalk.marks_for(user).going == {talk.pk}
        assert "Attended" in body
        assert "going=0" in body

    def test_a_hidden_talk_is_not_found(self, member_client: Client, user: CustomUser) -> None:
        """The endpoint does not confirm that a talk of a hidden event exists."""
        hidden = Event.objects.create(
            name="Hidden", slug="hidden", visibility=Event.Visibility.HIDDEN
        )
        talk = _talk(hidden, "Secret", START)
        response = member_client.post(reverse("toggle_going", args=[talk.pk]))
        assert response.status_code == HTTPStatus.NOT_FOUND
        assert not SavedTalk.objects.filter(user=user).exists()

    def test_get_is_refused(self, member_client: Client, overlapping: tuple[Talk, Talk]) -> None:
        """The endpoint writes, so a link or a prefetch must not trigger it."""
        response = member_client.get(reverse("toggle_going", args=[overlapping[0].pk]))
        assert response.status_code == HTTPStatus.METHOD_NOT_ALLOWED

    def test_without_htmx_it_redirects_with_a_message(
        self, member_client: Client, event: Event, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Each outcome tells the visitor what happened."""
        url = reverse("toggle_going", args=[overlapping[0].pk])
        unscheduled = _talk(event, "No slot", FAR_FUTURE)
        notices = []
        for target in (url, url, reverse("toggle_going", args=[unscheduled.pk])):
            response = member_client.post(target)
            assert response.status_code == HTTPStatus.FOUND
            notices.append([str(m) for m in get_messages(response.wsgi_request)][-1])
        assert "marked as one you attend" in notices[0]
        assert "mark is removed" in notices[1]
        assert "no time slot" in notices[2]

    @pytest.mark.parametrize("prefix", ["sched-save-", "sched-save-agenda-"])
    def test_a_schedule_card_gets_its_compact_buttons_back(
        self, member_client: Client, overlapping: tuple[Talk, Talk], prefix: str
    ) -> None:
        """Both buttons aim at the wrapper that held the last one, and the other copy follows."""
        wrapper = f"{prefix}{overlapping[0].pk}"
        body = _tap_going(member_client, overlapping[0], target=f"div#{wrapper}")
        assert body.count(f'hx-target="#{wrapper}"') == 2  # noqa: PLR2004
        assert "save-btn-" not in body
        for copy in ("sched-save-", "sched-save-agenda-"):
            assert body.count(f'hx-target="#{copy}{overlapping[0].pk}"') == 2  # noqa: PLR2004
        other = "sched-save-" if "agenda" in prefix else "sched-save-agenda-"
        assert f'<div id="{other}{overlapping[0].pk}"' in body
        assert body.count('aria-pressed="true"') == 2  # noqa: PLR2004


@pytest.mark.django_db
class TestClashBanner:
    """Where and how a clash is shown."""

    def test_schedule_and_list_name_the_clashing_talks(
        self, member_client: Client, user: CustomUser, event: Event, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Every page of talks shows the banner and one visible badge per clashing card."""
        _go(user, *overlapping)
        day = timezone.localtime(START).date().isoformat()
        for url_name, copies in (("talk_list", 1), ("schedule", 2), ("upcoming_talks", 1)):
            response = member_client.get(reverse(url_name), {"event": event.pk, "date": day})
            body = response.content.decode()
            # site.js splits this value on spaces and looks for a badge with each id.
            ids = body.partition('data-clash-ids="')[2].partition('"')[0]
            assert {int(pk) for pk in ids.split()} == {talk.pk for talk in overlapping}
            assert response.context["clashing_talk_ids"] == {talk.pk for talk in overlapping}
            visible = [
                tag
                for tag in body.split("<span ")[1:]
                if tag.startswith("data-clash-badge") and "hidden" not in tag.partition(">")[0]
            ]
            assert len(visible) == 2 * copies

    def test_bookmarks_show_no_banner(
        self, member_client: Client, user: CustomUser, event: Event, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The empty banner element is there for later taps, with nothing in it."""
        for talk in overlapping:
            SavedTalk.objects.create(user=user, talk=talk)
        for url_name in ("talk_list", "schedule", "upcoming_talks"):
            body = member_client.get(reverse(url_name), {"event": event.pk}).content.decode()
            assert 'id="clash-banner"' in body
            assert "data-clash-ids" not in body

    def test_a_tap_answers_with_the_new_banner(
        self, member_client: Client, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The clash shows up right away, and goes away again with the second tap."""
        _go(user, overlapping[0])
        body = _tap_going(member_client, overlapping[1])
        assert 'hx-swap-oob="innerHTML"' in body
        assert "Talk A" in body
        assert "Talk B" in body

        body = _tap_going(member_client, overlapping[1])
        assert 'hx-swap-oob="innerHTML"' in body
        assert "data-clash-ids" not in body

    def test_a_talks_own_page_leaves_out_other_clashes(
        self, member_client: Client, user: CustomUser, event: Event, overlapping: tuple[Talk, Talk]
    ) -> None:
        """On the page of talk C, the clash of A and B is not the subject."""
        free = _talk(event, "Talk C", START + timedelta(hours=3))
        _go(user, *overlapping, free)
        page = member_client.get(reverse("talk_detail", args=[free.pk])).content.decode()
        assert "data-clash-ids" not in page
        assert "clash_scope=talk" in page
        page = member_client.get(reverse("talk_detail", args=[overlapping[0].pk]))
        assert "data-clash-ids" in page.content.decode()

        # The same after a tap there, and the new buttons still know which page they are on.
        for _tap in range(2):
            body = _tap_going(member_client, free, clash_scope="talk")
            assert "data-clash-ids" not in body
            assert "clash_scope=talk" in body

    def test_the_schedule_leaves_out_the_clashes_of_other_days(
        self, member_client: Client, user: CustomUser, event: Event, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The page shows one day, and so does its banner, also after a tap."""
        next_day = START + timedelta(days=1)
        later = (_talk(event, "Later A", next_day), _talk(event, "Later B", next_day))
        _go(user, *overlapping, later[0])
        day = timezone.localtime(next_day).date().isoformat()
        response = member_client.get(reverse("schedule"), {"event": event.pk, "date": day})
        assert response.context["clashes"] == []
        page = response.content.decode()
        for endpoint in ("toggle_going", "toggle_save_talk"):
            assert f"{reverse(endpoint, args=[later[0].pk])}?clash_scope=day" in page

        body = _tap_going(
            member_client, later[1], f"div#sched-save-{later[1].pk}", clash_scope="day"
        )
        assert "Later A" in body
        assert "Talk A" not in body

    def test_removing_a_bookmark_ends_its_clash(
        self, member_client: Client, user: CustomUser, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The mark goes with the bookmark, so the answer empties the banner."""
        _go(user, *overlapping)
        response = member_client.post(
            reverse("toggle_save_talk", args=[overlapping[0].pk]),
            headers={"HX-Request": "true", "HX-Target": f"div#save-btn-{overlapping[0].pk}"},
        )
        body = response.content.decode()
        assert 'id="clash-banner"' in body
        assert "data-clash-ids" not in body

    def test_an_unknown_scope_is_not_echoed(
        self, member_client: Client, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The value goes into an attribute of the answer, so only the known ones do."""
        body = _tap_going(member_client, overlapping[0], clash_scope="'><b>x")
        assert 'clash_scope="' in body
        assert "<b>x" not in body

    def test_a_long_list_is_cut_short(
        self, member_client: Client, user: CustomUser, event: Event
    ) -> None:
        """Four talks at once are six clashes: three are named, the rest are counted."""
        _go(user, *(_talk(event, f"Parallel {i}", START) for i in range(4)))
        body = member_client.get(reverse("talk_list"), {"event": event.pk}).content.decode()
        assert "and 3 more overlaps" in body

    def test_titles_are_escaped(
        self, member_client: Client, user: CustomUser, event: Event, overlapping: tuple[Talk, Talk]
    ) -> None:
        """Titles come from Pretalx, where speakers write them."""
        _go(user, overlapping[0])
        nasty = _talk(event, "<script>alert(1)</script>", START)
        body = _tap_going(member_client, nasty)
        assert "<script>" not in body
        assert "&lt;script&gt;" in body


@pytest.mark.django_db
class TestGoingButton:
    """Who is offered the button."""

    @pytest.mark.parametrize("url_name", ["talk_list", "schedule", "upcoming_talks"])
    def test_signed_in_visitors_get_it_on_every_page_of_talks(
        self, member_client: Client, overlapping: tuple[Talk, Talk], url_name: str
    ) -> None:
        """The list, the schedule and the start page all offer it."""
        body = member_client.get(reverse(url_name)).content.decode()
        assert reverse("toggle_going", args=[overlapping[0].pk]) in body

    @pytest.mark.parametrize("url_name", ["talk_list", "schedule", "upcoming_talks", "talk_detail"])
    def test_a_loaded_page_shows_the_mark(
        self,
        member_client: Client,
        user: CustomUser,
        overlapping: tuple[Talk, Talk],
        url_name: str,
    ) -> None:
        """A marked talk is pressed and asks to take it back; the other one is not and marks."""
        _go(user, overlapping[0])
        for talk, pressed, wanted in ((overlapping[0], "true", 0), (overlapping[1], "false", 1)):
            args = [talk.pk] if url_name == "talk_detail" else []
            body = member_client.get(reverse(url_name, args=args)).content.decode()
            buttons = body.split(f'hx-post="{reverse("toggle_going", args=[talk.pk])}')[1:]
            assert len(buttons) == (2 if url_name == "schedule" else 1)
            for button in buttons:
                tag = button.partition(">")[0]
                assert f'aria-pressed="{pressed}"' in tag
                assert f"going={wanted}" in tag

    @pytest.mark.parametrize("url_name", ["talk_list", "schedule", "talk_detail"])
    @pytest.mark.parametrize(("going", "label"), [(True, "Attended"), (False, "I attended")])
    def test_a_past_talk_has_it_on_its_page_and_when_marked(
        self,
        member_client: Client,
        user: CustomUser,
        event: Event,
        url_name: str,
        going: bool,  # noqa: FBT001
        label: str,
    ) -> None:
        """An archive full of cards stays calm, and every mark can be seen and corrected."""
        yesterday = START - timedelta(days=2)
        talk = _talk(event, "Yesterday", yesterday)
        SavedTalk.objects.create(user=user, talk=talk, going=going)
        args = [talk.pk] if url_name == "talk_detail" else []
        query = {} if args else {"event": event.pk, "date": yesterday.date().isoformat()}
        body = member_client.get(reverse(url_name, args=args), query).content.decode()
        assert talk.title in body
        buttons = body.split(f'hx-post="{reverse("toggle_going", args=[talk.pk])}')[1:]
        assert bool(buttons) == (going or url_name == "talk_detail")
        assert all(label in button.partition("</button>")[0] for button in buttons)

    def test_a_marked_talk_that_lost_its_slot_keeps_it(
        self, member_client: Client, user: CustomUser, event: Event
    ) -> None:
        """Otherwise only removing the bookmark could take the mark back."""
        talk = _talk(event, "Postponed", FAR_FUTURE)
        _go(user, talk)
        body = member_client.get(reverse("talk_detail", args=[talk.pk])).content.decode()
        assert reverse("toggle_going", args=[talk.pk]) in body

    def test_a_talk_without_a_slot_does_not_have_it(
        self, member_client: Client, event: Event
    ) -> None:
        """There is nothing to attend yet, but the bookmark stays."""
        talk = _talk(event, "Not now", FAR_FUTURE)
        body = member_client.get(reverse("talk_detail", args=[talk.pk])).content.decode()
        assert reverse("toggle_going", args=[talk.pk]) not in body
        assert reverse("toggle_save_talk", args=[talk.pk]) in body

    def test_logged_out_visitors_are_asked_to_sign_in(
        self, client: Client, overlapping: tuple[Talk, Talk]
    ) -> None:
        """The mark lives on the account, so the talk page links to the login instead."""
        talk = overlapping[0]
        body = client.get(reverse("talk_detail", args=[talk.pk])).content.decode()
        assert reverse("toggle_going", args=[talk.pk]) not in body
        assert "Sign in to plan your day" in body


@pytest.mark.django_db
class TestSavedFilter:
    """``?saved=1`` and ``?saved=going``."""

    @pytest.fixture(autouse=True)
    def _marks(self, user: CustomUser, event: Event, overlapping: tuple[Talk, Talk]) -> None:
        """Go to A, only bookmark B, and do nothing with C."""
        _go(user, overlapping[0])
        SavedTalk.objects.create(user=user, talk=overlapping[1])
        _talk(event, "Talk C", START)

    @pytest.mark.parametrize("url_name", ["talk_list", "schedule"])
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("1", {"Talk A", "Talk B"}),
            ("going", {"Talk A"}),
            ("", {"Talk A", "Talk B", "Talk C"}),
            ("junk", {"Talk A", "Talk B", "Talk C"}),
        ],
    )
    def test_filter(
        self, member_client: Client, event: Event, url_name: str, value: str, expected: set[str]
    ) -> None:
        """Both pages read the same values, and ignore one they do not know."""
        response = member_client.get(
            reverse(url_name),
            {
                "event": event.pk,
                "date": timezone.localtime(START).date().isoformat(),
                "saved": value,
            },
        )
        shown = response.context.get("schedule_items")
        talks = [item["talk"] for item in shown] if shown else response.context["talks"]
        assert {talk.title for talk in talks} == expected

    def test_the_switch_is_on_the_saved_list_only(
        self, member_client: Client, event: Event
    ) -> None:
        """Its links keep the other filters and drop the poll's fingerprint."""
        url = reverse("talk_list")
        assert "All saved" not in member_client.get(url, {"event": event.pk}).content.decode()
        body = member_client.get(
            url, {"event": event.pk, "saved": "1", "fp": "abc"}
        ).content.decode()
        assert "All saved" in body
        assert f"?event={event.pk}&amp;saved=going" in body

    @pytest.mark.parametrize("url_name", ["talk_list", "schedule"])
    def test_both_pages_offer_the_filter(
        self, member_client: Client, event: Event, url_name: str
    ) -> None:
        """The dropdown and the switch show the active choice."""
        response = member_client.get(reverse(url_name), {"event": event.pk, "saved": "going"})
        # The formatter may break the tag over two lines.
        body = " ".join(response.content.decode().split())
        assert '<option value="going" selected>' in body
        assert "All saved" in body

    def test_a_shared_going_link_shows_a_logged_out_visitor_their_bookmarks(
        self, client: Client, event: Event
    ) -> None:
        """They have no "going" marks, so the page falls back to the browser's bookmarks."""
        body = client.get(reverse("talk_list"), {"event": event.pk, "saved": "going"})
        assert 'data-filter-saved-local="1"' in body.content.decode()
        assert "All saved" not in body.content.decode()

    def test_an_empty_going_list_says_what_to_do(
        self, member_client: Client, user: CustomUser, event: Event
    ) -> None:
        """Nothing marked yet is the normal state for everyone at first."""
        SavedTalk.objects.filter(user=user).update(going=False)
        for url_name in ("talk_list", "schedule"):
            response = member_client.get(reverse(url_name), {"event": event.pk, "saved": "going"})
            assert "to plan your day" in response.content.decode()

    def test_an_emptied_going_list_does_not_blame_the_marks(
        self, member_client: Client, event: Event
    ) -> None:
        """With talks marked, it is the search that hides them."""
        for url_name in ("talk_list", "schedule"):
            response = member_client.get(
                reverse(url_name), {"event": event.pk, "saved": "going", "q": "zzz"}
            )
            assert "to plan your day" not in response.content.decode()
