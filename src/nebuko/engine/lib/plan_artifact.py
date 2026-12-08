"""Typed plan artifact: the ``<planWorkflow>`` block of an approved plan (issue #1544).

The ``plan`` step's ``plan_workflow`` output section carries this block. An
``OutputField`` names a validator from :data:`FIELD_VALIDATORS`, and the finalize
gate runs it on the harvested section, so a malformed plan is refused in the same
turn, before the human gate.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from nebuko.engine.lib.epic.plan import PlanInvalid, parse_plan

BLOCK_PATTERN = re.compile(r"<planWorkflow>\s*(.*?)\s*</planWorkflow>", re.S)


class PlanStep(BaseModel):
    title: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    complexity: Literal["low", "medium", "high"]
    model: Optional[str] = None


class PlanWorkflow(BaseModel):
    issue: int
    steps: list[PlanStep] = Field(min_length=1)


def extract_plan_workflow(text: str) -> PlanWorkflow:
    """Parse the ``<planWorkflow>`` block of ``text``.

    Raises ``ValueError`` with the reason when the block is missing, is not JSON,
    or does not match :class:`PlanWorkflow`.
    """
    match = BLOCK_PATTERN.search(text or "")
    if match is None:
        raise ValueError("the plan has no <planWorkflow> block")
    try:
        payload: Any = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"the <planWorkflow> block is not valid JSON: {exc.msg}") from exc
    try:
        return PlanWorkflow.model_validate(payload)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(part) for part in error['loc']) or 'block'}: {error['msg']}"
            for error in exc.errors()[:5]
        ]
        raise ValueError("the <planWorkflow> block is invalid: " + "; ".join(problems)) from exc


def validate_plan_workflow(body: str) -> None:
    """Field validator: raise ``ValueError`` unless ``body`` holds a valid block."""
    extract_plan_workflow(body)


def validate_epic_plan(body: str) -> None:
    """Field validator: refuse a plan with an invalid ``<epicPlan>`` block at finalize."""
    try:
        parse_plan(body)
    except PlanInvalid as exc:
        raise ValueError("; ".join(exc.errors)) from exc


#: Validators an ``OutputField`` may name (``validator: <key>``).
FIELD_VALIDATORS: dict[str, Callable[[str], None]] = {
    "plan_workflow": validate_plan_workflow,
    "epic_plan": validate_epic_plan,
}
