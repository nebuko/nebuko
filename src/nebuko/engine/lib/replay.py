"""Deterministic, no-LLM replay of the engine's per-invocation decisions (issue #1314).

Answering "what tier / agent / config would the engine resolve for this step?"
used to require hand-written scratch scripts: extract the ``WORKFLOW_STATE``
block from the issue, hand-build ``prev_state`` / ``turn_outcome`` inputs, and
clear gate state by trial and error before ``resolve_config`` returned anything
useful.

This module is the read-only replacement. Given a workflow state (from an issue
number or a local JSON file) it rebuilds, for one history entry or all of them,
the ``prev_state`` as it stood *before* that invocation — through the same code
path the live run used, including the human-gate lock — and then runs
``resolve_config`` over it. One row per invocation reports the step, agent, base
tier, recorded delta, trigger + rationale, final ``CONFIG_COMPLEXITY`` and the
next step/agent.

Usage::

    uv run python -m nebuko.engine.lib.replay --issue 1299 --entry 14
    uv run python -m nebuko.engine.lib.replay --state state.json --all-entries
    uv run python -m nebuko.engine.lib.replay --state state.json --json

Non-goals: no LLM calls, no agent execution, no GitHub mutations. ``--state``
runs fully offline.

Fidelity limits (all deterministic, all reported in the header):

* Entry 0 is the seed invocation — the live run started from a human command
  and a trigger body, neither of which is recorded in state, so it is listed
  without a resolution.
* The trigger of every later invocation is reconstructed from the previous
  entry: a recorded :class:`GateDecision` that consumed its hold means a human
  ``/nebuko approve|reject gate``; a parked outcome that only a human can clear
  (``hold`` or a crashed run) means ``/nebuko resume``; everything else is the
  engine's own bot trigger. Rows whose trigger was reconstructed say so.
* A pending ``function_call`` hand-off and the per-step ``soft_retry`` counter
  are not recorded per history entry, so they cannot be reconstructed.
* ``parent_workflow``/``parent_workflow_step`` are derived from the recorded
  position chain rather than from the (unrecorded) state fields.
* A legacy snapshot that recorded neither a gate lock nor a gate decision is
  replayed without a lock: the live writer arms one when a gated step
  completes, so inventing it would report a hold the run never had.
* The replay uses the *checkout's* complexity policy, which may differ from the
  one pinned when the run happened; the header says so when it does.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Iterator, Optional, Sequence

from nebuko.engine.lib.complexity_governor.complexity_governor import (
    ComplexityAdjustment,
    tier_index,
)
from nebuko.engine.lib.config.sub_domains.complexity_policy.complexity_policy import (
    TIERS,
)
from nebuko.engine.lib.resolve_config import resolve_config
from nebuko.engine.lib.workflow_state import (
    Appreciation,
    GateDecision,
    GateLock,
    IncompleteReason,
    TurnStatus,
    WorkflowState,
)
from nebuko.engine.lib.workflow_state.features.get_last_state.get_last_state import (
    extract_latest_state_from_comments,
)
from nebuko.engine.lib.workflow_state.workflow_state import (
    STATE_MARKER_END,
    STATE_MARKER_START,
    STATE_SCHEMA_VERSION,
)

__all__ = [
    "ReplayRow",
    "PolicyProvenance",
    "load_state_from_text",
    "load_state_from_issue",
    "invocation_trigger",
    "InvocationTrigger",
    "rebuild_prev_state",
    "replay_entry",
    "replay_entries",
    "render_table",
    "render_provenance",
    "main",
]

#: Env vars that change what a replay resolves. Reported in the header so a
#: discrepancy against a live run can be attributed to the environment.
_PROVENANCE_ENV = (
    "AGENT_CONFIG_PATH",
    "WORKFLOWS_DIR",
    "LOCAL_WORKFLOWS_DIR",
    "MAX_SOFT_RETRIES",
    "COMPLEXITY_CONTEXT_SIGNALS",
)

#: The engine's own marker, so the replayed body classifies as a bot comment
#: exactly like the comment the live run was triggered from.
_TRIGGER_MARKER = "<!-- bot-workflow-terminal -->"

#: Human commands a replayed invocation may have been started by. The live
#: trigger body is not recorded, so it is reconstructed from the previous
#: entry's state (see :func:`invocation_trigger`).
_RESUME_TRIGGER = "/nebuko resume\n"
_RUN_TRIGGER = "/nebuko run workflow --name {name}\n"
_GATE_TRIGGERS = {
    "approved": "/nebuko approve gate\n",
    "rejected": "/nebuko reject gate\n",
}

#: Repository association the replay assumes for a reconstructed gate command.
#: ``MEMBER`` is in ``DEFAULT_GATE_ALLOWLIST``; the deciding login comes from
#: the recorded :class:`GateDecision` when there is one.
_REPLAY_GATE_ASSOCIATION = "MEMBER"


# ── State loading ─────────────────────────────────────────────────────────


def load_state_from_text(text: str) -> Optional[WorkflowState]:
    """Parse a workflow state from a marked comment body or a bare JSON file.

    Accepts every shape a user is likely to have at hand: a full issue/comment
    body carrying the ``WORKFLOW_STATE`` markers, a bare state document, or a
    wrapper object with a ``state`` key.
    """
    if not text or not text.strip():
        return None
    from_body = extract_latest_state_from_comments([{"body": text}])
    if from_body is not None:
        return from_body
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(data, dict) and isinstance(data.get("state"), dict):
        data = data["state"]
    if not isinstance(data, dict):
        return None
    try:
        return WorkflowState.model_validate(data)
    except Exception:  # noqa: BLE001 - an unparseable file is a user error
        return None


def load_state_from_issue(
    issue_number: int,
    repo: Optional[str] = None,
    *,
    transport: Any = None,
) -> Optional[WorkflowState]:
    """Fetch an issue's body + comments and extract the latest workflow state.

    The state lives in the newest comment carrying the ``WORKFLOW_STATE``
    markers; the issue body itself is included so a state seeded in the
    description is found too. Network access happens only here.
    """
    from nebuko.engine.lib.github_client import get_issue, get_issue_comments

    repo = repo or os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        raise ValueError(
            "--repo (or GITHUB_REPOSITORY) is required to replay from an issue"
        )
    issue = get_issue(repo, issue_number, transport=transport) or {}
    comments = get_issue_comments(repo, issue_number, transport=transport)
    bodies = [{"body": issue.get("body") or ""}, *comments]
    return extract_latest_state_from_comments(bodies)


# ── prev_state reconstruction ─────────────────────────────────────────────


def _pending_decision(
    decisions: Sequence[GateDecision],
    entry_comment_ids: Sequence[int],
    next_comment_ids: Sequence[int],
) -> Optional[GateDecision]:
    """The decision that *is* the trigger of the invocation after ``entry``.

    A hold is released only by a human ``/nebuko approve|reject gate`` command,
    so a decision ordered after the entry's own output comments (and before the
    next entry's) was that command — its comment is the next invocation's
    trigger, not a fact the invocation already saw.
    """
    entry_ids = [cid for cid in entry_comment_ids if cid]
    next_ids = [cid for cid in next_comment_ids if cid]
    lower = max(entry_ids) if entry_ids else None
    upper = min(next_ids) if next_ids else None
    for decision in decisions:
        if decision.comment_id is None:
            return decision
        if lower is not None and decision.comment_id <= lower:
            continue
        if upper is not None and decision.comment_id >= upper:
            continue
        return decision
    return None


@dataclass(frozen=True)
class _GateState:
    """The root gate lock as it stood before one invocation, plus its trigger."""

    gate: Optional[GateLock] = None
    #: The gate command that starts this invocation (None for other triggers).
    decision: Optional[GateDecision] = None
    note: str = ""


def _gate_before(
    state: WorkflowState,
    entry,
    next_entry,
    workflow: str,
    position: list,
    workflows_dir: str,
    local_workflows_dir: Optional[str],
    consumed: Sequence[GateDecision] = (),
) -> _GateState:
    """The root gate lock as it stood before the invocation that followed ``entry``.

    Mirrors the live arming rule: a ``human_gate: true`` step raises the lock
    when it completes, and only a recorded :class:`GateDecision` for that exact
    hold releases it. A crashed run has nothing to approve, so it carries no
    fresh lock (``apply_gate_lock``). ``consult_rounds``/``last_handoff`` are
    not recorded per entry, so an armed reconstruction starts with a fresh
    budget.

    When the release decision is the *next* invocation's trigger, the lock is
    reported armed and the decision is returned so the caller can rebuild that
    command.
    """
    from nebuko.engine.lib.resolve_config.features.resolve_route.resolve_route import (
        _is_human_gate_step,
    )

    step = entry.step or (position[-1].step if position else "")
    if not (workflow and step):
        return _GateState()
    if not _is_human_gate_step(workflow, step, workflows_dir, local_workflows_dir):
        return _GateState()
    if state.gate is None and not (state.gate_history or []):
        # The live writer arms the lock when a gated step completes
        # (``apply_gate_lock``), so a run that recorded neither a lock nor a
        # decision never had one: a legacy snapshot predating issue #1003, or a
        # run whose gated step was released. Arming one here would invent a
        # hold the live run never saw.
        return _GateState(note="no gate lock recorded in this run's state")
    outcome = entry.turn_outcome
    if outcome is not None and outcome.status == TurnStatus.INCOMPLETE:
        if outcome.incomplete_reason == IncompleteReason.FAILURE:
            return _GateState()
    decisions = [
        decision
        for decision in (state.gate_history or [])
        if decision.is_for(workflow, step, position)
        and not any(decision is done for done in consumed)
    ]
    pending = _pending_decision(
        decisions,
        list(entry.comment_ids or []),
        list(next_entry.comment_ids or []) if next_entry is not None else [],
    )
    if pending is not None:
        return _GateState(gate=GateLock(step=step), decision=pending)
    # No decision is this invocation's trigger, so the hold the entry raised is
    # still armed — whether an older decision released an earlier instance or
    # a later one releases this one.
    return _GateState(gate=GateLock(step=step))


def rebuild_prev_state(
    state: WorkflowState,
    index: int,
    workflows_dir: str,
    local_workflows_dir: Optional[str] = None,
) -> Optional[WorkflowState]:
    """The state as it stood before invocation ``index`` (0-based).

    ``history`` is the replayable log of every completed invocation, so the
    state consumed by invocation ``index`` is exactly ``history[:index]`` plus
    the facts the previous entry recorded: its step/agent/position, its turn
    outcome and its run preferences. Returns ``None`` for the seed invocation
    (index 0), which had no prior state.
    """
    rebuilt = _rebuild(state, index, workflows_dir, local_workflows_dir)
    return None if rebuilt is None else rebuilt[0]


def _decisions_before_trigger(
    gate_history: Sequence[GateDecision], trigger: Optional[GateDecision]
) -> list[GateDecision]:
    """The decisions recorded before invocation's own gate trigger.

    ``gate_history`` is append-only, so every decision after the trigger was
    recorded later. Keeping those would show the resolver a hold that the live
    run never saw: the single-shot guard then skips a re-run that the live run
    applied (the entry-3 mismatch on #1543). With no gate trigger there is no
    cut point, so the whole history is kept.
    """
    for index, decision in enumerate(gate_history):
        if decision is trigger:
            return list(gate_history[:index])
    return list(gate_history)


def _rebuild(
    state: WorkflowState,
    index: int,
    workflows_dir: str,
    local_workflows_dir: Optional[str],
) -> Optional[tuple[WorkflowState, _GateState]]:
    """``(prev_state, gate)`` for invocation ``index``; ``None`` for the seed."""
    return _rebuild_after(
        state,
        index,
        workflows_dir,
        local_workflows_dir,
        _consumed_decisions(state, index, workflows_dir, local_workflows_dir),
    )


def _consumed_decisions(
    state: WorkflowState,
    index: int,
    workflows_dir: str,
    local_workflows_dir: Optional[str],
) -> list[GateDecision]:
    """Decisions that triggered invocations before ``index``.

    A decision triggers exactly one invocation. Legacy decisions carry no
    comment id, so the replay pairs each invocation with the first decision no
    earlier invocation consumed, in the order the history recorded them.
    """
    consumed: list[GateDecision] = []
    for earlier in range(1, index):
        rebuilt = _rebuild_after(
            state, earlier, workflows_dir, local_workflows_dir, consumed
        )
        if rebuilt is not None and rebuilt[1].decision is not None:
            consumed.append(rebuilt[1].decision)
    return consumed


def _rebuild_after(
    state: WorkflowState,
    index: int,
    workflows_dir: str,
    local_workflows_dir: Optional[str],
    consumed: Sequence[GateDecision],
) -> Optional[tuple[WorkflowState, _GateState]]:
    """The body of :func:`_rebuild`, given the decisions earlier invocations used."""
    if index <= 0:
        return None
    history = list(state.history)
    if index > len(history):
        raise IndexError(
            f"entry {index} out of range: state has {len(history)} history entries"
        )
    prior = history[:index]
    last = prior[-1]
    position = list(last.position or [])
    if not position:
        # A legacy entry can record no position at all (a human command that
        # advanced the workflow). The position it consumed is the last one the
        # log still names, so fall back to it instead of the run's final step.
        for earlier in reversed(prior[:-1]):
            if earlier.position:
                position = list(earlier.position)
                # A script entry (#1543) ran a step of the innermost frame's
                # workflow, so its step replaces the leaf's step.
                if last.step and last.agent == "script":
                    position[-1] = position[-1].model_copy(update={"step": last.step})
                break
    workflow = position[-1].workflow if position else state.workflow
    # A legacy entry can carry an empty scalar step while its position still
    # names the step that ran; recover it the way ``build_state`` does. The
    # gate reconstruction reads the same recovered step.
    step = last.step or (position[-1].step if position else "")
    parent_workflow = position[-2].workflow if len(position) >= 2 else None
    parent_step = position[-2].step if len(position) >= 2 else None
    gate = _gate_before(
        state,
        last,
        history[index] if index < len(history) else None,
        workflow,
        position,
        workflows_dir,
        local_workflows_dir,
        consumed=consumed,
    )
    prev_state = WorkflowState(
        run_id=index,
        schema_version=STATE_SCHEMA_VERSION,
        workflow=workflow,
        step=step,
        agent=last.agent,
        history=prior,
        position=position,
        parent_workflow=parent_workflow,
        parent_workflow_step=parent_step,
        turn_outcome=last.turn_outcome,
        prefs=last.prefs,
        gate=gate.gate,
        gate_decision=state.gate_decision,
        # A decision that *is* this invocation's trigger was not yet recorded
        # when the live run resolved it (build_state appends it afterwards), so
        # it must not appear in the state the resolver sees — the gate path
        # refuses a hold that already carries a decision (single-shot).
        gate_history=_decisions_before_trigger(state.gate_history or [], gate.decision),
        scaffold_branch=state.scaffold_branch,
        issue=state.issue,
        pull_request=state.pull_request,
        started_by=state.started_by,
        workflow_ref=state.workflow_ref,
        circuit_breaker=state.circuit_breaker,
        complexity_policy=state.complexity_policy,
        pinned_comment_ids=list(state.pinned_comment_ids or []),
        current_context=dict(state.current_context or {}),
        thread=list(state.thread or []),
    )
    return prev_state, gate


def trigger_body_for(prev_state: WorkflowState, *, bot_marker: bool = True) -> str:
    """A trigger body carrying ``prev_state``: optional bot marker + state block."""
    payload = prev_state.model_dump(mode="json", exclude_defaults=True)
    prefix = (_TRIGGER_MARKER + "\n") if bot_marker else ""
    return (
        prefix
        + STATE_MARKER_START
        + "\n"
        + json.dumps(payload)
        + "\n"
        + STATE_MARKER_END
        + "\n"
    )


@dataclass(frozen=True)
class InvocationTrigger:
    """The trigger the live run consumed, reconstructed from the prior entry."""

    body: str
    is_bot: bool
    #: ``bot`` (engine auto-dispatch), ``resume``, ``gate`` or ``seed``.
    kind: str = "bot"
    #: The recorded gate decision, when ``kind == "gate"``.
    decision: Optional[GateDecision] = None
    note: str = ""


def _run_trigger(state: WorkflowState, prev_state: WorkflowState) -> InvocationTrigger:
    """A human ``/nebuko run workflow --name <wf>`` starting a fresh run.

    The name is the state's latest workflow: a run that started after a
    finished one is the only invocation a terminal state can be followed by.
    """
    return InvocationTrigger(
        body=_RUN_TRIGGER.format(name=state.workflow)
        + trigger_body_for(prev_state, bot_marker=False),
        is_bot=False,
        kind="run",
    )


def _is_terminal(result: dict[str, Any]) -> bool:
    return (
        result.get("SKIP_AGENT") == "true"
        and result.get("REASON") == "Terminal step reached"
    )


def _is_human_only_halt(prev_state: WorkflowState) -> bool:
    """True when only a human ``/nebuko resume`` can start the next invocation.

    A crashed run and an ``awaiting_input`` hold park the step until a human
    resumes it. A soft time-kill / interruption / checkpoint does *not*: the
    engine retries it in place while the per-step budget lasts, and that
    counter is not recorded per entry, so those stay on the bot trigger.
    """
    outcome = prev_state.turn_outcome
    if outcome is None:
        return False
    if outcome.status == TurnStatus.COMPLETED:
        return outcome.appreciation == Appreciation.HOLD
    return outcome.incomplete_reason == IncompleteReason.FAILURE


def invocation_trigger(
    state: WorkflowState,
    index: int,
    workflows_dir: str,
    local_workflows_dir: Optional[str] = None,
) -> Optional[InvocationTrigger]:
    """The trigger of invocation ``index``, rebuilt from the entry before it.

    The live trigger body is not persisted, so it is derived from the previous
    entry's recorded facts: a gate decision that consumed its hold means a
    human ``/nebuko approve|reject gate``; a parked outcome only a human can
    clear means ``/nebuko resume``; anything else is the engine's own bot
    trigger. Returns ``None`` for the seed invocation.
    """
    rebuilt = _rebuild(state, index, workflows_dir, local_workflows_dir)
    if rebuilt is None:
        return None
    prev_state, gate = rebuilt
    if gate.decision is not None:
        # A gate command is a human comment: it must not carry the bot marker,
        # which would classify the body as machine-authored and make the
        # identity check reject the very decision being replayed.
        return InvocationTrigger(
            body=_GATE_TRIGGERS[gate.decision.status]
            + trigger_body_for(prev_state, bot_marker=False),
            is_bot=False,
            kind="gate",
            decision=gate.decision,
        )
    if gate.gate is None and _is_human_only_halt(prev_state):
        return InvocationTrigger(
            body=_RESUME_TRIGGER + trigger_body_for(prev_state, bot_marker=False),
            is_bot=False,
            kind="resume",
        )
    return InvocationTrigger(
        body=trigger_body_for(prev_state),
        is_bot=True,
        kind="bot",
        note=gate.note,
    )


@contextmanager
def _no_secret_preflight() -> Iterator[None]:
    """Skip the personal-lane secret preflight for the duration of a replay.

    The preflight refuses a config whose secret the replaying machine lacks,
    but a replay calls no LLM and needs no secret. Without this, a replay of a
    personal run is skipped on any machine that lacks the run's secret.
    """
    import importlib
    from unittest import mock

    # ``resolve_config`` is re-exported as a function, shadowing the submodule
    # on the package, so the module is looked up through ``sys.modules``.
    module = importlib.import_module(
        "nebuko.engine.lib.resolve_config.resolve_config"
    )
    with mock.patch.object(module, "check_personal_secrets", return_value=None):
        yield


@contextmanager
def _gate_author_env(decision: Optional[GateDecision]) -> Iterator[None]:
    """Expose a recorded gate decision's author to the identity check.

    ``resolve_config`` reads the author from the CI event env; the replay has
    only the recorded decision, so it is mapped back onto those variables.
    """
    if decision is None:
        yield
        return
    from nebuko.engine.lib.resolve_config.features.resolve_route.resolve_route import (
        _AUTHOR_ASSOCIATION_ENV,
        _AUTHOR_LOGIN_ENV,
        _AUTHOR_TYPE_ENV,
        _TRIGGER_COMMENT_ID_ENV,
    )

    values = {
        _AUTHOR_LOGIN_ENV: decision.decided_by,
        _AUTHOR_TYPE_ENV: "User",
        _AUTHOR_ASSOCIATION_ENV: _REPLAY_GATE_ASSOCIATION,
        _TRIGGER_COMMENT_ID_ENV: (
            str(decision.comment_id) if decision.comment_id is not None else ""
        ),
    }
    previous = {name: os.environ.get(name) for name in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


# ── One invocation ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ReplayRow:
    """One replayed invocation, ready for the table."""

    entry: int
    step: str
    agent: str
    base_tier: str
    recorded_delta: Optional[int]
    replay_delta: Optional[int]
    trigger: str
    rationale: str
    config_complexity: str
    next_step: str
    next_agent: str
    resolved_step: str = ""
    resolved_agent: str = ""
    skip_kind: str = ""
    #: How the invocation was started: ``seed``, ``bot``, ``resume`` or ``gate``.
    trigger_kind: str = ""
    note: str = ""

    @property
    def matches(self) -> bool:
        """True when the replay resolved the step/agent the run actually executed."""
        if not self.resolved_step and not self.resolved_agent:
            return True
        return (
            self.resolved_step == self.step and self.resolved_agent == self.agent
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "entry": self.entry,
            "step": self.step,
            "agent": self.agent,
            "base_tier": self.base_tier,
            "recorded_delta": self.recorded_delta,
            "replay_delta": self.replay_delta,
            "trigger": self.trigger,
            "rationale": self.rationale,
            "config_complexity": self.config_complexity,
            "next_step": self.next_step,
            "next_agent": self.next_agent,
            "resolved_step": self.resolved_step,
            "resolved_agent": self.resolved_agent,
            "skip_kind": self.skip_kind,
            "trigger_kind": self.trigger_kind,
            "matches": self.matches,
            "note": self.note,
        }


def _base_tier(effective: str, adjustment: Optional[ComplexityAdjustment]) -> str:
    """Invert the governor overlay: the tier the workflow itself declared."""
    if not effective:
        return ""
    if adjustment is None:
        return effective
    index = max(0, min(len(TIERS) - 1, tier_index(effective) - adjustment.delta))
    return TIERS[index]


def _entry_step(entry) -> str:
    """The step a history entry ran, recovering a legacy empty scalar step."""
    if entry is None:
        return ""
    position = list(entry.position or [])
    return entry.step or (position[-1].step if position else "")


def _next_agent(
    workflow: str,
    step_name: str,
    workflows_dir: str,
    local_workflows_dir: Optional[str],
) -> str:
    """Best-effort agent of ``step_name`` in ``workflow`` (empty when unknown)."""
    if not (workflow and step_name):
        return ""
    try:
        from nebuko.engine.lib.resolve_workflow import _load_workflow_by_reference

        wf_def = _load_workflow_by_reference(
            workflow, workflows_dir, local_workflows_dir
        )
    except Exception:  # noqa: BLE001 - a lookup miss must not break the table
        return ""
    for step in getattr(wf_def, "steps", None) or []:
        if step.name == step_name:
            return step.agent or ""
    return ""


def _resolve_trigger(
    trigger: InvocationTrigger,
    prompt_base: str,
    workflows_dir: str,
    local_workflows_dir: Optional[str],
) -> dict[str, Any]:
    with _gate_author_env(trigger.decision), _no_secret_preflight():
        return resolve_config(
            trigger.body,
            prompt_base,
            workflows_dir,
            is_bot=trigger.is_bot,
            local_workflows_dir=local_workflows_dir,
        )


def _recover_step(
    state: WorkflowState, index: int, row: ReplayRow
) -> WorkflowState:
    """``state`` with a legacy empty history step filled from the replay.

    Entries recorded with an empty step (issue #1558) cannot route the next
    invocation. The replayed step is what the live run executed, so the later
    entries are replayed against it.
    """
    entry = state.history[index]
    if _entry_step(entry) or not row.resolved_step:
        return state
    position = list(entry.position or [])
    if position:
        position[-1] = position[-1].model_copy(
            update={"workflow": state.workflow, "step": row.resolved_step}
        )
    recovered = entry.model_copy(
        update={
            "step": row.resolved_step,
            "agent": row.resolved_agent or entry.agent,
            "position": position,
        }
    )
    history = [*state.history[:index], recovered, *state.history[index + 1 :]]
    return state.model_copy(update={"history": history})


def replay_entry(
    state: WorkflowState,
    index: int,
    *,
    workflows_dir: str,
    prompt_base: str,
    local_workflows_dir: Optional[str] = None,
) -> ReplayRow:
    """Replay the engine's decision for the invocation at ``index``."""
    history = list(state.history)
    if index < 0 or index >= len(history):
        raise IndexError(
            f"entry {index} out of range: state has {len(history)} history entries"
        )
    recorded = history[index]
    recorded_step = _entry_step(recorded)
    recorded_adjustment = recorded.complexity_adjustment
    recorded_delta = (
        recorded_adjustment.delta if recorded_adjustment is not None else None
    )
    recorded_tier = getattr(recorded.metrics, "complexity", "") or ""
    # The tier the workflow itself declared for this step, recovered by
    # inverting the overlay the live run recorded (issue #869 records the
    # *effective* tier on the entry).
    recorded_base = _base_tier(recorded_tier, recorded_adjustment)
    recorded_next = history[index + 1] if index + 1 < len(history) else None
    recorded_next_step = _entry_step(recorded_next) if recorded_next else ""

    if index == 0:
        return ReplayRow(
            entry=0,
            step=recorded_step,
            agent=recorded.agent,
            base_tier=recorded_base,
            recorded_delta=recorded_delta,
            replay_delta=None,
            trigger="",
            rationale="",
            config_complexity=recorded_tier,
            next_step=recorded_next_step,
            next_agent=recorded_next.agent if recorded_next else "",
            trigger_kind="seed",
            note="seed invocation (no prior state to replay)",
        )

    prev_state = rebuild_prev_state(state, index, workflows_dir, local_workflows_dir)
    assert prev_state is not None  # index > 0
    trigger = invocation_trigger(state, index, workflows_dir, local_workflows_dir)
    assert trigger is not None  # index > 0
    result = _resolve_trigger(trigger, prompt_base, workflows_dir, local_workflows_dir)
    if trigger.kind == "bot" and _is_terminal(result):
        # The previous workflow finished, so no bot hop can have started this
        # invocation: it was a human run command (issue #1572).
        trigger = _run_trigger(state, prev_state)
        result = _resolve_trigger(trigger, prompt_base, workflows_dir, local_workflows_dir)

    if result.get("SKIP_AGENT") == "true":
        skip_kind = result.get("SKIP_KIND", "")
        reason = result.get("REASON", "")
        if result.get("RUN_SCRIPT") == "true":
            # A script step is skipped by design (it runs a command, not an
            # agent); it has no REASON, so name it instead of printing nothing.
            note = f"script step '{result.get('WORKFLOW_STEP', '')}'"
        elif reason:
            note = f"skipped: {reason}"
        else:
            note = "skipped"
        return ReplayRow(
            entry=index,
            step=recorded_step,
            agent=recorded.agent,
            base_tier=recorded_base,
            recorded_delta=recorded_delta,
            replay_delta=None,
            trigger="",
            rationale="",
            config_complexity=result.get("CONFIG_COMPLEXITY", ""),
            next_step=result.get("WORKFLOW_NEXT", "") or recorded_next_step,
            next_agent=recorded_next.agent if recorded_next else "",
            resolved_step=result.get("WORKFLOW_STEP", ""),
            resolved_agent=result.get("ROLE_NAME", ""),
            skip_kind=skip_kind,
            trigger_kind=trigger.kind,
            note=note,
        )

    raw_adjustment = result.get("COMPLEXITY_ADJUSTMENT", "")
    replay_adjustment = (
        ComplexityAdjustment.from_json(raw_adjustment) if raw_adjustment else None
    )
    effective = result.get("CONFIG_COMPLEXITY", "")
    resolved_step = result.get("WORKFLOW_STEP", "")
    resolved_agent = result.get("ROLE_NAME", "")
    next_step = result.get("WORKFLOW_NEXT", "")
    if recorded_next is not None:
        next_agent = recorded_next.agent
        # The run recorded where it actually went; prefer that over an empty
        # forward edge (a terminal step still has a recorded successor when the
        # engine advanced through a parent return).
        next_step = next_step or recorded_next_step
    else:
        next_agent = _next_agent(
            result.get("WORKFLOW_NAME", ""),
            next_step,
            workflows_dir,
            local_workflows_dir,
        )

    # The recorded decision is the live run's fact; the replay's is the
    # recomputation. Report the recorded one when it exists so a disagreement
    # is visible in the delta columns instead of being papered over.
    shown = recorded_adjustment or replay_adjustment
    notes = []
    if result.get("RUN_SCRIPT") == "true":
        notes.append("script step")
    elif not (resolved_step == recorded_step and resolved_agent == recorded.agent):
        notes.append(f"replay resolved {resolved_agent}/{resolved_step}")
    if trigger.note:
        notes.append(trigger.note)

    return ReplayRow(
        entry=index,
        step=recorded_step,
        agent=recorded.agent,
        base_tier=recorded_base or _base_tier(effective, replay_adjustment),
        recorded_delta=recorded_delta,
        replay_delta=replay_adjustment.delta if replay_adjustment else None,
        trigger=shown.trigger if shown is not None else "",
        rationale=shown.rationale if shown is not None else "",
        config_complexity=effective,
        next_step=next_step,
        next_agent=next_agent,
        resolved_step=resolved_step,
        resolved_agent=resolved_agent,
        trigger_kind=trigger.kind,
        note="; ".join(notes),
    )


def replay_entries(
    state: WorkflowState,
    *,
    workflows_dir: str,
    prompt_base: str,
    local_workflows_dir: Optional[str] = None,
    entries: Optional[Sequence[int]] = None,
) -> list[ReplayRow]:
    """Replay every history entry (or just ``entries``) of ``state``."""
    indices = (
        list(range(len(state.history))) if entries is None else list(entries)
    )
    # Replay in order so each recovered step feeds the entries after it.
    # One entry past the last requested is replayed too: a skipped script step
    # names no successor, so its next step is the following invocation's step.
    last = min(max(indices, default=-1) + 1, len(state.history) - 1)
    rows: dict[int, ReplayRow] = {}
    current = state
    for index in range(last + 1):
        row = replay_entry(
            current,
            index,
            workflows_dir=workflows_dir,
            prompt_base=prompt_base,
            local_workflows_dir=local_workflows_dir,
        )
        rows[index] = row
        current = _recover_step(current, index, row)
    out = []
    for index in indices:
        row = rows[index]
        if not _entry_step(state.history[index]):
            row = replace(
                row,
                step=row.resolved_step,
                next_step=row.next_step
                or (rows[index + 1].resolved_step if index + 1 in rows else ""),
            )
        out.append(row)
    return out


# ── Policy provenance ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class PolicyProvenance:
    """Which policy and environment the replay resolved against."""

    config_path: str
    repo_layer: bool
    auto_adjust: bool
    max_auto_delta: int
    env: dict[str, str]
    pinned_policy_differs: bool


def policy_provenance(state: Optional[WorkflowState] = None) -> PolicyProvenance:
    """Resolve the checkout's policy and record where it came from."""
    from nebuko.engine.lib.complexity_governor.integration import (
        load_repo_policy_layer,
        resolve_run_policy,
    )

    repo_layer = load_repo_policy_layer()
    policy = resolve_run_policy(repo_layer)
    differs = False
    pinned = getattr(state, "complexity_policy", None) if state is not None else None
    if pinned is not None:
        try:
            differs = json.loads(pinned.model_dump_json()) != json.loads(
                policy.model_dump_json()
            )
        except Exception:  # noqa: BLE001 - provenance must never break a replay
            differs = False
    return PolicyProvenance(
        config_path=os.environ.get("AGENT_CONFIG_PATH") or "agent-config.yaml",
        repo_layer=repo_layer is not None,
        auto_adjust=policy.auto_adjust,
        max_auto_delta=policy.max_auto_delta,
        env={name: os.environ.get(name, "") for name in _PROVENANCE_ENV},
        pinned_policy_differs=differs,
    )


def render_provenance(
    provenance: PolicyProvenance,
    state: WorkflowState,
    source: str,
) -> str:
    """Header block: what was replayed and against which policy/environment."""
    layer = "builtin + repo layer" if provenance.repo_layer else "builtin only"
    lines = [
        f"Replay: {source}",
        (
            f"  state: run_id={state.run_id} workflow={state.workflow or '-'} "
            f"step={state.step or '-'} history={len(state.history)} entries"
        ),
        (
            f"  policy: {layer} ({provenance.config_path}); "
            f"auto_adjust={provenance.auto_adjust} "
            f"max_auto_delta={provenance.max_auto_delta}"
        ),
    ]
    env_bits = [
        f"{name}={value or '(unset)'}" for name, value in provenance.env.items()
    ]
    lines.append("  env: " + " ".join(env_bits))
    if provenance.pinned_policy_differs:
        lines.append(
            "  WARNING: the state's pinned policy differs from this checkout's — "
            "the replay may not reproduce the live decisions"
        )
    return "\n".join(lines)


# ── Rendering ─────────────────────────────────────────────────────────────


def _delta(value: Optional[int]) -> str:
    if value is None:
        return "-"
    return f"{value:+d}" if value else "0"


def render_table(rows: Sequence[ReplayRow]) -> str:
    """Fixed-width table, one row per invocation."""
    headers = [
        "entry",
        "step",
        "agent",
        "base",
        "recΔ",
        "replayΔ",
        "CONFIG_COMPLEXITY",
        "next",
        "trigger / rationale",
    ]
    body: list[list[str]] = []
    for row in rows:
        step = row.step or "-"
        if not row.matches:
            step = f"{step}*"
        next_bit = row.next_step or "(end)"
        if row.next_agent:
            next_bit = f"{next_bit} ({row.next_agent})"
        trigger = row.trigger or "-"
        if row.rationale:
            trigger = f"{trigger}: {row.rationale}"
        notes = []
        if row.trigger_kind in ("resume", "gate"):
            notes.append(f"{row.trigger_kind} trigger")
        if row.note:
            notes.append(row.note)
        if notes:
            trigger = f"{trigger} [{'; '.join(notes)}]"
        body.append(
            [
                str(row.entry),
                step,
                row.agent or "-",
                row.base_tier or "-",
                _delta(row.recorded_delta),
                _delta(row.replay_delta),
                row.config_complexity or "-",
                next_bit,
                trigger,
            ]
        )
    widths = [
        max(len(headers[i]), *(len(line[i]) for line in body))
        if body
        else len(headers[i])
        for i in range(len(headers))
    ]
    def fmt(cells: Sequence[str]) -> str:
        return "  ".join(
            cell.ljust(widths[i]) if i < len(cells) - 1 else cell
            for i, cell in enumerate(cells)
        ).rstrip()
    lines = [fmt(headers), fmt(["-" * width for width in widths])]
    lines.extend(fmt(line) for line in body)
    if any(not row.matches for row in rows):
        lines.append("")
        lines.append("* replay resolved a different step/agent than the run recorded")
    return "\n".join(lines)


# ── CLI ───────────────────────────────────────────────────────────────────


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    import nebuko.engine.lib.default_paths as default_paths

    parser = argparse.ArgumentParser(
        prog="python -m nebuko.engine.lib.replay",
        description=(
            "Deterministically replay the engine's per-invocation routing and "
            "complexity decisions from a workflow state (no LLM, no writes)."
        ),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--issue", type=int, help="Issue number to fetch the state from"
    )
    source.add_argument(
        "--state", help="Local workflow-state JSON file (or a marked comment body)"
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY"),
        help="Repository owner/name for --issue (default: GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--entry",
        type=int,
        default=None,
        help="History entry index to replay (0 = the seed invocation)",
    )
    parser.add_argument(
        "--all-entries",
        action="store_true",
        help="Replay every history entry (the default when --entry is absent)",
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit rows as JSON instead of a table"
    )
    parser.add_argument(
        "--workflows-dir",
        default=None,
        help="Shipped workflows dir (default: the checkout's defaults/workflows)",
    )
    parser.add_argument(
        "--local-workflows-dir",
        default=None,
        help="Repo-local workflows dir taking precedence over --workflows-dir",
    )
    parser.add_argument(
        "--prompt-base",
        default=None,
        help="Prompt files directory (default: the checkout's defaults/prompts)",
    )
    args = parser.parse_args(argv)
    if args.workflows_dir is None or args.local_workflows_dir is None:
        shipped, local = default_paths.workflow_dirs()
        if args.workflows_dir is None:
            args.workflows_dir = shipped
        if args.local_workflows_dir is None:
            args.local_workflows_dir = local
    if args.prompt_base is None:
        args.prompt_base = default_paths.config_dir("prompts", "PROMPT_BASE")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point. Returns a process exit code."""
    args = _parse_args(argv)

    if args.state:
        try:
            with open(args.state, "r", encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            print(f"error: cannot read {args.state}: {exc}", file=sys.stderr)
            return 2
        state = load_state_from_text(text)
        source = f"state file {args.state}"
    else:
        try:
            state = load_state_from_issue(args.issue, args.repo)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        source = f"issue #{args.issue} ({args.repo})"

    if state is None:
        print(f"error: no WORKFLOW_STATE found in {source}", file=sys.stderr)
        return 1
    if not state.history:
        print(f"error: {source} carries no history to replay", file=sys.stderr)
        return 1

    entries: Optional[list[int]] = None
    if args.entry is not None:
        if args.entry < 0 or args.entry >= len(state.history):
            print(
                f"error: --entry {args.entry} out of range "
                f"(state has {len(state.history)} entries, 0..{len(state.history) - 1})",
                file=sys.stderr,
            )
            return 2
        entries = [args.entry]

    rows = replay_entries(
        state,
        workflows_dir=args.workflows_dir,
        prompt_base=args.prompt_base,
        local_workflows_dir=args.local_workflows_dir,
        entries=entries,
    )

    if args.json:
        print(json.dumps([row.as_dict() for row in rows], indent=2))
        return 0

    provenance = policy_provenance(state)
    print(render_provenance(provenance, state, source))
    print()
    print(render_table(rows))
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
