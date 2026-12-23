from typing import Optional, Any

from nebuko.engine.lib.config import StepRef, WorkflowPosition

from nebuko.engine.lib.complexity_governor.complexity_governor import (
    ComplexityAdjustment,
    ComplexityReviewRequest,
)
from nebuko.engine.lib.config import ComplexityPolicy

from ...workflow_state import (
    WorkflowState,
    SoftRetryState,
    CircuitBreakerState,
    STATE_SCHEMA_VERSION,
)
from ...sub_domains.issue_info.issue_info import IssueInfo
from ...sub_domains.pull_request_info.pull_request_info import PullRequestInfo
from ...sub_domains.history_entry.history_entry import HistoryEntry
from ...sub_domains.state_metrics.state_metrics import StateMetrics
from ...sub_domains.step_resolution.step_resolution import StepResolution
from ...sub_domains.run_prefs.run_prefs import RunPrefs
from ...sub_domains.secret_scan.secret_scan import SecretScan
from ...sub_domains.function_call import FunctionCall
from ...sub_domains.gate_decision.gate_decision import GateDecision
from ...sub_domains.gate_lock.gate_lock import GateLock
from ...step_output_record import STEP_OUTPUTS_KEY, StepOutputRecord, adhoc_label
from ...sub_domains.thread_record.thread_record import ThreadRecord
from ...sub_domains.step_input_record.step_input_record import StepInputRecord
from ...sub_domains.turn_outcome.turn_outcome import IncompleteReason, TurnOutcome
from ...sub_domains.child_issue_ref.child_issue_ref import ChildIssueRef


def _position_refs(position: Optional[dict]) -> list[StepRef]:
    """Normalize a position input to the flat v3 refs list (issue #638).

    Accepts the ``parse_position_env`` block (``to_state_dict`` shape), a
    refs list, or ``None`` (v1 position-less run) — one reader for every
    shape the build path can hand over.
    """
    if isinstance(position, (list, tuple)):
        return [StepRef.model_validate(r) for r in position if r]
    parsed = WorkflowPosition.from_state_dict(position)
    return parsed.refs if parsed else []


def restore_mount_root(position: list[StepRef], history: list[HistoryEntry]) -> list[StepRef]:
    """Re-attach the mount root a recorded position lost (issue #1543).

    The run-22 review of #1543 was recorded with ``tmp-impl/step_2 >
    dev-review-loop/review``: the mount root ``plan-orchestration/sub_impl``
    was dropped, so approving it ended the run. A recorded stack that is the
    tail of a longer stack in history, with the same outer frames, is the same
    mount instance, so the longer stack's outer frames are restored and the
    recorded leaf is kept.

    ``history`` must be the entries recorded *before* ``position``: a later
    mount instance of the same path must not heal an earlier entry.

    Only the immediately preceding mounted entry is considered. Walking further
    back would reach an earlier mount instance of the same path, and an agent
    entry with an empty position is a top-level state (the mount has returned),
    so both stop the search. Script entries with an empty position (states
    recorded before they carried one) are skipped.
    """
    depth = len(position)
    if depth < 2:
        return position
    outer = [(ref.workflow, ref.step) for ref in position[:-1]]
    for entry in reversed(history):
        stack = list(entry.position or [])
        if not stack:
            if entry.agent != "script":
                break
            continue
        if stack == position:
            continue
        if len(stack) <= depth:
            break
        tail = stack[-depth:]
        same_outer = [(ref.workflow, ref.step) for ref in tail[:-1]] == outer
        if same_outer and tail[-1].workflow == position[-1].workflow:
            return [*stack[:-depth], *position]
        break
    return position


def position_base(prev_state: Optional[WorkflowState]) -> list[StepRef]:
    """The full mount chain at ``prev_state`` (issue #1543).

    A state whose position was written empty by a script hop (states recorded
    before script entries carried one, issue #1543) is healed from the latest
    non-script entry that has a position. Only trailing script entries are
    skipped: an agent entry with an empty position is a real top-level state
    (a mount that has returned), so an earlier mounted position is not revived.
    The healed outer frames are kept and the innermost step is the state's own
    step, since copying that entry's leaf verbatim would name the last agent
    step instead of the script that ran after it.

    A non-empty position that lost its mount root is restored the same way
    (see :func:`restore_mount_root`). The line that first drops the root on the
    resumed job is still unidentified.
    """
    if prev_state is None:
        return []
    if prev_state.position:
        return restore_mount_root(list(prev_state.position), prev_state.history)
    for entry in reversed(prev_state.history):
        if entry.position:
            leaf = entry.position[-1].model_copy(update={"step": prev_state.step})
            return [*entry.position[:-1], leaf]
        if entry.agent != "script":
            break
    return []


def script_position(prev_state: Optional[WorkflowState], step: str) -> list[StepRef]:
    """Position of a script step's entry (issue #1543).

    A script step is a step of the innermost frame's workflow, so every outer
    frame is carried forward and the innermost step becomes the script step.
    """
    refs = position_base(prev_state)
    if not refs:
        return []
    return [*refs[:-1], refs[-1].model_copy(update={"step": step})]


def fresh_start(
    prev_state: Optional[WorkflowState], *, keep_scaffold_branch: bool = False
) -> Optional[WorkflowState]:
    """The previous state reset for ``/nebuko run workflow`` (issue #1572).

    A ``run`` starts a new run, so the recorded routing (step, position, mount
    frames), the script rejection, the gate lock and decision, and the step
    outputs routed as inputs do not carry over. The scaffold branch is cleared
    unless ``keep_scaffold_branch`` is set: a ``run --step`` keeps the mounted
    selector fallback (#1553). History stays: it is the audit log and a policy
    input. Callers must not use :func:`position_base` on the result, because it
    heals an empty position from history and would revive the previous run's
    frames.
    """
    if prev_state is None:
        return None
    from nebuko.engine.lib.script_rejection import CONTEXT_KEY  # noqa: PLC0415

    context = {
        key: value
        for key, value in prev_state.current_context.items()
        if key not in (CONTEXT_KEY, STEP_OUTPUTS_KEY)
    }
    return prev_state.model_copy(
        update={
            "step": "",
            "position": [],
            "parent_workflow": None,
            "parent_workflow_step": None,
            "scaffold_branch": prev_state.scaffold_branch if keep_scaffold_branch else None,
            "gate": None,
            "gate_decision": None,
            "current_context": context,
        }
    )


def _last_history_value(history: list[HistoryEntry], field: str) -> str:
    """Return the last non-empty value of ``field`` across history entries."""
    for entry in reversed(history):
        value = getattr(entry, field, "")
        if value:
            return value
    return ""


def _fallback_field(explicit: str, prev_state: Optional[WorkflowState], base_history: list[HistoryEntry], field: str) -> str:
    """Fallback chain for scalar state fields: explicit arg -> previous state
    value -> last non-empty history entry -> '' (issue #458)."""
    if explicit:
        return explicit
    if prev_state is None:
        return ""
    prev_value = getattr(prev_state, field, "") or ""
    if prev_value:
        return prev_value
    return _last_history_value(base_history, field)


def build_state(
    prev_state: Optional[WorkflowState],
    *,
    workflow: str = "",
    step: str = "",
    agent: str = "",
    phase: str = "",
    summary: str = "",
    comment_ids: Optional[list[int]] = None,
    artifacts: Optional[list[str]] = None,
    pin: bool = False,
    inject_context: bool = True,
    result: Optional[str] = None,
    metrics_dict: Optional[dict[str, Any]] = None,
    context_updates: Optional[dict[str, Any]] = None,
    parent_workflow: Optional[str] = None,
    parent_workflow_step: Optional[str] = None,
    scaffold_branch: Optional[str] = None,
    issue: Optional[IssueInfo] = None,
    pull_request: Optional[PullRequestInfo] = None,
    resolution: Optional[StepResolution] = None,
    turn_outcome: Optional[TurnOutcome] = None,
    prefs: Optional[RunPrefs] = None,
    function_call: Optional[FunctionCall] = None,
    callback: Optional[str] = None,
    started_by: Optional[str] = None,
    position: Optional[dict | list[StepRef]] = None,
    soft_retry_attempt: bool = False,
    is_human_resume: bool = False,
    gate_decision: Optional[GateDecision] = None,
    workflow_ref: Optional[str] = None,
    gate: Optional[GateLock] = None,
    agent_config: Optional[str] = None,
    lane: Optional[str] = None,
    credential_owner: Optional[str] = None,
    agent_config_announced: str = "",
    complexity_adjustment: Optional[ComplexityAdjustment] = None,
    complexity_review_request: Optional[ComplexityReviewRequest] = None,
    complexity_policy: Optional[ComplexityPolicy] = None,
    thread: Optional[list[ThreadRecord]] = None,
    inputs: Optional[list[StepInputRecord]] = None,
    child_issues: Optional[list[ChildIssueRef]] = None,
    adhoc: bool = False,
) -> WorkflowState:
    """
    Build a new WorkflowState by advancing from a previous state.

    This is a pure state-transition function: given a previous state (or None
    for initial state) and the current step's data, returns a new WorkflowState
    with the history advanced and all fields updated.

    Args:
        prev_state: Previous state, or None for initial state.
        workflow: Current workflow name.
        step: Current step name.
        agent: Current agent role.
        phase: Current phase name.
        summary: 1-2 sentence summary of this step's output.
        comment_ids: GitHub comment IDs for this step's output (multi-part
            messages are posted as several comments, issue #504).
        artifacts: List of artifact names produced by this step.
        pin: If True, add all of this step's comment_ids to pinned_comment_ids.
        metrics_dict: Full metrics dict from the current agent run.
        context_updates: Key-value pairs to merge into current_context.
        parent_workflow: Parent workflow name (if in a sub-workflow).
        parent_workflow_step: Parent step name (if in a sub-workflow).
        scaffold_branch: Feature branch the branch-mounted scaffold plan was
            pushed to (issue #604). None preserves the previous state's
            value; a non-None value overwrites it (a re-scaffold updates it).
        issue: Issue metadata (once set, persists across transitions).
        pull_request: PR metadata (once set, persists across transitions).
        resolution: Step resolution context from resolve_config (replaced each transition).
        turn_outcome: Factual outcome of this step's turn (issue #964) —
            engine-measured completion + the agent's verdict — recorded on the
            new history entry. This is the only routing input.
        prefs: Non-routing run preferences of this step (issue #964),
            carried onto the entry and the state.
        function_call: Imperative agent-to-agent hand-off from the typed
            ``call_agent`` tool call (replaced each transition; None clears
            any pending call).
        callback: Return address for a function-call callee (issue #765),
            carried from the caller's ``function_call.callback``. None clears
            it, so a stale callback cannot re-fire on a later transition.
        started_by: Login of whoever started the workflow (issue #795).
            Captured on the first run (``prev_state is None``) and carried
            forward verbatim afterwards — a later run must not overwrite the
            human who is on the hook with its own trigger author. None keeps
            the previous value (and stays None on legacy blobs).
        position: v3 flat workflow position (issue #638), parsed from the
            WORKFLOW_POSITION env via ``parse_position_env`` — the
            ``WorkflowPosition.to_state_dict()`` block. Non-empty positions
            are normalized to the flat refs list and recorded on both the new
            history entry and the state (``history[-1].position == position``
            invariant).
        soft_retry_attempt: True only when this run is an *engine-issued*
            soft-kill retry (the ``SOFT_RETRY_ATTEMPT`` marker emitted by
            ``resolve_soft_kill_route``, issue #704). It is the single trigger
            that consumes one ``SoftRetryState`` attempt for the step, so a
            human/manual trigger never burns the budget.
        is_human_resume: True when this run was started by an explicit human
            ``/nebuko resume``. An explicit human resume starts a fresh
            per-step budget (``attempts=0``) since the human has taken over.
        gate_decision: A new engine-owned gate decision (issue #648) produced
            by an identity-verified ``/nebuko approve|reject gate`` command.
            Recorded as the latest decision and appended to ``gate_history``;
            None carries the previous values forward.
        gate: The root-level human-gate lock (issue #1003). None preserves the
            previous lock verbatim; a :class:`GateLock` replaces it (arming it
            on entering a gated step, releasing it with ``RELEASED`` when a
            gate command clears it). The lock lives at the root, never inside a
            step entry, so it is independent of ``position``.
        workflow_ref: Pinned ref of the reusable workflow that defined this run
            (issue #862), read from ``job.workflow_ref``. None preserves the
            previous value (``None`` on legacy blobs), so a run hosted outside
            the reusable workflow records nothing.
        agent_config: Agent config selected for this run by
            ``/nebuko run workflow --config <file>`` (issue #1389), as the raw
            flag value. None preserves the previous value, so a hand-off
            comment keeps the provider the human selected.
        lane: Execution lane from ``WORKFLOW_LANE`` (ADR 0017). None preserves
            the previous value, so a continuation keeps the lane it started on.
        credential_owner: Per-user credential owner login from
            ``CLAUDE_CREDENTIAL_OWNER``. None preserves the previous value.
        thread: The reconciled thread ledger (issue #872). Non-None replaces the
            ledger wholesale (the engine folds the full comment list into it
            before advancing); None preserves the previous ledger.
        inputs: Deterministically materialized step inputs of THIS step
            (issue #872), recorded verbatim on the new history entry. None/empty
            for a step that declares none.
        child_issues: The epic's child-issue progress list (issue #1592). None
            preserves the previous list (every non-epic state keeps its empty
            default); a non-None value replaces it wholesale.
        adhoc: True for an ad-hoc run (issue #1649) recorded beside a paused
            workflow. Its history entry and step-output locator use
            ``adhoc:<agent>``; the step, agent, position, phase, turn outcome,
            function call, prefs, resolution and callback are carried forward,
            so the run never advances or re-routes the workflow.

    Returns:
        A new WorkflowState instance.
    """
    if prev_state is None:
        base_run_id = 0
        base_history: list[HistoryEntry] = []
        base_pinned: list[int] = []
        base_context: dict[str, Any] = {}
        base_workflow = ""
        base_parent_wf = None
        base_parent_step = None
        base_scaffold_branch = None
        base_issue = None
        base_pr = None
        base_started_by = None
        base_workflow_ref = None
        base_agent_config = None
        base_lane = None
        base_credential_owner = None
        base_lane_changed_from = None
        base_lane_changed_by = None
        base_circuit_breaker = CircuitBreakerState()
        base_gate_decision: Optional[GateDecision] = None
        base_gate_history: list[GateDecision] = []
        base_gate: Optional[GateLock] = None
        base_git = None
        base_complexity_policy: Optional[ComplexityPolicy] = None
        base_secret_scan: Optional[SecretScan] = None
        base_thread: list[ThreadRecord] = []
        base_thread_omitted = 0
        base_child_issues: list[ChildIssueRef] = []
    else:
        base_run_id = prev_state.run_id
        base_history = list(prev_state.history)
        base_pinned = list(prev_state.pinned_comment_ids)
        base_context = dict(prev_state.current_context)
        base_workflow = prev_state.workflow
        base_parent_wf = prev_state.parent_workflow
        base_parent_step = prev_state.parent_workflow_step
        base_scaffold_branch = prev_state.scaffold_branch
        base_issue = prev_state.issue
        base_pr = prev_state.pull_request
        base_started_by = prev_state.started_by
        base_workflow_ref = prev_state.workflow_ref
        base_agent_config = prev_state.agent_config
        base_lane = prev_state.lane
        base_credential_owner = prev_state.credential_owner
        base_lane_changed_from = prev_state.lane_changed_from
        base_lane_changed_by = prev_state.lane_changed_by
        base_circuit_breaker = prev_state.circuit_breaker
        base_gate_decision = prev_state.gate_decision
        base_gate_history = list(prev_state.gate_history)
        base_gate = prev_state.gate
        base_git = prev_state.git
        base_complexity_policy = prev_state.complexity_policy
        base_secret_scan = prev_state.secret_scan
        base_thread = list(prev_state.thread)
        base_thread_omitted = prev_state.thread_omitted
        base_child_issues = list(prev_state.child_issues)

    # Build history entry for the current step
    # Normalize the position block to the flat v3 refs list (issue #638);
    # the same refs are recorded on the entry and the state so
    # history[-1].position == state.position.
    position_refs = _position_refs(position)
    # Metrics for THIS step (issue #792): each entry carries its own record and
    # ``history[-1].metrics`` is the single metrics authority.
    entry_metrics = (
        StateMetrics.from_full_metrics_dict(metrics_dict) if metrics_dict else None
    )
    # Every history entry is a routing fact (issue #964): a caller that has no
    # measured outcome (a deterministic step, a low-level writer) records the
    # honest "no verdict" instance instead of a null.
    entry_outcome = turn_outcome or TurnOutcome.for_incomplete(
        IncompleteReason.NO_OUTCOME
    )
    entry_step = adhoc_label(agent) if adhoc else step
    entry = HistoryEntry(
        step=entry_step,
        agent=agent,
        summary=summary,
        comment_ids=comment_ids or [],
        artifacts=artifacts or [],
        pin=pin,
        inject_context=inject_context,
        result=result,
        position=position_refs,
        turn_outcome=entry_outcome,
        prefs=prefs,
        metrics=entry_metrics,
        complexity_adjustment=complexity_adjustment,
        complexity_review_request=complexity_review_request,
        inputs=inputs or [],
    )
    new_history = base_history + [entry]

    # Handle pinned comments — a pinned multi-part entry pins all of its IDs
    new_pinned = list(base_pinned)
    for cid in comment_ids or []:
        if pin and cid not in new_pinned:
            new_pinned.append(cid)

    # Merge context updates
    new_context = dict(base_context)
    if context_updates:
        new_context.update(context_updates)

    # Determine parent workflow tracking
    new_parent_wf = parent_workflow if parent_workflow is not None else base_parent_wf
    new_parent_step = parent_workflow_step if parent_workflow_step is not None else base_parent_step

    # Preserve issue info across transitions (once set, it persists)
    new_issue = issue or base_issue

    # Preserve PR info across transitions (once set, it persists)
    new_pr = pull_request or base_pr

    # Preserve scaffold branch across transitions (issue #604): None means
    # "no new scaffold info" (keep previous); a non-None value overwrites
    # (a re-scaffold updates the branch — last write wins).
    new_scaffold_branch = (
        scaffold_branch if scaffold_branch is not None else base_scaffold_branch
    )

    # Workflow starter (issue #795): captured once, on the first run, then
    # carried forward verbatim. A later (chained, bot-triggered) run must not
    # re-point the human ping at its own trigger author. A previous state that
    # never recorded one adopts the first human starter it is given (#1295),
    # so a value missed on the first run does not stay missing forever.
    new_started_by = started_by if prev_state is None else (base_started_by or started_by)

    # Workflow provenance (issue #862): the pinned ref of the reusable workflow
    # that defined this run, from ``job.workflow_ref``. A run that carries the
    # env var records it; a run without it preserves the previous value (and
    # stays None on legacy blobs).
    new_workflow_ref = (
        workflow_ref if workflow_ref is not None else base_workflow_ref
    )

    # Per-run agent config selection (issue #1389): a run that carries a
    # ``--config`` records it; a later hand-off comment (a new job that carries
    # no flag) preserves it, so the provider does not silently revert.
    new_agent_config = (
        agent_config if agent_config is not None else base_agent_config
    )
    # Lane binding (ADR 0017): recorded on the first step, then carried forward
    # so a continuation cannot silently drop the lane its workflow started on.
    # The owner belongs to the lane: an explicit lane (e.g. a fresh run's shared lane)
    # resets the carried owner, so a new lane never inherits the previous owner.
    if lane is not None:
        new_lane, new_credential_owner = lane, credential_owner
    else:
        new_lane = base_lane
        new_credential_owner = (
            credential_owner if credential_owner is not None else base_credential_owner
        )

    # Human_gate decision (issue #648): when this run was started by an
    # identity-verified gate command, record the new decision as the latest
    # and append it to the full audit trail. Otherwise carry the previous
    # values forward — a decision persists until a new one supersedes it.
    if gate_decision is not None:
        new_gate_decision: Optional[GateDecision] = gate_decision
        new_gate_history = base_gate_history + [gate_decision]
    else:
        new_gate_decision = base_gate_decision
        new_gate_history = base_gate_history

    # Root-level human-gate lock (issue #1003): an explicitly supplied lock
    # replaces the previous one (arm on entering a gated step, release when a
    # gate command clears it); None carries the previous lock forward verbatim.
    new_gate = gate if gate is not None else base_gate

    # Resolved complexity policy snapshot (issue #869): pinned at run start and
    # carried forward; a later run re-pins only when it supplies a fresh one.
    new_complexity_policy = (
        complexity_policy if complexity_policy is not None else base_complexity_policy
    )

    # Preserve per-step soft-kill retry accounting across transitions (issue
    # #704). The counter is default-filled from the previous state so a
    # pre-#704 blob (or a legacy blob without the key) starts empty; the
    # increment/reset is applied below once the effective step is known.
    base_soft_retry = (
        prev_state.soft_retry if prev_state is not None else SoftRetryState()
    )

    # Invocation counter and payload shape generation (issue #821). These are
    # two distinct meanings that the legacy single ``version`` field conflated:
    # ``run_id`` counts state updates (first run = 1) and is carried forward so
    # a reset is detectable, while ``schema_version`` records the shape this
    # writer emits (a constant). No floor: the counter is truthful.
    new_run_id = base_run_id + 1

    # Invariant: step/agent must not be silently dropped when a previous value
    # is recoverable (issue #458: empty WORKFLOW_STEP env produced states whose
    # scalar step disagreed with their own history).
    # An ad-hoc run (issue #1649) keeps every routing field of the paused state:
    # only its history entry and its own step-output locator are new.
    if adhoc:
        effective_step = prev_state.step if prev_state is not None else ""
        effective_agent = prev_state.agent if prev_state is not None else ""
    else:
        effective_step = _fallback_field(step, prev_state, base_history, "step")
        effective_agent = _fallback_field(agent, prev_state, base_history, "agent")
    locator_step = entry_step if adhoc else effective_step

    # A step's output is its posted comment (issue #756, ADR-0013): record the
    # locator for the effective step. The comment id is unknown at build time
    # (the comment is posted after this state is built); it is backfilled at
    # publish time on the host and by the thread read (index alignment). Latest
    # run wins, so a loop re-run re-points the locator at the newest comment.
    if locator_step:
        StepOutputRecord(step=locator_step, comment_id=None).upsert_into(new_context)

    # Per-step soft-kill retry accounting (issue #704). ``build_state`` is the
    # single writer of the counter; every mutation goes through the
    # ``SoftRetryState`` mutators so the increment/reset lifecycle has exactly
    # one owner:
    #   - retry path: only an engine-issued retry (``soft_retry_attempt``,
    #     emitted by ``resolve_soft_kill_route``) consumes one attempt for its
    #     step (``record``). Gating on the explicit marker — rather than on the
    #     previous outcome status — keeps a human/manual trigger from burning
    #     the budget (issue #704 review round 3).
    #   - human-resume path: an explicit human resume takes over, so the step
    #     restarts with a fresh budget (issue #704 review round 3).
    #   - advance path: a normal transition into a different step resets the
    #     counter for the new step (``reset_for``).
    if adhoc:
        new_soft_retry = base_soft_retry
    elif is_human_resume:
        new_soft_retry = SoftRetryState(step=effective_step, attempts=0)
    elif soft_retry_attempt:
        new_soft_retry = base_soft_retry.record(effective_step)
    elif base_soft_retry.step is not None and base_soft_retry.step != effective_step:
        new_soft_retry = base_soft_retry.reset_for(effective_step)
    else:
        new_soft_retry = base_soft_retry

    # Routing fields: an ad-hoc run carries the paused state's values verbatim,
    # so its own verdict, call and position never reach the routing readers.
    routed = prev_state if adhoc else None

    return WorkflowState(
        run_id=new_run_id,
        schema_version=STATE_SCHEMA_VERSION,
        workflow=workflow or base_workflow,
        step=effective_step,
        agent=effective_agent,
        phase=routed.phase if routed is not None else phase,
        history=new_history,
        pinned_comment_ids=new_pinned,
        current_context=new_context,
        parent_workflow=new_parent_wf,
        parent_workflow_step=new_parent_step,
        scaffold_branch=new_scaffold_branch,
        issue=new_issue,
        pull_request=new_pr,
        resolution=routed.resolution if routed is not None else resolution,
        turn_outcome=routed.turn_outcome if routed is not None else turn_outcome,
        prefs=routed.prefs if routed is not None else prefs,
        function_call=routed.function_call if routed is not None else function_call,
        callback=routed.callback if routed is not None else callback,
        started_by=new_started_by,
        workflow_ref=new_workflow_ref,
        agent_config=new_agent_config,
        lane=new_lane,
        credential_owner=new_credential_owner,
        agent_config_announced=agent_config_announced,
        lane_changed_from=base_lane_changed_from,
        lane_changed_by=base_lane_changed_by,
        position=routed.position if routed is not None else position_refs,
        soft_retry=new_soft_retry,
        # Per-issue circuit-breaker policy (issue #839): carried forward
        # verbatim. It is written only by the ``update circuit-breaker``
        # command, never by a normal transition.
        circuit_breaker=base_circuit_breaker,
        gate_decision=new_gate_decision,
        gate_history=new_gate_history,
        gate=new_gate,
        git=base_git,
        complexity_policy=new_complexity_policy,
        # A redaction is permanent for the run (issue #1347): the record is
        # carried forward verbatim so a later step cannot re-introduce the
        # value without the warning showing up again.
        secret_scan=base_secret_scan,
        thread=thread if thread is not None else base_thread,
        # A reconciled ledger is the full thread again, so nothing is omitted.
        thread_omitted=0 if thread is not None else base_thread_omitted,
        child_issues=(
            list(child_issues) if child_issues is not None else base_child_issues
        ),
    )
