"""Wake the epic when a child ``epic-task`` run reaches a terminal state (#1568 §3).

The child run carries the epic marker (``<!-- nebuko:epic:<repo>#<N> task:<id> -->``)
in its own issue body, so the engine needs no extra state to find its epic. When
the run ends after review approval, on a hold for input, or after the soft-retry
budget is exhausted, the engine dispatches an ``epic`` run through the same lane
the ``dispatch`` step uses. That run is the existing pipeline: collect → sync →
apply → dispatch.

A wake is a machine-to-machine ``nebuko-run`` *dispatch*, never a comment: the
payload's ``prompt_body`` only names the workflow to start, so the human-only
``/nebuko`` comment guard is untouched.

Wakes are deduplicated per ``(epic, reason, child_run)`` in ``EpicState.wakes``
and serialised per epic by the ``concurrency:`` group on the wake path in
``nebuko-workflow.yaml``. A scheduled ``epic`` run (see
``.github/workflows/nebuko-epic-safety-net.yaml``) is the safety net if a wake is
lost.
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import Callable, Mapping

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.apply import EpicWriteError
from nebuko.engine.lib.epic.dispatch import CHILD_EVENT, CHILD_WORKFLOW
from nebuko.engine.lib.epic.issues import MARKER_PATTERN
from nebuko.engine.lib.epic.lane import Lane, LaneError, resolve_lane
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.epic.target import EpicRef
from nebuko.engine.lib.github_client import get_issue, update_issue_body
from nebuko.engine.models import ExitCode, RunOutcome, SkipKind

log = logging.getLogger(__name__)

EPIC_WORKFLOW = "epic"
#: Wake keys kept in ``EpicState.wakes``; older keys fall out of the dedupe window.
WAKE_WINDOW = 200


def find_epic(body: str) -> EpicRef | None:
    """The epic named by the child body's marker, or None when it carries none."""
    match = MARKER_PATTERN.search(body or "")
    if match is None:
        return None
    return EpicRef(match.group("repo"), int(match.group("epic")))


def wake_key(epic: EpicRef, reason: str, child_run: str) -> str:
    """The dedupe key of one wake: the epic, why it woke, and the child run."""
    return f"{epic}:{reason}:{child_run}"


def payload(
    epic: EpicRef,
    reason: str,
    child_run: str,
    *,
    child_issue: int | None = None,
    wake_note: str = "",
    review_rounds: int = 0,
) -> dict[str, object]:
    """The ``nebuko-run`` payload that starts the epic pipeline.

    Shaped like ``claim_and_send``'s: the run consumer reads the command from
    ``prompt_body`` and the target from ``org_repo``/``issue_number``. The
    ``wake`` fields select the per-epic concurrency group and name the reason;
    ``child_issue``, ``wake_note`` and ``review_rounds`` tell ``dispatch`` which
    task ended, why, and after how many review rounds (issue #1580).
    """
    return {
        "prompt_body": f"/nebuko run workflow --name {EPIC_WORKFLOW}",
        "actor": epic.repo.split("/", 1)[0],
        "org_repo": epic.repo,
        "issue_number": epic.number,
        "wake": "epic",
        "wake_reason": reason,
        "child_run": child_run,
        "child_issue": child_issue,
        "wake_note": wake_note,
        "review_rounds": review_rounds,
    }


def wake_reason(outcome: RunOutcome, *, terminal: bool = False) -> str | None:
    """Why a finished ``epic-task`` run should wake its epic, or None when it should not.

    Only a terminal run wakes the epic: an advancing step hands over to the next
    one, and an ``ERROR`` exit is an engine break reported by its own failure
    notice, so neither sends anything. ``terminal`` is the engine's own verdict
    that the step this run executed is a declared workflow finish; a run
    stopped by a skip carries that fact in its exit code instead.
    """
    code = ExitCode(outcome.exit_code)
    if code is ExitCode.ERROR:
        return None
    if (
        code is ExitCode.HOLD
        or outcome.skip_kind is SkipKind.HUMAN_GATE_HOLD
        or _appreciation(outcome.turn_outcome) == "hold"
    ):
        return "held"
    if code is ExitCode.ADVANCE and outcome.skip_kind is None and not terminal:
        return None
    if (
        _appreciation(outcome.turn_outcome) == "approved"
        or _appreciation(getattr(outcome.state, "turn_outcome", None)) == "approved"
    ):
        return "approved"
    # The soft-retry-exhausted halt and every other terminal stop.
    return "failed"


def _appreciation(outcome: object) -> str:
    """The turn outcome's appreciation value, or ``""`` when it has none."""
    value = getattr(outcome, "appreciation", None)
    return str(getattr(value, "value", value) or "")


def _turn_outcome(outcome: RunOutcome):
    """This run's turn outcome, falling back to the recorded one on its state."""
    return outcome.turn_outcome or getattr(outcome.state, "turn_outcome", None)


def _wake_note(outcome: RunOutcome) -> str:
    """The child's hold/failure note, empty when it recorded none."""
    return str(getattr(_turn_outcome(outcome), "note", "") or "").strip()


def _review_rounds(outcome: RunOutcome) -> int:
    """How many ``review`` steps the child run recorded in its history."""
    history = getattr(outcome.state, "history", None) or []
    return sum(1 for entry in history if str(getattr(entry, "step", "")) == "review")


def _read(epic: EpicRef) -> tuple[str, EpicState]:
    issue = get_issue(epic.repo, epic.number)
    if issue is None:
        raise LookupError(f"could not read epic {epic}")
    body = issue.get("body") or ""
    return body, region.extract(body) or EpicState()


def _write(epic: EpicRef, mutate: Callable[[EpicState], EpicState]) -> EpicState:
    body, state = _read(epic)
    updated = mutate(state)
    if not update_issue_body(epic.repo, epic.number, region.replace(body, updated)):
        raise EpicWriteError(f"could not write the dashboard to epic {epic}")
    return updated


def _claim(epic: EpicRef, key: str) -> bool:
    """Record ``key`` in the epic's wake list; False when it (or a concurrent write) won.

    GitHub has no compare-and-set on the issue body, so the key is written and
    read back. Sequential wakes are deduplicated; wakes that write at the same
    moment are serialised by the per-epic ``concurrency:`` group, not here.
    """
    _, state = _read(epic)
    if key in state.wakes:
        return False

    def add(current: EpicState) -> EpicState:
        return current.model_copy(
            update={"wakes": [*current.wakes, key][-WAKE_WINDOW:]}
        )

    _write(epic, add)
    _, after = _read(epic)
    # A key that did not survive the read-back was overwritten, so this wake is
    # not recorded: the next child wake or the scheduled run retries it.
    return key in after.wakes


def _release(epic: EpicRef, key: str) -> None:
    """Drop a key whose dispatch failed, so the next wake can retry it."""

    def drop(current: EpicState) -> EpicState:
        return current.model_copy(
            update={"wakes": [wake for wake in current.wakes if wake != key]}
        )

    _write(epic, drop)


def _issue_body(repo: str, number: int, body: str, reads: Callable[..., object]) -> str:
    if body:
        return body
    issue = reads(repo, number)
    return str((issue or {}).get("body") or "") if isinstance(issue, dict) else ""


def maybe_send_wake(
    outcome: RunOutcome,
    *,
    workflow: str,
    repo: str,
    issue_number: int | None,
    issue_body: str = "",
    terminal: bool = False,
    env: Mapping[str, str] | None = None,
    reads: Callable[..., object] = get_issue,
    lane: Lane | None = None,
) -> bool:
    """Wake the epic of a finished ``epic-task`` run; return True when one was sent.

    The engine's single choke point for wakes: it returns False for every run
    that must not wake — another workflow, an advancing or failed step, a child
    whose issue carries no epic marker, and an already-woken child. A wake must
    never change the run's own outcome, so a lane refusal is logged, not raised.
    """
    if workflow != CHILD_WORKFLOW or not repo or not issue_number:
        return False
    reason = wake_reason(outcome, terminal=terminal)
    if reason is None:
        return False
    body = _issue_body(repo, issue_number, issue_body, reads)
    epic = find_epic(body)
    if epic is None:
        return False
    run_id = ((env or os.environ).get("GITHUB_RUN_ID") or "").strip()
    # Without a run id the wake cannot be deduplicated; the unique key keeps the
    # wake itself from being dropped (serialisation still holds it to one run).
    child_run = run_id or f"local-{uuid.uuid4().hex}"
    try:
        chosen = lane or resolve_lane(env or os.environ)
        return send_wake(
            epic,
            reason,
            child_run,
            chosen,
            child_issue=issue_number,
            wake_note=_wake_note(outcome),
            review_rounds=_review_rounds(outcome),
        )
    except (LaneError, EpicWriteError, LookupError, ValueError) as exc:
        log.warning("[epic-wake] could not wake %s (%s): %s", epic, reason, exc)
        return False


def send_wake(
    epic: EpicRef,
    reason: str,
    child_run: str,
    lane: Lane,
    *,
    child_issue: int | None = None,
    wake_note: str = "",
    review_rounds: int = 0,
) -> bool:
    """Wake ``epic`` once for ``(reason, child_run)``; return False when already woken.

    The key is claimed before the dispatch and released when the lane refuses,
    so a lost wake can be retried. Raises :class:`LaneError` for the caller to
    log; a wake never changes the child's own outcome.
    """
    key = wake_key(epic, reason, child_run)
    if not _claim(epic, key):
        return False
    try:
        lane.send(CHILD_EVENT, payload(
            epic,
            reason,
            child_run,
            child_issue=child_issue,
            wake_note=wake_note,
            review_rounds=review_rounds,
        ))
    except LaneError:
        _release(epic, key)
        raise
    return True


__all__ = [
    "CHILD_WORKFLOW",
    "EPIC_WORKFLOW",
    "WAKE_WINDOW",
    "find_epic",
    "maybe_send_wake",
    "payload",
    "send_wake",
    "wake_key",
    "wake_reason",
]
