"""Tests for linking the speaker profiles of one person: the links, the pages, the admin actions."""

from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.db import OperationalError, connection, transaction
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.speakers import batch_create_or_update_speakers
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import FAR_FUTURE, Person, Speaker, Talk
from talks.people import LINK_LOCK_KEY, link_profiles, same_name_not_linked, unlink_profiles
from talks.tests._pretalx_factory import make_speaker, make_submission
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test import Client
    from pytest_django import DjangoCaptureOnCommitCallbacks


pytestmark = pytest.mark.django_db


def _event(year: int, visibility: Event.Visibility = Event.Visibility.PUBLIC) -> Event:
    return Event.objects.create(
        name=f"Conf {year}", slug=f"conf-{year}", is_active=True, visibility=visibility
    )


def _profile(code: str, *events: Event, name: str = "Ada Example", bio: str = "") -> Speaker:
    """Return a speaker with one talk, called after *code*, at each of *events*."""
    speaker = baker.make(Speaker, name=name, pretalx_id=code, biography=bio)
    for event in events:
        start = datetime(int(event.name[-4:]), 4, 15, 10, 0, tzinfo=UTC)
        talk = baker.make(Talk, event=event, title=f"Talk {code}", start_time=start)
        talk.speakers.add(speaker)
    return speaker


@pytest.fixture
def old() -> Speaker:
    """Return the profile of 2025."""
    return _profile("OLD", _event(2025), bio="Wrote about snakes.")


@pytest.fixture
def new() -> Speaker:
    """Return the profile of 2026, made after the one of 2025."""
    return _profile("NEW", _event(2026), bio="Wrote about parrots.")


def _people() -> dict[str, int | None]:
    return dict(Speaker.objects.values_list("pretalx_id", "person_id"))


class TestLinks:
    """``talks.people`` keeps the profiles apart and leaves no person without a purpose."""

    def test_linking_keeps_both_profiles(self, old: Speaker, new: Speaker) -> None:
        """Linked profiles share a person and stay as they are."""
        assert link_profiles([old.pk, new.pk]) == [old, new]

        old.refresh_from_db()
        new.refresh_from_db()
        assert old.person == new.person
        assert old.person is not None
        assert (old.biography, new.biography) == ("Wrote about snakes.", "Wrote about parrots.")

    def test_linking_joins_whole_groups(self) -> None:
        """Two linked pairs become one person when a profile of each is linked."""
        a, b, c, d = (_profile(code) for code in "ABCD")
        link_profiles([a.pk, b.pk])
        link_profiles([c.pk, d.pk])

        assert link_profiles([b.pk, c.pk]) == [a, b, c, d]
        assert len(set(_people().values())) == 1
        assert Person.objects.count() == 1

    def test_unlinking_one_of_three_keeps_the_others_linked(self) -> None:
        """Only the chosen profile leaves the person."""
        a, b, c = (_profile(code) for code in "ABC")
        link_profiles([a.pk, b.pk, c.pk])

        assert unlink_profiles([a.pk]) == 1
        people = _people()
        assert people["A"] is None
        assert people["B"] == people["C"] is not None

    def test_unlinking_one_of_two_removes_the_person(self, old: Speaker, new: Speaker) -> None:
        """A person with a single profile links nothing."""
        link_profiles([old.pk, new.pk])

        assert unlink_profiles([old.pk]) == 1
        assert set(_people().values()) == {None}
        assert not Person.objects.exists()

    def test_deleting_a_profile_removes_a_needless_person(
        self,
        old: Speaker,
        new: Speaker,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """The profile that is left stays, without a link."""
        link_profiles([old.pk, new.pk])

        with django_capture_on_commit_callbacks(execute=True):
            old.delete()
        assert _people() == {"NEW": None}
        assert not Person.objects.exists()

    def test_a_missing_profile_leaves_no_link(self, old: Speaker) -> None:
        """One of the two may have been deleted a moment before."""
        assert link_profiles([old.pk, old.pk + 1000]) == []
        assert not Person.objects.exists()

    @pytest.mark.skipif(connection.vendor != "postgresql", reason="advisory locks are PostgreSQL's")
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("change", [link_profiles, unlink_profiles])
    def test_changes_wait_for_each_other(self, change: Callable[[list[int]], object]) -> None:
        """
        While another connection changes links, this one waits.

        Here it gives up at once.
        """
        pair = [_profile(code).pk for code in "AB"]
        other = connection.copy()
        try:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", [LINK_LOCK_KEY])
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '50ms'")
                with pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
                    change(pair)
        finally:
            other.close()
        change(pair)

    def test_same_name_not_linked(self) -> None:
        """Accents, capitals, and spaces do not matter; linked and single names are left out."""
        a = _profile("A", name="Zoë  Example")
        b = _profile("B", name="zoe example")
        _profile("C", name="Somebody Else")
        assert sorted(same_name_not_linked()) == [a.pk, b.pk]

        link_profiles([a.pk, b.pk])
        assert same_name_not_linked() == []

        c = _profile("D", name="Zoe Example")
        assert sorted(same_name_not_linked()) == [a.pk, b.pk, c.pk]


class TestDetailPage:
    """The page of a profile shows the talks of all linked profiles that the viewer may see."""

    def test_talks_of_all_profiles_newest_event_first(
        self, client: Client, old: Speaker, new: Speaker
    ) -> None:
        """Each profile keeps its own biography, and both list the same talks."""
        link_profiles([old.pk, new.pk])

        html = client.get(reverse("speaker_detail", args=[old.pk])).content.decode()
        assert "Wrote about snakes." in html
        assert "Wrote about parrots." not in html
        expected = ["Conf 2026</h3>", "Talk NEW", "Conf 2025</h3>", "Talk OLD"]
        assert sorted(expected, key=html.index) == expected

    def test_profiles_that_are_not_linked_stay_apart(
        self, client: Client, old: Speaker, new: Speaker
    ) -> None:
        """The same name alone does not join the talks."""
        html = client.get(reverse("speaker_detail", args=[old.pk])).content.decode()
        assert "Talk OLD" in html
        assert "Talk NEW" not in html
        assert new.name == old.name

    def test_hidden_event_stays_hidden(self, client: Client, old: Speaker) -> None:
        """A link shows neither the talks nor the profile of an event the viewer may not see."""
        secret = _profile("SECRET", _event(2027, Event.Visibility.HIDDEN))
        link_profiles([old.pk, secret.pk])
        client.force_login(CustomUser.objects.create_user(email="visitor@example.com"))

        html = client.get(reverse("speaker_detail", args=[old.pk])).content.decode()
        assert "Talk OLD" in html
        assert "Talk SECRET" not in html
        assert "Conf 2027" not in html
        hidden = client.get(reverse("speaker_detail", args=[secret.pk]))
        assert hidden.status_code == HTTPStatus.NOT_FOUND

    def test_talk_with_both_profiles_is_listed_once(
        self, client: Client, old: Speaker, new: Speaker
    ) -> None:
        """Somebody can be on one talk with two accounts."""
        old.talks.get().speakers.add(new)
        link_profiles([old.pk, new.pk])

        response = client.get(reverse("speaker_detail", args=[old.pk]))
        assert [talk.title for talk in response.context["talks"]] == ["Talk OLD", "Talk NEW"]
        directory = client.get(reverse("speaker_list"), {"event": "all"})
        assert directory.context["cards"] == [(new, 2)]

    def test_talk_without_a_slot_does_not_date_an_old_event(
        self, client: Client, old: Speaker, new: Speaker
    ) -> None:
        """A talk of 2025 that never got a slot does not move 2025 above 2026."""
        leftover = baker.make(
            Talk, event=old.talks.get().event, title="Never held", start_time=FAR_FUTURE
        )
        leftover.speakers.add(old)
        link_profiles([old.pk, new.pk])

        response = client.get(reverse("speaker_detail", args=[old.pk]))
        events = [event.name for event, _ in response.context["talks_by_event"]]
        assert events == ["Conf 2026", "Conf 2025"]


class TestDirectory:
    """The directory shows a person once, with the newest profile the viewer may see."""

    @staticmethod
    def _cards(client: Client, **params: str | int) -> list[tuple[str, int]]:
        query: dict[str, str | int] = {"event": "all", **params}
        response = client.get(reverse("speaker_list"), query)
        return [(speaker.pretalx_id, count) for speaker, count in response.context["cards"]]

    def test_one_card_with_all_talks(self, client: Client, old: Speaker, new: Speaker) -> None:
        """Two cards before the link, one after it."""
        assert sorted(self._cards(client)) == [("NEW", 1), ("OLD", 1)]

        link_profiles([old.pk, new.pk])
        assert self._cards(client) == [("NEW", 2)]

    def test_newest_is_decided_by_the_talks(self, client: Client, new: Speaker) -> None:
        """An event imported late does not make its profile the newest."""
        late_import = _profile("LATE", _event(2024))
        link_profiles([new.pk, late_import.pk])

        assert self._cards(client) == [("NEW", 2)]

    def test_profile_without_slots_is_the_newest(self, client: Client, old: Speaker) -> None:
        """Before the schedule is out, the talks of the coming event have no start time."""
        coming = _profile("COMING", _event(2027))
        coming.talks.update(start_time=FAR_FUTURE)
        link_profiles([old.pk, coming.pk])

        assert self._cards(client) == [("COMING", 2)]

    def test_one_event_shows_its_own_profile(
        self, client: Client, old: Speaker, new: Speaker
    ) -> None:
        """With an event selected, the card is the profile of that event."""
        link_profiles([old.pk, new.pk])

        assert self._cards(client, event=old.talks.get().event_id) == [("OLD", 1)]

    def test_search_in_an_older_profile_finds_the_person(
        self, client: Client, old: Speaker, new: Speaker
    ) -> None:
        """A match in the biography of 2025 gives the same card as without a search."""
        _profile("OTHER", _event(2024), name="Somebody Else")
        link_profiles([old.pk, new.pk])

        assert self._cards(client, q="snakes") == [("NEW", 2)]
        assert self._cards(client, q="nothing like this") == []

    def test_hidden_event_is_neither_shown_nor_counted(self, client: Client, old: Speaker) -> None:
        """The visitor sees the older profile, as if the hidden one did not exist."""
        secret = _profile("SECRET", _event(2027, Event.Visibility.HIDDEN), bio="secret topic")
        link_profiles([old.pk, secret.pk])

        assert self._cards(client) == [("OLD", 1)]
        assert self._cards(client, q="secret topic") == []


class TestAdmin:
    """The admin site links and unlinks the selected profiles."""

    @staticmethod
    def _run(client: Client, action: str, *speakers: Speaker) -> str:
        response = client.post(
            reverse("admin:talks_speaker_changelist"),
            {"action": action, "_selected_action": [speaker.pk for speaker in speakers]},
            follow=True,
        )
        assert response.status_code == HTTPStatus.OK
        return " ".join(str(message) for message in response.context["messages"])

    def test_link_and_unlink(self, admin_client: Client, old: Speaker, new: Speaker) -> None:
        """The message names the profiles, so that a wrong choice is noticed."""
        message = self._run(admin_client, "link_as_same_person", old, new)
        assert "Ada Example (OLD), Ada Example (NEW)" in message
        assert None not in _people().values()

        assert "2 profiles unlinked" in self._run(admin_client, "unlink", old, new)
        assert set(_people().values()) == {None}
        assert LogEntry.objects.filter(object_id__in=[old.pk, new.pk]).count() == 4  # noqa: PLR2004

    def test_one_profile_is_not_enough(self, admin_client: Client, old: Speaker) -> None:
        """A person needs two profiles."""
        assert "Select 2 to 5" in self._run(admin_client, "link_as_same_person", old)
        assert not Person.objects.exists()

    def test_whole_page_is_refused(self, admin_client: Client) -> None:
        """More profiles than anybody has are a mistake."""
        many = [_profile(f"P{number}", name=f"Speaker {number}") for number in range(6)]
        assert "Select 2 to 5" in self._run(admin_client, "link_as_same_person", *many)
        assert not Person.objects.exists()

    def test_two_pairs_are_refused(self, admin_client: Client) -> None:
        """Two repeated names are two people."""
        pairs = [
            _profile(f"{name}{number}", name=name) for name in ("Ada", "Bob") for number in "12"
        ]
        message = self._run(admin_client, "link_as_same_person", *pairs)
        assert "different people" in message
        assert not Person.objects.exists()

    def test_different_names_can_be_linked(self, admin_client: Client, old: Speaker) -> None:
        """People change their name between events."""
        renamed = _profile("RENAMED", name="Ada Married")
        assert "Ada Married (RENAMED)" in self._run(
            admin_client, "link_as_same_person", old, renamed
        )

    def test_filters(self, admin_client: Client, old: Speaker, new: Speaker) -> None:
        """One filter finds what may have to be linked, the other what is."""
        _profile("OTHER", name="Somebody Else")

        def found(value: str) -> set[str]:
            url = reverse("admin:talks_speaker_changelist")
            rows = admin_client.get(url, {"linked": value}).context["cl"].result_list
            return {speaker.pretalx_id for speaker in rows}

        assert found("same-name") == {"OLD", "NEW"}
        assert found("yes") == set()
        link_profiles([old.pk, new.pk])
        assert found("same-name") == set()
        assert found("yes") == {"OLD", "NEW"}

    def test_form_links_to_the_other_profile(
        self, admin_client: Client, old: Speaker, new: Speaker
    ) -> None:
        """The form names the other profile, not the one that is open."""
        link_profiles([old.pk, new.pk])

        url = reverse("admin:talks_speaker_change", args=[old.pk])
        html = admin_client.get(url).content.decode()
        assert "Ada Example (NEW)" in html
        assert "Ada Example (OLD)" not in html

    def test_list_no_n_plus_one(self, admin_client: Client) -> None:
        """The linked profiles are loaded once for the page."""
        for number in range(8):
            pair = [_profile(f"{letter}{number}", name=f"S{number}") for letter in "AB"]
            link_profiles([speaker.pk for speaker in pair])

        with assert_no_n_plus_one():
            response = admin_client.get(reverse("admin:talks_speaker_changelist"))
        assert response.status_code == HTTPStatus.OK

    def test_viewer_gets_no_action(self, client: Client, old: Speaker, new: Speaker) -> None:
        """Only people who may change speakers can link them."""
        viewer = CustomUser.objects.create_user(email="viewer@example.com", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_speaker"))
        client.force_login(viewer)

        self._run(client, "link_as_same_person", old, new)
        assert not Person.objects.exists()

        link_profiles([old.pk, new.pk])
        self._run(client, "unlink", old, new)
        assert None not in _people().values()


class TestSameAccount:
    """The import links the profiles of one Pretalx account, and only when it creates them."""

    commits: DjangoCaptureOnCommitCallbacks

    @pytest.fixture(autouse=True)
    def _commits(self, django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks) -> None:
        """Keep what runs after a commit, which never comes in a test."""
        self.commits = django_capture_on_commit_callbacks

    def _import(self, event: Event, bio: str, *, no_update: bool = False) -> Speaker:
        """Import one talk by the speaker OLD into *event*, and return their profile there."""
        submission = make_submission(speakers=[make_speaker("OLD", "Ada Example", bio)])
        ctx = ImportContext(
            verbosity=VerbosityLevel.NORMAL, log_fn=Mock(), event_obj=event, no_update=no_update
        )
        with self.commits(execute=True):
            batch_create_or_update_speakers([submission], ctx)
        return Speaker.objects.get(event=event, pretalx_id="OLD")

    @pytest.fixture
    def past(self) -> Speaker:
        """Return the profile of a past event, with what an administrator added to it."""
        event = _event(2025)
        profile = _profile("OLD", event, bio="Wrote about snakes.")
        profile.event = event
        profile.user = baker.make(CustomUser, email="ada@example.com")
        profile.pronouns = "they/them"
        profile.save()
        return profile

    @pytest.mark.parametrize("no_update", [True, False])
    def test_a_hidden_event_does_not_change_a_public_profile(
        self, client: Client, past: Speaker, *, no_update: bool
    ) -> None:
        """The new biography can mention the event nobody knows about yet."""
        hidden = _event(2027, Event.Visibility.HIDDEN)
        new = self._import(hidden, "Keynote at the secret event", no_update=no_update)
        baker.make(Talk, event=hidden, title="Keynote").speakers.add(new)

        page = client.get(reverse("speaker_detail", args=[past.pk])).content.decode()
        assert "Wrote about snakes." in page
        assert "Keynote" not in page
        past.refresh_from_db()
        assert past.person is not None
        assert past.person == new.person
        assert (new.user, new.pronouns) == (past.user, "they/them")

    def test_an_empty_profile_does_not_hide_an_older_one(self, past: Speaker) -> None:
        """A profile that another import made a moment ago has nothing to take over yet."""
        baker.make(Speaker, event=_event(2026), pretalx_id="OLD", name="Ada Example")
        new = self._import(_event(2027), "Bio")
        assert (new.user, new.pronouns) == (past.user, "they/them")

    def test_a_removed_link_stays_removed(self, past: Speaker) -> None:
        """An administrator who unlinks two profiles must not have to do so after every import."""
        event = _event(2026)
        new = self._import(event, "One")
        unlink_profiles([past.pk, new.pk])

        assert self._import(event, "Two").person is None

    def test_profiles_are_linked_after_they_are_saved(self, past: Speaker) -> None:
        """
        Linked in the same transaction, the import and an administrator could wait for each other.

        The import would hold the profiles and want the lock, the administrator the other way round.
        """
        event = _event(2026)
        with self.commits() as waiting:
            batch_create_or_update_speakers(
                [make_submission(speakers=[make_speaker("OLD", "Ada Example", "Bio")])],
                ImportContext(
                    verbosity=VerbosityLevel.NORMAL, log_fn=Mock(), event_obj=event, no_update=False
                ),
            )
        assert len(waiting) == 1
        assert Speaker.objects.get(event=event).person is None
        waiting[0]()
        past.refresh_from_db()
        assert Speaker.objects.get(event=event).person == past.person is not None
