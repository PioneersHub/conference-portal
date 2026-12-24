"""Git hooks in the work tree run as soon as somebody checks out the branch."""

import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("path", [".beads/hooks"])
def test_hooks_are_not_tracked(path: str) -> None:
    """They run on the machine of whoever checks out the branch."""
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    tracked = subprocess.run(  # noqa: S603
        ["git", "ls-files", path],  # noqa: S607
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    assert tracked.stdout == b""
