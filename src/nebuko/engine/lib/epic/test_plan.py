"""Tests for the epic-plan ``<epicPlan>`` parser and its finalize validator."""

from __future__ import annotations

import json

import pytest

from nebuko.engine.lib.epic.plan import (
    BLOCK_PATTERN,
    EpicPlan,
    PlanInvalid,
    parse_plan,
    plan_digest,
    topo_order,
    validate_epic_plan,
)
from nebuko.engine.lib.plan_artifact import FIELD_VALIDATORS


def _task(task_id, **overrides):
    task = {
        "id": task_id,
        "repo": "owner/repo",
        "title": f"Title {task_id}",
        "body": f"Body {task_id}",
        "depends_on": [],
        "complexity": "medium",
    }
    task.update(overrides)
    return task


def _text(tasks, epic=7):
    payload = {"epic": epic, "tasks": tasks}
    return f"## Plan\n<epicPlan>\n{json.dumps(payload)}\n</epicPlan>\n"


VALID = _text(
    [
        _task("T1"),
        _task("T2", depends_on=["T1"]),
        _task("T3", repo="other/repo", depends_on=["T1", "T2"]),
    ]
)


def test_epic_plan_collapsed_in_details_still_parses():
    text = (
        "Architecture prose.\n\n<details>\n<summary>Epic plan: machine-readable JSON (1 task)</summary>\n\n"
        '<epicPlan>{"tasks": [{"id": "T1", "repo": "owner/repo", "title": "t", "body": "b"}]}</epicPlan>'
        "\n\n</details>"
    )
    assert BLOCK_PATTERN.search(text) is not None
    assert parse_plan(text).tasks[0].id == "T1"
    assert plan_digest(text) is not None


def test_valid_plan_is_parsed():
    plan = parse_plan(VALID, epic=7)
    assert isinstance(plan, EpicPlan)
    assert [task.id for task in plan.tasks] == ["T1", "T2", "T3"]
    assert plan.tasks[1].depends_on == ["T1"]


def test_topo_order_puts_dependencies_first():
    text = _text([_task("T2", depends_on=["T1"]), _task("T1")])
    assert [task.id for task in topo_order(parse_plan(text))] == ["T1", "T2"]


@pytest.mark.parametrize(
    "text, fragment",
    [
        (_text([_task("T1"), _task("T1")]), "duplicate task id T1"),
        (_text([_task("T1", depends_on=["T9"])]), "depends_on unknown id T9"),
        (
            _text([_task("T1", depends_on=["T2"]), _task("T2", depends_on=["T1"])]),
            "dependency cycle",
        ),
        (_text([_task("T1", depends_on=["T1"])]), "depends on itself"),
        (_text([_task("T1", title="")]), "tasks.0.title"),
        (_text([{"id": "T1", "repo": "owner/repo", "body": "b"}]), "tasks.0.title"),
        (_text([_task("T1", repo="not-a-repo")]), "is not owner/name"),
        (_text([_task("T1", complexity="huge")]), "tasks.0.complexity"),
        (_text([_task("T1", extra=1)]), "tasks.0.extra"),
        (_text([_task("T 1")]), "id must match"),
        (_text([_task("T1-->x")]), "id must match"),
        ("## Plan\n no block here", "has no <epicPlan> block"),
        ("<epicPlan>\n{not json}\n</epicPlan>", "not valid JSON"),
    ],
)
def test_invalid_plan_collects_error(text, fragment):
    with pytest.raises(PlanInvalid) as excinfo:
        parse_plan(text)
    assert any(fragment in error for error in excinfo.value.errors)


def test_all_errors_are_collected_together():
    text = _text([_task("T1"), _task("T1", depends_on=["T9"])])
    errors = validate_epic_plan(text)
    assert any("duplicate" in error for error in errors)
    assert any("unknown id T9" in error for error in errors)


def test_epic_number_must_match():
    with pytest.raises(PlanInvalid) as excinfo:
        parse_plan(VALID, epic=8)
    assert "does not match epic #8" in excinfo.value.errors[0]


def test_validate_epic_plan_returns_empty_for_valid_plan():
    assert validate_epic_plan(VALID) == []


def test_epic_plan_field_validator_raises_value_error():
    validator = FIELD_VALIDATORS["epic_plan"]
    validator(VALID)
    with pytest.raises(ValueError, match="duplicate task id T1"):
        validator(_text([_task("T1"), _task("T1")]))
