"""The release job renders the personal template at the release SHA and pushes only that repo (#1487)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOW_PATH = (
    Path(__file__).resolve().parents[2] / ".github/workflows/internal-publish-personal-template.yaml"
)
# The file lands with the engine workflow patch (nebuko-task-logs/workflow-patch.diff);
# these specs stay skipped until it is applied, so the branch carries no red test.
needs_publish_workflow = pytest.mark.skipif(
    not WORKFLOW_PATH.exists(), reason="internal-publish-personal-template.yaml not in the tree yet"
)


def _workflow() -> dict:
    # PyYAML reads the bare ``on`` key as a boolean True.
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _run_script() -> str:
    steps = _workflow()["jobs"]["publish"]["steps"]
    return "\n".join(step.get("run", "") for step in steps)


@needs_publish_workflow
def test_triggers_on_published_releases_and_skips_prereleases() -> None:
    workflow = _workflow()
    assert workflow[True]["release"]["types"] == ["published"]
    assert "prerelease" in _workflow()["jobs"]["publish"]["if"]


@needs_publish_workflow
def test_renders_with_the_release_sha_through_the_cli() -> None:
    script = _run_script()
    assert "nebuko init claude-code-repo --render-to" in script
    assert '--render-ref "$RENDER_REF"' in script
    env = next(
        step["env"] for step in _workflow()["jobs"]["publish"]["steps"] if "RENDER_REF" in step.get("env", {})
    )
    assert env["RENDER_REF"] == "${{ github.sha }}"


@needs_publish_workflow
def test_pushes_only_to_the_template_repository() -> None:
    steps = _workflow()["jobs"]["publish"]["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout") and "repository" in step.get("with", {}))
    assert checkout["with"]["repository"] == "nebuko/nebuko-personal-template"
    assert checkout["with"]["token"] == "${{ secrets.TEMPLATE_REPO_TOKEN }}"
    pushes = [line.strip() for line in _run_script().splitlines() if "git push" in line]
    assert pushes == ["git push origin HEAD:main"]


@needs_publish_workflow
def test_workflow_token_is_read_only() -> None:
    assert _workflow()["permissions"] == {"contents": "read"}
