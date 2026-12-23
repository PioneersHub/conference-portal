"""Run ``docker/ensure_permissions.sh`` with stand-ins for every command that changes the host."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from django.conf import settings


SCRIPT = Path(settings.BASE_DIR) / "docker" / "ensure_permissions.sh"

# ``id -u`` says root, which the script insists on. The other calls know the accounts in USERS, a
# list of ``name=gid`` pairs. Only ``id -g`` prints the group, as the real command does.
FAKE_ID = """#!/bin/bash
[[ "$*" == "-u" ]] && { echo 0; exit; }
for user in $USERS; do
  [[ "${user%=*}" == "${@: -1}" ]] || continue
  case "$*" in
    "-g ${user%=*}") echo "${user#*=}" ;;
    *) echo "not-a-gid" ;;
  esac
  exit
done
exit 1
"""
FAKE_COMMAND = """#!/bin/bash
echo "$(basename "$0") $*" >> "$CALLS"
"""
HOST_COMMANDS = ("mkdir", "chown", "chmod", "find", "xargs")

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(
    tmp_path: Path,
    env: dict[str, str],
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the script and return its result with the stand-in commands it called."""
    stubs = dict.fromkeys(HOST_COMMANDS, FAKE_COMMAND)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {"id": FAKE_ID, **stubs}.items():
        stub = bin_dir / name
        stub.write_text(body)
        stub.chmod(0o755)
    calls = tmp_path / "calls"
    calls.touch()
    result = subprocess.run(  # noqa: S603
        [str(shutil.which("bash")), str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "DEPLOY_USER": "deployer",
            "USERS": "deployer=1000 www-data=33 nginx=101",
            **env,
        },
    )
    return result, calls.read_text().splitlines()


@pytest.mark.parametrize("env", [{}, {"APP_DOMAIN": ""}], ids=["unset", "empty"])
def test_a_missing_domain_stops_the_script_before_it_changes_anything(
    tmp_path: Path,
    env: dict[str, str],
) -> None:
    """A default domain would create directories no site uses and report success."""
    result, calls = _run(tmp_path, env)

    assert result.returncode == 1
    assert "Set APP_DOMAIN" in result.stderr
    assert calls == []


def test_the_domain_names_the_directories(tmp_path: Path) -> None:
    """Static files, media, and logs all live under the site's own domain."""
    result, calls = _run(tmp_path, {"APP_DOMAIN": "talks.example.com"})

    assert result.returncode == 0, result.stderr
    assert [call for call in calls if call.startswith("mkdir")] == [
        "mkdir -p /var/cache/talks.example.com/staticfiles/",
        "mkdir -p /var/opt/talks.example.com/media//talk_images",
        "mkdir -p /var/log/talks.example.com/",
    ]
