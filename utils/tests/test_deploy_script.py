"""
Run ``docker/deploy/deploy-event.sh`` with stand-ins for ``docker`` and ``rsync``.

The script runs unattended on the production server, and the paths that matter most, a failed deploy
and its rollback, are the ones nobody exercises by hand.
"""

import hashlib
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from django.conf import settings


SCRIPT = Path(settings.BASE_DIR) / "docker" / "deploy" / "deploy-event.sh"
TARGET = "talks.pycon.de"
# Deployed by an older version of the script, which used the first 12 characters of the commit.
OLD_TAG = "a" * 12
NEW_TAG = "b" * 40
COMPOSE = "services: {}\n"

# The database container exists, and the app container is healthy unless .env names a tag listed in
# UNHEALTHY_TAGS. ``compose up`` fails for a tag listed in UP_FAILS_TAGS. ``create`` needs a command
# after the static image, as the real one does, because that image has none of its own. ``cp`` to
# standard output sends a tar archive.
FAKE_DOCKER = """#!/bin/bash
echo "$*" >> "$CALLS"
tag="$(sed -n 's/^IMAGE_TAG=//p' "$HOME/talks.pycon.de/.env")"
case "$*" in
  create*-static:*) [[ $# -ge 3 ]] && echo container-id ;;
  create*) echo container-id ;;
  cp*compose.yaml*) tar -cf - -C "$HOME/release" compose.yaml ;;
  image*inspect*) echo "${@: -1}" | sed 's/:[^:]*$/@sha256:0000/' ;;
  exec*pg_dump*) echo "dump of the database" ;;
  *State.Running*) echo true ;;
  *State.Health*) [[ " $UNHEALTHY_TAGS " == *" $tag "* ]] && echo starting || echo healthy ;;
  compose*) [[ " $UP_FAILS_TAGS " != *" $tag "* ]] ;;
esac
"""
FAKE_RSYNC = """#!/bin/bash
echo "rsync $*" >> "$CALLS"
"""
FAKE_GH = """#!/bin/bash
echo "gh $*" >> "$CALLS"
[[ -z "$NO_PROVENANCE" ]]
"""
# The script waits three seconds between two health checks.
FAKE_SLEEP = """#!/bin/bash
exec /bin/sleep 0.2
"""


def _has_gnu_tools() -> bool:
    """Return whether ``sed`` is GNU sed, as on the server: the script uses ``sed -i``."""
    sed = shutil.which("sed")
    if sed is None or shutil.which("bash") is None:
        return False
    result = subprocess.run([sed, "--version"], capture_output=True, text=True, check=False)  # noqa: S603
    return "GNU sed" in result.stdout


pytestmark = pytest.mark.skipif(not _has_gnu_tools(), reason="needs bash and GNU sed")


@dataclass
class Server:
    """A throwaway home directory laid out like the deploy account's on the server."""

    root: Path

    @property
    def compose_dir(self) -> Path:
        """Return the directory holding the target's ``.env``."""
        return self.root / TARGET

    @property
    def calls(self) -> list[str]:
        """Return every ``docker`` and ``rsync`` command line the script ran."""
        return (self.root / "calls").read_text().splitlines()

    @property
    def deployed_tag(self) -> str:
        """Return the image tag ``.env`` names, which the next deploy rolls back to."""
        lines = (self.compose_dir / ".env").read_text().splitlines()
        [tag] = [line.removeprefix("IMAGE_TAG=") for line in lines if line.startswith("IMAGE_TAG=")]
        return tag

    @property
    def dumps(self) -> list[str]:
        """Return the names of the database dumps, oldest first."""
        return sorted(path.name for path in (self.compose_dir / "db-backups").glob("*"))

    def deploy(self, tag: str = NEW_TAG, **env: str) -> subprocess.CompletedProcess[str]:
        """Run the script the way the forced SSH command does."""
        return subprocess.run(  # noqa: S603
            [str(shutil.which("bash")), str(SCRIPT), TARGET],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            env={
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                "HOME": str(self.root),
                "CALLS": str(self.root / "calls"),
                "SSH_ORIGINAL_COMMAND": tag,
                "HEALTH_TIMEOUT": "1",
                "UNHEALTHY_TAGS": "",
                "UP_FAILS_TAGS": "",
                **env,
            },
        )


@pytest.fixture
def server(tmp_path: Path) -> Server:
    """Return a server that currently runs ``OLD_TAG``."""
    (tmp_path / "bin").mkdir()
    stubs = {"docker": FAKE_DOCKER, "rsync": FAKE_RSYNC, "gh": FAKE_GH, "sleep": FAKE_SLEEP}
    for name, body in stubs.items():
        stub = tmp_path / "bin" / name
        stub.write_text(body)
        stub.chmod(0o755)
    (tmp_path / "calls").touch()
    (tmp_path / TARGET).mkdir()
    env_file = tmp_path / TARGET / ".env"
    env_file.write_text(f"CONTAINER_PREFIX=talks # note\nIMAGE_TAG={OLD_TAG}\n")
    env_file.chmod(0o600)
    (tmp_path / "release").mkdir()
    for folder in ("release", TARGET):
        (tmp_path / folder / "compose.yaml").write_text(COMPOSE)
    return Server(tmp_path)


def test_a_healthy_deploy_moves_to_the_new_tag_and_prunes_old_assets(server: Server) -> None:
    """The ordinary case: dump, new tag, and only then the cleanup."""
    result = server.deploy()

    assert result.returncode == 0, result.stderr
    assert server.deployed_tag == NEW_TAG
    assert [call for call in server.calls if "--delete" in call]
    [dump] = server.dumps
    assert dump.endswith(f"-before-{NEW_TAG}-from-{OLD_TAG}.sql")


@pytest.mark.parametrize(
    ("unhealthy", "returncode"), [("", 0), (NEW_TAG, 1)], ids=["ok", "rollback"]
)
def test_a_deploy_never_deletes_images(server: Server, unhealthy: str, returncode: int) -> None:
    """The server also runs other projects, and a prune would delete their untagged images."""
    result = server.deploy(UNHEALTHY_TAGS=unhealthy)

    assert result.returncode == returncode, result.stderr
    deletions = ("rmi", "image rm", "image remove", "image prune", "system prune")
    assert not [call for call in server.calls if call.startswith(deletions) or "--rmi" in call]


@pytest.mark.parametrize("failure", ["UNHEALTHY_TAGS", "UP_FAILS_TAGS"])
def test_a_failed_deploy_rolls_back_to_the_previous_tag(server: Server, failure: str) -> None:
    """
    Both ways to fail roll back: a container that never gets healthy, and one that cannot start.

    The second used to end the script at once, with the broken tag left in ``.env``.
    """
    result = server.deploy(**{failure: NEW_TAG})

    assert result.returncode == 1
    assert f"rolled back to {OLD_TAG}, which is healthy" in result.stderr
    assert server.deployed_tag == OLD_TAG
    assert server.calls.count("compose up -d --no-build") == 2  # noqa: PLR2004
    assert not [call for call in server.calls if "--delete" in call], "the old assets are in use"


def test_a_failed_rollback_says_that_the_site_may_be_down(server: Server) -> None:
    """The message must not claim a rollback that did not work."""
    result = server.deploy(UP_FAILS_TAGS=f"{NEW_TAG} {OLD_TAG}")

    assert result.returncode == 1
    assert "may be DOWN" in result.stderr


def test_a_retry_keeps_the_dump_taken_before_the_migration(server: Server) -> None:
    """A dump taken on the retry would hold the schema the first attempt already migrated."""
    server.deploy(UNHEALTHY_TAGS=NEW_TAG)
    first = server.dumps

    server.deploy()

    assert server.dumps == first


def test_only_the_newest_dumps_are_kept(server: Server) -> None:
    """Pruning goes by age and never removes the dump just taken."""
    backups = server.compose_dir / "db-backups"
    backups.mkdir()
    for day in ("01", "02", "03"):
        (backups / f"2020-01-{day}_00-00-00-before-ccccccc-from-ddddddd.sql").touch()

    server.deploy(BACKUP_KEEP="2")

    assert server.dumps[0].startswith("2020-01-03")
    assert server.dumps[1].endswith(f"-before-{NEW_TAG}-from-{OLD_TAG}.sql")
    assert len(server.dumps) == 2  # noqa: PLR2004


@pytest.mark.parametrize("tag", ["", "latest", "b" * 12, f"{NEW_TAG};id", "../evil"])
def test_anything_but_a_git_sha_is_refused_before_any_command_runs(
    server: Server,
    tag: str,
) -> None:
    """The tag is the one value a stolen CI key controls."""
    result = server.deploy(tag)

    assert result.returncode == 1
    assert "invalid tag" in result.stderr
    assert server.calls == []
    assert server.deployed_tag == OLD_TAG


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o400])
def test_an_env_file_with_another_mode_stops_the_deploy(server: Server, mode: int) -> None:
    """Other accounts must not read the secrets in it, and the deploy itself has to write to it."""
    (server.compose_dir / ".env").chmod(mode)

    result = server.deploy()

    assert result.returncode == 1
    assert f"has mode {mode:o}" in result.stderr
    assert server.calls == []


def test_both_images_must_come_from_the_deployed_commit(server: Server) -> None:
    """Whoever may push packages can move a tag, but cannot sign for another commit."""
    server.deploy()

    checks = [call for call in server.calls if call.startswith("gh attestation verify")]
    images = [check.split("oci://")[1].split("@")[0].rsplit("/", 1)[1] for check in checks]
    assert images == ["conference-portal", "conference-portal-static"]
    for check in checks:
        assert f"--source-digest {NEW_TAG}" in check
        assert "--deny-self-hosted-runners" in check


def test_a_failed_provenance_check_changes_nothing(server: Server) -> None:
    """The images are downloaded by then, but nothing runs them."""
    result = server.deploy(NO_PROVENANCE="1")

    assert result.returncode == 1
    assert "no valid provenance" in result.stderr
    assert server.deployed_tag == OLD_TAG
    assert server.dumps == []
    assert not [call for call in server.calls if call.startswith("compose")]


def test_the_provenance_check_needs_an_explicit_no(server: Server) -> None:
    """A server without the GitHub CLI can still deploy, and the log says what is missing."""
    result = server.deploy(VERIFY_ATTESTATION="false", NO_PROVENANCE="1")

    assert result.returncode == 0, result.stderr
    assert "VERIFY_ATTESTATION is off" in result.stdout


def test_an_outdated_compose_file_is_reported(server: Server) -> None:
    """New PostgreSQL and Redis images reach the server only with a new ``compose.yaml``."""
    assert "::warning::" not in server.deploy().stdout
    (server.compose_dir / "compose.yaml").write_text("services: {}  # last year's\n")

    result = server.deploy()

    assert result.returncode == 0, result.stderr
    assert (
        "::warning::talks.pycon.de: the compose.yaml on the server is not the one" in result.stdout
    )


@pytest.mark.parametrize("tag", [NEW_TAG, "latest"], ids=["deployed", "refused"])
def test_the_log_names_the_version_of_the_script(server: Server, tag: str) -> None:
    """The workflow finds an outdated script by this line, also when the deploy is refused."""
    digest = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()

    assert f">> deploy-event {digest}" in server.deploy(tag).stdout.splitlines()


@pytest.mark.parametrize(
    ("version_line", "status", "warns"),
    [
        (">> deploy-event current", 0, False),
        (">> deploy-event current", 1, False),
        (">> deploy-event older", 0, True),
        ("", 0, True),
        ("", 1, True),
        ("", 255, False),
    ],
    ids=["current", "current-failed", "outdated", "no-line", "no-line-failed", "connection-lost"],
)
def test_the_workflow_warns_about_an_outdated_script(
    tmp_path: Path, version_line: str, status: int, *, warns: bool
) -> None:
    """The warning stops nothing, and a failed deploy still fails the job."""
    workflow = yaml.safe_load((settings.BASE_DIR / ".github/workflows/deploy.yml").read_text())
    [command] = [
        step["run"]
        for step in workflow["jobs"]["deploy"]["steps"]
        if step["name"] == "Trigger remote deploy"
    ]
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/bash\necho '{version_line}'\nexit {status}\n")
    ssh.chmod(0o755)

    # "bash -e" is how GitHub runs a step.
    result = subprocess.run(  # noqa: S603
        [str(shutil.which("bash")), "-e", "-c", command],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "SCRIPT_SHA256": "current",
            "SSH_USER": "user",
            "SSH_HOST": "host",
            "DEPLOY_TAG": NEW_TAG,
        },
    )

    assert result.returncode == status, result.stderr
    assert ("::warning::" in result.stdout) is warns


def test_dumps_leave_the_sessions_out(server: Server) -> None:
    """Each key in the session table is a working login."""
    server.deploy()
    [dump] = [call for call in server.calls if "pg_dump" in call]
    assert "--exclude-table-data=django_session" in dump


def test_a_backup_needs_a_limit_and_leaves_the_sessions_out(tmp_path: Path) -> None:
    """The stand-in for ``docker`` prints its command line, so the dump holds the command."""
    (tmp_path / "docker").write_text('#!/bin/bash\necho "$*"\n')
    (tmp_path / "docker").chmod(0o755)
    folder = tmp_path / "backups"
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "BKP_DIR": str(folder)}
    env["POSTGRES_CONTAINER"] = "db"
    command = [str(shutil.which("bash")), str(SCRIPT.parents[1] / "backup_db.sh")]

    refused = subprocess.run(command, env=env, check=False, capture_output=True, text=True)  # noqa: S603
    assert refused.returncode != 0
    assert "BACKUP_KEEP" in refused.stderr
    subprocess.run(command, env={**env, "BACKUP_KEEP": "1"}, check=True)  # noqa: S603

    [dump] = folder.iterdir()
    assert "--exclude-table-data=django_session" in dump.read_text()
    assert dump.stat().st_mode & 0o777 == 0o600  # noqa: PLR2004
