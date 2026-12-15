"""A merged child PR wakes its epic, engine-side (issue #1585, R3).

The workflow is delivered as a ``workflow-patch.diff`` when the agent token has
no ``workflow`` scope (AGENTS.md), so it may be absent until a human applies the
patch; the test then has nothing to check yet.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_YAML = REPO_ROOT / ".github" / "workflows" / "nebuko-epic-merge-wake.yaml"

pytestmark = pytest.mark.skipif(
    not WORKFLOW_YAML.exists(),
    reason="nebuko-epic-merge-wake.yaml is delivered as a workflow patch",
)


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW_YAML.read_text(encoding="utf-8"))


def test_it_runs_when_a_pull_request_closes(workflow):
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["pull_request"]["types"] == ["closed"]


def test_it_only_wakes_on_a_merge(workflow):
    (job,) = workflow["jobs"].values()
    assert job["if"] == "github.event.pull_request.merged == true"


def test_it_runs_the_wake_module_with_the_merged_pr(workflow):
    (job,) = workflow["jobs"].values()
    script = " ".join(step.get("run", "") for step in job["steps"])
    assert "nebuko.engine.lib.epic.wake" in script
    assert "github.event.pull_request.number" in script
