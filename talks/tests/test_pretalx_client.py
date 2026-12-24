"""
Unit tests for the in-repo Pretalx HTTP client.

These mock the network with ``httpx2_mock`` (a respx router on the httpx2 backend) so the client's
real behaviour is exercised: pagination, validation-skip, header construction, the ``expand`` query,
throttling, retry/reraise, and the optional dev cache. respx bridges httpx -> httpx2 internally, so
canned responses are built with ``httpx.Response`` while raised transport errors use ``httpx2``.
"""

# ruff: noqa: PLR2004

import time
from typing import TYPE_CHECKING, Any

import httpx
import httpx2
import pytest
from django.core.management import CommandError

from talks.management.commands._pretalx import client as client_mod
from talks.management.commands._pretalx.client import (
    MAX_RETRY_WAIT_SECONDS,
    SUBMISSION_EXPAND,
    PaginationError,
    PretalxClient,
    fetch_submissions,
    throttle,
)
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.types import UNKNOWN_CODE, VerbosityLevel


if TYPE_CHECKING:
    from pathlib import Path

    import respx
    from pytest_django import Settings


_HOST = "pretalx.com"
_SUBS_PATH = "/api/events/evt/submissions/"
_EVENT_PATH = "/api/events/evt/"


@pytest.fixture(autouse=True)
def _no_pause_before_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the real backoff, which would add seconds to every retry test."""
    monkeypatch.setattr(client_mod, "_sleep_before_retry", lambda _seconds: None)


def _noop_log(*_args: Any, **_kwargs: Any) -> None:
    """Silent log callback for the import context."""


def _ctx(**overrides: Any) -> ImportContext:
    return ImportContext(verbosity=VerbosityLevel.MINIMAL, log_fn=_noop_log, **overrides)


def _sub(code: str, *, title: str = "T", state: str = "confirmed") -> dict[str, Any]:
    return {"code": code, "title": title, "state": state, "speakers": []}


def _page(results: list[dict[str, Any]], next_url: str | None = None) -> dict[str, Any]:
    return {"count": len(results), "next": next_url, "results": results}


def _client(max_retries: int = 3) -> PretalxClient:
    # A high rate keeps the throttle from sleeping half a second between mocked requests. The
    # throttle has its own test (test_throttle_spaces_successive_calls).
    return PretalxClient(
        api_token="tok",
        api_base_url="https://pretalx.com/",
        calls_per_second=1000,
        max_retries=max_retries,
    )


def test_submissions_follows_pagination(httpx2_mock: respx.Router) -> None:
    """PretalxClient.submissions() walks every page via ``next`` and returns validated models."""
    page2 = "https://pretalx.com/api/events/evt/submissions/?expand=x&page=2"
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).mock(
        side_effect=[
            httpx.Response(200, json=_page([_sub("A")], next_url=page2)),
            httpx.Response(200, json=_page([_sub("B")])),
        ],
    )

    submissions = _client().submissions("evt")

    assert [s.code for s in submissions] == ["A", "B"]


def test_submissions_skips_unparsable_records(httpx2_mock: respx.Router) -> None:
    """A record that fails validation is skipped; the rest are kept."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(
        json=_page([_sub("GOOD"), {"code": "BAD"}]),  # BAD lacks title/state
    )

    submissions = _client().submissions("evt")

    assert [s.code for s in submissions] == ["GOOD"]


def test_submissions_records_the_codes_it_skipped(httpx2_mock: respx.Router) -> None:
    """Skipped codes are kept so the importer does not report those talks as vanished."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(
        json=_page([_sub("GOOD"), {"code": "BAD"}, {"title": "no code"}]),
    )
    client = _client()
    assert client.unparsable_codes is None  # nothing fetched yet

    client.submissions("evt")

    assert client.unparsable_codes == ["BAD", UNKNOWN_CODE]


@pytest.mark.parametrize("code", [None, "", "   ", 42])
def test_submissions_records_an_unreadable_code_as_unknown(
    httpx2_mock: respx.Router, code: object
) -> None:
    """A null, blank, or non-string code counts as unknown, so the vanished check stands down."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([{"code": code}]))
    client = _client()

    client.submissions("evt")

    assert client.unparsable_codes == [UNKNOWN_CODE]


def test_submissions_sends_expand_query(httpx2_mock: respx.Router) -> None:
    """The submissions request asks for exactly the importer's expansions."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([]))

    _client().submissions("evt")

    assert httpx2_mock.calls.last.request.url.params["expand"] == SUBMISSION_EXPAND


def test_request_carries_auth_and_version_headers(httpx2_mock: respx.Router) -> None:
    """A token client sends the version header and a ``Token`` Authorization header."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([]))

    _client().submissions("evt")

    request = httpx2_mock.calls.last.request
    assert request.headers["Pretalx-Version"] == "v1"
    assert request.headers["Authorization"] == "Token tok"


def test_request_omits_auth_without_token(httpx2_mock: respx.Router) -> None:
    """A tokenless client sends no Authorization header."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([]))

    PretalxClient(api_token="", api_base_url="https://pretalx.com/").submissions("evt")

    assert "Authorization" not in httpx2_mock.calls.last.request.headers


def test_event_parses_payload(httpx2_mock: respx.Router) -> None:
    """PretalxClient.event() returns a parsed Event for a well-formed payload."""
    httpx2_mock.get(host=_HOST, path=_EVENT_PATH).respond(
        json={"name": {"en": "PyCon"}, "slug": "evt"},
    )

    event = _client().event("evt")

    assert event is not None
    assert event.name.en == "PyCon"


def test_event_returns_none_on_bad_payload(httpx2_mock: respx.Router) -> None:
    """PretalxClient.event() returns None when the payload fails validation, rather than raising."""
    httpx2_mock.get(host=_HOST, path=_EVENT_PATH).respond(json={"slug": "evt"})  # missing name

    assert _client().event("evt") is None


def test_throttle_spaces_successive_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second call within the window sleeps for the remaining interval."""
    sleeps: list[float] = []
    clock = iter([100.0, 100.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", sleeps.append)

    wrapped = throttle(calls=2, seconds=1)(lambda: None)  # min_interval = 0.5s
    wrapped()
    wrapped()

    assert sleeps == [pytest.approx(0.5)]


def test_submissions_skips_records_with_unexpanded_track(httpx2_mock: respx.Router) -> None:
    """A record whose track is a bare id (not the expanded object) is skipped, not page-fatal."""
    bad: dict[str, Any] = {
        "code": "BAD001",
        "title": "T",
        "state": "confirmed",
        "speakers": [],
        "track": 7,  # bare id, not the expanded object
    }
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([_sub("GOOD"), bad]))

    submissions = _client().submissions("evt")

    assert [s.code for s in submissions] == ["GOOD"]


def test_fetch_submissions_retries_then_succeeds(httpx2_mock: respx.Router) -> None:
    """A transient transport error is retried, and the later success is returned."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).mock(
        side_effect=[
            httpx2.ConnectError("boom"),
            httpx.Response(200, json=_page([_sub("A")])),
        ],
    )

    submissions = fetch_submissions(_client(), "evt", _ctx(use_cache=False))

    assert [s.code for s in submissions] == ["A"]


def test_fetch_submissions_retries_on_http_status_error(httpx2_mock: respx.Router) -> None:
    """A 5xx status is retried (HTTPStatusError leg) and the retry's success is returned."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(200, json=_page([_sub("A")])),
        ],
    )

    submissions = fetch_submissions(_client(), "evt", _ctx(use_cache=False))

    assert [s.code for s in submissions] == ["A"]
    assert len(httpx2_mock.calls) == 2


@pytest.mark.parametrize("status", [401, 403, 404])
def test_fetch_submissions_does_not_retry_a_client_error(
    httpx2_mock: respx.Router, status: int
) -> None:
    """A wrong token or slug fails at once: no retry can fix it."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).mock(return_value=httpx.Response(status))
    client, ctx = _client(), _ctx(use_cache=False)

    with pytest.raises(httpx2.HTTPStatusError):
        fetch_submissions(client, "evt", ctx)

    assert len(httpx2_mock.calls) == 1


def test_fetch_submissions_retries_a_rate_limit(httpx2_mock: respx.Router) -> None:
    """A 429 is transient, so it is retried."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json=_page([_sub("A")]))],
    )

    submissions = fetch_submissions(_client(), "evt", _ctx(use_cache=False))

    assert [s.code for s in submissions] == ["A"]


def test_fetch_submissions_reraises_after_exhaustion(httpx2_mock: respx.Router) -> None:
    """When retries are exhausted the original transport error propagates (reraise=True)."""
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).mock(side_effect=httpx2.ConnectError("boom"))
    client = _client(max_retries=2)
    ctx = _ctx(use_cache=False)

    with pytest.raises(httpx2.ConnectError):
        fetch_submissions(client, "evt", ctx)


def test_a_rate_limit_on_a_late_page_retries_only_that_page(
    httpx2_mock: respx.Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 on page 3 waits as Retry-After asks and fetches page 3 again, not pages 1 and 2."""
    sleeps: list[float] = []
    monkeypatch.setattr(client_mod, "_sleep_before_retry", sleeps.append)
    base = "https://pretalx.com/api/events/evt/submissions/?expand=x&page="
    page2 = httpx2_mock.get(host=_HOST, path=_SUBS_PATH, params={"page": "2"}).respond(
        json=_page([_sub("B")], next_url=f"{base}3"),
    )
    page3 = httpx2_mock.get(host=_HOST, path=_SUBS_PATH, params={"page": "3"}).mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(200, json=_page([_sub("C")])),
        ],
    )
    # Routes match in order, so this one only gets the first page, which has no page parameter.
    page1 = httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(
        json=_page([_sub("A")], next_url=f"{base}2"),
    )

    submissions = fetch_submissions(_client(), "evt", _ctx(use_cache=False))

    assert [s.code for s in submissions] == ["A", "B", "C"]
    assert (page1.call_count, page2.call_count, page3.call_count) == (1, 1, 2)
    assert sleeps == [7.0]


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        (b"Wed, 21 Oct 2015 07:28:00 GMT", 0.0),  # already past: retry at once
        (b"3600", MAX_RETRY_WAIT_SECONDS),  # an hour would hold the admin's request too long
        (b"soon", 1.0),  # unreadable: the first step of the exponential backoff
        ("\u00b2".encode(), 1.0),  # a Unicode digit: str.isdigit() accepts it, float() does not
    ],
)
def test_retry_after_is_read_and_bounded(
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
    retry_after: bytes,
    expected: float,
) -> None:
    """A past date, a huge delay, and an unreadable header each give a sane wait, never a crash."""
    sleeps: list[float] = []
    monkeypatch.setattr(client_mod, "_sleep_before_retry", sleeps.append)
    httpx2_mock.get(host=_HOST, path=_EVENT_PATH).mock(
        side_effect=[
            httpx.Response(429, headers={b"Retry-After": retry_after}),
            httpx.Response(200, json={"name": {"en": "PyCon"}, "slug": "evt"}),
        ],
    )

    event = _client().event("evt")

    assert event is not None
    assert sleeps == [pytest.approx(expected)]


def test_the_client_closes_its_connection_pool() -> None:
    """Leaving the with block releases the pool that every request shares."""
    with _client() as client:
        pool = client._http

    assert pool.is_closed


def _use_tmp_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the dev cache at *tmp_path*, keyed per event slug like the real path."""
    monkeypatch.setattr(client_mod, "_cache_path", lambda slug: tmp_path / f".pretalx_cache_{slug}")


def test_fetch_submissions_uses_cache(
    httpx2_mock: respx.Router,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the cache on, a second fetch is served from disk without another request."""
    _use_tmp_cache(monkeypatch, tmp_path)
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([_sub("A")]))
    ctx = _ctx(use_cache=True)
    client = _client()

    first = fetch_submissions(client, "evt", ctx)
    second = fetch_submissions(client, "evt", ctx)

    assert [s.code for s in first] == ["A"]
    assert [s.code for s in second] == ["A"]
    assert len(httpx2_mock.calls) == 1  # second call hit the cache, not the network


def test_fetch_submissions_cache_is_keyed_by_event(
    httpx2_mock: respx.Router,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached event does not leak into a different event's fetch."""
    _use_tmp_cache(monkeypatch, tmp_path)
    httpx2_mock.get(host=_HOST, path="/api/events/evt1/submissions/").respond(
        json=_page([_sub("A")])
    )
    httpx2_mock.get(host=_HOST, path="/api/events/evt2/submissions/").respond(
        json=_page([_sub("B")])
    )
    ctx = _ctx(use_cache=True)
    client = _client()

    first = fetch_submissions(client, "evt1", ctx)
    second = fetch_submissions(client, "evt2", ctx)

    assert [s.code for s in first] == ["A"]
    assert [s.code for s in second] == ["B"]  # evt2 is not served evt1's cache


def test_fetch_submissions_recovers_from_corrupt_cache(
    httpx2_mock: respx.Router,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A corrupt cache file is ignored and the data is fetched fresh."""
    _use_tmp_cache(monkeypatch, tmp_path)
    (tmp_path / ".pretalx_cache_evt").write_bytes(b"not a pickle")
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([_sub("A")]))

    submissions = fetch_submissions(_client(), "evt", _ctx(use_cache=True))

    assert [s.code for s in submissions] == ["A"]


def test_fetch_submissions_recovers_from_empty_cache(
    httpx2_mock: respx.Router,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty/truncated cache (interrupted dump) is treated as a miss, not a crash."""
    _use_tmp_cache(monkeypatch, tmp_path)
    (tmp_path / ".pretalx_cache_evt").write_bytes(b"")  # EOFError on pickle.load
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([_sub("A")]))

    submissions = fetch_submissions(_client(), "evt", _ctx(use_cache=True))

    assert [s.code for s in submissions] == ["A"]


def test_fetch_submissions_ignores_stale_format_cache(
    httpx2_mock: respx.Router,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cache from an older format (a non-list payload) is discarded and refetched."""
    import pickle  # noqa: PLC0415  # nosec: B403

    _use_tmp_cache(monkeypatch, tmp_path)
    (tmp_path / ".pretalx_cache_evt").write_bytes(
        pickle.dumps((1, ["stale"]))
    )  # old (count, list) tuple
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([_sub("A")]))

    submissions = fetch_submissions(_client(), "evt", _ctx(use_cache=True))

    assert [s.code for s in submissions] == ["A"]


def test_a_next_link_back_to_the_same_page_stops_the_fetch(httpx2_mock: respx.Router) -> None:
    """A broken API that loops its pagination must not keep the import going forever."""
    loop = "https://pretalx.com/api/events/evt/submissions/?expand=x&page=2"
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(json=_page([_sub("A")], next_url=loop))

    client = _client()

    with pytest.raises(PaginationError):
        client.submissions("evt")

    assert len(httpx2_mock.calls) == 2


def test_more_pages_than_any_event_fills_stops_the_fetch(
    httpx2_mock: respx.Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each page links to a new one: the page cap ends it."""
    monkeypatch.setattr(client_mod, "MAX_PAGES", 3)
    counter = iter(range(100))

    def next_page(_request: httpx.Request) -> httpx.Response:
        page = f"https://pretalx.com/api/events/evt/submissions/?page={next(counter)}"
        return httpx.Response(200, json=_page([], next_url=page))

    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).mock(side_effect=next_page)

    client = _client()

    with pytest.raises(PaginationError):
        client.submissions("evt")

    assert len(httpx2_mock.calls) == 4


def test_retries_stop_when_the_time_budget_is_spent(
    httpx2_mock: respx.Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However many attempts are left, a request is not retried once the budget is used up."""
    monkeypatch.setattr(client_mod, "RETRY_BUDGET_SECONDS", 0)
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).mock(side_effect=httpx2.ConnectError("down"))

    client = _client(max_retries=10)

    with pytest.raises(httpx2.ConnectError):
        client.submissions("evt")

    assert len(httpx2_mock.calls) == 1


@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/",
        "http://pretalx.com/",
        "https://pretalx.com@evil.example/",
        "https://pretalx.com.evil.example/",
    ],
)
def test_the_token_stays_away_from_other_hosts(url: str, httpx2_mock: respx.Router) -> None:
    """The client refuses before any request leaves."""
    httpx2_mock.get().respond(json=_page([]))
    client = PretalxClient("tok", url)
    with pytest.raises(CommandError, match="PRETALX_API_HOSTS"):
        client.submissions("evt")
    assert not httpx2_mock.calls


@pytest.mark.httpx2(assert_all_called=False)
def test_a_next_link_cannot_lead_the_token_away(httpx2_mock: respx.Router) -> None:
    """Of the link to the next page only the path and the parameters are used, not the host."""
    elsewhere = httpx2_mock.get(host="evil.example").respond(json=_page([]))
    httpx2_mock.get(host=_HOST, path=_SUBS_PATH).respond(
        json=_page([_sub("AAA")], "https://evil.example/page2")
    )
    httpx2_mock.get(host=_HOST, path="/page2").respond(json=_page([]))

    _client().submissions("evt")

    assert not elsewhere.called


def test_another_host_works_once_it_is_listed(
    httpx2_mock: respx.Router, settings: Settings
) -> None:
    """A site with its own Pretalx server names it in the setting."""
    settings.PRETALX_API_HOSTS = ["Talks.example.com"]
    httpx2_mock.get(host="talks.example.com").respond(json=_page([]))
    assert PretalxClient("tok", "https://talks.example.com/").submissions("evt") == []
