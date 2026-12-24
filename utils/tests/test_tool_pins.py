"""CI runs the hooks on main, so what they install must not change without a commit."""

import re
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings


ROOT = Path(settings.BASE_DIR)


def _hook_repos() -> list[dict[str, Any]]:
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    return [repo for repo in config["repos"] if repo["repo"] != "local"]


def test_hooks_and_their_plugins_are_pinned() -> None:
    """The owner of a repository can move a tag, and no version means the newest one."""
    repos = _hook_repos()
    hooks = [hook for repo in repos for hook in repo["hooks"]]
    plugins = [plugin for hook in hooks for plugin in hook.get("additional_dependencies", [])]

    assert [repo["rev"] for repo in repos if not re.fullmatch("[0-9a-f]{40}", repo["rev"])] == []
    assert plugins
    assert [plugin for plugin in plugins if "==" not in plugin] == []


def test_every_workflow_uses_the_uv_of_the_docker_image() -> None:
    """The setup action installs the newest uv unless it gets a version."""
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    pinned = re.search(r"astral-sh/uv:([\d.]+)@", dockerfile)
    assert pinned
    workflows = [path.read_text(encoding="utf-8") for path in ROOT.glob(".github/workflows/*.yml")]
    actions = sum(text.count("uses: astral-sh/setup-uv@") for text in workflows)
    versions = [
        version for text in workflows for version in re.findall(r'version: "([\d.]+)"', text)
    ]

    assert actions
    assert versions == [pinned[1]] * actions


def test_a_release_takes_no_layers_from_the_shared_cache() -> None:
    """Every job on main can write to that cache, also the ones that run third-party tools."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    assert "--set '*.cache" not in str(workflow["jobs"]["build"])
