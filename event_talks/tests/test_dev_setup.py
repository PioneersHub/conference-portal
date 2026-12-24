"""Check what the setup script downloads, and who can reach what it starts."""

import re
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def _bash(script: str) -> subprocess.CompletedProcess[str]:
    """Run ``script`` with the download helpers loaded, in the bash the setup script gets."""
    command = ["/bin/bash", "-c", f'set -euo pipefail\nsource "{SCRIPTS}/download.sh"\n{script}']
    return subprocess.run(command, check=False, capture_output=True, text=True)  # noqa: S603


@pytest.mark.parametrize("name", ["scripts/dev-setup.sh", ".vscode/tasks.json"])
def test_setup_opens_no_port_to_the_network(name: str) -> None:
    """Mailpit asks for no login, and after a restore it can hold mail to real attendees."""
    listeners = re.findall(
        r"--(?:smtp|listen) \"?([\d.]+):", (ROOT / name).read_text(encoding="utf-8")
    )
    assert listeners == ["127.0.0.1", "127.0.0.1"]


def test_every_download_has_a_fixed_version_and_a_hash() -> None:
    """A "latest" address serves whatever somebody published last."""
    setup = (SCRIPTS / "dev-setup.sh").read_text(encoding="utf-8")
    assert "releases/latest" not in setup
    assert not re.search(r"^[^#\n]*\bcurl ", setup, re.MULTILINE)
    tools = [
        line.split()
        for line in (SCRIPTS / "dev-tools.txt").read_text(encoding="utf-8").splitlines()
        if not line.startswith("#")
    ]
    assert {tool for tool, *_ in tools} == {"tailwindcss", "mailpit", "uv"}
    assert all(re.fullmatch("[0-9a-f]{64}", sha256) for *_, sha256 in tools)


def test_the_tools_are_the_ones_of_the_docker_image() -> None:
    """The same commit should build the same CSS, on a laptop and in the image."""
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    tools = (SCRIPTS / "dev-tools.txt").read_text(encoding="utf-8")
    for arch in ("X64", "ARM64"):
        found = [
            re.search(rf"^ARG TAILWIND_{arch}_{part}=(\S+)$", dockerfile, re.MULTILINE)
            for part in ("VERSION", "SHA256")
        ]
        version, sha256 = (match[1] for match in found if match)
        assert re.search(
            rf"^tailwindcss linux-{arch.lower()} +{version} {sha256}$", tools, re.MULTILINE
        )
    uv = re.search(r"astral-sh/uv:([\d.]+)@", dockerfile)
    assert uv
    assert re.search(rf"^uv +installer +{re.escape(uv[1])} ", tools, re.MULTILINE)


def test_a_download_with_the_wrong_hash_is_not_installed(tmp_path: Path) -> None:
    """Neither the program nor a half-finished file stays behind."""
    result = _bash(
        'curl() { echo tampered > "${@: -1}"; }\n'
        f'fetch_verified https://example.invalid/tool {"0" * 64} "{tmp_path}/tool"\n'
    )
    assert result.returncode == 1
    assert "Checksum mismatch" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_an_unknown_platform_stops_the_setup(tmp_path: Path) -> None:
    """Without a hash on file there is nothing to check a download against."""
    result = _bash(
        "curl() { echo downloaded >&2; }\n"
        f'fetch_tool mailpit solaris-sparc https://example.invalid/tool "{tmp_path}/tool"\n'
    )
    assert result.returncode == 1
    assert "No mailpit for solaris-sparc" in result.stderr
    assert "downloaded" not in result.stderr


@pytest.mark.parametrize(
    ("hooks_path", "refused"),
    [("", False), (".beads/hooks", True), ("{repo}/.beads/hooks", True)],
    ids=["default", "relative", "absolute"],
)
@pytest.mark.parametrize("folder_exists", [True, False])
def test_setup_refuses_hooks_that_a_branch_can_change(
    tmp_path: Path, hooks_path: str, *, refused: bool, folder_exists: bool
) -> None:
    """Git would run the hooks of a pull request as soon as somebody checks it out."""
    setup = (SCRIPTS / "dev-setup.sh").read_text(encoding="utf-8")
    function = setup.split("\nrefuse_hooks_in_work_tree() {", 1)[1].split("\n}\n", 1)[0]
    if folder_exists:
        (tmp_path / ".beads" / "hooks").mkdir(parents=True)
    path = hooks_path.format(repo=tmp_path)
    result = _bash(
        # Set by git while it runs a hook, such as the one that runs these tests.
        "unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE\n"
        f'cd "{tmp_path}"\ngit init -q .\n'
        + (f'git config core.hooksPath "{path}"\n' if path else "")
        + 'error() { echo "$1" >&2; exit 1; }\n'
        + f"refuse_hooks_in_work_tree() {{{function}\n}}\nrefuse_hooks_in_work_tree\n"
    )
    assert (result.returncode, "core.hooksPath" in result.stderr) == (
        (1, True) if refused else (0, False)
    )
