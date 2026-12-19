"""Run the epic's tasks one after the other, in this process (the ``run`` step, #1607).

Usage: ``python -m nebuko.engine.lib.epic.loop [--epic N] [--repo owner/repo]``.

One invocation walks ``EpicState.tasks`` in list order. It picks the first task
that is ``todo``, ``gated`` or an interrupted ``in_progress`` whose dependencies
are done, claims it, and runs the ``epic-task`` workflow **in-process** against
the task's issue (a fresh adapter bound to ``TARGET_ISSUE``, a fresh engine per
step, so every task starts with a clean agent context plus its epic block). Only
the summary — state, evidence, attempts — is written back to the epic; the task's
own ``WORKFLOW_STATE`` stays on the task issue, so a later epic run resumes a
gated or interrupted task at the step it stopped on.

Nothing is dispatched: no ``repository_dispatch``, no broker ``/dispatch``, no
``/nebuko`` command posted by an agent. Membership is by construction, because
the loop only ever reads the validated ``EpicState.tasks`` list.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, Mapping, Optional

import yaml
from pydantic import BaseModel

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.apply import EpicWriteError
from nebuko.engine.lib.epic.artifacts import EpicDocLinks, epic_branch_name
from nebuko.engine.lib.epic.collect import collect_status
from nebuko.engine.lib.epic.docs_sync import current_docs_pr_head, repin_docs_ref
from nebuko.engine.lib.epic.issues import neutralise
from nebuko.engine.lib.epic.limits import EpicLimits, Totals, fold_child_totals, reached
from nebuko.engine.lib.epic.prompt_context import PLAN_NOT_RECORDED
from nebuko.engine.lib.epic.render_plan import task_file_name
from nebuko.engine.lib.epic.state import EpicState, EpicTask, TaskState
from nebuko.engine.lib.epic.target import EpicRef, add_target_args, resolve_target
from nebuko.engine.lib.git.token_refresh import TokenRefreshError, TokenRefresher
from nebuko.engine.lib.github_client import (
    BOT_MARKER,
    get_issue,
    get_issue_comments,
    post_comment,
    update_issue_body,
)
from nebuko.engine.lib.replay import load_state_from_issue
from nebuko.engine.lib.workflow_state.step_output_record import StepOutputRecord
from nebuko.engine.models import ExitCode, RunOutcome, SkipKind
from nebuko.engine.run_limits import child_can_start

CHILD_WORKFLOW = "epic-task"
#: The step whose recorded comment is the approved architecture (R3).
PLAN_STEP = "plan"
#: Steps one child task may run in one turn (``epic-task`` ships 7).
CHILD_MAX_STEPS = 12
#: The child trigger that starts (or re-enters) ``epic-task`` on the task issue.
CHILD_START = f"/nebuko run workflow --name {CHILD_WORKFLOW}"
#: The child trigger that re-runs the step its own state stopped on.
CHILD_RESUME = "/nebuko resume"
#: The env keys of the outer epic run a child must not inherit.
_OUTER_STEP_ENV = (
    "TRIGGER_COMMENT_HEADER",
    "WORKFLOW_NAME",
    "WORKFLOW_STEP",
    "WORKFLOW_POSITION",
    "WORKFLOW_LOOP_STEP",
)
_CREATED_REF = re.compile(r"([^#\s]+)#(\d+)")


class LoopPlan(BaseModel):
    """What the loop does next: run ``task_id``, or stop with ``stop_reason``."""

    task_id: str | None = None
    # True when the task already ran before: its child state resumes it in place.
    resume: bool = False
    # A budget reason (`reached`); only this kind of stop is announced once.
    budget: bool = False
    stop_reason: str | None = None
    # Every tracked task is done and nothing waits: the epic is complete (#1616, R4).
    all_done: bool = False


class TaskResult(BaseModel):
    """The epic's reading of one child run."""

    kind: Literal["done", "gated", "failed", "mechanical"]
    note: str = ""
    review_rounds: int = 0


def _task(state: EpicState, task_id: str) -> EpicTask | None:
    return next((task for task in state.tasks if task.id == task_id), None)


#: Fragment of the stop reason that marks a task waiting for a dependency's merge.
DEPENDENCY_WAIT = "depends on"


def _dependency_done(state: EpicState, merged: set[str], dep_id: str) -> bool:
    """True only when ``dep_id``'s tracked PR is merged (#1585, R2).

    A dashboard ``done`` is the PO's summary of a child run, not a merge: the
    row turns ``done`` when the child is approved, while its PR may still be
    open. Gating on it would start a dependent against unmerged code, so only
    ``merged_refs`` releases a dependent.
    """
    dep = _task(state, dep_id)
    if dep is None:
        return False
    return dep.id in merged or dep.ref.strip() in merged


def _waiting_deps(state: EpicState, merged: set[str], task: EpicTask) -> list[str]:
    """The task's dependencies that are not merged yet, in list order."""
    return [dep for dep in task.depends_on if not _dependency_done(state, merged, dep)]


def runnable(state: EpicState, merged: set[str]) -> list[str]:
    """Ids of the tasks that may start now, in list order (#1585, R1)."""
    return [
        task.id
        for task in state.tasks
        if task.state not in ("done", "diverged", "blocked")
        and not _waiting_deps(state, merged, task)
    ]


def plan_next(state: EpicState, merged: set[str], limits: EpicLimits, totals: Totals) -> LoopPlan:
    """Pick the next runnable task, or the reason the loop stops. Pure: no I/O.

    A task whose dependencies are not merged yet is scanned past, not returned:
    the sequential loop must still start an independent task listed after it
    (#1585, R1). It only stops the loop once nothing else can run.
    """
    if state.halted:
        return LoopPlan(stop_reason="epic is halted by a stop command")
    reason = reached(limits, totals)
    if reason is not None:
        return LoopPlan(stop_reason=reason, budget=True)
    ready = set(runnable(state, merged))
    waits: list[str] = []
    for task in state.tasks:
        if task.state in ("done", "diverged"):
            continue
        if task.state == "blocked":
            return LoopPlan(stop_reason=f"task {task.id} is blocked")
        if task.id in ready:
            return LoopPlan(task_id=task.id, resume=task.state in ("gated", "in_progress"))
        missing = _waiting_deps(state, merged, task)
        if missing:
            waits.append(f"task {task.id} {DEPENDENCY_WAIT} {', '.join(missing)} (not merged)")
    if waits:
        return LoopPlan(stop_reason=waits[0])
    return LoopPlan(all_done=bool(state.tasks) and all(t.state == "done" for t in state.tasks))


def _appreciation(outcome: Optional[object]) -> str:
    """The verdict's appreciation value (a run, a turn outcome or a state), else ``""``."""
    value = getattr(outcome, "appreciation", None)
    if value is None:
        value = getattr(getattr(outcome, "turn_outcome", None), "appreciation", None)
    return str(getattr(value, "value", value) or "")


def _review_rejects(outcome: Optional[RunOutcome]) -> int:
    """How many ``review`` rounds the child run recorded as rejected."""
    history = getattr(getattr(outcome, "state", None), "history", None) or []
    return sum(
        1
        for entry in history
        if getattr(entry, "step", "") == "review"
        and _appreciation(getattr(entry, "turn_outcome", None)) == "rejected"
    )


def classify(outcome: RunOutcome, limits: EpicLimits) -> TaskResult:
    """Map one finished child run to the epic's task outcome (R4/R5)."""
    rounds = _review_rejects(outcome)
    note = str(getattr(getattr(outcome, "turn_outcome", None), "note", "") or "").strip()
    code = ExitCode(outcome.exit_code)
    if (
        code is ExitCode.HOLD
        or outcome.skip_kind is SkipKind.HUMAN_GATE_HOLD
        or _appreciation(outcome) == "hold"
    ):
        return TaskResult(kind="gated", note=note, review_rounds=rounds)
    if code is ExitCode.ERROR or outcome.skip_kind is SkipKind.CONFIG_ERROR:
        # Token expiry, step cap or a recoverable finalize failure: the child's own
        # state is the resume point, so the loop may retry it (R5).
        return TaskResult(
            kind="mechanical", note=note or "the child run did not finish", review_rounds=rounds
        )
    if rounds >= limits.max_review_rounds:
        return TaskResult(kind="failed", note=note, review_rounds=rounds)
    if _appreciation(outcome) == "rejected" or outcome.skip_kind is SkipKind.GATE_NOOP:
        return TaskResult(
            kind="failed", note=note or "the child run was rejected", review_rounds=rounds
        )
    if outcome.skip_kind is not None:
        # A terminal skip (`NO_NEXT_AGENT` / `TERMINAL`) is the child's declared finish.
        return TaskResult(kind="done", note=note, review_rounds=rounds)
    if code is ExitCode.TERMINAL or _appreciation(outcome) == "approved":
        return TaskResult(kind="done", note=note, review_rounds=rounds)
    # No terminal step and no skip: the child stopped mid-workflow, so a later run resumes it.
    return TaskResult(
        kind="mechanical", note=note or "the child run stopped mid-workflow", review_rounds=rounds
    )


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


def _plan_link(epic: EpicRef) -> str:
    """Link to the epic's recorded ``plan`` comment, or the explicit not-recorded note (R3)."""
    try:
        state = load_state_from_issue(epic.number, epic.repo)
    except (LookupError, ValueError):
        return PLAN_NOT_RECORDED
    if state is None:
        return PLAN_NOT_RECORDED
    record = StepOutputRecord.index(dict(state.current_context)).get(PLAN_STEP)
    if record is None or not record.comment_id:
        return PLAN_NOT_RECORDED
    return f"https://github.com/{epic.repo}/issues/{epic.number}#issuecomment-{record.comment_id}"


def _dep_ref(state: EpicState, dep_id: str) -> str:
    """A dependency as the child reads it: its created ref, or the proposal note (R4)."""
    dep = _task(state, dep_id)
    if dep is None:
        return f"{dep_id} (unknown task)"
    match = _CREATED_REF.fullmatch(dep.ref.strip())
    if match is not None:
        return f"{match.group(1)}#{match.group(2)}"
    repo = dep.ref.split(" ", 1)[0]
    return f"{dep_id} ({repo}, proposal, not created)"


def _claim(epic: EpicRef, task_id: str) -> EpicTask | None:
    """Claim the task (``in_progress``, one attempt, one child run); None when it cannot run."""
    claimed_at = datetime.now(timezone.utc).isoformat()

    def mark(current: EpicState) -> EpicState:
        if _task(current, task_id) is None:
            return current

        def change(task: EpicTask) -> None:
            task.state = "in_progress"
            task.claim = claimed_at
            task.claimed_at = claimed_at
            task.attempts += 1

        updated = _with_task(current, task_id, change)
        counters = updated.counters.model_copy(
            update={"child_runs": updated.counters.child_runs + 1}
        )
        return updated.model_copy(update={"counters": counters})

    updated = _write(epic, mark)
    return _task(updated, task_id)


def _set_state(
    epic: EpicRef,
    task_id: str,
    state: TaskState,
    note: str = "",
    evidence: str | None = None,
) -> EpicState:
    """Record the task's summary (state, evidence, note) and release its claim."""

    def mark(current: EpicState) -> EpicState:
        def change(task: EpicTask) -> None:
            task.state = state
            task.claim = None
            task.claimed_at = None
            if evidence:
                task.evidence = evidence
            if note:
                task.notes.append(note)

        return _with_task(current, task_id, change)

    return _write(epic, mark)


def _mark_pinged(epic: EpicRef, task_id: str) -> bool:
    """Record the one ping a task gets; False when it was already pinged."""
    newly: list[str] = []

    def mark(current: EpicState) -> EpicState:
        if task_id in current.pinged:
            return current
        newly.append(task_id)
        return current.model_copy(update={"pinged": [*current.pinged, task_id]})

    _write(epic, mark)
    return bool(newly)


def _ping(task: EpicTask, limits: EpicLimits, result: TaskResult) -> str:
    """The one epic comment a stopped task gets: its name and what the human must do."""
    if result.kind == "gated":
        question = result.note or "the child is waiting for an answer"
        body = f"Task `{task.id}` is gated: the child run held for input \u2014 {question}"
        follow_up = "Answer on the task issue, then run `/nebuko run workflow --name epic` again"
    elif result.review_rounds >= limits.max_review_rounds:
        body = (
            f"Task `{task.id}` is blocked: its review kept rejecting after "
            f"{result.review_rounds} rounds (cap {limits.max_review_rounds})"
        )
        follow_up = "Check the task run, then set the task back to `todo` on the dashboard"
    else:
        body = (
            f"Task `{task.id}` is blocked: its child run failed after {task.attempts} "
            f"attempts (cap {limits.max_attempts_per_task})"
        )
        follow_up = "Check the task run, then set the task back to `todo` on the dashboard"
    return neutralise(f"{body}.\n\n{follow_up} to retry.")


def _limit_notice(reason: str, totals: Totals) -> str:
    """The one notice for a stop: the limit that stopped the loop plus the totals (R2)."""
    if DEPENDENCY_WAIT in reason:
        # A dependency wait needs nothing from the human: the merge-wake
        # workflow (#1585) re-runs the epic when the PR merges.
        return neutralise(
            f"Epic loop paused: {reason}.\n\n"
            "The engine re-runs the epic automatically when the dependency's PR is "
            "merged; no command is needed."
        )
    return neutralise(
        f"Epic loop stopped: {reason}.\n\n"
        f"Totals: {totals.child_runs} child runs, {totals.agent_turns} agent turns, "
        f"${totals.cost_usd:.2f}.\n\n"
        "Raise the limit in `epic:` (`.nebuko/nebuko.yaml`) and run "
        "`/nebuko resume --personal`, then `/nebuko run workflow --name epic` again."
    )


def _completion_notice(state: EpicState) -> str:
    """The human-action notice once the epic is complete: merge the docs PR, or delete it.

    The engine closes, merges and deletes nothing itself (K1); the human chooses.
    """
    pr = f"#{state.docs_pr}" if state.docs_pr is not None else "the docs PR"
    branch = epic_branch_name(state.docs.epic, "docs") if state.docs is not None else "the docs branch"
    return neutralise(
        f"Epic complete: all {len(state.tasks)} tasks are done.\n\n"
        "Nothing has been merged, closed or deleted. Choose one:\n\n"
        f"- **Merge**: refactor the epic docs into project documentation, then merge the docs PR {pr}.\n"
        f"- **Delete**: close the docs PR {pr} on GitHub, then delete the branch `{branch}`. "
        "The links stay valid: they are pinned to a commit that "
        "`refs/pull/<n>/head` keeps reachable."
    )


def _notice_needed(state: EpicState, plan: LoopPlan) -> bool:
    """False when the stop was already announced, so a run does not re-post.

    A budget stop is announced once (``limit_notified``); a blocked task keeps
    its own per-task dedupe (``pinged``). A halt was announced by the stop
    command itself, so the loop stays silent. The completion notice needs the
    epic docs and is posted once (``completion_notified``).
    """
    if state.halted:
        return False
    if plan.all_done:
        return state.docs is not None and not state.completion_notified
    if plan.budget and state.limit_notified:
        return False
    if any(task.state == "blocked" and task.id in state.pinged for task in state.tasks):
        return False
    return bool(plan.stop_reason)


def _mark_limit_notified(epic: EpicRef) -> None:
    """Record the budget notice so a later run at the limit posts nothing."""

    def mark(current: EpicState) -> EpicState:
        if current.limit_notified:
            return current
        return current.model_copy(update={"limit_notified": True})

    _write(epic, mark)


def _mark_completion_notified(epic: EpicRef) -> None:
    """Record the completion notice so a later run of a complete epic posts nothing."""

    def mark(current: EpicState) -> EpicState:
        if current.completion_notified:
            return current
        return current.model_copy(update={"completion_notified": True})

    _write(epic, mark)


def _record_child_totals(epic: EpicRef, issue: int) -> None:
    """Fold one finished child's agent turns and cost into the epic's counters (R2).

    ``child_totals`` keeps what was already folded per child: a resumed child
    reports its whole history again, so only the increase is added.
    """
    try:
        totals = fold_child_totals(
            getattr(_last_state(issue, epic.repo), "history", None) or (),
            get_issue_comments(epic.repo, issue),
        )
    except Exception as exc:  # noqa: BLE001 - an unreadable child must not stop the epic
        print(f"epic loop: could not fold totals of #{issue}: {exc}", file=sys.stderr)
        return
    key = str(issue)

    def mark(current: EpicState) -> EpicState:
        seen = current.child_totals.get(key) or Totals()
        turns = max(0, totals.agent_turns - seen.agent_turns)
        cost = max(0.0, totals.cost_usd - seen.cost_usd)
        if not (turns or cost):
            return current
        counters = Totals(
            child_runs=current.counters.child_runs,
            agent_turns=current.counters.agent_turns + turns,
            cost_usd=current.counters.cost_usd + cost,
        )
        return current.model_copy(
            update={
                "counters": counters,
                "child_totals": {**current.child_totals, key: totals},
            }
        )

    _write(epic, mark)


def _halt(epic: EpicRef) -> bool:
    """Halt the epic's dispatch; False when it was already halted (R3).

    Raises ``LookupError`` when the issue carries no dashboard: a stop command
    must never turn an ordinary issue into an epic.
    """
    if _existing_state(epic) is None:
        raise LookupError(f"{epic} is not an epic (no dashboard region)")

    changed: list[bool] = []

    def mark(current: EpicState) -> EpicState:
        if current.halted:
            return current
        changed.append(True)
        return current.model_copy(update={"halted": True})

    _write(epic, mark)
    return bool(changed)


def _reset_halt(epic: EpicRef) -> bool:
    """Clear a stop and the one-shot budget notice; False when neither was set (R4).

    Counters are kept: raising a limit means editing ``epic:`` in the manifest.
    """
    if _existing_state(epic) is None:
        raise LookupError(f"{epic} is not an epic (no dashboard region)")

    changed: list[bool] = []

    def mark(current: EpicState) -> EpicState:
        if not (current.halted or current.limit_notified):
            return current
        changed.append(True)
        return current.model_copy(update={"halted": False, "limit_notified": False})

    _write(epic, mark)
    return bool(changed)


def _existing_state(epic: EpicRef) -> Optional[EpicState]:
    """The epic's stored state, or None when the issue has no dashboard region."""
    issue = get_issue(epic.repo, epic.number)
    if issue is None:
        raise LookupError(f"could not read epic {epic}")
    return region.extract(issue.get("body") or "")


def _load_limits(root: Path = Path(".")) -> EpicLimits:
    """``epic:`` limits from ``.nebuko/nebuko.yaml`` in the checkout; defaults when absent."""
    from nebuko.engine.models import NebukoManifest

    path = root / ".nebuko" / "nebuko.yaml"
    if not path.is_file():
        return EpicLimits()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return NebukoManifest.model_validate(data).epic


def _last_state(issue: int, repo: str):
    """The task issue's recorded workflow state, or None when it has none."""
    try:
        return load_state_from_issue(issue, repo)
    except (LookupError, ValueError):
        return None


def _resumable(state) -> bool:
    """True when ``/nebuko resume`` may re-run the step ``state`` stopped on.

    The same shapes the resolver accepts: a ``hold`` verdict and an incomplete
    halt (soft timeout, interruption, agent checkpoint or failure).
    """
    from nebuko.engine.lib.workflow_state import IncompleteReason

    outcome = getattr(state, "turn_outcome", None)
    if outcome is None:
        return False
    if _appreciation(state) == "hold":
        return True
    return getattr(outcome, "incomplete_reason", None) in (
        IncompleteReason.SOFT_TIMEOUT,
        IncompleteReason.INTERRUPTED,
        IncompleteReason.AGENT_CHECKPOINT,
        IncompleteReason.FAILURE,
    )


def _child_command(resume_state) -> str:
    """The command the child runs: start, resume the held step, or re-enter it by name."""
    step = str(getattr(resume_state, "step", "") or "")
    if not step:
        return CHILD_START
    if _resumable(resume_state):
        return CHILD_RESUME
    return f"{CHILD_START} --step {step}"


def _doc_links(state: EpicState) -> Optional[EpicDocLinks]:
    """The epic docs links the dashboard records, or None when the epic has no docs (Q2)."""
    return state.docs


def _payload(
    epic: EpicRef, state: EpicState, task: EpicTask, issue: int, command: str = CHILD_START
) -> dict:
    """The synthetic dispatch payload: the child's command plus its epic context block."""
    payload = {
        "prompt_body": command,
        "actor": epic.repo.split("/", 1)[0],
        "epic": str(epic),
        "task": task.id,
        "org_repo": epic.repo,
        "issue_number": issue,
        "plan_link": _plan_link(epic),
        "dep_refs": [_dep_ref(state, dep) for dep in task.depends_on],
    }
    docs = _doc_links(state)
    if docs is not None:
        payload["docs"] = docs.model_dump(mode="json")
        payload["task_file"] = task_file_name(task)
    return payload


def _child_env(
    env_snapshot: Mapping[str, str], epic: EpicRef, issue: int, workdir: Path, event_path: Path
) -> dict[str, str]:
    """The child's environment: a reset copy of the outer env, bound to the task issue."""
    env = {key: value for key, value in env_snapshot.items() if key not in _OUTER_STEP_ENV}
    env.update(
        {
            "REPO_NAME": epic.repo,
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_EVENT_NAME": "repository_dispatch",
            "TARGET_ISSUE": str(issue),
            "TARGET_NUMBER": str(issue),
            # Per-task artifacts and the state hand-off never mix with the epic's.
            "RUNNER_TEMP": str(workdir),
            # The loop decides when the child continues; the lane posts no continue token.
            "WORKFLOW_NO_CONTINUE": "1",
        }
    )
    return env


def _probe(adapter: object) -> Callable[[], frozenset[str]]:
    """The child thread's human comment ids, for the driver's human-comment stop."""

    def probe() -> frozenset[str]:
        entries = adapter.load_history()  # type: ignore[attr-defined]
        return frozenset(
            entry.comment_id
            for entry in entries
            if entry.comment_id
            and BOT_MARKER not in entry.body.partition("\n")[0]
            and not entry.author.endswith("[bot]")
        )

    return probe


def run_child(epic: EpicRef, task: EpicTask, env_snapshot: Mapping[str, str]) -> RunOutcome:
    """Run ``epic-task`` on ``task``'s issue in this process; return its last outcome.

    ``env_snapshot`` is the outer step's environment: the child gets a reset copy
    of it, ``TARGET_ISSUE`` bound to the task's issue and a synthetic dispatch
    event carrying the epic context, so its prompts render ``{{ epic_context }}``
    unchanged. A resumed task is not special-cased: the child's own state on the
    task issue already names the step it stopped on, and the resolver follows it.
    """
    from nebuko.adapters import build_adapter
    from nebuko.engine.lib.config import HistoryWindowConfig
    from nebuko.engine.paths import repo_root
    from nebuko.engine.run_loop import Engine
    from nebuko.engine.step_driver import DriverConfig, StepDriver

    issue = _child_issue(task, epic.repo)
    if issue is None:
        raise ValueError(f"task {task.id} is not an issue of {epic.repo}")
    _, state = _read(epic)
    workdir = Path(tempfile.mkdtemp(prefix="nebuko-epic-"))
    event_path = workdir / "epic-child-event.json"
    command = _child_command(_last_state(issue, epic.repo))
    payload = {"client_payload": _payload(epic, state, task, issue, command)}
    event_path.write_text(json.dumps(payload), encoding="utf-8")
    env = _child_env(env_snapshot, epic, issue, workdir, event_path)
    window = HistoryWindowConfig.from_env(env)

    def adapter():
        return build_adapter("github", repo=epic.repo, event_path=event_path, target_issue=issue)

    def make_engine(index: int) -> Engine:
        return Engine(
            adapter=adapter(),
            repo_root=repo_root(),
            env=dict(env),
            history_limit=window.normalized_count(),
            render_limit=window.render_limit(),
        )

    refresher = TokenRefresher.from_env(env)
    driver = StepDriver(
        DriverConfig(enabled=True, step_budget_s=0.0, max_steps=CHILD_MAX_STEPS),
        engine_factory=make_engine,
        # Built per call: a probe's adapter caches the token it was made with.
        adapter_probe=lambda: _probe(adapter())(),
        clock=lambda: 0.0,
        notify=lambda body: adapter().post(body),
        origin=0.0,
        refresher=refresher.refresh if refresher is not None else None,
    )
    saved = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(env)
        return driver.run()
    finally:
        os.environ.clear()
        os.environ.update(saved)


def merged_refs(repo: str, number: int) -> set[str]:
    """Ids and refs of the dashboard rows whose tracked PR is merged."""
    merged = {
        str(row.get(key) or "")
        for row in collect_status(repo, number).get("refs", [])
        if row.get("status") == "merged"
        for key in ("id", "ref")
    }
    merged.discard("")
    return merged


def _run_time_notice(task_id: str) -> str:
    """The notice for a loop that stops because the job has no run time left for a child."""
    return neutralise(
        f"Epic loop paused before task {task_id}: the job's remaining run time cannot fit "
        "another child task. Dispatch the epic again to continue."
    )


def _evidence(task: EpicTask, outcome: Optional[RunOutcome]) -> str:
    """The link a ``done`` task records: its PR when the child opened one."""
    pr = getattr(getattr(outcome, "state", None), "pull_request", None)
    return str(getattr(pr, "url", "") or "") or task.ref


def _repin_docs(epic: EpicRef) -> None:
    """Pin the docs links to the docs PR head, so a human-applied suggestion is what a child sees.

    A failed lookup keeps the old ref and warns: the docs bookkeeping never blocks a task.
    """
    _, state = _read(epic)
    if state.docs is None or state.docs_pr is None:
        return
    head = current_docs_pr_head(epic.repo, state.docs_pr)
    if head is None:
        print(f"epic loop: could not read the docs PR head; keeping docs ref {state.docs.ref}", file=sys.stderr)
        return
    if head != state.docs.ref:
        _write(epic, lambda current: repin_docs_ref(current, head))


def _run_task(
    epic: EpicRef, task: EpicTask, limits: EpicLimits, env_snapshot: Mapping[str, str]
) -> tuple[TaskResult, Optional[RunOutcome]]:
    """Run one child; a crashed child is a mechanical failure the loop may retry (R5)."""
    try:
        outcome = run_child(epic, task, env_snapshot)
    except Exception as exc:  # noqa: BLE001 - a broken child must not kill the loop
        print(f"epic loop: task {task.id} did not finish: {exc}", file=sys.stderr)
        return TaskResult(kind="mechanical", note=neutralise(f"child run crashed: {exc}")), None
    return classify(outcome, limits), outcome


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_target_args(parser)
    args = parser.parse_args(argv)
    try:
        repo, number = resolve_target(args)
        epic = EpicRef(repo, number)
        limits = _load_limits()
        if not limits.autonomous:
            print("epic loop: autonomous runs are off (set epic.autonomous: true to enable)")
            return 0
        # The outer loop's own calls (gh) read GH_TOKEN, so it is refreshed here too (#1635).
        refresher = TokenRefresher.from_env(os.environ)
        env_snapshot = dict(os.environ)
        ran: list[str] = []
        while True:
            if refresher is not None:
                refresher.refresh(os.environ)
                env_snapshot = dict(os.environ)
            _, state = _read(epic)
            plan = plan_next(state, merged_refs(repo, number), limits, state.counters)
            if plan.task_id is None:
                if _notice_needed(state, plan):
                    if plan.all_done:
                        post_comment(repo, number, _completion_notice(state))
                        _mark_completion_notified(epic)
                    else:
                        post_comment(repo, number, _limit_notice(plan.stop_reason or "", state.counters))
                        if plan.budget:
                            _mark_limit_notified(epic)
                break
            if not child_can_start():
                post_comment(repo, number, _run_time_notice(plan.task_id))
                break
            claimed = _claim(epic, plan.task_id)
            if claimed is None:
                break
            ran.append(claimed.id)
            _repin_docs(epic)
            result, outcome = _run_task(epic, claimed, limits, env_snapshot)
            if refresher is not None:
                # A child can outlive the token it started with; the outer calls after it need a fresh one.
                refresher.refresh(os.environ)
            child_issue = _child_issue(claimed, repo)
            if child_issue is not None:
                _record_child_totals(epic, child_issue)
            note = neutralise(result.note)
            if result.kind == "done":
                _set_state(epic, claimed.id, "done", evidence=_evidence(claimed, outcome))
                continue
            if result.kind == "gated":
                _set_state(epic, claimed.id, "gated", note=note or "child held for input")
                if _mark_pinged(epic, claimed.id):
                    post_comment(repo, number, _ping(claimed, limits, result))
                break
            if claimed.attempts >= limits.max_attempts_per_task or (
                result.review_rounds >= limits.max_review_rounds
            ):
                _set_state(epic, claimed.id, "blocked", note=note or "child run failed")
                if _mark_pinged(epic, claimed.id):
                    post_comment(repo, number, _ping(claimed, limits, result))
                break
            # Below both caps the loop retries the task; the child's state on the
            # task issue is the resume point, so it picks up where it stopped.
            _set_state(epic, claimed.id, "todo", note=note or "child run failed; retrying")
    except (ValueError, LookupError, EpicWriteError, TokenRefreshError) as exc:
        print(f"epic loop: {exc}", file=sys.stderr)
        return 1
    print(f"epic loop: ran {', '.join(ran) or 'nothing'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
