from pydantic import BaseModel, Field, model_validator
from typing import Any, Mapping, Optional

from nebuko.engine.lib.config import (
    POSITION_STATE_VERSION,
    ComplexityPolicy,
    StepRef,
    WorkflowPosition,
)

# Import domain entities first (no circular dependency)
from .sub_domains.history_entry.history_entry import HistoryEntry
from .sub_domains.issue_info.issue_info import IssueInfo
from .sub_domains.pull_request_info.pull_request_info import PullRequestInfo
from .sub_domains.run_prefs.run_prefs import RunPrefs
from .sub_domains.secret_scan.secret_scan import SecretScan
from .sub_domains.turn_outcome.turn_outcome import TurnOutcome
from .sub_domains.gate_decision.gate_decision import GateDecision
from .sub_domains.gate_lock.gate_lock import GateLock, GateStatus
from .sub_domains.git_info.git_info import GitInfo
from .sub_domains.function_call import FunctionCall
from .sub_domains.step_resolution.step_resolution import StepResolution
from .sub_domains.thread_record.thread_record import ThreadRecord
from .sub_domains.child_issue_ref.child_issue_ref import ChildIssueRef

STATE_MARKER_START = "<!-- WORKFLOW_STATE_START -->"
STATE_MARKER_END = "<!-- WORKFLOW_STATE_END -->"

class SoftRetryState(BaseModel):  # @stub-protected
    """Per-step soft-kill retry accounting (issue #704).

    The soft time-kill (the ~20 min wind-down) interrupts the running agent
    before it finishes its step. The engine must re-run that step in place,
    bounded by the ``MAX_SOFT_RETRIES`` workflow parameter, instead of
    advancing. This model records, per step, how many soft retries have already
    been consumed so the router can decide between retrying and halting for a
    human.

    Fields:
        step: The step the counter applies to (None when no step has consumed
            a retry yet).
        attempts: Number of soft retries consumed for that step.
    """

    step: Optional[str] = None  # @stub-protected
    attempts: int = 0  # @stub-protected

    def record(self, step: str) -> "SoftRetryState":  # @stub-protected
        """Return the counter advanced by one soft retry for ``step``.

        Sole owner of the retry increment (issue #704). Called by
        :func:`build_state` on the **engine-retry path** — the previous run was
        soft-killed and this run was explicitly re-dispatched by the engine
        (``soft_retry_attempt`` marker), so it is the retry that consumes one
        attempt. A counter recorded for a different step is restarted at ``1``
        for ``step``.

        Args:
            step: Workflow step the retry is being consumed for.

        Returns:
            A new SoftRetryState with ``step`` set to ``step`` and ``attempts``
            advanced by one.
        """
        if self.step == step:
            return self.model_copy(update={"attempts": self.attempts + 1})
        return SoftRetryState(step=step, attempts=1)

    def reset_for(self, step: str) -> "SoftRetryState":  # @stub-protected
        """Return the counter reset for a normal transition into ``step``.

        Sole owner of the retry reset (issue #704). Called by
        :func:`build_state` on the **advance path** — a normal (non-soft-kill)
        transition that enters a different step. A counter already recorded for
        ``step`` is returned untouched so an in-progress retry budget is not
        wiped when the same step simply re-runs normally.

        Args:
            step: Workflow step being entered.

        Returns:
            ``self`` when the counter already applies to ``step``; otherwise a
            fresh SoftRetryState for ``step`` with ``attempts == 0``.
        """
        if self.step == step:
            return self
        return SoftRetryState(step=step, attempts=0)


class CircuitBreakerState(BaseModel):  # @stub-protected
    """Per-issue circuit-breaker policy persisted in workflow_state (issue #839).

    The breaker is a stateless mechanism: every run recounts the bot markers
    and compares the count to an effective threshold. This model is the
    per-issue *policy source* for that threshold, letting a human raise (or
    tighten) the call budget for a single issue without touching the
    ``circuit_breaker_threshold`` workflow parameter.

    Fields:
        limit: Per-issue override. ``None`` means "inherit the workflow
            parameter" (``CIRCUIT_BREAKER_THRESHOLD``, effective default 15),
            so a state blob predating this feature never silently regresses a
            host running with a custom parameter.
    """

    limit: Optional[int] = None  # @stub-protected

    def effective(self, env_default: int) -> int:  # @stub-protected
        """Resolve the threshold: per-issue override wins, else ``env_default``.

        Args:
            env_default: The workflow-parameter threshold (the untouched
                ``CIRCUIT_BREAKER_THRESHOLD`` value, default 15).

        Returns:
            The override when set, otherwise ``env_default``.
        """
        return self.limit if self.limit is not None else env_default

    def with_limit(self, value: int) -> "CircuitBreakerState":  # @stub-protected
        """Return a new policy carrying ``value`` as the per-issue limit.

        Immutable replace mirroring :meth:`SoftRetryState.record`, so callers
        (the ``update circuit-breaker`` command) never mutate shared state.

        Args:
            value: The new per-issue limit (a positive integer).

        Returns:
            A new :class:`CircuitBreakerState` with ``limit=value``.
        """
        return self.model_copy(update={"limit": value})


# Payload shape generation of the state document (issue #821). Distinct from
# the ``WorkflowPosition`` block's own ``version`` (that one is the position
# block's shape marker, pinned to ``POSITION_STATE_VERSION``). Bumped when the
# top-level state shape changes: v1 flat -> v2 recursive position -> v3
# universal position -> v4 (``run_id`` + ``schema_version`` split) -> v5 (thread
# ledger + per-step input records, issue #872) -> v6 (``turn_outcome`` replaces
# the legacy ``dispatch``, issue #964) -> v7 (``agent_config`` per-run agent
# config selection, issue #1389) -> v8 (``lane`` + ``credential_owner``, ADR 0017).
STATE_SCHEMA_VERSION = 8


class WorkflowState(BaseModel):
    """
    Structured workflow state embedded in GitHub comments.

    Provides typed, machine-parseable state management replacing the previous
    HTML-comment-based phase detection. Every agent step produces a fresh
    full-snapshot state (Strategy 1 + summarization).

    Fields:
        run_id: Monotonically increasing invocation counter — the Nth state
            update in this workflow run (issue #821). Carried across the
            trigger->agent hand-off so an anomaly (a reset) is detectable.
        schema_version: Payload shape generation (issue #821). The
            ``STATE_SCHEMA_VERSION`` this state was written at. Defaults to
            ``0`` on a bare model; a legacy blob that still carries the
            conflated ``version`` key is read as generation ``3`` (its actual
            shape).
        workflow: Name of the active workflow (e.g., "spec-driven-design").
        step: Current step name within the workflow.
        agent: Agent role executing the current step.
        phase: High-level phase (e.g., "analysis", "planning", "execution").
        history: Summarized records of all prior steps in this workflow run.
            Each entry carries the metrics of its own step (``history[-1].metrics``
            is the single metrics authority; issue #792).
        pinned_comment_ids: GitHub comment IDs whose full content should be
            fetched at runtime for high-fidelity context.
        thread: Categorized ledger of every artifact on the issue (issue body,
            commands, engine notices, agent answers, human feedback), keyed by
            its GitHub id — the source of truth the prompt's "Recent thread" is
            rendered from (issue #872). Empty on legacy blobs, which load
            unchanged.
        current_context: Free-form context dict for shared data between agents
            (pending tasks, constraints, decisions, etc.).
        parent_workflow: Parent workflow name if currently in a sub-workflow.
        parent_workflow_step: Step in parent that triggered the sub-workflow.
        scaffold_branch: Feature branch the branch-mounted scaffold plan was
            pushed to (issue #604). Set by the engine when the scaffold step
            finishes; used as the fetch-on-miss ref so a sub-workflow file
            that only exists on that branch (e.g. tmp_impl/workflow.yaml)
            can still be resolved. None until the scaffold step has run.
        issue: Static issue metadata (number, URL, title, author, repo).
        pull_request: Static PR metadata (number, URL, title, author, repo).
        gate_decision: Latest engine-owned human gate decision (issue #648),
            written from an identity-verified ``/nebuko approve gate`` /
            ``/nebuko reject gate`` command. None on legacy blobs without the
            key.
        gate_history: Full append-only audit of every gate decision for this
            workflow run, oldest first. Empty on legacy blobs without the key.
        gate: Root-level human-gate lock (issue #1003), independent of
            ``position`` and of any step's ``turn_outcome``. Set when an armed
            ``human_gate`` step is entered and cleared by a gate command; it
            blocks the workflow *advance* only — a ``call_agent`` consult from
            the gated step stays legal. ``None`` on legacy blobs and once
            released, so they load unchanged.
        position: Flat workflow step path, outermost-first; last ref = the
            step actually executed (issue #638). The flat ``workflow``/
            ``step`` fields keep leaf (v1) semantics.
        soft_retry: Per-step soft-kill retry accounting (issue #704). Tracks
            how many soft retries the current step has consumed so routing can
            retry the step in place (bounded by ``MAX_SOFT_RETRIES``) instead
            of advancing. Defaults to an empty counter, so legacy state blobs
            without this key load unchanged.
        circuit_breaker: Per-issue circuit-breaker override (issue #839). When
            set, it wins over the ``circuit_breaker_threshold`` workflow
            parameter for this issue; when unset the parameter (default 25)
            applies. Defaults to an empty policy, so legacy blobs without this
            key load unchanged and serialize byte-identically.
        callback: Optional return address (issue #765). When this agent was
            reached through a ``function_call``, this is the caller to return
            to once the agent finishes without an explicit decision of its own
            (the agent-as-tools pattern). None for workflow-driven runs, so
            legacy blobs without this key load unchanged.
        started_by: Login of whoever *started* the workflow (issue #795),
            captured from the first run's trigger author and carried forward
            verbatim by every later transition. It is the target of the
            engine's human-action notices, so a chained run (whose own trigger
            is a bot comment) still pings the human who is on the hook.
        workflow_ref: Pinned ref (SHA, tag, or branch) of the reusable workflow
            that defined this run (issue #862), captured from ``job.workflow_ref``
            via the ``NEBUKO_WORKFLOW_REF`` env var. Provenance only — the
            checkout pin is resolved by the workflow YAML itself. None when the
            var is absent, so legacy blobs load and serialize unchanged.
        secret_scan: Secret-scan record for this run (issue #1347): the status
            (``clean`` / ``redacted``), the redacted locations and the step the
            scan ran in. Never the value. None on legacy blobs and on a run
            that never scanned.
        agent_config: Agent config selected for this run by
            ``/nebuko run workflow --config <file>`` (issue #1389), stored as the
            raw flag value. It selects which credentials the child process
            receives, so it is routing-adjacent like ``workflow_ref`` and
            persists across hand-off comments — each comment is a new job that
            would otherwise fall back to the workflow's own config. None when
            the run never selected one, so legacy blobs load unchanged.
        lane: Execution lane the workflow was started on (``user-repo`` for a
            Lane D run in the user's own repo), from ``WORKFLOW_LANE``. A
            continuation of a ``user-repo`` state must run in that lane (ADR
            0017). None on legacy blobs and shared-lane runs.
        credential_owner: Login bound to the credential of a per-user lane, from
            ``CLAUDE_CREDENTIAL_OWNER``. A login only, never a secret. None when
            no owner is bound.
        child_issues: The child issues an epic runs itself, in plan order
            (issue #1592). Epic state only: each child keeps its own full state
            in its own thread, so this list carries just its URL and the
            epic's ``todo``/``running``/``done`` progress. Empty on every
            non-epic blob, which serializes unchanged (``exclude_defaults``).
    """

    run_id: int = 0
    schema_version: int = 0
    workflow: str = ""
    step: str = ""
    agent: str = ""
    phase: str = ""

    history: list[HistoryEntry] = Field(default_factory=list)
    pinned_comment_ids: list[int] = Field(default_factory=list)
    # Categorized thread ledger (issue #872). default_factory keeps legacy blobs
    # without this key loadable; an empty ledger serializes to nothing
    # (exclude_defaults + collapse), so pre-#872 states round-trip unchanged.
    thread: list[ThreadRecord] = Field(default_factory=list)
    # Ledger records dropped from the posted block by ``slim_for_posting`` (the
    # running total). Reset to 0 when the full ledger is reconciled.
    thread_omitted: int = 0
    current_context: dict[str, Any] = Field(default_factory=dict)
    parent_workflow: Optional[str] = None
    parent_workflow_step: Optional[str] = None
    scaffold_branch: Optional[str] = None
    issue: Optional[IssueInfo] = None
    pull_request: Optional[PullRequestInfo] = None
    # Factual outcome of the latest transition (issue #964): the router's only
    # input. None on a state that has not yet recorded a turn.
    turn_outcome: Optional[TurnOutcome] = None  # @stub-protected
    # Non-routing run preferences of the latest transition (issue #964).
    prefs: Optional[RunPrefs] = None  # @stub-protected
    # Engine-owned human gate decision (issue #648): the latest recorded
    # decision plus the full append-only audit of every decision. Written
    # only by the gate-decision resolver from an identity-verified human
    # command; None/empty on legacy blobs, which keep loading unchanged.
    gate_decision: Optional[GateDecision] = None
    gate_history: list[GateDecision] = Field(default_factory=list)
    # Root-level human-gate lock (issue #1003). Raised when an armed
    # ``human_gate`` step is entered and cleared only by a gate command; it
    # blocks the workflow *advance* and never an agent-to-agent ``call_agent``.
    # Independent of ``position`` and of any step's ``turn_outcome``, so a
    # gated agent can end its turn with a real verdict and still delegate.
    # ``None`` on legacy blobs (and once released), which load unchanged.
    gate: Optional[GateLock] = None
    # Engine-owned git actions (issue #1153): branch, PR and the per-run action
    # history, for audit. ``None`` on legacy blobs, which load unchanged.
    git: Optional[GitInfo] = None
    resolution: Optional[StepResolution] = None
    # Imperative one-shot hand-off (the typed ``call_agent`` tool call).
    # Consumed by the next run's resolver, which emits a fresh state with it
    # cleared so it cannot re-fire (consumption by supersession).
    function_call: Optional[FunctionCall] = None
    # Return address for a function-call callee (issue #765): the caller to
    # fall back to when this agent finishes without an explicit decision.
    # Cleared on every non-function-call transition so it cannot re-fire.
    callback: Optional[str] = None
    # Login of whoever started the workflow (issue #795). Captured once (first
    # run) then carried forward; None on legacy blobs, which load unchanged.
    started_by: Optional[str] = None
    # Pinned ref of the reusable workflow that defined this run (issue #862),
    # from ``NEBUKO_WORKFLOW_REF`` (``job.workflow_ref``). Provenance only;
    # None on legacy blobs, which load and serialize unchanged.
    workflow_ref: Optional[str] = None
    # Per-run agent config selection (issue #1389), from the ``--config`` flag
    # of ``/nebuko run workflow``. Persisted so later hand-off comments (each a
    # new job) keep the same provider; None on legacy blobs, which load
    # unchanged.
    agent_config: Optional[str] = None  # @stub-protected
    # Execution lane and credential owner the workflow was started on (ADR 0017).
    # Carried forward by every transition; None on legacy blobs.
    lane: Optional[str] = None  # @stub-protected
    credential_owner: Optional[str] = None  # @stub-protected
    # Epic progress over the child issues it runs itself (issue #1592).
    # default_factory keeps every non-epic blob loadable and byte-identical.
    child_issues: list[ChildIssueRef] = Field(default_factory=list)  # @stub-protected
    # The agent-config line this run already announced (issue #1493). Kept while
    # the run continues and cleared when it stops, so its later steps stay quiet
    # and the next run announces again. Legacy blobs load with "".
    agent_config_announced: str = ""
    # Set when the starter re-baselines a user-repo lane (ADR 0017): the lane and
    # owner it moved off, and the human who did it. Rendered in the footer.
    lane_changed_from: Optional[str] = None
    lane_changed_by: Optional[str] = None
    # Flat workflow step path, outermost-first, last ref = the step actually
    # executed (issue #638). Legacy v2 nested position blocks in posted
    # states are migrated to the flat refs by the validator below.
    position: list[StepRef] = Field(default_factory=list)
    # Per-step soft-kill retry accounting (issue #704). default_factory keeps
    # legacy blobs without this key loadable and byte-identical on read.
    soft_retry: SoftRetryState = Field(default_factory=SoftRetryState)  # @stub-protected
    # Per-issue circuit-breaker override (issue #839). default_factory keeps
    # legacy blobs without this key loadable and byte-identical on read; an
    # all-default policy serializes to nothing (exclude_defaults + collapse).
    circuit_breaker: CircuitBreakerState = Field(  # @stub-protected
        default_factory=CircuitBreakerState
    )
    # Set by the engine when the run's answer comment could not be delivered
    # (issue #805). Defaults to False so legacy blobs without this key load
    # unchanged; serialized only when True (``exclude_defaults``).
    publish_failed: bool = False  # @stub-protected
    # Resolved complexity policy snapshot (issue #869), pinned at run start for
    # auditability. Carries builtin->repo provenance. None on legacy blobs,
    # which load and serialize unchanged.
    complexity_policy: Optional[ComplexityPolicy] = None  # @stub-protected
    # Secret-scan facts for this run (issue #1347): what the pre-push and
    # pre-post scans redacted, by file/line/rule — never the value. None on
    # legacy blobs and on a run that never scanned, which load unchanged.
    secret_scan: Optional[SecretScan] = None  # @stub-protected

    @model_validator(mode="before")
    @classmethod
    def _migrate_position(cls, data: Any) -> Any:
        """Coerce legacy position shapes to the flat v3 refs list (issue #638).

        Accepts: a list of refs (already-typed or raw dicts — the normal v3
        shape), the ``to_state_dict`` block (``refs`` key / legacy v2 nested
        chain), or absent (v1 -> empty list). Operates on a copy so the
        caller's raw dict (e.g. a freshly ``json.load``-ed state file) is
        never mutated — it must stay JSON-serializable after validation.
        """
        if not isinstance(data, dict) or "position" not in data:
            return data
        new_data = dict(data)
        value = new_data.pop("position")
        if isinstance(value, (list, tuple)):
            refs = [StepRef.model_validate(r) for r in value if r]
        else:
            position = WorkflowPosition.from_state_dict(value)
            refs = position.refs if position else []
        new_data["position"] = refs
        return new_data

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_version(cls, data: Any) -> Any:
        """Split the legacy conflated ``version`` into ``run_id`` /
        ``schema_version`` (issue #821).

        A single ``version`` field used to carry two meanings: the payload
        shape generation (floored at ``POSITION_STATE_VERSION``) and the
        state-update counter. Old blobs — posted comments, the
        ``$RUNNER_TEMP`` hand-off, fixtures — still carry it. Map it to the
        counter (``run_id``) so monotonicity across the trigger->agent
        boundary is preserved, and infer the legacy shape generation (v3)
        when ``schema_version`` is absent. Operates on a copy so the caller's
        raw dict (e.g. a freshly ``json.load``-ed state file) is never
        mutated.
        """
        if not isinstance(data, dict) or "version" not in data:
            return data
        new_data = dict(data)
        legacy = new_data.pop("version")
        new_data.setdefault("run_id", legacy)
        new_data.setdefault("schema_version", POSITION_STATE_VERSION)
        return new_data


def workflow_ref_from_env(env: Mapping[str, str]) -> Optional[str]:
    """Read the reusable workflow's pinned ref from ``NEBUKO_WORKFLOW_REF``.

    Provenance capture (issue #862): the checkout itself is pinned by the
    workflow YAML (``job.workflow_sha``), but the ref name that the caller
    requested (``job.workflow_ref``, e.g. ``octocat/hello-world/.github/
    workflows/nebuko-workflow.yaml@refs/tags/v1.2``) is only available inside
    the Actions runtime. Forwarding it lets a run record which workflow
    version produced it. An absent or empty value maps to ``None`` so a run
    outside the reusable-workflow host records nothing (backward compatible).

    Args:
        env: Environment mapping (normally ``os.environ``).

    Returns:
        The non-empty ``NEBUKO_WORKFLOW_REF`` value, or ``None``.
    """
    value = (env.get("NEBUKO_WORKFLOW_REF") or "").strip()
    return value or None


def agent_config_from_env(env: Mapping[str, str]) -> Optional[str]:
    """Read this run's selected agent config from ``AGENT_CONFIG``.

    The resolver emits the raw ``--config`` value (issue #1389) so the state
    built after the run records it; the child process itself uses the resolved
    ``AGENT_CONFIG_PATH``. An absent or empty value maps to ``None`` so a run
    that selected nothing preserves the previous state's value.

    Args:
        env: Environment mapping (normally ``os.environ``).

    Returns:
        The non-empty ``AGENT_CONFIG`` value, or ``None``.
    """
    value = (env.get("AGENT_CONFIG") or "").strip()
    return value or None


def lane_from_env(env: Mapping[str, str]) -> Optional[str]:
    """Read this run's execution lane from ``WORKFLOW_LANE`` (ADR 0017).

    Args:
        env: Environment mapping (normally ``os.environ``).

    Returns:
        The non-empty ``WORKFLOW_LANE`` value, or ``None`` for the shared lane.
    """
    value = (env.get("WORKFLOW_LANE") or "").strip()
    return value or None


def dispatch_actor_from_event(env: Mapping[str, str]) -> Optional[str]:
    """The ``client_payload.actor`` of a ``repository_dispatch`` run, else None.

    Read from ``GITHUB_EVENT_PATH`` so it does not depend on which env vars the
    workflow exported. Any non-dispatch event, or an unreadable file, is None.
    """
    import json

    if (env.get("GITHUB_EVENT_NAME") or "").strip() != "repository_dispatch":
        return None
    path = (env.get("GITHUB_EVENT_PATH") or "").strip()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    client_payload = payload.get("client_payload") if isinstance(payload, dict) else None
    actor = client_payload.get("actor") if isinstance(client_payload, dict) else None
    value = str(actor or "").strip()
    return value or None


def lane_binding_from_env(
    env: Mapping[str, str], dispatch_actor: Optional[str]
) -> tuple[Optional[str], Optional[str]]:
    """This run's ``(lane, credential_owner)`` (ADR 0017).

    ``WORKFLOW_LANE`` / ``CLAUDE_CREDENTIAL_OWNER`` override when set. Otherwise
    a ``repository_dispatch`` run whose runner owner (``GITHUB_REPOSITORY_OWNER``)
    matches the dispatch actor is the actor's own ``user-repo`` lane, bound to
    that actor. Anything else is the shared lane: ``(None, None)``.
    """
    lane = lane_from_env(env)
    owner = credential_owner_from_env(env)
    if lane is not None or owner is not None:
        return lane, owner
    actor = (dispatch_actor or "").strip()
    running_owner = (env.get("GITHUB_REPOSITORY_OWNER") or "").strip()
    if not actor or running_owner.lower() != actor.lower():
        return None, None
    return "user-repo", actor


def is_fresh_run(env: Mapping[str, str]) -> bool:
    """True when the trigger comment is a human ``/nebuko run workflow`` without ``--step``.

    A fresh run starts a new workflow rather than continuing the recorded one, so
    it neither inherits nor is refused by the previous state's lane. A ``run``
    carrying ``--step`` continues the recorded state at that step, so it is not
    fresh and the state's lane applies.
    """
    from nebuko.engine.lib.resolve_config.sub_domains.workflow_command.workflow_command import (
        parse_workflow_command,
    )

    command = parse_workflow_command(env.get("TRIGGER_COMMENT_HEADER") or "")
    return (
        command is not None
        and command.action == "run"
        and command.resource == "workflow"
        and "step" not in command.params
    )


def is_run_command(env: Mapping[str, str]) -> bool:
    """True when the trigger is a ``/nebuko run workflow`` with or without ``--step``.

    Only the trigger comment of a run carries the command; the hand-off
    invocations that follow it do not. A run always starts fresh (issue #1572),
    so the previous state's routing is reset for this invocation only.
    """
    from nebuko.engine.lib.resolve_config.sub_domains.workflow_command.workflow_command import (
        parse_workflow_command,
    )

    command = parse_workflow_command(env.get("TRIGGER_COMMENT_HEADER") or "")
    return command is not None and command.action == "run" and command.resource == "workflow"


def credential_owner_from_env(env: Mapping[str, str]) -> Optional[str]:
    """Read the per-user credential owner login from ``CLAUDE_CREDENTIAL_OWNER``.

    Args:
        env: Environment mapping (normally ``os.environ``).

    Returns:
        The non-empty owner login, or ``None`` when no owner is bound.
    """
    value = (env.get("CLAUDE_CREDENTIAL_OWNER") or "").strip()
    return value or None


def to_json(state: WorkflowState) -> str:
    from .features.to_json.to_json import state_to_json
    return state_to_json(state)

def to_git_comment(state: WorkflowState) -> str:
    from .features.comment.to_git_comment import format_collapsed_section
    return format_collapsed_section(state)

def from_body(body: str) -> Optional[WorkflowState]:
    from .features.get_last_state.get_last_state import extract_state_from_body
    return extract_state_from_body(body)

def go_next(
    prev_state: Optional[WorkflowState] = None,
    *,
    workflow: str = "",
    step: str = "",
    agent: str = "",
    phase: str = "",
    summary: str = "",
    comment_ids: Optional[list[int]] = None,
    artifacts: Optional[list[str]] = None,
    pin: bool = False,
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
    workflow_ref: Optional[str] = None,
    gate: Optional[GateLock] = None,
    agent_config: Optional[str] = None,
    lane: Optional[str] = None,
    credential_owner: Optional[str] = None,
) -> WorkflowState:
    from .features.build_state.build_state import build_state
    return build_state(
        prev_state=prev_state,
        workflow=workflow,
        step=step,
        agent=agent,
        phase=phase,
        summary=summary,
        comment_ids=comment_ids,
        artifacts=artifacts,
        pin=pin,
        result=result,
        metrics_dict=metrics_dict,
        context_updates=context_updates,
        parent_workflow=parent_workflow,
        parent_workflow_step=parent_workflow_step,
        scaffold_branch=scaffold_branch,
        issue=issue,
        pull_request=pull_request,
        resolution=resolution,
        turn_outcome=turn_outcome,
        prefs=prefs,
        function_call=function_call,
        callback=callback,
        workflow_ref=workflow_ref,
        gate=gate,
        agent_config=agent_config,
        lane=lane,
        credential_owner=credential_owner,
    )
