"""
Keep django-vars.env and docker/.env in sync with each other and with settings.py.

The two files are hand-edited templates, and AGENTS.md asks for every change to land in both. They
still drifted: variables present in only one, variables nothing reads any more, and settings nobody
could discover without reading settings.py. These checks make that drift fail CI instead.
"""

import json
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
DEV_ENV = ROOT / "django-vars.env"
DOCKER_ENV = ROOT / "docker" / ".env"
SETTINGS = ROOT / "event_talks" / "settings.py"

# A variable line, set or commented out. A commented-out line still counts as listed: it is how a
# file shows a variable it does not need, so the two files can keep the same list.
_VAR_LINE = re.compile(r"^(?:# ?)?([A-Z][A-Z0-9_]*)=(.*)$")
# Any env read in settings.py: env("X", ...), env.bool("X", ...), and calls split over lines.
_ENV_READ = re.compile(r"(?<!\w)env(?:\.\w+)?\(\s*\"([A-Z][A-Z0-9_]*)\"")

# Read by Docker Compose, the deploy script, or manage.py, never by settings.py.
COMPOSE_ONLY = {
    "APP_DB_PASSWORD",
    "APP_DB_USER",
    "COMPOSE_BAKE",
    "COMPOSE_PROJECT_NAME",
    "CONTAINER_PREFIX",
    "DJANGO_HOST_PORT",
    "WEB_CONCURRENCY",  # read by uvicorn
    "DJANGO_SETTINGS_MODULE",
    "DOCKER_PLATFORM",
    "IMAGE_NAME",
    "IMAGE_TAG",
    "MOUNT_LOGS_DIR",
    "MOUNT_MEDIA_ROOT",
    "POSTGRES_DB",
    "POSTGRES_PASSWORD",
    "POSTGRES_USER",
    "REDIS_PASSWORD",
}


def _entries(path: Path) -> list[tuple[str, str]]:
    """Return ``(name, value)`` for every variable line in an env file, in file order."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [(m[1], m[2]) for line in lines if (m := _VAR_LINE.match(line))]


def _names(path: Path) -> list[str]:
    return [name for name, _value in _entries(path)]


def _settings_reads() -> set[str]:
    return set(_ENV_READ.findall(SETTINGS.read_text(encoding="utf-8")))


def test_both_files_list_the_same_variables_in_the_same_order() -> None:
    """A side-by-side diff of the two files should only ever show values, never names."""
    assert _names(DEV_ENV) == _names(DOCKER_ENV)


@pytest.mark.parametrize("path", [DEV_ENV, DOCKER_ENV], ids=lambda p: p.name)
def test_no_variable_is_listed_twice(path: Path) -> None:
    """With a duplicate, the later line silently wins, and editing the first one does nothing."""
    names = _names(path)
    assert sorted({n for n in names if names.count(n) > 1}) == []


def test_every_setting_read_from_the_environment_is_listed() -> None:
    """Otherwise the only way to learn a setting exists is to read settings.py."""
    assert sorted(_settings_reads() - set(_names(DOCKER_ENV))) == []


def test_every_listed_variable_is_read_somewhere() -> None:
    """A variable nothing reads looks like a working knob and is not one."""
    assert sorted(set(_names(DOCKER_ENV)) - _settings_reads() - COMPOSE_ONLY) == []


@pytest.mark.parametrize("path", [DEV_ENV, DOCKER_ENV], ids=lambda p: p.name)
def test_discord_roles_is_valid_json(path: Path) -> None:
    """settings.py parses it with env.json() at import time, so bad JSON stops the app booting."""
    value = dict(_entries(path))["DISCORD_ROLES"].strip("'\"")
    assert isinstance(json.loads(value), dict)


def test_docker_env_does_not_empty_the_whitelist() -> None:
    """
    An empty AUTHORIZED_EMAILS_WHITELIST is an empty list, not "use the ADMIN_EMAILS default".

    docker/.env is the template every server's .env is copied from, so a blank line there quietly
    removed the admins' bypass of the ticket check on each new deployment.
    """
    lines = DOCKER_ENV.read_text(encoding="utf-8").splitlines()
    assert "AUTHORIZED_EMAILS_WHITELIST=" not in lines
