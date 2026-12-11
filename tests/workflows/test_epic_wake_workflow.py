"""The wake path of the reusable workflow: per-epic serialisation (#1568 §3).

A wake is a machine ``nebuko-run`` dispatch, never a comment. The wake fields
exist only on the ``repository_dispatch`` / ``workflow_call`` paths, so an
``issue_comment`` run can never select the per-epic concurrency group.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from nebuko.engine.init import personal_template as template

REPO_ROOT = Path(__file__).resolve().parents[2]
REUSABLE_PATH = REPO_ROOT / ".github" / "workflows" / "nebuko-workflow.yaml"
SAFETY_NET_PATH = REPO_ROOT / ".github" / "workflows" / "nebuko-epic-safety-net.yaml"

# The workflow files reach the branch as a human-applied patch (AGENTS.md), so
# these assertions XPASS once the patch lands and never turn CI red before it.
pytestmark = pytest.mark.xfail(
    strict=False, reason="workflow change is delivered as a patch for a human to apply"
)


def _reusable() -> dict:
    # PyYAML reads the bare ``on`` key as a boolean True.
    return yaml.safe_load(REUSABLE_PATH.read_text(encoding="utf-8"))


def test_wake_fields_are_optional_string_inputs() -> None:
    inputs = _reusable()[True]["workflow_call"]["inputs"]

    assert {"wake", "wake_reason", "child_run"} <= set(inputs)
    for name in ("wake", "wake_reason", "child_run"):
        assert inputs[name]["required"] is False
        assert inputs[name]["type"] == "string"
        assert inputs[name]["default"] == ""


def test_the_wake_group_is_serialised_per_epic_and_never_cancelled() -> None:
    concurrency = _reusable()["concurrency"]

    assert concurrency["cancel-in-progress"] is False
    group = concurrency["group"]
    assert "format('-issue-{0}', inputs.issue_number || github.event.client_payload.issue_number)" in group
    # Only the dispatch paths carry the wake fields; a comment payload never does.
    assert "inputs.wake || github.event.client_payload.wake" in group
    assert "github.event.comment" not in group


def test_the_personal_caller_forwards_the_wake_fields() -> None:
    caller = yaml.safe_load(template.render_workflow("a" * 40))
    agent = caller["jobs"]["agent"]

    for name in ("wake", "wake_reason", "child_run"):
        assert agent["with"][name] == "${{ github.event.client_payload.%s }}" % name


def test_the_safety_net_is_opt_in_and_dispatches_the_epic_workflow() -> None:
    doc = yaml.safe_load(SAFETY_NET_PATH.read_text(encoding="utf-8"))

    triggers = doc[True]
    assert "schedule" in triggers
    job = doc["jobs"]["wake"]
    assert "vars.NEBUKO_EPIC_CRON_ENABLED == 'true'" in job["if"]
    run = job["steps"][0]["run"]
    assert '/nebuko run workflow --name epic' in run
    assert "repos/$GITHUB_REPOSITORY/dispatches" in run
    assert 'wake: "epic"' in run
    # It never runs the engine on schedule: Guard 3 refuses a schedule actor.
    assert "nebuko.engine.run" not in run


@pytest.mark.parametrize("workflow", [REUSABLE_PATH, SAFETY_NET_PATH])
def test_the_workflows_parse(workflow: Path) -> None:
    assert isinstance(yaml.safe_load(workflow.read_text(encoding="utf-8")), dict)
