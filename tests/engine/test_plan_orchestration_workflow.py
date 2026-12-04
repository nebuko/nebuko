"""Shipped-config regression guards for plan-orchestration (issue #784).

The failure this pins: ``plan-orchestration`` promised a human approval gate at
its ``plan`` step and a "materialize the plan only" ``scaffold`` step, but the
control-flow definition carried neither, so execution ran with no plan artifact
and no review. These tests assert the shipped YAML keeps both structural.
"""

from __future__ import annotations

import re
from pathlib import Path

from nebuko.engine.lib.config import load_workflow

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / "defaults" / "workflows"


def _steps(workflow_name: str) -> dict:
    definition = load_workflow(str(WORKFLOWS / workflow_name))
    return {step.name: step for step in definition.steps}


class TestPlanOrchestrationGate:
    def test_plan_step_is_a_human_gate(self):
        assert _steps("plan-orchestration.yaml")["plan"].human_gate is True

    def test_spec_driven_gates_remain_intact(self):
        assert _steps("spec-driven.yaml")["spec"].human_gate is True
        assert _steps("spec-driven-impl.yaml")["stub_approval"].human_gate is True


class TestPlanWorkflowBlockContract:
    def test_plan_step_injects_plan_orchestration_skill(self):
        skill = _steps("plan-orchestration.yaml")["plan"].skill
        assert [(spec.mode, spec.names) for spec in skill] == [
            ("inject", ["plan-orchestration"])
        ]

    def test_architect_analysis_step_does_not_inject_the_plan_skill(self):
        skill = _steps("plan-orchestration.yaml")["architect"].skill
        assert all("plan-orchestration" not in spec.names for spec in skill)

    def test_plan_output_declares_plan_workflow_section(self):
        fields = {f.name for f in _steps("plan-orchestration.yaml")["plan"].output.fields}
        assert {"plan", "plan_workflow"} <= fields

    def test_plan_orchestration_skill_has_a_description(self):
        skill_text = (REPO_ROOT / "defaults" / "skills" / "plan-orchestration.md").read_text()
        front_matter = skill_text.split("---", 2)[1]
        assert re.search(r'^description:\s*"[^"]+\S', front_matter, re.MULTILINE)


class TestScaffoldScopeContract:
    def test_scaffold_replaces_the_role_prompt(self):
        scaffold = _steps("plan-orchestration.yaml")["scaffold"]
        assert scaffold.prompt_replace is True
        assert scaffold.prompt and scaffold.prompt.strip()

    def test_scaffold_no_longer_carries_implementation_flow(self):
        scaffold = _steps("plan-orchestration.yaml")["scaffold"]
        assert scaffold.skill is None
        assert scaffold.next == "scaffold_review"

    def test_scaffold_review_loops_back_to_scaffold_on_rejection(self):
        review = _steps("plan-orchestration.yaml")["scaffold_review"]
        routes = {condition.on_result: condition.next for condition in review.conditions}
        assert routes == {"approved": "sub_impl", "rejected": "scaffold"}


class TestPlanCheckGate:
    def test_approved_plan_is_checked_before_scaffold(self):
        plan = _steps("plan-orchestration.yaml")["plan"]
        routes = {condition.on_result: condition.next for condition in plan.conditions}
        assert routes == {"approved": "plan_check", "rejected": "plan"}

    def test_plan_check_is_a_fail_closed_script_gate(self):
        check = _steps("plan-orchestration.yaml")["plan_check"]
        assert check.script is not None
        assert "nebuko.engine.lib.plan_orchestration.check_plan" in check.script.args
        routes = {condition.on_result: condition.next for condition in check.conditions}
        assert routes == {"approved": "scaffold", "rejected": "plan"}

    def test_plan_never_routes_straight_to_scaffold(self):
        plan = _steps("plan-orchestration.yaml")["plan"]
        assert all(condition.next != "scaffold" for condition in plan.conditions)

    def test_scaffold_prompt_does_not_inline_the_plan_twice(self):
        prompt = _steps("plan-orchestration.yaml")["scaffold"].prompt
        assert "{{ plan.plan_workflow }}" not in prompt
