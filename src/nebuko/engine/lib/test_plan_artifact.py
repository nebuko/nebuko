"""Tests for the typed plan artifact (issue #1544)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from nebuko.engine.lib.config import OutputField
from nebuko.engine.lib.plan_artifact import (
    FIELD_VALIDATORS,
    extract_plan_workflow,
    validate_plan_workflow,
)

VALID = (
    "## Plan workflow\n"
    '<planWorkflow>\n{"issue": 7, "steps": [{"title": "A", "instructions": "do a", '
    '"complexity": "medium", "model": null}]}\n</planWorkflow>\n'
)


def test_valid_block_is_parsed():
    plan = extract_plan_workflow(VALID)
    assert plan.issue == 7
    assert [step.title for step in plan.steps] == ["A"]


@pytest.mark.parametrize(
    "text, reason",
    [
        ("## Planning artifact\nno block here", "no <planWorkflow> block"),
        ("<planWorkflow>\n{not json}\n</planWorkflow>", "not valid JSON"),
        ('<planWorkflow>{"issue": 7, "steps": []}</planWorkflow>', "steps"),
        (
            '<planWorkflow>{"issue": 7, "steps": [{"title": "A", "instructions": "x", '
            '"complexity": "huge"}]}</planWorkflow>',
            "complexity",
        ),
        (
            '<planWorkflow>{"issue": 7, "steps": [{"title": "", "instructions": "x", '
            '"complexity": "low"}]}</planWorkflow>',
            "title",
        ),
    ],
)
def test_unparseable_plan_is_rejected_with_reason(text, reason):
    with pytest.raises(ValueError, match=reason):
        extract_plan_workflow(text)


def test_field_validator_accepts_a_valid_block():
    assert validate_plan_workflow(VALID) is None


def test_plan_workflow_validator_is_registered():
    assert FIELD_VALIDATORS["plan_workflow"] is validate_plan_workflow


def test_output_field_rejects_an_unknown_validator():
    with pytest.raises(ValidationError, match="unknown validator 'nope'"):
        OutputField(name="plan_workflow", validator="nope")


EPIC_PLAN = (
    "Prose.\n<epicPlan>\n{epic_json}\n</epicPlan>\n"
)


def _epic_plan(payload: dict) -> str:
    import json

    return EPIC_PLAN.format(epic_json=json.dumps(payload))


def _task(task_id: str = "T1", **extra) -> dict:
    return {"id": task_id, "title": f"Title {task_id}", "body": "Body", "depends_on": [], **extra}


def _ctx(number: int | None = 1558, runner: str | None = "olivier-norture/nebuko-personal"):
    from nebuko.engine.lib.run_context import RunContext

    return RunContext(target_repo="nebuko/nebuko", target_number=number, runner_repo=runner)


class TestValidatorsWithRunContext:
    def test_epic_plan_refuses_a_wrong_epic_naming_both_numbers(self):
        from nebuko.engine.lib.plan_artifact import validate_epic_plan

        with pytest.raises(ValueError, match="1550.*1558|1558.*1550"):
            validate_epic_plan(_epic_plan({"epic": 1550, "tasks": [_task(repo="nebuko/nebuko")]}), _ctx())

    def test_epic_plan_without_epic_and_repo_is_valid_for_the_target(self):
        from nebuko.engine.lib.plan_artifact import validate_epic_plan

        validate_epic_plan(_epic_plan({"tasks": [_task()]}), _ctx())

    def test_epic_plan_refuses_a_task_on_the_runner_repo(self):
        from nebuko.engine.lib.plan_artifact import validate_epic_plan

        body = _epic_plan({"epic": 1558, "tasks": [_task(repo="olivier-norture/nebuko-personal")]})
        with pytest.raises(ValueError, match="personal runner repo"):
            validate_epic_plan(body, _ctx())

    def test_epic_plan_without_context_skips_the_run_checks(self):
        from nebuko.engine.lib.plan_artifact import validate_epic_plan

        validate_epic_plan(_epic_plan({"epic": 1550, "tasks": [_task(repo="olivier-norture/nebuko-personal")]}))

    def test_epic_plan_task_without_repo_is_refused_when_no_project_repo_is_known(self):
        from nebuko.engine.lib.plan_artifact import validate_epic_plan

        with pytest.raises(ValueError, match="repo is missing"):
            validate_epic_plan(_epic_plan({"tasks": [_task()]}))

    def test_plan_workflow_refuses_a_wrong_issue(self):
        with pytest.raises(ValueError, match="issue 7 does not match issue #1558"):
            validate_plan_workflow(VALID, _ctx())

    def test_plan_workflow_accepts_the_target_issue(self):
        validate_plan_workflow(VALID.replace('"issue": 7', '"issue": 1558'), _ctx())

    def test_field_validators_take_the_context(self):
        FIELD_VALIDATORS["plan_workflow"](VALID, None)
        with pytest.raises(ValueError):
            FIELD_VALIDATORS["plan_workflow"](VALID, _ctx())
