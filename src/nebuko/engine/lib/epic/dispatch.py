"""Start the child run of every ready task of an epic (the ``dispatch`` step).

Usage: ``python -m nebuko.engine.lib.epic.dispatch [--epic N] [--repo owner/repo]``.

A task is ready when it is ``todo``, every dependency's PR is merged, and the
concurrency cap has room. Each start is claimed in the epic body before the
child is dispatched through the lane. A claim older than ``claim_timeout_minutes``
is stale: its task is marked ``blocked`` and the human is pinged once. A child
wake that reports a hold, or a failure at the attempt or review-round cap, also
blocks its task and pings once (issue #1580). Wakes are recorded by id and a
repeated wake is skipped; two wakes running at the same moment can still both
start a task (see ``_claim``).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import yaml
from pydantic import BaseModel, Field

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.collect import collect_status
from nebuko.engine.lib.epic.apply import EpicWriteError
from nebuko.engine.lib.epic.issues import neutralise
from nebuko.engine.lib.epic.lane import Lane, LaneError, resolve_lane
from nebuko.engine.lib.epic.limits import EpicLimits, Totals, reached
from nebuko.engine.lib.epic.prompt_context import PLAN_NOT_RECORDED
from nebuko.engine.lib.epic.state import EpicState, EpicTask
from nebuko.engine.lib.epic.target import EpicRef, add_target_args, resolve_target
from nebuko.engine.lib.github_client import get_issue, post_comment, update_issue_body
from nebuko.engine.lib.replay import load_state_from_issue
from nebuko.engine.lib.workflow_state.step_output_record import StepOutputRecord
from nebuko.engine.models import NebukoManifest

CHILD_EVENT = "nebuko-run"
CHILD_WORKFLOW = "epic-task"
#: The step whose recorded comment is the approved architecture (R3).
PLAN_STEP = "plan"
_CREATED_REF = re.compile(r"([^#\s]+)#(\d+)")


class DispatchPlan(BaseModel):
    start: list[str] = Field(default_factory=list)
    # In-progress tasks whose child never reported back; they hold no capacity.
    stale: list[str] = Field(default_factory=list)
    stop_reason: Optional[str] = None


def _claim_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        claimed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return claimed if claimed.tzinfo else claimed.replace(tzinfo=timezone.utc)


def stale_claims(state: EpicState, limits: EpicLimits, now: datetime) -> list[str]:
    """Ids of in-progress tasks whose claim is missing, unreadable or older than the timeout."""
    cutoff = now - timedelta(minutes=limits.claim_timeout_minutes)
    stale = []
    for task in state.tasks:
        if task.state != "in_progress":
            continue
        claimed = _claim_time(task.claimed_at)
        if claimed is None or claimed < cutoff:
            stale.append(task.id)
    return stale


def plan_dispatch(
    state: EpicState,
    merged: set[str],
    limits: EpicLimits,
    totals: Totals,
    now: datetime,
) -> DispatchPlan:
    """Pick the ready tasks that fit the cap. Pure: no I/O."""
    stale = stale_claims(state, limits, now)
    if state.halted:
        return DispatchPlan(stale=stale, stop_reason="epic is halted by a stop command")
    reason = reached(limits, totals)
    if reason is not None:
        return DispatchPlan(stale=stale, stop_reason=reason)
    running = sum(1 for task in state.tasks if task.state == "in_progress" and task.id not in stale)
    capacity = limits.max_concurrent - running
    if capacity <= 0:
        return DispatchPlan(stale=stale)
    ready = [
        task.id
        for task in state.tasks
        if task.state == "todo" and all(dep in merged for dep in task.depends_on)
    ]
    return DispatchPlan(start=ready[:capacity], stale=stale)


def _read(epic: EpicRef) -> tuple[str, EpicState]:
    issue = get_issue(epic.repo, epic.number)
    if issue is None:
        raise LookupError(f"could not read epic {epic}")
    body = issue.get("body") or ""
    return body, region.extract(body) or EpicState()


def _write(epic: EpicRef, mutate: Callable[[EpicState], EpicState]) -> EpicState:
    # Read the body right before writing: humans may have edited it since the plan.
    body, state = _read(epic)
    updated = mutate(state)
    if not update_issue_body(epic.repo, epic.number, region.replace(body, updated)):
        raise EpicWriteError(f"could not write the dashboard to epic {epic}")
    return updated


def _task(state: EpicState, task_id: str) -> EpicTask | None:
    return next((task for task in state.tasks if task.id == task_id), None)


def _with_task(state: EpicState, task_id: str, change: Callable[[EpicTask], None]) -> EpicState:
    tasks = [task.model_copy(deep=True) if task.id == task_id else task for task in state.tasks]
    for task in tasks:
        if task.id == task_id:
            change(task)
    return state.model_copy(update={"tasks": tasks})


def _child_issue(task: EpicTask, repo: str) -> int | None:
    """The task's issue number when it lives in the epic's repo, else None."""
    match = re.fullmatch(r"([^#\s]+)#(\d+)", task.ref.strip())
    if match is None or match.group(1) != repo:
        return None
    return int(match.group(2))


def _plan_link(epic: EpicRef, context: dict) -> str:
    """Link to the epic's recorded ``plan`` comment, or the explicit not-recorded note (R3, K2)."""
    record = StepOutputRecord.index(context).get(PLAN_STEP)
    if record is None or not record.comment_id:
        return PLAN_NOT_RECORDED
    return f"https://github.com/{epic.repo}/issues/{epic.number}#issuecomment-{record.comment_id}"


def _dep_ref(state: EpicState, dep_id: str) -> str:
    """A dependency as the child reads it: its created ref, or the proposal/unknown note (R4)."""
    dep = _task(state, dep_id)
    if dep is None:
        return f"{dep_id} (unknown task)"
    match = _CREATED_REF.fullmatch(dep.ref.strip())
    if match is not None:
        return f"{match.group(1)}#{match.group(2)}"
    repo = dep.ref.split(" ", 1)[0]
    return f"{dep_id} ({repo}, proposal, not created)"


def _context_fields(
    context: dict, state: EpicState, epic: EpicRef, task: EpicTask
) -> dict[str, object]:
    """The epic-context payload fields of ``task``: the plan link and its dependency refs."""
    return {
        "plan_link": _plan_link(epic, context),
        "dep_refs": [_dep_ref(state, dep) for dep in task.depends_on],
    }


def _workflow_context(epic: EpicRef) -> dict:
    """The epic's latest workflow state context; empty when none is recorded (K2)."""
    try:
        state = load_state_from_issue(epic.number, epic.repo)
    except (LookupError, ValueError):
        return {}
    return dict(state.current_context) if state is not None else {}


def _claim(epic: EpicRef, task_id: str, wake_id: str) -> EpicTask | None:
    """Mark the task ``in_progress`` for ``wake_id``; return it, or None when it cannot start.

    GitHub has no compare-and-set on the issue body, so the claim is written and then
    read back. Sequential wakes cannot both claim a task; wakes that write at the same
    moment can each see their own claim, so they are not serialised yet.
    """
    _, state = _read(epic)
    task = _task(state, task_id)
    if task is None or task.state != "todo" or task.claim is not None:
        return None
    if _child_issue(task, epic.repo) is None:
        return None
    claimed_at = datetime.now(timezone.utc).isoformat()

    def mark(current: EpicState) -> EpicState:
        def change(t: EpicTask) -> None:
            t.state = "in_progress"
            t.claim = wake_id
            t.claimed_at = claimed_at
            t.attempts += 1
        updated = _with_task(current, task_id, change)
        counters = updated.counters.model_copy(update={"child_runs": updated.counters.child_runs + 1})
        return updated.model_copy(update={"counters": counters})

    _write(epic, mark)
    _, after = _read(epic)
    claimed = _task(after, task_id)
    if claimed is None or claimed.claim != wake_id:
        return None
    return claimed


def _release(epic: EpicRef, task_id: str) -> None:
    """Hand a claimed task back to ``todo`` after its dispatch failed."""
    def change_state(current: EpicState) -> EpicState:
        def change(t: EpicTask) -> None:
            t.state = "todo"
            t.claim = None
            t.claimed_at = None
            t.attempts = max(0, t.attempts - 1)
        released = _with_task(current, task_id, change)
        counters = released.counters.model_copy(update={"child_runs": max(0, released.counters.child_runs - 1)})
        return released.model_copy(update={"counters": counters})

    _write(epic, change_state)


def _block_stale(epic: EpicRef, task_ids: list[str], timeout_minutes: int) -> list[str]:
    """Mark stale claims ``blocked``; return the ids that have not been pinged before."""
    newly: list[str] = []

    def block(current: EpicState) -> EpicState:
        updated = current
        for task_id in task_ids:
            task = _task(updated, task_id)
            if task is None or task.state != "in_progress":
                continue

            def change(t: EpicTask) -> None:
                t.state = "blocked"
                t.claim = None
                t.claimed_at = None
                t.notes.append(f"claim stale: no child report within {timeout_minutes} minutes")

            updated = _with_task(updated, task_id, change)
            if task_id not in current.pinged:
                newly.append(task_id)
        return updated.model_copy(update={"pinged": [*updated.pinged, *newly]})

    _write(epic, block)
    return newly


def _block(epic: EpicRef, task_id: str, note: str) -> bool:
    """Mark ``task_id`` ``blocked`` with ``note``; True when it is newly pinged.

    Same one-ping-per-task dedupe as ``_block_stale`` (``EpicState.pinged``): a
    task that is already blocked is left untouched, so a repeated wake neither
    rewrites the note nor pings again (K2).
    """
    newly: list[str] = []

    def block(current: EpicState) -> EpicState:
        task = _task(current, task_id)
        if task is None or task.state == "blocked":
            return current

        def change(t: EpicTask) -> None:
            t.state = "blocked"
            t.claim = None
            t.claimed_at = None
            t.notes.append(note)

        updated = _with_task(current, task_id, change)
        if task_id not in current.pinged:
            newly.append(task_id)
        return updated.model_copy(update={"pinged": [*updated.pinged, *newly]})

    _write(epic, block)
    return bool(newly)


def _requeue(epic: EpicRef, task_id: str, note: str = "") -> None:
    """Hand a claimed task back to ``todo`` after its child failed below the caps.

    Unlike ``_release`` the attempt and child-run counters are kept: the child
    did run, so this attempt is spent and counts against ``max_attempts_per_task``.
    """
    def change_state(current: EpicState) -> EpicState:
        def change(t: EpicTask) -> None:
            t.state = "todo"
            t.claim = None
            t.claimed_at = None
            if note:
                t.notes.append(note)
        return _with_task(current, task_id, change)

    _write(epic, change_state)


def _note(epic: EpicRef, task_id: str, text: str) -> None:
    def change_state(current: EpicState) -> EpicState:
        def change(t: EpicTask) -> None:
            t.notes.append(text)
        return _with_task(current, task_id, change)

    _write(epic, change_state)


def claim_and_send(epic: EpicRef, plan: DispatchPlan, lane: Lane, wake_id: str) -> list[str]:
    """Claim each planned task, dispatch its child, and note the run link. Returns started ids."""
    started: list[str] = []
    if not plan.start:
        return started
    context = _workflow_context(epic)
    _, state = _read(epic)
    for task_id in plan.start:
        task = _claim(epic, task_id, wake_id)
        if task is None:
            continue
        payload = {
            # The run consumer reads the command from ``prompt_body``, the target from
            # ``org_repo``/``issue_number`` and the lane owner from ``actor``. The
            # epic context rides these fields, never ``prompt_body`` (K1).
            "prompt_body": f"/nebuko run workflow --name {CHILD_WORKFLOW}",
            "actor": epic.repo.split("/", 1)[0],
            "epic": str(epic),
            "task": task_id,
            "org_repo": epic.repo,
            "issue_number": _child_issue(task, epic.repo),
            **_context_fields(context, state, epic, task),
        }
        try:
            link = lane.send(CHILD_EVENT, payload)
        except LaneError:
            # The child never started: hand the task back so the next wake can retry it.
            _release(epic, task_id)
            continue
        _note(epic, task_id, neutralise(f"dispatched child run {link or '(link unavailable)'}"))
        started.append(task_id)
    return started


def _child_task(state: EpicState, repo: str, child_issue: int | None) -> EpicTask | None:
    """The in-progress task whose child issue is ``child_issue``, if any."""
    if child_issue is None:
        return None
    return next(
        (
            task
            for task in state.tasks
            if task.state == "in_progress" and _child_issue(task, repo) == child_issue
        ),
        None,
    )


def _review_capped(task: EpicTask, review_rounds: int, limits: EpicLimits) -> bool:
    """True when the child's review rounds reached the epic's cap (K1)."""
    return review_rounds >= limits.max_review_rounds


def _ping(reason: str, task: EpicTask, limits: EpicLimits, note: str, review_rounds: int) -> str:
    """The one epic comment a newly blocked task gets: its name and the question."""
    if reason == "held":
        question = note or "the child is waiting for an answer"
        body = (
            f"Task `{task.id}` is blocked: the child run held for input \u2014 {question}"
        )
        follow_up = "Answer on the child issue, then set the task back to `todo`"
    elif task.attempts >= limits.max_attempts_per_task:
        body = (
            f"Task `{task.id}` is blocked: its child run failed after {task.attempts} "
            f"attempts (cap {limits.max_attempts_per_task})"
        )
        follow_up = "Check the child run, then set the task back to `todo`"
    else:
        body = (
            f"Task `{task.id}` is blocked: its review kept rejecting after "
            f"{review_rounds} rounds (cap {limits.max_review_rounds})"
        )
        follow_up = "Check the child run, then set the task back to `todo`"
    return neutralise(f"{body}.\n\n{follow_up} on the dashboard to retry.")


def handle_wake(
    epic: EpicRef,
    reason: str | None,
    child_issue: int | None,
    note: str,
    review_rounds: int,
    limits: EpicLimits,
) -> str | None:
    """Block, requeue or ignore the task a child wake names; return its ping.

    A ``held`` child blocks its task with the child's note; a ``failed`` child
    blocks it once the attempt or review-round cap is reached, and is requeued
    to ``todo`` below both caps. ``approved``, a `scheduled` wake and a wake
    whose task is no longer in progress change nothing, as does a wake for a
    task already blocked (one ping per task, K2). Returns the comment to post
    for a newly blocked task, else None.
    """
    if reason not in ("held", "failed") or child_issue is None:
        return None
    _, state = _read(epic)
    task = _child_task(state, epic.repo, child_issue)
    if task is None:
        return None
    if reason == "failed" and not (
        task.attempts >= limits.max_attempts_per_task
        or _review_capped(task, review_rounds, limits)
    ):
        # Below both caps the attempt budget still has room: the next dispatch retries.
        _requeue(epic, task.id, neutralise(note or "child run failed; next dispatch retries"))
        return None
    block_note = (
        f"child held for input: {note}" if reason == "held"
        else _failed_note(task, note, review_rounds, limits)
    )
    if not _block(epic, task.id, block_note):
        return None
    return _ping(reason, task, limits, note, review_rounds)


def _failed_note(task: EpicTask, note: str, review_rounds: int, limits: EpicLimits) -> str:
    """The dashboard note naming why a failed child's task is blocked."""
    if task.attempts >= limits.max_attempts_per_task:
        return (
            f"child failed: attempt cap reached "
            f"({task.attempts}/{limits.max_attempts_per_task})"
        )
    detail = f": {note}" if note else ""
    return (
        f"child failed: review cap reached ({review_rounds}/{limits.max_review_rounds}){detail}"
    )


def _wake_fields() -> dict[str, object]:
    """This run's wake fields, from the dispatch payload or the call inputs.

    A ``repository_dispatch`` wake carries them in ``client_payload``; the
    personal lane's ``workflow_call`` carries the same values in ``inputs``. Any
    other trigger (a comment, a scheduled safety-net run) has no fields, and
    ``handle_wake`` then changes nothing (K2).
    """
    from nebuko.engine.step_driver import read_dispatch_payload

    payload = read_dispatch_payload(os.environ)
    if payload:
        return payload
    path = (os.environ.get("GITHUB_EVENT_PATH") or "").strip()
    if not path:
        return {}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    inputs = raw.get("inputs") if isinstance(raw, dict) else None
    return dict(inputs) if isinstance(inputs, dict) else {}


def _as_int(value: object) -> int | None:
    """An integer payload field, or None when absent or malformed."""
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _load_limits(root: Path = Path(".")) -> EpicLimits:
    """``epic:`` limits from ``.nebuko/nebuko.yaml`` in the checkout; defaults when absent."""
    path = root / ".nebuko" / "nebuko.yaml"
    if not path.is_file():
        return EpicLimits()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return NebukoManifest.model_validate(data).epic


def _limit_notice(epic: EpicRef, reason: str, totals: Totals) -> str:
    return neutralise(
        f"Autonomous dispatch stopped: {reason}.\n\n"
        f"Totals: {totals.child_runs} child runs, {totals.agent_turns} agent turns, "
        f"${totals.cost_usd:.2f}.\n\n"
        "Resume the epic with `/nebuko resume --personal` to raise or reset the limits."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_target_args(parser)
    parser.add_argument("--wake-id", default=None, help="Dedupe id of this dispatch (default: GITHUB_RUN_ID)")
    # The wake that triggered this run (``epic.yaml`` forwards the dispatch payload).
    parser.add_argument("--wake-reason", default=None, help="Why the epic was woken: held, approved or failed")
    parser.add_argument("--child-issue", type=int, default=None, help="The child issue of the run that woke the epic")
    parser.add_argument("--wake-note", default="", help="The child's hold/failure note")
    parser.add_argument("--review-rounds", type=int, default=0, help="Review rounds the child run recorded")
    args = parser.parse_args(argv)
    try:
        repo, number = resolve_target(args)
        epic = EpicRef(repo, number)
        limits = _load_limits()
        if not limits.autonomous:
            print("epic dispatch: autonomous dispatch is off (set epic.autonomous: true to enable)")
            return 0
        wake_id = args.wake_id or os.environ.get("GITHUB_RUN_ID") or uuid.uuid4().hex
        _, state = _read(epic)
        if wake_id in state.wakes:
            print(f"epic dispatch: wake {wake_id} already handled")
            return 0
        # The wake that triggered this run. The engine reads it from the dispatch
        # payload (``client_payload`` of GITHUB_EVENT_PATH); the flags are for a
        # direct run and win when given.
        wake = _wake_fields()
        wake_reason = args.wake_reason or wake.get("wake_reason") or None
        child_issue = args.child_issue if args.child_issue is not None else _as_int(wake.get("child_issue"))
        wake_note = args.wake_note or str(wake.get("wake_note") or "")
        review_rounds = args.review_rounds or _as_int(wake.get("review_rounds")) or 0
        # Block the task this wake reports on *before* planning, so a blocked task
        # frees its slot and its ready siblings still start in this dispatch (R5).
        ping = handle_wake(epic, wake_reason, child_issue, wake_note, review_rounds, limits)
        if ping:
            post_comment(repo, number, ping)
        # Re-read: a task blocked above is no longer ``in_progress``, so it frees
        # its concurrency slot and its ready siblings start in this same dispatch.
        _, state = _read(epic)
        status = collect_status(repo, number)
        merged = {row["id"] for row in status["refs"] if row.get("status") == "merged"}
        plan = plan_dispatch(state, merged, limits, state.counters, datetime.now(timezone.utc))
        started: list[str] = []
        if plan.stale:
            newly = _block_stale(epic, plan.stale, limits.claim_timeout_minutes)
            if newly:
                post_comment(repo, number, neutralise(
                    f"Claim for {', '.join(newly)} is stale: no report from the child run within "
                    f"{limits.claim_timeout_minutes} minutes. The child may still be running, so this is "
                    "not a confirmed failure. The task is blocked; check the run, then set it back to "
                    "`todo` on the dashboard to retry."
                ))
        if plan.start:
            started = claim_and_send(epic, plan, resolve_lane(os.environ), wake_id)
        if plan.stop_reason and not state.halted and not state.limit_notified:
            post_comment(repo, number, _limit_notice(epic, plan.stop_reason, state.counters))
            _write(epic, lambda s: s.model_copy(update={"limit_notified": True}))
        elif plan.stop_reason is None and state.limit_notified:
            _write(epic, lambda s: s.model_copy(update={"limit_notified": False}))
        _write(epic, lambda s: s.model_copy(update={"wakes": [*s.wakes, wake_id][-200:]}))
    except (ValueError, LookupError, EpicWriteError, LaneError) as exc:
        print(f"epic dispatch: {exc}", file=sys.stderr)
        return 1
    print(f"epic dispatch: started {', '.join(started) or 'nothing'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
