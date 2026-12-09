"""Waking the epic when a child run stops, and continuing a child after a mechanical stop.

Both go through a ``Lane``. A failed dispatch returns False instead of raising, so the
caller can keep the task as it is and report the failure.
"""

from __future__ import annotations

from nebuko.engine.lib.epic.issues import MARKER_PATTERN
from nebuko.engine.lib.epic.lane import Lane, LaneError
from nebuko.engine.lib.epic.limits import EpicLimits
from nebuko.engine.lib.epic.target import EpicRef

WAKE_EVENT = "epic-wake"
CHILD_EVENT = "nebuko-run"
CHILD_WORKFLOW = "epic-task"


def find_epic(body: str) -> EpicRef | None:
    """The epic a child belongs to, read from the marker in the child's body."""
    match = MARKER_PATTERN.search(body or "")
    if match is None:
        return None
    return EpicRef(match.group("repo"), int(match.group("epic")))


def wake_key(epic: EpicRef, reason: str, child_run: str) -> str:
    """Dedupe key for one wake: the same child run never wakes the epic twice for one reason."""
    return f"{epic}|{reason}|{child_run}"


def send_wake(lane: Lane, epic: EpicRef, reason: str, child_run: str) -> bool:
    payload = {
        "epic": str(epic),
        "reason": reason,
        "child_run": child_run,
        "wake_key": wake_key(epic, reason, child_run),
    }
    try:
        lane.send(WAKE_EVENT, payload)
    except LaneError:
        return False
    return True


def continue_child(
    lane: Lane,
    epic: EpicRef,
    task_id: str,
    next_step: str,
    attempts: int,
    limits: EpicLimits,
) -> bool:
    """Re-dispatch a child at ``next_step``; refused once ``attempts`` reaches the cap."""
    if attempts >= limits.max_attempts_per_task:
        return False
    payload = {
        "workflow": CHILD_WORKFLOW,
        "epic": str(epic),
        "task": task_id,
        "step": next_step,
    }
    try:
        lane.send(CHILD_EVENT, payload)
    except LaneError:
        return False
    return True
