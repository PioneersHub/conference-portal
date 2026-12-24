"""
Check the production Compose file.

A server gets this file by hand and CI starts none of it, so a limit lost in an edit would stay
unnoticed.
"""

import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml


DOCKER = Path(__file__).resolve().parents[2] / "docker"
SERVICES = yaml.safe_load((DOCKER / "compose.yaml").read_text(encoding="utf-8"))["services"]


def _env() -> dict[str, str]:
    lines = (DOCKER / ".env").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and line[0] != "#")


@pytest.mark.parametrize("name", SERVICES)
def test_every_container_is_hardened(name: str) -> None:
    """A flaw in one service should not give root, new privileges or a writable image."""
    service = SERVICES[name]
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert service["read_only"] is True


def test_django_does_not_know_the_database_superuser() -> None:
    """A superuser may run shell commands in the database container."""
    env = _env()
    assert urlsplit(env["DATABASE_URL"]).username == env["APP_DB_USER"] != env["POSTGRES_USER"]
    assert urlsplit(env["DATABASE_URL"]).password == env["APP_DB_PASSWORD"]
    assert {"POSTGRES_USER=", "POSTGRES_PASSWORD="} <= set(SERVICES["django"]["environment"])


def test_only_the_app_reaches_the_cache() -> None:
    """Django unpickles cached values, so whoever writes to Redis runs code in the app."""
    redis, database = SERVICES["redis"], SERVICES["db"]
    assert "--requirepass" in redis["command"]
    assert not set(redis["networks"]) & set(database["networks"])
    env = _env()
    assert urlsplit(env["DJANGO_CACHE_URL"]).password == env["REDIS_PASSWORD"]


def test_the_script_for_the_database_account_can_run() -> None:
    """The image runs an executable script and only reads any other, and git records the mode."""
    script = DOCKER / "postgres" / "10-app-role.sh"
    assert script.stat().st_mode & 0o111
    [mount] = [v for v in SERVICES["db"]["volumes"] if isinstance(v, dict)]
    assert (DOCKER / mount["source"]).resolve() == script.parent
    assert mount["bind"] == {"create_host_path": False}
    assert subprocess.run(["/bin/bash", "-n", str(script)], check=False).returncode == 0  # noqa: S603
