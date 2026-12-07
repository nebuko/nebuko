"""Dashboard operations proposed by the PO and the rules that gate them.

The agent never edits the table. It emits a list of ops; ``OpApplier`` checks
every op against the current state and either applies the whole list or
rejects it with one message per failing op.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from nebuko.engine.lib.epic.state import EpicState, EpicTask, TaskState

_FENCE_RE = re.compile(r"^```[A-Za-z]*\n(.*)\n```$", re.S)


class OpRejected(Exception):
    """The op list breaks at least one rule; ``errors`` lists every failure."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class _Op(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddOp(_Op):
    op: Literal["add"]
    id: str = Field(min_length=1)
    ref: str = Field(min_length=1)
    title: str = Field(min_length=1)
    state: TaskState = "todo"
    evidence: str | None = None
    next: str | None = None
    depends_on: list[str] = Field(default_factory=list)


class SetOp(_Op):
    op: Literal["set"]
    id: str = Field(min_length=1)
    state: TaskState | None = None
    evidence: str | None = None
    next: str | None = None


class NoteOp(_Op):
    op: Literal["note"]
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)


class DropOp(_Op):
    op: Literal["drop"]
    id: str = Field(min_length=1)
    reason: str = Field(min_length=1)


Op = Annotated[Union[AddOp, SetOp, NoteOp, DropOp], Field(discriminator="op")]

_OPS_ADAPTER: TypeAdapter[list[Op]] = TypeAdapter(list[Op])


def parse_ops(raw: str) -> list[Op]:
    """Parse the ``dashboard_ops`` JSON list, tolerating one surrounding code fence."""
    text = (raw or "").strip()
    fenced = _FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise OpRejected([f"dashboard_ops is not valid JSON: {exc}"]) from exc
    if not isinstance(data, list):
        raise OpRejected(["dashboard_ops must be a JSON list"])
    try:
        return _OPS_ADAPTER.validate_python(data)
    except ValidationError as exc:
        errors = []
        for err in exc.errors():
            location = ".".join(str(part) for part in err["loc"])
            errors.append(f"{location}: {err['msg']}")
        raise OpRejected(errors) from exc


def _dependency_errors(tasks: dict[str, EpicTask], order: list[str]) -> list[str]:
    """Unknown ``depends_on`` IDs and cycles (self-cycles included) in the resulting state."""
    errors: list[str] = []
    for task_id in order:
        for dep in tasks[task_id].depends_on:
            if dep not in tasks:
                errors.append(f"task {task_id}: depends_on unknown id {dep}")

    state: dict[str, int] = {}  # 1 = on the DFS stack, 2 = finished
    reported: set[str] = set()

    def visit(task_id: str, path: list[str]) -> None:
        state[task_id] = 1
        for dep in tasks[task_id].depends_on:
            if dep not in tasks:
                continue
            if state.get(dep) == 1:
                cycle = path[path.index(dep):] + [dep]
                if dep not in reported:
                    reported.add(dep)
                    errors.append("dependency cycle: " + " -> ".join(cycle))
            elif dep not in state:
                visit(dep, path + [dep])
        state[task_id] = 2

    for task_id in order:
        if task_id not in state:
            visit(task_id, [task_id])
    return errors


class OpApplier:
    """Apply ops to a state, all or nothing."""

    def apply(self, state: EpicState, ops: list[Op]) -> EpicState:
        tasks: dict[str, EpicTask] = {t.id: t.model_copy(deep=True) for t in state.tasks}
        order = [t.id for t in state.tasks]
        dropped = list(state.dropped)
        errors: list[str] = []

        for index, op in enumerate(ops, start=1):
            where = f"op {index} ({op.op} {op.id})"
            if isinstance(op, AddOp):
                if op.id in tasks or op.id in dropped:
                    errors.append(f"{where}: id {op.id} is already used; IDs are never reused")
                elif op.state == "done" and not op.evidence:
                    errors.append(f"{where}: state done requires evidence")
                else:
                    tasks[op.id] = EpicTask(
                        id=op.id,
                        ref=op.ref,
                        title=op.title,
                        state=op.state,
                        evidence=op.evidence,
                        next=op.next,
                        depends_on=list(op.depends_on),
                    )
                    order.append(op.id)
                continue

            if op.id not in tasks:
                errors.append(f"{where}: unknown id {op.id}")
                continue
            task = tasks[op.id]

            if isinstance(op, SetOp):
                if op.state is None and op.evidence is None and op.next is None:
                    errors.append(f"{where}: set needs state, evidence or next")
                    continue
                new_state = op.state or task.state
                evidence = op.evidence if op.evidence is not None else task.evidence
                if new_state == "done" and not evidence:
                    errors.append(f"{where}: state done requires evidence")
                    continue
                task.state = new_state
                task.evidence = evidence
                if op.next is not None:
                    task.next = op.next
            elif isinstance(op, NoteOp):
                task.notes.append(op.text)
            elif isinstance(op, DropOp):
                del tasks[op.id]
                order.remove(op.id)
                dropped.append(op.id)

        errors.extend(_dependency_errors(tasks, order))
        if errors:
            raise OpRejected(errors)
        return EpicState(
            v=state.v,
            tasks=[tasks[task_id] for task_id in order],
            dropped=dropped,
        )
