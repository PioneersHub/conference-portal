"""Tests for the project-wide system checks in event_talks.checks."""

import pytest
from django.conf import settings
from django.core.checks import run_checks
from django.test import override_settings

from event_talks.checks import (
    _PLACEHOLDER_MARKER,
    check_database_password,
    check_secret_key,
    check_shared_cache,
)


STRONG_KEY = "k" * 20 + "0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.mark.parametrize(
    "key",
    [
        "unsafe-secret-key",
        "XXX_DJ_SECRET_XXX",
        "django-insecure-" + "a1b2c3d4e5" * 6,
        "short-but-random-9f8e7d",
        "a" * 60,
    ],
)
def test_weak_key_is_an_error_in_production(key: str) -> None:
    """A placeholder, development or too simple key stops a production start."""
    with override_settings(DEBUG=False, SECRET_KEY=key):
        assert [message.id for message in check_secret_key()] == ["event_talks.E001"]


def test_strong_key_passes_in_production() -> None:
    """A long, varied key raises nothing."""
    with override_settings(DEBUG=False, SECRET_KEY=STRONG_KEY):
        assert check_secret_key() == []


def test_development_key_is_fine_with_debug() -> None:
    """Local development keeps working with the committed development key."""
    with override_settings(DEBUG=True, SECRET_KEY="unsafe-secret-key"):
        assert check_secret_key() == []


@pytest.mark.django_db
def test_check_is_registered() -> None:
    """The check runs with every ``manage.py`` command that runs checks, ``migrate`` included."""
    with override_settings(DEBUG=False, SECRET_KEY="unsafe-secret-key"):
        assert "event_talks.E001" in {message.id for message in run_checks()}


def test_weak_fallback_key_is_an_error_in_production() -> None:
    """A fallback key still verifies signatures, so a weak one stops a production start too."""
    with override_settings(
        DEBUG=False, SECRET_KEY=STRONG_KEY, SECRET_KEY_FALLBACKS=[STRONG_KEY, "unsafe-secret-key"]
    ):
        assert [message.id for message in check_secret_key()] == ["event_talks.E002"]


def test_too_simple_fallback_key_is_an_error_in_production() -> None:
    """A long key of one repeated character is as guessable as a placeholder."""
    with override_settings(DEBUG=False, SECRET_KEY=STRONG_KEY, SECRET_KEY_FALLBACKS=["a" * 60]):
        assert [message.id for message in check_secret_key()] == ["event_talks.E002"]


def test_short_random_fallback_key_is_only_a_warning() -> None:
    """
    An old key cannot be made longer.

    Refusing it would force its removal and log out everyone it signed in, so a fallback that is
    random but shorter than 50 characters gets the same warning Django's own W025 gives.
    """
    old_key = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLM"
    with override_settings(DEBUG=False, SECRET_KEY=STRONG_KEY, SECRET_KEY_FALLBACKS=[old_key]):
        assert [message.id for message in check_secret_key()] == ["event_talks.W002"]


def test_strong_fallback_keys_pass_in_production() -> None:
    """Rotating to a new key keeps the old strong one as a fallback without complaint."""
    with override_settings(DEBUG=False, SECRET_KEY=STRONG_KEY, SECRET_KEY_FALLBACKS=[STRONG_KEY]):
        assert check_secret_key() == []


def test_weak_fallback_key_is_fine_with_debug() -> None:
    """Development may keep any fallback key."""
    with override_settings(DEBUG=True, SECRET_KEY_FALLBACKS=["unsafe-secret-key"]):
        assert check_secret_key() == []


LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
REDIS = {"default": {"BACKEND": "django.core.cache.backends.redis.RedisCache"}}


@pytest.mark.parametrize(
    ("debug", "caches", "workers", "expected"),
    [
        (False, LOCMEM, "3", ["event_talks.W001"]),
        (False, LOCMEM, "1", []),
        (False, LOCMEM, None, []),
        (False, LOCMEM, "many", []),
        (False, REDIS, "3", []),
        (True, LOCMEM, "3", []),
    ],
)
def test_shared_cache_check(
    monkeypatch: pytest.MonkeyPatch,
    *,
    debug: bool,
    caches: dict[str, dict[str, str]],
    workers: str | None,
    expected: list[str],
) -> None:
    """Only a production LocMem cache shared by several worker processes is reported."""
    if workers is None:
        monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("WEB_CONCURRENCY", workers)
    with override_settings(DEBUG=debug, CACHES=caches):
        assert [message.id for message in check_shared_cache()] == expected


@pytest.mark.django_db
def test_the_docker_image_refuses_debug_and_still_checks_the_key() -> None:
    """One wrong line in a server's .env must not switch off both protections."""
    with override_settings(DEBUG=True, RUNS_IN_CONTAINER=True, SECRET_KEY="a" * 60):
        assert {"event_talks.E001", "event_talks.E003"} <= {message.id for message in run_checks()}


@pytest.mark.parametrize(
    ("debug", "password", "expected"),
    [
        (False, f"{_PLACEHOLDER_MARKER}EXAMPLE", ["event_talks.E004"]),
        (True, f"{_PLACEHOLDER_MARKER}EXAMPLE", []),
        (False, "a-real-one", []),
        (False, "", []),
    ],
)
def test_placeholder_database_password(
    monkeypatch: pytest.MonkeyPatch, *, debug: bool, password: str, expected: list[str]
) -> None:
    """The template is public, so production must not start with its password."""
    monkeypatch.setitem(settings.DATABASES["default"], "PASSWORD", password)
    with override_settings(DEBUG=debug):
        assert [message.id for message in check_database_password()] == expected
