from pathlib import Path

import yaml

from nebuko.engine.lib.default_paths import checkout_root


def _steps() -> dict:
    path = Path(checkout_root()) / "defaults" / "workflows" / "epic.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {step["name"]: step for step in data["steps"]}


def _edge(step: dict, verdict: str):
    for condition in step.get("conditions", []):
        if condition.get("on_result") == verdict:
            return condition.get("next")
    raise AssertionError(f"no on_result: {verdict} edge")


def test_rejected_apply_routes_back_to_sync():
    steps = _steps()
    assert _edge(steps["apply"], "rejected") == "sync"
    assert _edge(steps["apply"], "approved") == "run"


def test_run_is_the_last_step_and_runs_the_tasks_in_process():
    steps = _steps()
    assert steps["run"]["script"]["args"] == ["-m", "nebuko.engine.lib.epic.loop"]
    assert _edge(steps["run"], "approved") is None
    assert _edge(steps["run"], "rejected") is None
    # R7/R8: the out-of-process dispatch step is gone for good.
    assert "dispatch" not in steps


def test_collect_feeds_sync_and_failure_stops_the_run():
    steps = _steps()
    assert steps["collect"]["next"] == "sync"
    assert "collect" in steps["sync"]["inputs"]
    assert _edge(steps["collect"], "rejected") is None


def test_sync_is_not_a_human_gate_in_v1():
    assert "human_gate" not in _steps()["sync"]


def test_epic_task_workflow_has_no_plan_gate():
    path = Path(checkout_root()) / "defaults" / "workflows" / "epic-task.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    steps = {step["name"]: step for step in data["steps"]}
    assert data["name"] == "epic-task"
    assert steps["plan"].get("human_gate") is not True
    assert "review" in steps


def test_epic_task_prompts_carry_the_epic_context_token():
    path = Path(checkout_root()) / "defaults" / "workflows" / "epic-task.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    sites = [
        step["name"]
        for step in data["steps"]
        if "{{ epic_context }}" in (step.get("prompt") or "")
    ]
    assert sites == ["analyze", "plan", "implement", "review"]


def test_epic_task_review_prompt_pins_the_contract_rule():
    path = Path(checkout_root()) / "defaults" / "workflows" / "epic-task.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    steps = {step["name"]: step for step in data["steps"]}
    prompt = steps["review"]["prompt"]
    assert "{{ epic_context }}" in prompt
    assert "### Interface contract (section 5a)" in prompt
    assert "contract deviations: request changes and name the contract item" in prompt
    assert "Differences in internal details that the contract does not cover are not deviations." in prompt
    assert (
        "Escape hatch: request changes only when the code could follow the contract and did not."
        in prompt
    )
    assert (
        "do not request changes: hold for the human (appreciation 'hold', hold_kind 'awaiting_input'), "
        "name the contract item and propose the amendment to section 5a, so dev and review "
        "don't loop on a contract that can't be met."
        in prompt
    )
    assert "Otherwise dev and review loop until the loop guard." not in prompt
    assert "If the epic context has no such section, skip this check." in prompt
    assert "{{ epic_context }}\n\nContract check:" in prompt
    assert "skip this check.\n\nIf `run_tests`" in prompt


def test_epic_task_implement_prompt_builds_against_the_contract():
    path = Path(checkout_root()) / "defaults" / "workflows" / "epic-task.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    steps = {step["name"]: step for step in data["steps"]}
    prompt = steps["implement"]["prompt"]
    assert "{{ epic_context }}" in prompt
    assert (
        "If the epic context above includes an interface contract (section 5a), build against it. "
        "If an item can't be met as written, don't silently deviate; say which item and why in your report."
        in prompt
    )
