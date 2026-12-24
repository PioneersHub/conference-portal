"""Project-wide pytest fixtures and Hypothesis profiles."""

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import time_machine
from django.core.cache import cache
from django.utils import timezone, translation
from hypothesis import settings as hypothesis_settings


if TYPE_CHECKING:
    from collections.abc import Generator

    from pytest_django import Settings


# cspell:words derandomize
hypothesis_settings.register_profile("ci", max_examples=100, derandomize=True, deadline=None)
hypothesis_settings.register_profile("dev", max_examples=50, deadline=None)
_default_profile = "ci" if os.environ.get("CI") else "dev"
hypothesis_settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", _default_profile))


@pytest.fixture(autouse=True)
def _reset_active_language() -> Generator[None]:
    """
    Start and end every test with no language explicitly activated.

    ``LocaleMiddleware`` activates a language per request but never restores the previous one. On a
    server that is harmless, because the next request activates again. In the test process the
    thread-local survives into the next test, so a single test client call carrying a ``de`` cookie
    leaves German active for whatever runs next. Combined with ``--random-order``, that turns any
    assertion on a translated string into a failure that only shows up under some seeds.
    """
    translation.deactivate()
    yield
    translation.deactivate()


@pytest.fixture(autouse=True)
def _avatar_cache_of_the_test_run(
    settings: Settings, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep the tests away from the photos a developer's own imports have downloaded."""
    settings.AVATAR_CACHE_DIR = tmp_path_factory.getbasetemp() / "pretalx-avatars"


@pytest.fixture(autouse=True)
def _skip_retry_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Let tenacity retry without actually waiting between attempts.

    The external API clients back off exponentially (one second and up) between retries, so every
    test of the retry path spent real seconds asleep. Only the ``time`` that ``tenacity.nap`` sees
    is replaced, so the retries still run and code that calls ``time.sleep`` itself is unaffected.
    """
    monkeypatch.setattr("tenacity.nap.time", SimpleNamespace(sleep=lambda _seconds: None))


@pytest.fixture(autouse=True)
def _clear_cache(settings: Settings) -> Generator[None]:
    """
    Start and end every test with an empty, in-process cache.

    Anything counter-like (the Q&A rate limiter) or token-like (the allauth OAuth bearer) leaks
    across tests otherwise, because a local-memory cache lives in the test process and is shared by
    the whole run. With ``--random-order`` the resulting failure only appears under some seeds.

    The backend is forced to local memory rather than trusting the configured one. ``cache.clear()``
    on Redis is a ``FLUSHDB``, so a developer or CI job that happens to have ``DJANGO_CACHE_URL``
    pointing at a real Redis would have this fixture wipe that whole database twice per test.
    """
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "pytest",
            # Well above the 300-entry default, so a test that writes many keys cannot have its
            # own counters culled out from under it.
            "OPTIONS": {"MAX_ENTRIES": 10_000, "CULL_FREQUENCY": 50},
        },
    }
    settings.PICKLE_PRETALX_TALKS = False
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _no_site_url(settings: Settings) -> None:
    """
    Run without ``SITE_URL``, whatever the developer's own ``django-vars.env`` says.

    It changes every link in an email, so the tests of those links would depend on that file.
    """
    settings.SITE_URL = ""


@pytest.fixture
def early_in_the_day() -> Generator[None]:
    """
    Set the clock to 08:00 today.

    The staffing grid hides what is over, so a test with a talk later today would otherwise depend
    on the hour the suite runs at.
    """
    early = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)
    with time_machine.travel(early):
        yield
