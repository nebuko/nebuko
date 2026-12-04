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
