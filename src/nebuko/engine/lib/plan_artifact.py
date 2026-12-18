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

from nebuko.engine.lib.epic.architecture_doc import (
    missing_edges,
    resolve_architecture_path,
    validate_architecture_doc,
)
from nebuko.engine.lib.epic.plan import PlanInvalid, parse_plan
from nebuko.engine.lib.run_context import RunContext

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


def validate_plan_workflow(body: str, ctx: RunContext | None = None) -> None:
    """Field validator: raise ``ValueError`` unless ``body`` holds a valid block.

    With a run context, the block's ``issue`` must be the target issue.
    """
    plan = extract_plan_workflow(body)
    if ctx is not None and ctx.target_number is not None and plan.issue != ctx.target_number:
        raise ValueError(
            f"the <planWorkflow> issue {plan.issue} does not match issue #{ctx.target_number}"
        )


def validate_epic_plan(body: str, ctx: RunContext | None = None) -> None:
    """Field validator: refuse an invalid ``<epicPlan>`` block at finalize, before the gate.

    With a run context the plan's ``epic`` must be the target epic, a task's
    omitted ``repo`` defaults to the project repo, and no task may name the
    personal lane's runner repo. With a target epic whose ``architecture.md`` exists, every
    ``depends_on`` pair must have an ``A→B:`` line in its section 5a.
    """
    target_repo = ctx.target_repo if ctx is not None else ""
    target_number = ctx.target_number if ctx is not None else None
    try:
        plan = parse_plan(body, epic=target_number, default_repo=target_repo or None)
    except PlanInvalid as exc:
        raise ValueError("; ".join(exc.errors)) from exc
    if ctx is not None and ctx.runner_repo:
        runner = ctx.runner_repo.lower()
        errors = [
            f"task {task.id}: repo {task.repo} is the personal runner repo, never a task repo; "
            f"use the project repo {ctx.target_repo}"
            for task in plan.tasks
            if task.repo and task.repo.lower() == runner
        ]
        if errors:
            raise ValueError("; ".join(errors))
    try:
        path = resolve_architecture_path(ctx)
    except ValueError:
        path = None  # validate_architecture_doc reports an unresolvable path
    if path is not None and path.is_file():
        missing = missing_edges(path.read_text(encoding="utf-8"), plan)
        if missing:
            raise ValueError("section 5a is missing interfaces for: " + ", ".join(missing))


#: Validators an ``OutputField`` may name (``validator: <key>``).
FIELD_VALIDATORS: dict[str, Callable[[str, RunContext | None], None]] = {
    "plan_workflow": validate_plan_workflow,
    "epic_plan": validate_epic_plan,
    "epic_architecture_doc": validate_architecture_doc,
}
