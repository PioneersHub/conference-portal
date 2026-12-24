"""
System checks for settings that must never reach production with a development value.

``migrate`` runs every registered check, and the container entrypoint runs ``migrate`` before it
starts the server, so an error here stops a misconfigured container from serving traffic. The image
build only runs ``collectstatic``, which skips these checks, so a build with no real key still
works.
"""

import os
from typing import Any

from django.conf import settings
from django.core.checks import (
    CheckMessage,
    Error,
    Warning as CheckWarning,
    register,
)


#: Values a key takes in this repository before anyone configures it.
_PLACEHOLDER_SECRET_KEYS = frozenset({"unsafe-secret-key"})
_PLACEHOLDER_MARKER = "XXX_"
#: Django's own ``startproject`` prefix, used by the committed development key.
_INSECURE_PREFIX = "django-insecure-"
#: The same length and variety floor as Django's ``security.W009`` deploy check.
_MIN_SECRET_KEY_LENGTH = 50
_MIN_SECRET_KEY_UNIQUE_CHARACTERS = 5
_NEW_KEY_HINT = (
    "Set {name} to a long random value, for example the output of "
    "'python -c \"import secrets; print(secrets.token_urlsafe(64))\"'."
)


def _is_unsafe_secret_key(key: str) -> bool:
    """Return True when *key* is a known placeholder, a development key, or too simple to guess."""
    return (
        key in _PLACEHOLDER_SECRET_KEYS
        or _PLACEHOLDER_MARKER in key
        or key.startswith(_INSECURE_PREFIX)
        or len(set(key)) < _MIN_SECRET_KEY_UNIQUE_CHARACTERS
    )


def _is_weak_secret_key(key: str) -> bool:
    """Return True when *key* is unsafe or shorter than the length Django asks for."""
    return _is_unsafe_secret_key(key) or len(key) < _MIN_SECRET_KEY_LENGTH


@register()
def check_secret_key(app_configs: Any = None, **kwargs: Any) -> list[CheckMessage]:
    """
    Refuse a production start with a placeholder or development ``SECRET_KEY``.

    Django only warns about a weak key under ``check --deploy``, which nothing in the deploy runs. A
    production server left on the settings default or the ``docker/.env`` placeholder would sign
    sessions and login codes with a key anyone can read in this repository.

    Each key in ``SECRET_KEY_FALLBACKS`` still verifies sessions, login codes and feed links, so an
    unsafe fallback is refused too. A fallback that is only short gets a warning, as Django's own
    ``security.W025`` gives: an old key cannot be made longer, and refusing it would force its
    removal, which logs out everyone it signed in.
    """
    del app_configs, kwargs
    # In the Docker image, debug mode is refused as well, and must not hide a bad key.
    if settings.DEBUG and not settings.RUNS_IN_CONTAINER:
        return []
    messages: list[CheckMessage] = []
    if _is_weak_secret_key(settings.SECRET_KEY):
        messages.append(
            Error(
                "DJANGO_SECRET_KEY is a placeholder, a development key, or too short.",
                hint=_NEW_KEY_HINT.format(name="DJANGO_SECRET_KEY"),
                id="event_talks.E001",
            )
        )
    fallbacks = settings.SECRET_KEY_FALLBACKS
    if any(_is_unsafe_secret_key(key) for key in fallbacks):
        messages.append(
            Error(
                "DJANGO_SECRET_KEY_FALLBACKS holds a placeholder, a development key, or a key that "
                "is too simple.",
                hint="Remove that key from DJANGO_SECRET_KEY_FALLBACKS: anyone can sign with it.",
                id="event_talks.E002",
            )
        )
    elif any(len(key) < _MIN_SECRET_KEY_LENGTH for key in fallbacks):
        messages.append(
            CheckWarning(
                "DJANGO_SECRET_KEY_FALLBACKS holds a key shorter than 50 characters.",
                hint="Remove it once the sessions it signed have expired.",
                id="event_talks.W002",
            )
        )
    return messages


@register()
def check_debug_is_off_in_the_container(
    app_configs: Any = None, **kwargs: Any
) -> list[CheckMessage]:
    """Refuse a start of the Docker image in debug mode, which shows settings to every visitor."""
    del app_configs, kwargs
    if not (settings.DEBUG and settings.RUNS_IN_CONTAINER):
        return []
    return [
        Error(
            "DJANGO_DEBUG is on in the Docker image.",
            hint="Set DJANGO_DEBUG=false. Debug pages show settings and code to every visitor.",
            id="event_talks.E003",
        )
    ]


@register()
def check_database_password(app_configs: Any = None, **kwargs: Any) -> list[CheckMessage]:
    """Refuse a production start with the database password that ``docker/.env`` ships."""
    del app_configs, kwargs
    password = str(settings.DATABASES["default"].get("PASSWORD") or "")
    if settings.DEBUG or _PLACEHOLDER_MARKER not in password:
        return []
    return [
        Error(
            "The password in DATABASE_URL is still the placeholder from docker/.env.",
            hint="Change it in PostgreSQL first, then in DATABASE_URL and POSTGRES_PASSWORD.",
            id="event_talks.E004",
        )
    ]


def _web_concurrency() -> int:
    """Return how many server processes uvicorn starts, as it reads ``WEB_CONCURRENCY``."""
    try:
        return int(os.environ.get("WEB_CONCURRENCY", "1"))
    except ValueError:
        return 1


@register()
def check_shared_cache(app_configs: Any = None, **kwargs: Any) -> list[CheckMessage]:
    """
    Warn when several server processes would each keep their own in-memory cache.

    Rate limits, the OAuth token cache and the branding cache live in the cache. With LocMem, each
    uvicorn worker counts on its own, so a "5 per 10 minutes" limit becomes 5 per worker.
    """
    del app_configs, kwargs
    backend = settings.CACHES["default"]["BACKEND"]
    if settings.DEBUG or not backend.endswith("LocMemCache") or _web_concurrency() <= 1:
        return []
    return [
        CheckWarning(
            "The default cache is in-memory, but WEB_CONCURRENCY starts several processes.",
            hint="Point DJANGO_CACHE_URL at Redis so every process shares rate limits and caches.",
            id="event_talks.W001",
        )
    ]
