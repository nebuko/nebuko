import json
from pathlib import Path

import pytest
import yaml

from nebuko.engine.lib.default_paths import checkout_root
from nebuko.engine.lib.plan_artifact import validate_epic_plan


def _definition() -> dict:
    path = Path(checkout_root()) / "defaults" / "workflows" / "epic-plan.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _steps() -> dict:
    return {step["name"]: step for step in _definition()["steps"]}


def _edge(step: dict, verdict: str):
    for condition in step.get("conditions", []):
        if condition.get("on_result") == verdict:
            return condition.get("next")
    raise AssertionError(f"no on_result: {verdict} edge")


def test_order_is_analyze_context_plan_create_issues_init_dashboard():
    steps = _steps()
    assert steps["analyze"]["next"] == "context"
    assert steps["context"]["next"] == "plan"
    assert _edge(steps["plan"], "approved") == "create_issues"
    assert _edge(steps["create_issues"], "approved") == "init_dashboard"
    assert _edge(steps["init_dashboard"], "approved") is None


def test_plan_is_the_only_human_gate():
    steps = _steps()
    assert steps["plan"]["human_gate"] is True
    assert all("human_gate" not in step for name, step in steps.items() if name != "plan")


def test_rejection_routes_back_to_plan_from_every_gate_and_script():
    steps = _steps()
    assert _edge(steps["plan"], "rejected") == "plan"
    assert _edge(steps["create_issues"], "rejected") == "plan"
    assert _edge(steps["init_dashboard"], "rejected") == "plan"


def test_plan_declares_the_plan_and_epic_plan_fields():
    fields = {field["name"]: field for field in _steps()["plan"]["output"]["fields"]}
    assert fields["plan"]["heading"] == "Planning artifact"
    assert fields["epic_plan"]["validator"] == "epic_plan"


def test_plan_field_is_gated_on_the_architecture_document():
    fields = {field["name"]: field for field in _steps()["plan"]["output"]["fields"]}
    assert fields["plan"]["validator"] == "epic_architecture_doc"
    assert "architecture" not in fields


def test_plan_prompt_writes_only_architecture_md_through_write_epic_doc():
    prompt = _steps()["plan"]["prompt"]
    assert "write_epic_doc" in prompt
    assert '"architecture.md"' in prompt
    assert "13" in prompt
    assert "Write no other file" in prompt
    assert "do not write a link" in prompt.lower()


def test_architect_role_prompt_stays_workflow_neutral():
    role = (Path(checkout_root()) / "defaults" / "prompts" / "architect.md").read_text(encoding="utf-8")
    assert "write_epic_doc" not in role
    assert "architecture.md" not in role


@pytest.mark.parametrize("name, module", [
    ("create_issues", "nebuko.engine.lib.epic.create_issues"),
    ("init_dashboard", "nebuko.engine.lib.epic.init_dashboard"),
])
def test_script_steps_run_their_module(name, module):
    script = _steps()[name]["script"]
    assert script["command"] == "python"
    assert script["args"] == ["-m", module]


def test_epic_plan_validator_accepts_a_valid_block_and_refuses_a_cycle():
    def block(tasks):
        return "<epicPlan>\n" + json.dumps({"epic": 7, "tasks": tasks}) + "\n</epicPlan>"

    task = {"id": "T1", "repo": "owner/repo", "title": "t", "body": "b"}
    validate_epic_plan(block([task]))

    cyclic = [
        {**task, "id": "T1", "depends_on": ["T2"]},
        {**task, "id": "T2", "depends_on": ["T1"]},
    ]
    with pytest.raises(ValueError, match="cycle"):
        validate_epic_plan(block(cyclic))


def test_plan_step_is_pinned_to_the_high_tier():
    assert _steps()["plan"]["complexity"] == "high"


def test_plan_prompt_states_the_edge_and_section_eight_rules():
    prompt = _steps()["plan"]["prompt"]
    assert "`A→B:`" in prompt
    assert "T4→T5:" in prompt
    assert "T2→T5:" in prompt
    for heading in ("### Secrets", "### Network and external services", "### Cost and limits", "### Failure modes"):
        assert heading in prompt


def test_plan_step_declares_write_epic_doc_as_a_step_tool():
    assert _steps()["plan"]["tools"] == ["write_epic_doc"]


def test_architect_without_write_epic_doc_can_write_architecture_md():
    """The resolved plan step adds write_epic_doc to an architect whose agent config lacks it (issue #1630)."""
    from nebuko.engine.lib.agent_script.sub_domains.tool_resolution.tool_resolution import (
        resolve_toolset,
    )
    from nebuko.engine.lib.resolve_workflow import resolve_workflow_step
    from nebuko.engine.step_tools import merge_tools, parse_step_tools

    workflows_dir = Path(checkout_root()) / "defaults" / "workflows"
    resolved = resolve_workflow_step(
        task="architect",
        workflow_name="epic-plan",
        step_name="plan",
        branch_key="",
        workflows_dir=str(workflows_dir),
        prompt_base="/tmp/prompts",
    )
    assert resolved["SKIP_AGENT"] == "false"
    assert resolved["WORKFLOW_STEP"] == "plan"

    agent_tools = ["terminal", "read", "edit", "write", "think", "finish"]
    assert "write_epic_doc" not in agent_tools
    tools = merge_tools(agent_tools, parse_step_tools(resolved["STEP_TOOLS"]))
    names = [tool.name for tool in resolve_toolset(tools, "architect").sdk_tools]
    assert "write_epic_doc" in names
