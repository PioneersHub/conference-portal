"""
Pretalx API client and submission fetching.

All network interaction with the Pretalx REST API is centralized here so that throttling, retry
policy, and the optional dev cache are applied consistently. The :class:`PretalxClient` and
:func:`throttle` helpers are deliberately minimal: they cover only what the importer needs. The
typed response models live in :mod:`~talks.management.commands._pretalx.pretalx_models`.
"""

import functools
import logging
import pickle  # nosec: B403  # dev-only cache of our own API responses
import threading
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, cast

import httpx2
from django.conf import settings
from django.core.management import CommandError
from pydantic import ValidationError
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential,
)

from talks.management.commands._pretalx.pretalx_models import Event, Submission
from talks.management.commands._pretalx.types import UNKNOWN_CODE, VerbosityLevel


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import TracebackType

    from talks.management.commands._pretalx.context import ImportContext

logger = logging.getLogger(__name__)

#: A parsed JSON object as returned by the Pretalx API.
type JSONDict = dict[str, Any]

#: ``expand`` value sent on the submissions endpoint. Since API v1 these sub-documents are no
#: longer inlined by default, so we ask for exactly the ones the importer reads (room, speakers,
#: track, submission type) and nothing more, keeping the payload small.
SUBMISSION_EXPAND = "slots,slots.room,speakers,submission_type,track"

#: Filename of the dev-only fetch cache (written under ``settings.BASE_DIR``).
CACHE_FILENAME = ".pretalx_cache"

#: Seconds before a request to Pretalx gives up. A large event's submissions page can be slow.
REQUEST_TIMEOUT_SECONDS = 60.0

#: Longest pause before a retry, whatever the backoff or a Retry-After header asks for. The admin's
#: "Check Pretalx now" button waits for the import, so a retry must not hold it for minutes.
MAX_RETRY_WAIT_SECONDS = 60

#: Time after which a failing request is not tried again, however many attempts are left. Without
#: it one page could hold the admin's request for minutes: three timeouts plus two waits.
RETRY_BUDGET_SECONDS = 120

#: Most pages one fetch follows. A large event fills a few dozen; more means a broken API.
MAX_PAGES = 500


class PaginationError(RuntimeError):
    """Pretalx sent a ``next`` link that repeats a page, or more pages than any event fills."""


_backoff = wait_exponential(multiplier=1, min=1, max=MAX_RETRY_WAIT_SECONDS)


def throttle[**P, R](calls: int, seconds: int = 1) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """
    Space calls at least ``seconds / calls`` apart (a simple rate-limiting decorator).

    Pretalx rate-limits aggressively, so the client paces its requests rather than risk a 429.
    Rather than track a window of timestamps, we keep a single "earliest next call is allowed at"
    marker on a monotonic clock and sleep until it passes. Thread-safe via a lock.
    """
    min_interval = seconds / calls

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        lock = threading.Lock()
        next_allowed = 0.0  # monotonic timestamp; 0.0 lets the first call run immediately

        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            nonlocal next_allowed
            with lock:
                now = time.monotonic()
                if now < next_allowed:
                    time.sleep(next_allowed - now)
                    now = next_allowed
                next_allowed = now + min_interval
                return func(*args, **kwargs)

        return wrapper

    return decorator


def _refuse_untrusted_host(url: httpx2.URL) -> None:
    """
    Raise ``CommandError`` unless the API token may be sent to *url*.

    One token serves the whole site, but each event's Pretalx URL is typed into the admin. Without a
    check, anyone allowed to edit an event could collect the token on a server of their own.
    """
    trusted = {host.strip().lower() for host in settings.PRETALX_API_HOSTS}
    if url.scheme != "https" or url.host.lower() not in trusted:
        msg = (
            f"The Pretalx token is not sent to {url.scheme}://{url.host}. "
            "Use https and a host listed in PRETALX_API_HOSTS."
        )
        raise CommandError(msg)


class PretalxClient:
    """
    Minimal synchronous client for the Pretalx REST API.

    Only the two calls the importer needs are implemented: :meth:`submissions` (a paginated list)
    and :meth:`event` (a single object). Requests carry the API token and version headers and are
    throttled. Submissions that fail validation are skipped with a warning rather than aborting the
    whole fetch, so one malformed record cannot block an import.

    Each request is retried on its own (see :func:`_is_transient`), so a 429 on a late page does not
    fetch the earlier pages again. All requests share one connection pool; use the client as a
    context manager, or call :meth:`close`, to release it.
    """

    def __init__(
        self,
        api_token: str,
        api_base_url: str = "https://pretalx.com/",
        *,
        api_version: str = "v1",
        calls_per_second: int = 2,
        max_retries: int = 3,
    ) -> None:
        self._api_token = api_token
        self._api_base_url = api_base_url if api_base_url.endswith("/") else api_base_url + "/"
        self._api_version = api_version
        self._max_retries = max_retries
        self._http = httpx2.Client(timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=True)
        # ``set_throttling`` is what actually binds ``_get_throttled``; declare the type here.
        self._get_throttled: Callable[..., httpx2.Response]
        #: Codes of the submissions the last :meth:`submissions` call skipped as unparsable
        #: (``"?"`` when a record had no readable code). ``None`` until a live fetch has run, for
        #: example when the dev cache answered instead. The importer needs it to tell "Pretalx no
        #: longer has this talk" apart from "the talk came back but could not be read".
        self.unparsable_codes: list[str] | None = None
        self.set_throttling(calls=calls_per_second, seconds=1)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the shared connection pool."""
        self._http.close()

    def set_throttling(self, calls: int, seconds: int) -> None:
        """Limit outgoing requests to *calls* per *seconds*."""
        self._get_throttled = throttle(calls, seconds)(self._get)

    def _get(
        self,
        endpoint: str,
        params: httpx2.QueryParams | dict[str, Any] | None = None,
    ) -> httpx2.Response:
        """Issue a single GET against *endpoint* (a path, joined onto the configured base URL)."""
        url = httpx2.URL(self._api_base_url).join(endpoint).copy_merge_params(params or {})
        headers = {"Pretalx-Version": self._api_version}
        if self._api_token:
            _refuse_untrusted_host(url)
            headers["Authorization"] = f"Token {self._api_token}"

        logger.debug("GET %s", url)
        return self._http.get(url, headers=headers)

    def _get_json(
        self,
        endpoint: str,
        params: httpx2.QueryParams | dict[str, Any] | None = None,
    ) -> JSONDict:
        """
        GET *endpoint* through the throttle and return the parsed JSON body.

        A transient failure is retried up to the client's attempt limit, and the last error is
        raised once that is used up.
        """
        for attempt in Retrying(
            stop=stop_after_attempt(self._max_retries) | stop_after_delay(RETRY_BUDGET_SECONDS),
            wait=_retry_wait,
            sleep=_sleep_before_retry,
            retry=retry_if_exception(_is_transient),
            reraise=True,
        ):
            with attempt:
                resp = self._get_throttled(endpoint, params)
                resp.raise_for_status()
        return cast("JSONDict", resp.json())

    def _paginate(self, first_page: JSONDict) -> Iterator[JSONDict]:
        """
        Yield every result dict across all pages, following ``next`` links.

        Raises :class:`PaginationError` when a ``next`` link repeats a page or the page count passes
        ``MAX_PAGES``: a broken API must not keep the import, or the admin's request, going forever.
        """
        page = first_page
        yield from page["results"]
        seen: set[str] = set()
        while (next_url := page.get("next")) is not None:
            if next_url in seen or len(seen) >= MAX_PAGES:
                msg = f"Pretalx pagination stopped at {next_url}: repeated page or too many pages."
                raise PaginationError(msg)
            seen.add(next_url)
            url = httpx2.URL(next_url)
            page = self._get_json(url.path, url.params)
            yield from page["results"]

    def submissions(self, event_slug: str) -> list[Submission]:
        """List all submissions for *event_slug*, fully paginated and validated."""
        endpoint = f"/api/events/{event_slug}/submissions/"
        first_page = self._get_json(endpoint, {"expand": SUBMISSION_EXPAND})
        skipped: list[str] = []
        submissions = list(self._validate_each(self._paginate(first_page), skipped))
        self.unparsable_codes = skipped
        return submissions

    def event(self, event_slug: str) -> Event | None:
        """Return the :class:`Event` for *event_slug*, or ``None`` if it fails to validate."""
        raw = self._get_json(f"/api/events/{event_slug}/")
        try:
            return Event.model_validate(raw)
        except ValidationError as exc:
            logger.warning("Could not parse event %s: %s", event_slug, exc)
            return None

    @staticmethod
    def _validate_each(raw_items: Iterator[JSONDict], skipped: list[str]) -> Iterator[Submission]:
        """Validate each raw submission, skipping (and logging) any that do not parse."""
        for raw in raw_items:
            try:
                yield Submission.model_validate(raw)
            except ValidationError as exc:
                code = _readable_code(raw)
                logger.warning("Skipping unparsable submission %s: %s", code, exc)
                skipped.append(code)


def _readable_code(raw: object) -> str:
    """
    Return the submission code of an unparsable record, or ``UNKNOWN_CODE`` if it has none.

    A null, empty, or non-string code must become ``UNKNOWN_CODE`` too: the vanished-talk check only
    stands down on that value, and ``"None"`` or ``""`` would let it flag a talk that is still on
    Pretalx. ``raw`` is typed as a dict, but a malformed page could place anything in ``results``,
    so this must not raise inside the error handler.
    """
    code = raw.get("code") if isinstance(raw, dict) else None
    if isinstance(code, str) and code.strip():
        return code.strip()
    return UNKNOWN_CODE


def fetch_submissions(
    client: PretalxClient,
    event_slug: str,
    ctx: ImportContext,
) -> list[Submission]:
    """
    Return all submissions for *event_slug*, using the dev cache when enabled.

    A cache hit short-circuits before any network call. The client retries each request of the live
    fetch on its own. Per-submission schema failures are swallowed inside
    :meth:`PretalxClient.submissions`, so they are never retried.
    """
    cache_file = _cache_path(event_slug) if ctx.use_cache else None
    if cache_file is not None:
        cached = _read_cache(cache_file)
        if cached is not None:
            return cached

    submissions = client.submissions(event_slug)

    if cache_file is not None:
        _write_cache(cache_file, submissions, ctx)
    return submissions


def _is_transient(exc: BaseException) -> bool:
    """
    Return whether a failed fetch is worth retrying.

    A network error, a 429 or a 5xx can pass. A 401, 403 or 404 means a wrong token or slug, which
    no retry fixes: retrying it only spent the backoff (inside the admin's "Check Pretalx now"
    request, too) before reporting the same error.
    """
    if isinstance(exc, httpx2.RequestError):
        return True
    if isinstance(exc, httpx2.HTTPStatusError):
        status = exc.response.status_code
        return status == HTTPStatus.TOO_MANY_REQUESTS or status >= HTTPStatus.INTERNAL_SERVER_ERROR
    return False


def _sleep_before_retry(seconds: float) -> None:
    """
    Pause before a retry.

    Separate from the throttle's sleep, so a test can record each one.
    """
    time.sleep(seconds)


def _retry_wait(retry_state: RetryCallState) -> float:
    """Wait as long as a 429's Retry-After header asks, or else back off exponentially."""
    exc = retry_state.outcome.exception() if retry_state.outcome is not None else None
    if isinstance(exc, httpx2.HTTPStatusError):
        delay = _retry_after_seconds(exc.response)
        if delay is not None:
            return min(delay, MAX_RETRY_WAIT_SECONDS)
    return _backoff(retry_state)


def _retry_after_seconds(response: httpx2.Response) -> float | None:
    """
    Return the delay a Retry-After header asks for, or None when it has none we can read.

    The header holds either a number of seconds or an HTTP date. A date in the past means no wait.
    str.isdigit() also accepts Unicode digits such as a superscript two, which float() rejects, so
    only ASCII counts as a number.
    """
    value = response.headers.get("Retry-After", "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _cache_path(event_slug: str) -> Path:
    """Return the dev-cache file path for *event_slug* under the project base directory."""
    return Path(settings.BASE_DIR) / f"{CACHE_FILENAME}_{event_slug}"


def _read_cache(path: Path) -> list[Submission] | None:
    """
    Load cached submissions, or ``None`` when the cache is missing, unreadable, or stale.

    The cache is best-effort: a truncated/empty file (an interrupted ``pickle.dump``) or a payload
    from an older format is treated as a miss so the caller just fetches fresh.
    """
    if not path.exists():
        return None
    try:
        with path.open("rb") as f:
            data = pickle.load(f)  # noqa: S301  # nosec: B301
    except pickle.PickleError, OSError, EOFError, AttributeError, ValueError:
        return None
    return cast("list[Submission]", data) if isinstance(data, list) else None


def _write_cache(path: Path, submissions: list[Submission], ctx: ImportContext) -> None:
    """Persist *submissions* to the dev cache, warning (not raising) on I/O errors."""
    try:
        with path.open("wb") as f:
            pickle.dump(submissions, f)
    except OSError:
        ctx.log(
            f"Failed to cache Pretalx talks to {path}",
            VerbosityLevel.NORMAL,
            "WARNING",
        )
