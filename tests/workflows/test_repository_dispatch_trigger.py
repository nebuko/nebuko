"""The reusable workflow runs for a repository_dispatch caller (ADR-0017 Lane D, #1099).

``run-task`` must accept the caller's ``nebuko-run`` dispatch, and the caller
template must forward the org-repo fields. The org token travels through
``secrets:`` only (ADR-0008), never ``with:``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from nebuko.engine.init import claude_code_repo as ccr

REUSABLE_PATH = Path(__file__).resolve().parents[2] / ".github/workflows/nebuko-workflow.yaml"
SHA = "a" * 40
CREDENTIAL = re.compile(r"(^|_)(pat|token)(_|$)", re.IGNORECASE)


def _reusable() -> dict:
    # PyYAML reads the bare ``on`` key as a boolean True.
    return yaml.safe_load(REUSABLE_PATH.read_text(encoding="utf-8"))


def test_run_task_condition_accepts_nebuko_run_dispatch() -> None:
    condition = _reusable()["jobs"]["run-task"]["if"]

    assert "github.event_name == 'repository_dispatch'" in condition
    assert "github.event.action == 'nebuko-run'" in condition


def test_org_repo_and_issue_are_non_secret_inputs() -> None:
    inputs = _reusable()[True]["workflow_call"]["inputs"]

    assert {"org_repo", "issue_number"} <= set(inputs)
    assert not any(CREDENTIAL.search(name) for name in inputs)


def test_gh_pat_is_a_declared_secret() -> None:
    secrets = _reusable()[True]["workflow_call"]["secrets"]

    assert "GH_PAT" in secrets


def test_caller_forwards_org_fields_and_maps_token_to_secret() -> None:
    caller = yaml.safe_load(ccr.render_workflow(SHA))
    agent = caller["jobs"]["agent"]

    assert {"prompt_body", "org_repo", "issue_number"} <= set(agent["with"])
    # step is read by the engine from the event payload (Trigger.step); forwarding it
    # through with: would require the reusable workflow to declare a step input.
    assert "step" not in agent["with"]
    # The payload's agent_config never reaches AGENT_CONFIG_PATH (a path read before
    # the name allowlist); the engine selects it by name from the event payload.
    assert agent["with"]["agent_config_path"] == "agent-config-anthropic.yaml"
    assert agent["secrets"]["GH_PAT"] == "${{ github.event.client_payload.gh_token }}"
    # The broker's credentials list is a secret, never an input, so it is masked.
    assert agent["secrets"]["NEBUKO_CREDENTIALS"] == (
        "${{ toJSON(github.event.client_payload.credentials) }}"
    )
    assert not any(CREDENTIAL.search(key) for key in agent["with"])


def _run_task_steps() -> list[dict]:
    return _reusable()["jobs"]["run-task"]["steps"]


def _step(name: str) -> dict:
    return next(step for step in _run_task_steps() if step.get("name") == name)


# The workflow change reaches the branch as nebuko-task-logs/workflow-patch.diff,
# so these pin the patched file: xfail(strict=False) until a human applies it.
PATCH_PENDING = pytest.mark.xfail(
    strict=False, reason="nebuko-workflow.yaml change ships as workflow-patch.diff"
)


@PATCH_PENDING
def test_reusable_declares_optional_credentials_secret() -> None:
    secrets = _reusable()[True]["workflow_call"]["secrets"]

    assert secrets["NEBUKO_CREDENTIALS"]["required"] is False


@PATCH_PENDING
def test_caller_pat_step_writes_credential_map_before_git_config() -> None:
    names = [step.get("name") for step in _run_task_steps()]
    run = _step("Use caller-provided GH_PAT")["run"]

    assert "umask 077" in run
    assert "nebuko-credentials.json" in run
    assert "jq -e 'type == \"array\" and length > 0'" in run
    assert "::add-mask::$CRED_TOKEN" in run
    assert "NEBUKO_CREDENTIAL_MAP_FILE" in run
    assert names.index("Use caller-provided GH_PAT") < names.index("Sync locked dependencies")


@PATCH_PENDING
def test_broker_request_carries_access_repos_only_when_set() -> None:
    run = _step("Acquire GitHub token (OIDC broker)")["run"]

    assert "contents/.nebuko/nebuko.yaml" in run
    assert "application/vnd.github.raw" in run
    assert '{extra_repos: .}' in run
    assert 'BROKER_BODY_ARGS=()' in run
    assert "--data-binary" in run


def test_agent_metrics_job_does_not_request_extra_repos() -> None:
    metrics = yaml.safe_load(REUSABLE_PATH.read_text(encoding="utf-8"))["jobs"]["agent-metrics"]
    text = yaml.safe_dump(metrics)

    assert "extra_repos" not in text
    assert "NEBUKO_CREDENTIALS" not in text
