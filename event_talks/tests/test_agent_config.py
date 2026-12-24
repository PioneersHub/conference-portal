"""Coding agents start programs from files in this repository, so a pull request could add some."""

import json
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("path", [".claude/settings.local.json", ".beads/hooks"])
def test_personal_settings_and_hooks_are_not_tracked(path: str) -> None:
    """Both take effect on the machine of whoever checks out the branch."""
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    tracked = subprocess.run(  # noqa: S603
        ["git", "ls-files", path],  # noqa: S607
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    assert tracked.stdout == b""


def test_shared_settings_approve_no_server_in_advance() -> None:
    """Everybody decides on their own machine which helper programs may start."""
    shared = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert not {"enableAllProjectMcpServers", "enabledMcpjsonServers"} & shared.keys()


def test_mcp_images_are_pinned_by_digest() -> None:
    """They get the SonarQube token, and the owner of an image can move its tag."""
    servers = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    images = [
        server["args"][-1] for server in servers.values() if server.get("command") == "docker"
    ]
    assert images
    assert [image for image in images if "@sha256:" not in image] == []
