"""Reject an approved plan that lacks a parseable ``<planWorkflow>`` block.

Usage: ``python -m nebuko.engine.lib.plan_orchestration.check_plan [--epic N] [--repo owner/repo]``.

Runs after the human-approved ``plan`` step and before ``scaffold``. A plan
without a valid block exits 1 (verdict ``rejected``), so the workflow routes
back to ``plan`` with the reason instead of letting ``scaffold`` stop on it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from nebuko.engine.lib.epic.target import add_target_args, resolve_target
from nebuko.engine.lib.github_client import get_comment_body
from nebuko.engine.lib.replay import load_state_from_issue
from nebuko.engine.lib.workflow_state.step_output_record import StepOutputRecord

PLAN_STEP = "plan"
BLOCK_PATTERN = re.compile(r"<planWorkflow>\s*(.*?)\s*</planWorkflow>", re.S)


class PlanStep(BaseModel):
    title: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    complexity: Literal["low", "medium", "high"]
    model: Optional[str] = None


class PlanWorkflow(BaseModel):
    issue: int
    steps: list[PlanStep] = Field(min_length=1)


def extract_plan_workflow(comment: str) -> PlanWorkflow:
    """Parse the ``<planWorkflow>`` block of ``comment``.

    Raises ``ValueError`` with the reason when the block is missing, is not JSON,
    or does not match :class:`PlanWorkflow`.
    """
    match = BLOCK_PATTERN.search(comment or "")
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


def read_plan_comment(repo: str, number: int, *, transport: Any = None) -> str:
    """Fetch the body of the ``plan`` step's comment on the issue."""
    state = load_state_from_issue(number, repo, transport=transport)
    context = state.current_context if state is not None else {}
    record = StepOutputRecord.index(context).get(PLAN_STEP)
    if record is None or not record.comment_id:
        raise LookupError(f"no {PLAN_STEP} output is recorded on {repo}#{number}")
    comment = get_comment_body(str(record.comment_id), repo, transport=transport)
    if not comment:
        raise LookupError(f"could not read the {PLAN_STEP} comment {record.comment_id}")
    return comment


def check_plan(repo: str, number: int, *, transport: Any = None) -> PlanWorkflow:
    """Return the approved plan, or raise ``ValueError`` when it is not scaffoldable."""
    return extract_plan_workflow(read_plan_comment(repo, number, transport=transport))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_target_args(parser)
    args = parser.parse_args(argv)
    try:
        repo, number = resolve_target(args)
        plan = check_plan(repo, number)
    except (ValueError, LookupError) as exc:
        print(f"plan-orchestration: plan rejected: {exc}", file=sys.stderr)
        return 1
    print(f"Plan accepted: {len(plan.steps)} step(s) with a valid <planWorkflow> block.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
