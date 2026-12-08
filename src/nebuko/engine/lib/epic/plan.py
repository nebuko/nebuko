"""Approved ``<epicPlan>`` block: the task list ``epic-plan`` materializes as issues.

The plan is the single machine-readable artifact of the ``plan`` step. Parsing is
fail-closed: every problem is collected into one :class:`PlanInvalid`, and nothing
is returned unless the whole plan is valid.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

BLOCK_PATTERN = re.compile(r"<epicPlan>\s*(.*?)\s*</epicPlan>", re.S)
REPO_PATTERN = re.compile(r"^[\w.-]+/[\w.-]+$")
# The id is written into the hidden idempotency marker and read back with \S+,
# so it must not contain whitespace or the marker terminator.
TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")


class PlanTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    # Omitted means the project repo; ``parse_plan`` fills it from ``default_repo``.
    repo: Optional[str] = Field(default=None, min_length=1)
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
    complexity: Literal["low", "medium", "high"] = "medium"


class EpicPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Omitted means the target epic; a given value must match it (``parse_plan``).
    epic: Optional[int] = None
    tasks: list[PlanTask]


class PlanInvalid(ValueError):
    """The ``<epicPlan>`` block is missing or invalid; ``errors`` lists every problem."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def _structure_errors(exc: ValidationError) -> list[str]:
    return [
        f"{'.'.join(str(part) for part in error['loc']) or 'block'}: {error['msg']}"
        for error in exc.errors()
    ]


def _semantic_errors(plan: EpicPlan) -> list[str]:
    errors: list[str] = []
    seen: set[str] = set()
    for task in plan.tasks:
        if not TASK_ID_PATTERN.match(task.id):
            errors.append(f"task {task.id!r}: id must match [A-Za-z0-9_.-]+")
        if task.id in seen:
            errors.append(f"duplicate task id {task.id}")
        seen.add(task.id)
        if task.repo is None:
            errors.append(f"task {task.id}: repo is missing and no project repo is known")
        elif not REPO_PATTERN.match(task.repo):
            errors.append(f"task {task.id}: repo {task.repo!r} is not owner/name")

    ids = {task.id for task in plan.tasks}
    for task in plan.tasks:
        for dep in task.depends_on:
            if dep not in ids:
                errors.append(f"task {task.id}: depends_on unknown id {dep}")
            elif dep == task.id:
                errors.append(f"task {task.id}: depends on itself")

    try:
        topo_order(plan)
    except PlanInvalid as exc:
        errors.extend(exc.errors)
    return errors


def parse_plan(text: str, epic: int | None = None, default_repo: str | None = None) -> EpicPlan:
    """Parse and validate the ``<epicPlan>`` block of ``text``.

    ``epic`` (when given) must equal the plan's ``epic`` number when the plan
    states one. ``default_repo`` fills every task whose ``repo`` is omitted.
    Raises :class:`PlanInvalid` listing every problem found.
    """
    match = BLOCK_PATTERN.search(text or "")
    if match is None:
        raise PlanInvalid(["the plan has no <epicPlan> block"])
    try:
        payload: Any = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise PlanInvalid([f"the <epicPlan> block is not valid JSON: {exc.msg}"]) from exc
    try:
        plan = EpicPlan.model_validate(payload)
    except ValidationError as exc:
        raise PlanInvalid(_structure_errors(exc)) from exc

    if default_repo:
        for task in plan.tasks:
            if task.repo is None:
                task.repo = default_repo
    errors = _semantic_errors(plan)
    if epic is not None and plan.epic is not None and plan.epic != epic:
        errors.append(f"plan epic {plan.epic} does not match epic #{epic}")
    if errors:
        raise PlanInvalid(errors)
    return plan


def plan_digest(text: str) -> Optional[str]:
    """sha256 of the ``<epicPlan>`` block as compact, key-sorted JSON.

    The digest names the machine-readable plan, not the prose around it, so a
    re-plan that rewrites the prose but not the block has the same digest. ``None``
    when the block is absent or is not JSON.
    """
    match = BLOCK_PATTERN.search(text or "")
    if match is None:
        return None
    try:
        payload: Any = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def topo_order(plan: EpicPlan) -> list[PlanTask]:
    """Tasks with dependencies first (Kahn's algorithm, ties keep plan order)."""
    by_id = {task.id: task for task in plan.tasks}
    remaining = {task.id: {dep for dep in task.depends_on if dep in by_id} for task in plan.tasks}
    order: list[PlanTask] = []
    while remaining:
        ready = list(
            dict.fromkeys(task.id for task in plan.tasks if task.id in remaining and not remaining[task.id])
        )
        if not ready:
            cyclic = sorted(remaining)
            raise PlanInvalid([f"dependency cycle among tasks: {', '.join(cyclic)}"])
        for task_id in ready:
            order.append(by_id[task_id])
            del remaining[task_id]
        for deps in remaining.values():
            deps.difference_update(ready)
    return order


def validate_epic_plan(text: str) -> list[str]:
    """Return the validation errors of ``text`` (empty when the plan is valid)."""
    try:
        parse_plan(text)
    except PlanInvalid as exc:
        return exc.errors
    return []
