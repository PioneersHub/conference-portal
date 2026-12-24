"""Tests for TalkListView search filter."""

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.models import MAX_TALK_TITLE_LENGTH, Rating, Speaker, Talk
from talks.search import MAX_QUERY_LENGTH
from talks.views import _apply_search_filter
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test.client import Client


# Expected aggregates for the search fan-out regression test below.
_EXPECTED_RATING_COUNT = 2
_EXPECTED_AVERAGE = 4.0


@pytest.fixture
def event() -> Event:
    """Return the event the searched talks and logged-in user share (event-scoped)."""
    return Event.objects.create(slug="search", name="Search", year=2099)


@pytest.mark.django_db
class TestTalkListSearch:
    """Verify full-text search by title, description, abstract and speaker name."""

    @pytest.fixture(autouse=True)
    def _login(self, client: Client, event: Event) -> None:
        """Create and log in a user with access to the search event."""
        user = CustomUser.objects.create(email="m.palin@example.com")
        user.events.add(event)
        client.force_login(user)

    def test_search_by_title(self, client: Client, event: Event) -> None:
        """A query should match titles case-insensitively."""
        baker.make(Talk, event=event, title="Spam 101: Nudge Nudge")
        baker.make(Talk, event=event, title="Nobody expects unladen swallows")

        url = reverse("talk_list") + "?q=spam"
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK
        content = resp.content.decode()
        # Highlighting wraps matches with mark tags; strip them for assertion
        content_no_mark = re.sub(r"</?mark[^>]*>", "", content, flags=re.IGNORECASE)
        assert "Spam 101" in content_no_mark
        assert "swallows" not in content

    def test_search_by_description_and_abstract(self, client: Client, event: Event) -> None:
        """Query should match both description and abstract fields."""
        t1 = baker.make(
            Talk,
            event=event,
            title="DescMatch The Olympic Hide-and-Seek Final",
            description=("Deep dive into how not to be seen by a parrot."),
        )
        t2 = baker.make(
            Talk,
            event=event,
            title="AbsMatch The Lumberjack has ceased to be",
            abstract=("According to the parrot: tis but a scratch."),
        )
        t3 = baker.make(
            Talk,
            event=event,
            title="NoMatch Cheese Shop",
            description="Something completely different about coconuts",
        )

        url = reverse("talk_list") + "?q=parrot"
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK
        content = resp.content.decode()
        assert t1.title in content
        assert t2.title in content
        assert t3.title not in content

    def test_search_by_speaker_name(self, client: Client, event: Event) -> None:
        """Query should match talks having speakers with matching names."""
        # Create two talks with different speakers
        talk1 = baker.make(Talk, event=event, title="Introduction to Silly Walks a1b2")
        talk2 = baker.make(Talk, event=event, title="Self-Defence Against Fresh Fruit c3d4")
        speaker1: Speaker = baker.make(Speaker, name="Graham Chapman")
        speaker2: Speaker = baker.make(Speaker, name="John Cleese")
        talk1.speakers.add(speaker1)
        talk2.speakers.add(speaker2)

        url = reverse("talk_list") + "?q=chapman&search_in=author"
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK
        content = resp.content.decode()
        assert talk1.title in content
        assert talk2.title not in content

    def test_search_empty_returns_all(self, client: Client, event: Event) -> None:
        """Empty query value should behave like no search param (no filter applied)."""
        baker.make(Talk, event=event, _quantity=3)

        url = reverse("talk_list") + "?q="
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK
        assert "No talks found" not in resp.content.decode()

    @pytest.mark.parametrize("scope", ["", "&search_in=title", "&search_in=author"])
    def test_search_by_pretalx_code(self, client: Client, event: Event, scope: str) -> None:
        """A query matching the pretalx code finds the talk under every search scope."""
        baker.make(
            Talk,
            event=event,
            title="Ministry of Silly Walks",
            pretalx_link="https://pretalx.com/pycon/talk/XYZ789/",
        )
        baker.make(Talk, event=event, title="Dead Parrot Sketch")

        url = reverse("talk_list") + f"?q=XYZ789{scope}"
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK
        content = resp.content.decode()
        assert "Ministry of Silly Walks" in content
        assert "Dead Parrot" not in content

    def test_search_by_pretalx_code_without_trailing_slash(
        self,
        client: Client,
        event: Event,
    ) -> None:
        """Links stored without a trailing slash match the same way."""
        baker.make(
            Talk,
            event=event,
            title="Ministry of Silly Walks",
            pretalx_link="https://pretalx.com/pycon/talk/XYZ789",
        )

        resp = client.get(reverse("talk_list") + "?q=xyz789")
        assert resp.status_code == HTTPStatus.OK
        assert "Ministry of Silly Walks" in resp.content.decode()

    @pytest.mark.parametrize("query", ["https", "pretalx", "com", "pycon", "talk", "XYZ"])
    def test_search_does_not_match_url_around_the_code(
        self,
        client: Client,
        event: Event,
        query: str,
    ) -> None:
        """The rest of the pretalx URL is not searchable, only the whole code is."""
        baker.make(
            Talk,
            event=event,
            title="Ministry of Silly Walks",
            description="Ambulation, but funnier.",
            pretalx_link="https://pretalx.com/pycon/talk/XYZ789/",
        )

        resp = client.get(reverse("talk_list") + f"?q={query}")
        assert resp.status_code == HTTPStatus.OK
        assert "Ministry of Silly Walks" not in resp.content.decode()

    def test_search_scope_title_only(self, client: Client, event: Event) -> None:
        """When limited to title, matches in author should be ignored."""
        # Title contains the token only for talk_a
        baker.make(Talk, event=event, title="Brian and the Holy Grail")
        talk_b = baker.make(Talk, event=event, title="The Bright Side of Life")
        # Speaker name contains token for talk B, but should be ignored with title scope
        sp: Speaker = baker.make(Speaker, name="Brian Cohen")
        talk_b.speakers.add(sp)

        url = reverse("talk_list") + "?q=brian&search_in=title"
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK
        content = resp.content.decode().lower()
        # Check words from the matching title appear (allowing for highlight markup)
        assert "holy" in content
        assert "grail" in content
        # Non-matching title should not appear
        assert talk_b.title.lower() not in content


@pytest.mark.django_db
class TestSearchMatchingSwitches:
    """Verify the whole-word and case-sensitive switches on the talk list search."""

    @pytest.fixture(autouse=True)
    def _login(self, client: Client, event: Event) -> None:
        """Create and log in a user with access to the search event."""
        user = CustomUser.objects.create(email="e.idle@example.com")
        user.events.add(event)
        client.force_login(user)

    @pytest.fixture
    def ast_talks(self, event: Event) -> None:
        """Create the talks that make a substring search for "ast" unusable."""
        baker.make(Talk, event=event, title="Rewriting Python with the AST module")
        baker.make(Talk, event=event, title="Fast enough: profiling in anger")
        baker.make(Talk, event=event, title="Astronomy pipelines at scale")
        talk = baker.make(Talk, event=event, title="Type hints in practice")
        talk.speakers.add(baker.make(Speaker, name="Sebastian Ramirez"))

    def _content(self, client: Client, url_query: str) -> str:
        resp = client.get(reverse("talk_list") + url_query)
        assert resp.status_code == HTTPStatus.OK
        # Highlighting wraps matches in mark tags, which would split the titles being asserted on.
        return re.sub(r"</?mark[^>]*>", "", resp.content.decode())

    def test_substring_search_is_still_the_default(self, client: Client, ast_talks: None) -> None:
        """Without the switches, "ast" keeps matching inside other words."""
        content = self._content(client, "?q=ast")
        assert "AST module" in content
        assert "Fast enough" in content
        assert "Astronomy pipelines" in content
        assert "Sebastian Ramirez" in content

    def test_whole_word_drops_the_substring_matches(
        self,
        client: Client,
        ast_talks: None,
    ) -> None:
        """Whole word keeps the acronym and drops "fast", "astronomy" and "Sebastian"."""
        content = self._content(client, "?q=ast&whole_word=1")
        assert "AST module" in content
        assert "Fast enough" not in content
        assert "Astronomy pipelines" not in content
        assert "Sebastian Ramirez" not in content

    def test_whole_word_ignores_case_on_its_own(self, client: Client, ast_talks: None) -> None:
        """A lowercase query still finds an uppercase word: the two switches are independent."""
        assert "AST module" in self._content(client, "?q=AsT&whole_word=1")

    def test_case_sensitive_drops_the_lowercase_matches(
        self,
        client: Client,
        ast_talks: None,
    ) -> None:
        """Case sensitivity alone keeps "AST" and drops the words that only match in lowercase."""
        content = self._content(client, "?q=AST&case_sensitive=1")
        assert "AST module" in content
        assert "Fast enough" not in content
        assert "Astronomy pipelines" not in content

    def test_case_sensitive_lowercase_query_misses_the_acronym(
        self,
        client: Client,
        ast_talks: None,
    ) -> None:
        """The switch works both ways: lowercase "ast" no longer matches "AST"."""
        content = self._content(client, "?q=ast&case_sensitive=1")
        assert "AST module" not in content
        assert "Fast enough" in content

    def test_both_switches_together(self, client: Client, ast_talks: None) -> None:
        """Whole word and case sensitivity combine into an exact-word search."""
        content = self._content(client, "?q=AST&whole_word=1&case_sensitive=1")
        assert "AST module" in content
        assert "Fast enough" not in content
        assert "AST module" not in self._content(client, "?q=ast&whole_word=1&case_sensitive=1")

    def test_whole_word_matches_at_the_edges_of_the_text(
        self,
        client: Client,
        event: Event,
    ) -> None:
        """A word at the start or end of a field has no character next to it to match on."""
        talk = baker.make(Talk, event=event, title="AST")
        baker.make(Talk, event=event, title="Coasted through the tutorial")

        content = self._content(client, "?q=AST&whole_word=1&search_in=title")
        assert reverse("talk_detail", args=[talk.pk]) in content
        assert "Coasted through" not in content

    def test_whole_word_in_description_scope(self, client: Client, event: Event) -> None:
        """The switches apply to every scope, not just the title."""
        baker.make(
            Talk,
            event=event,
            title="Compiler corner",
            description="We walk the AST, then emit bytecode.",
        )
        baker.make(Talk, event=event, title="Speed run", description="Fast by default.")

        content = self._content(client, "?q=ast&whole_word=1&search_in=description")
        assert "Compiler corner" in content
        assert "Speed run" not in content

    def test_whole_word_in_author_scope(self, client: Client, event: Event) -> None:
        """A speaker whose name merely contains the term is no longer a hit."""
        talk = baker.make(Talk, event=event, title="Dead Parrot Sketch")
        talk.speakers.add(baker.make(Speaker, name="Sebastian Ramirez"))

        assert "Dead Parrot" not in self._content(client, "?q=ast&whole_word=1&search_in=author")

    def test_regex_characters_in_the_query_are_literal(
        self,
        client: Client,
        event: Event,
    ) -> None:
        """A query is text, not a pattern: "C++" must not reach the engine as a quantifier."""
        baker.make(Talk, event=event, title="Writing C++ extensions")
        baker.make(Talk, event=event, title="Writing CCC extensions")

        content = self._content(client, "?q=C%2B%2B&whole_word=1")
        assert "C++ extensions" in content
        assert "CCC extensions" not in content

    @pytest.mark.parametrize("switches", ["&whole_word=1", "&case_sensitive=1"])
    def test_pretalx_code_ignores_the_switches(
        self,
        client: Client,
        event: Event,
        switches: str,
    ) -> None:
        """A code is an identifier, already matched whole: the switches do not narrow it."""
        baker.make(
            Talk,
            event=event,
            title="Ministry of Silly Walks",
            pretalx_link="https://pretalx.com/pycon/talk/XYZ789/",
        )

        content = self._content(client, f"?q=xyz789{switches}")
        assert "Ministry of Silly Walks" in content

    def test_switches_mark_the_filter_panel_active(self, client: Client, event: Event) -> None:
        """The collapsed filter panel has to say that a switch is narrowing the results."""
        baker.make(Talk, event=event, title="Any talk")

        resp = client.get(reverse("talk_list") + "?q=any&whole_word=1")
        assert resp.context["filters_active"] is True

    def test_switches_without_a_query_do_not_mark_the_panel_active(
        self,
        client: Client,
        event: Event,
    ) -> None:
        """With no search term the switches narrow nothing, so the panel must not claim they do."""
        baker.make(Talk, event=event, title="Any talk")

        resp = client.get(reverse("talk_list") + "?whole_word=1&case_sensitive=1")
        assert resp.context["filters_active"] is False


@pytest.mark.django_db
def test_rating_count_not_inflated_by_search_speaker_join() -> None:
    """
    A multi-speaker talk reports its true rating count when a search joins speakers.

    The default ("all") search scope ORs a Q(speakers__name__icontains=...) into the filter, which
    fans each talk row out once per speaker. Before the fix, the shared with_rating_stats()
    annotation used a plain Count("ratings"), so the displayed count was multiplied by the speaker
    count. This drives the exact query chain TalkListView.get_queryset builds.
    """
    event = Event.objects.create(slug="ratings", name="Ratings", year=2099)
    talk = baker.make(Talk, event=event, title="Distinctive Title")
    talk.speakers.add(baker.make(Speaker), baker.make(Speaker))  # two speakers -> 2x fan-out
    for _ in range(_EXPECTED_RATING_COUNT):
        Rating.objects.create(talk=talk, user=baker.make(CustomUser), score=4)

    # Matches by title; the OR still joins all speakers, reproducing the fan-out.
    request = RequestFactory().get("/", {"q": "Distinctive", "search_in": "all"})
    stats = (
        _apply_search_filter(Talk.objects.all(), request)
        .with_rating_stats()
        .values("rating_count", "average_rating")
        .get(pk=talk.pk)
    )

    assert stats["rating_count"] == _EXPECTED_RATING_COUNT  # not 4
    assert stats["average_rating"] == _EXPECTED_AVERAGE


@pytest.mark.django_db
@pytest.mark.parametrize("page", ["talk_list", "speaker_list"])
def test_the_database_never_sees_a_long_pattern(client: Client, page: str) -> None:
    """The page is public, and a long term took the database more than a second."""
    event = baker.make(Event, visibility=Event.Visibility.PUBLIC)
    talk = baker.make(Talk, event=event)
    talk.speakers.add(baker.make(Speaker, name="Ada"))
    params = {"event": "all", "q": "x" * 7400, "whole_word": "1"}
    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse(page), params)
    assert response.status_code == HTTPStatus.OK
    assert f'maxlength="{MAX_QUERY_LENGTH}"' in response.content.decode()
    sql = "".join(query["sql"] for query in queries)
    assert "x" * MAX_QUERY_LENGTH in sql
    assert "x" * (MAX_QUERY_LENGTH + 1) not in sql


@pytest.mark.django_db
@pytest.mark.parametrize("switch", ["", "whole_word", "case_sensitive"])
def test_the_longest_title_can_be_found(client: Client, switch: str) -> None:
    """People paste a whole title into the search field."""
    title = ("A long title " * 30)[: MAX_TALK_TITLE_LENGTH - 1] + "."
    event = baker.make(Event, visibility=Event.Visibility.PUBLIC)
    talk = baker.make(Talk, event=event, title=title)

    response = client.get(reverse("talk_list"), {"event": "all", "q": title, switch or "x": "1"})

    assert list(response.context["talks"]) == [talk]
