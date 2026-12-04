"""Tests for the plan_check gate (issue #1544)."""

from __future__ import annotations

import pytest

from nebuko.engine.lib.plan_orchestration.check_plan import extract_plan_workflow

VALID = (
    "## Planning artifact\n...\n## Plan workflow\n"
    '<planWorkflow>\n{"issue": 7, "steps": [{"title": "A", "instructions": "do a", '
    '"complexity": "medium", "model": null}]}\n</planWorkflow>\n'
)


def test_valid_block_is_parsed():
    plan = extract_plan_workflow(VALID)
    assert plan.issue == 7
    assert [step.title for step in plan.steps] == ["A"]


@pytest.mark.parametrize(
    "comment, reason",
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
def test_unparseable_plan_is_rejected_with_reason(comment, reason):
    with pytest.raises(ValueError, match=reason):
        extract_plan_workflow(comment)
