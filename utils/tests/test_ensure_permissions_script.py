"""Run ``docker/ensure_permissions.sh`` with stand-ins for every command that changes the host."""

import os
import shutil
import stat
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

# Changing the owner needs root, so this only notes the call, and which files and directories under
# the given one other accounts could not read at that moment.
FAKE_CHOWN = """#!/bin/bash
echo "chown $*" >> "$CALLS"
find "${@: -1}" \\( -type f ! -perm -004 -o -type d ! -perm -005 \\) |
  sed 's/^/unreadable /' >> "$CALLS"
"""
HOST_COMMANDS = ("mkdir", "chown", "chmod", "find", "xargs", "ls")

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(
    tmp_path: Path,
    env: dict[str, str],
    stubs: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """
    Run the script and return its result with the stand-in commands it called.

    By default every command that changes the host is replaced.
    """
    if stubs is None:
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
        "mkdir -p /var/opt/talks.example.com/media/talk_images",
        "mkdir -p /var/log/talks.example.com/",
    ]


def test_the_modes_are_set_and_static_files_stay_readable(tmp_path: Path) -> None:
    """Only the owner change is faked here: the files start out readable by their owner alone."""
    dirs = {name: tmp_path / name.lower() for name in ("STATIC_DIR", "MEDIA_DIR", "LOGS_DIR")}
    for path in dirs.values():
        (path / "sub").mkdir(parents=True)
        (path / "sub" / "file").touch(mode=0o400)
        (path / "sub").chmod(0o500)

    result, calls = _run(
        tmp_path,
        {"APP_DOMAIN": "talks.example.com", **{name: str(path) for name, path in dirs.items()}},
        stubs={"chown": FAKE_CHOWN},
    )

    assert result.returncode == 0, result.stderr
    modes = {
        name: tuple(stat.S_IMODE((path / part).stat().st_mode) for part in ("sub", "sub/file"))
        for name, path in dirs.items()
    }
    assert modes == {
        "STATIC_DIR": (0o755, 0o644),
        "MEDIA_DIR": (0o2750, 0o640),
        "LOGS_DIR": (0o700, 0o600),
    }
    # A live site would lose its CSS if nginx stopped being the owner before the modes were set.
    assert f"chown -R deployer:101 {dirs['STATIC_DIR']}" in calls
    assert not [call for call in calls if call.startswith(f"unreadable {dirs['STATIC_DIR']}")]


@pytest.mark.parametrize(
    ("env", "gid"),
    [
        ({}, "101"),
        ({"USERS": "deployer=1000 www-data=33"}, "33"),
        ({"USERS": "deployer=1000", "NGINX_GID": "82"}, "82"),
    ],
    ids=["nginx-first", "www-data", "explicit"],
)
def test_media_belongs_to_the_nginx_group(tmp_path: Path, env: dict[str, str], gid: str) -> None:
    """Only the group lets nginx read media, so it has to be the one nginx runs as."""
    result, calls = _run(tmp_path, {"APP_DOMAIN": "talks.example.com", **env})

    assert result.returncode == 0, result.stderr
    assert f"chown -R 65532:{gid} /var/opt/talks.example.com/media/" in calls


def test_an_unknown_nginx_group_stops_the_script_before_it_changes_anything(tmp_path: Path) -> None:
    """A guessed group would leave nginx unable to read media while the script reports success."""
    result, calls = _run(tmp_path, {"APP_DOMAIN": "talks.example.com", "USERS": "deployer=1000"})

    assert result.returncode == 1
    assert "set NGINX_GID" in result.stderr
    assert calls == []


def test_the_result_is_shown(tmp_path: Path) -> None:
    """Listing the directories is what makes a typo in the domain visible."""
    result, calls = _run(tmp_path, {"APP_DOMAIN": "talks.example.com"})

    assert "Permissions set for talks.example.com:" in result.stdout
    assert calls[-1] == (
        "ls -ld /var/cache/talks.example.com/staticfiles/ /var/opt/talks.example.com/media/"
        " /var/log/talks.example.com/"
    )
