"""Build output feature — workflow state building and output file writing."""

import json
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Optional

from openhands.sdk import get_logger
from openhands.sdk.conversation import get_agent_final_response
from openhands.sdk.event import ActionEvent, MessageEvent
from openhands.sdk.llm.message import content_to_str
from openhands.sdk.tool.builtins.finish import FinishTool
from pydantic import ValidationError

from nebuko.engine.engine_tools import DEFAULT_ENGINE_TOOLS

from nebuko.engine.lib.config import (
    CommentSizePolicy,
    is_self_function_call,
    load_workflow,
    parse_position_env,
    resolve_workflow_reference,
)
from nebuko.engine.lib.github_client import get_issue_comments
from nebuko.engine.lib.metrics_schema import Metrics
from nebuko.engine.lib.workflow_state import (
    Appreciation,
    FunctionCall,
    GateDecision,
    GateLock,
    GateStatus,
    HoldKind,
    IncompleteReason,
    IssueInfo,
    PullRequestInfo,
    RunPrefs,
    StepInputRecord,
    StepResolution,
    TurnOutcome,
    TurnStatus,
    WorkflowState,
    workflow_ref_from_env,
    agent_config_from_env,
    dispatch_actor_from_event,
    is_fresh_run,
    lane_binding_from_env,
)
from nebuko.engine.harness.credentials import SHARED_LANE
from nebuko.engine.lib.workflow_state import extract_function_call
from nebuko.engine.lib.workflow_state import extract_latest_state_from_comments
from nebuko.engine.lib.workflow_state.features.build_state.build_state import build_state
from nebuko.engine.lib.workflow_state.features.to_json.to_json import state_to_json
from nebuko.engine.lib.workflow_state.state_codec import WorkflowStateCodec

from nebuko.engine.lib.agent_script.sub_domains.scaffold_branch.scaffold_branch import (
    extract_scaffold_branch_any,
    scaffold_branch_summary,
    strip_scaffold_branch,
)
from nebuko.engine.lib.agent_script.sub_domains.message_splitter.message_splitter import split_message
from nebuko.engine.lib.agent_script.features.extract_recovery_trace.extract_recovery_trace import (
    extract_recovery_trace,
    recovery_trace_to_markdown,
)
from nebuko.engine.harness.base import warn_if_hold_means_done
from nebuko.engine.lib.agent_script.features.run_agent.dispatch_recall import DISPATCH_RECALL_PROMPT
from nebuko.engine.lib.agent_script.features.run_agent.run_failure import RunFailure, RunFailureKind
from nebuko.engine.lib.agent_script.features.run_agent.run_outcome import OutcomeStatus, RunOutcome
from nebuko.engine.lib.agent_script.features.dispatch_next_tool import (
    clear_run,
    get_recorded_run_prefs,
    get_recorded_turn_outcome,
)
from nebuko.engine.lib.agent_script.features.call_agent_tool import (
    clear_run as clear_call_agent_run,
    get_recorded_function_call,
)
from nebuko.engine.lib.agent_script.features.complexity_review_tool import (
    clear_complexity_review_run,
    get_recorded_review_request,
)
from nebuko.engine.lib.agent_script.features.scaffold_branch_tool.scaffold_branch_tool import (
    clear_scaffold_branch_run,
    get_recorded_scaffold_branch,
)
from nebuko.engine.lib.complexity_governor.complexity_governor import ComplexityAdjustment
from nebuko.engine.lib.complexity_governor.integration import ADJUSTMENT_ENV, POLICY_ENV

logger = get_logger(__name__)

# Artifact file holding the agent's latest full answer (issue #522).
# Written by the capture layer in build_output(); consumed by the ETL layer
# in prepare_comment.py as the preferred posted-comment body.
LATEST_ANSWER_FILE = "latest_answer.md"

# Tool names whose turns carry the agent's text in ``ActionEvent.thought``
# instead of a standalone ``MessageEvent`` (issue #553/#555). Agents place
# their full deliverable on the same turn as these control-plane calls.
FINISH_TOOL_NAME = FinishTool.name
DISPATCH_NEXT_TOOL_NAME = "dispatch_next"
# Every step now ends through the engine-elicited finalize turn (issue #1033),
# whose text is the report; the engine prompt that quotes the section skeleton
# must never be harvested as the deliverable (issues #1020, #1032).
FINALIZE_TOOL_NAME = "finalize"


# Tag patterns whose imbalance indicates a truncated tool-call block.
_MALFORMED_TAG_PAIRS: list[tuple[str, str]] = [
    ("<antThinking>", "</antThinking>"),
    ("<thinking>", "</thinking>"),
    ("<tool_call>", "</tool_call>"),
    ("<tool_code>", "</tool_code>"),
    ("<function_calls>", "</function_calls>"),
]


def is_malformed_final_message(message: str) -> bool:
    """Return True if the message contains unbalanced tag pairs.

    Checks for common XML-style delimiters used by agents during tool calls.
    An unbalanced pair indicates the response was likely truncated mid-block.

    Args:
        message: The final message extracted from the agent response.

    Returns:
        True if any tag pair is unbalanced, False otherwise.
    """
    for open_tag, close_tag in _MALFORMED_TAG_PAIRS:
        if message.count(open_tag) != message.count(close_tag):
            return True
    return False


def _get_run_outcome(conversation):
    """Read the RunOutcome attached to the conversation by run_agent (or None)."""
    return getattr(conversation, "run_outcome", None)


def _build_timeout_summary() -> str:
    """Synthesize a final message for a graceful timeout that produced none."""
    return "\n".join(
        [
            "_⏱ The agent reached its soft time budget and execution was "
            "gracefully interrupted (issue #489). It was asked to conclude its "
            "work but did not produce a closing summary._",
            "",
            "**Checkpoint:** after this run the engine commits and pushes the "
            "pending changes and opens or updates the PR. The next run will "
            "resume from the recovery log instead of starting over.",
        ]
    )


_UNREACHABLE_RESUME_HINT = (
    "**To resume the workflow once the provider is reachable, "
    "post this comment:**"
)
_GENERIC_RESUME_HINT = "**To resume the workflow, post this comment:**"

_GENERIC_FAILURE_SUMMARY = (
    "> \u26a0\ufe0f **The agent run failed before producing any output.** "
    "Check the full logs in the workflow run for details."
)


def _resume_hint(kind: RunFailureKind) -> str:
    """Recovery instruction tailored to the failure kind."""
    if kind is RunFailureKind.LLM_UNREACHABLE:
        return _UNREACHABLE_RESUME_HINT
    return _GENERIC_RESUME_HINT


def _render_failure_detail(detail: str) -> list[str]:
    """Render the raw exception text inside a collapsed block, if any."""
    if not detail:
        return []
    return [
        "",
        "<details><summary>Technical detail</summary>",
        "",
        f"`{detail}`",
        "",
        "</details>",
    ]


def _build_failure_summary(run_outcome: RunOutcome) -> str:  # @stub-protected
    """Synthesize a final message for a FAILURE run that produced none.

    Names the cause of the failure — e.g. an unreachable LLM API provider —
    and prints the command that resumes the workflow once the provider is
    reachable again (issue #668).

    Args:
        run_outcome: The observed run outcome, carrying the RunFailure.

    Returns:
        Markdown summary for the terminal comment.
    """
    failure = run_outcome.failure or RunFailure(
        kind=RunFailureKind.UNKNOWN,
        summary=_GENERIC_FAILURE_SUMMARY,
        detail="",
    )
    lines = [
        failure.summary,
        "",
        _resume_hint(failure.kind),
        "",
        "```",
        failure.resume_command,
        "```",
    ]
    lines.extend(_render_failure_detail(failure.detail))
    return "\n".join(lines)


def _soft_kill_outcome() -> TurnOutcome:  # @stub-protected
    """Build the soft-kill outcome for a gracefully timed-out run (#704).

    A soft time-kill (the ~20 min wind-down) interrupts the running step
    without completing it. The outcome handed to the workflow engine must be
    INCOMPLETE so the router re-runs the interrupted step (bounded by
    ``MAX_SOFT_RETRIES``) instead of advancing to the next one.
    ``build_output`` uses this in place of the agent's own outcome whenever the
    run status is ``OutcomeStatus.GRACEFULLY_TIMED_OUT``.

    Returns:
        An INCOMPLETE/SOFT_TIMEOUT outcome with the timeout note.
    """
    return TurnOutcome.for_incomplete(
        IncompleteReason.SOFT_TIMEOUT,
        note=(
            "Soft time-kill: the run was interrupted by the wind-down timeout "
            "before completing the step. Retry this step in place; halt for a "
            "human once MAX_SOFT_RETRIES is exhausted."
        ),
    )


def _agent_checkpoint_outcome() -> TurnOutcome:  # @stub-protected
    """Build the checkpoint outcome for a folded run (issue #965).

    The agent called the ``handoff`` tool with ``fold: true``: it saved its
    state and asked for a fresh start. The step did not complete, so the
    outcome must not carry a verdict — it is INCOMPLETE/AGENT_CHECKPOINT,
    which the router treats exactly like a soft kill (re-run in place, bounded
    by ``MAX_SOFT_RETRIES``, halt for a human once spent).

    Returns:
        An INCOMPLETE/AGENT_CHECKPOINT outcome.
    """
    return TurnOutcome.for_incomplete(
        IncompleteReason.AGENT_CHECKPOINT,
        note=(
            "Agent checkpoint: the run saved a session handoff and asked to "
            "fold (start fresh). Retry this step in place; halt for a human "
            "once MAX_SOFT_RETRIES is exhausted."
        ),
    )


def _parse_step_input_records_env() -> list[StepInputRecord]:
    """Parse this step's materialized-input records from ``STEP_INPUT_RESULTS``.

    Emitted by the engine before the agent is invoked (issue #872) so the
    advancing step's ``HistoryEntry`` records what deterministic inputs were
    wired to it. Absent/empty yields no records; a malformed value is ignored
    (logged) rather than aborting the run.
    """
    raw = os.environ.get("STEP_INPUT_RESULTS", "").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Ignoring malformed STEP_INPUT_RESULTS env value")
        return []
    records: list[StepInputRecord] = []
    for item in payload if isinstance(payload, list) else []:
        try:
            records.append(StepInputRecord.model_validate(item))
        except Exception:
            logger.warning("Ignoring malformed STEP_INPUT_RESULTS entry")
    return records


def _parse_gate_decision_env() -> Optional[GateDecision]:
    """Parse the engine-owned gate decision from the ``GATE_DECISION`` env.

    Emitted by the gate-decision resolution in ``resolve_config`` (issue
    #648) as a serialized :class:`GateDecision`. Parsed here so
    ``build_state`` can persist it in workflow state — the decision is
    recorded outside the agent loop and is the only artifact that releases a
    gate. A malformed value is ignored (logged) rather than aborting the run.
    """
    raw = os.environ.get("GATE_DECISION", "").strip()
    if not raw:
        return None
    try:
        return GateDecision.model_validate_json(raw)
    except Exception:
        logger.warning("Ignoring malformed GATE_DECISION env value")
        return None


def _parse_gate_released_env() -> bool:
    """True when this run releases the root-level gate lock (issue #1003).

    Set by the gate-decision resolution in ``resolve_config`` alongside
    ``GATE_DECISION``: the decision is the only authorized release, so the
    armed :class:`GateLock` is marked ``RELEASED`` rather than carried forward.
    """
    return os.environ.get("GATE_RELEASED", "").strip().lower() in (
        "true",
        "1",
        "yes",
    )


def resolve_post_decision_gate(  # @stub-protected: signature defined by architect — do not modify
    gate: Optional[GateLock],
    workflow_step: str,
    decision: Optional[GateDecision],
    gate_released: bool,
) -> Optional[GateLock]:
    """Final gate state to persist for the completing turn of a gate-command run.

    - decision is None -> gate unchanged (no gate command rode along).
    - decision.status == "rejected" and decision.feedback and
      decision target step == workflow_step -> fresh armed
      GateLock(step=workflow_step): the rejection consumed the previous hold
      and the re-run's completion raises a new one.
    - gate_released and gate is not None -> gate.model_copy(update={"status": GateStatus.RELEASED}).
    - otherwise -> gate unchanged.

    When no gate command rode along but ``gate_released`` is set (the auto
    reject-verdict route of issue #1274), the armed lock is consumed on the
    routed edge so the dispatched run is not re-parked; the gate re-arms
    naturally when the gated step completes again (``apply_gate_lock``).
    """
    if decision is not None:
        if (
            decision.status == "rejected"
            and decision.feedback
            and decision.target_step == workflow_step
        ):
            return GateLock(step=workflow_step)
        if gate_released and gate is not None:
            return gate.model_copy(update={"status": GateStatus.RELEASED})
        return gate
    if gate_released and gate is not None:
        return gate.model_copy(update={"status": GateStatus.RELEASED})
    return gate


def _carried_config_announced(
    turn_outcome: Optional[TurnOutcome],
    run_outcome: Optional[RunOutcome],
    gate: Optional[GateLock],
    gate_decision: Optional[GateDecision],
) -> str:
    """The agent-config line this state carries forward (issue #1493).

    The line stays while the run continues, so its later steps stay quiet. A
    run that stops (a failure, a hold, a human gate refusal, or an armed gate)
    clears it, so the next command on the issue, or a resume, announces it
    again. A review ``rejected`` verdict is an ordinary dev/review round and
    keeps the line.
    """
    if run_outcome is not None and run_outcome.status is OutcomeStatus.FAILURE:
        return ""
    if turn_outcome is not None and turn_outcome.appreciation is Appreciation.HOLD:
        return ""
    if gate_decision is not None and gate_decision.status == "rejected":
        return ""
    if gate is not None and gate.armed():
        return ""
    return os.environ.get("AGENT_CONFIG_ANNOUNCED", "").strip()


def _parse_gate_consult_env() -> str:
    """The callee of a gate consultation resolved this run (issue #1003).

    Set by the consult resolution in ``resolve_config`` alongside the routed
    callee config: this run *is* the delegated ``call_agent``, so the root lock
    spends one consult round before it is carried forward. An empty value means
    the run is not a consultation.
    """
    return os.environ.get("GATE_CONSULT", "").strip()


def _parse_complexity_adjustment_env() -> Optional[ComplexityAdjustment]:
    """Parse the boundary complexity adjustment from ``COMPLEXITY_ADJUSTMENT``.

    Emitted by ``resolve_config`` (issue #869) as a serialized
    :class:`ComplexityAdjustment` computed from run history single source. A
    malformed value is ignored (logged loudly) rather than aborting the run.
    """
    raw = os.environ.get(ADJUSTMENT_ENV, "").strip()
    if not raw:
        return None
    try:
        return ComplexityAdjustment.from_json(raw)
    except ValueError as exc:
        logger.warning(f"Ignoring malformed {ADJUSTMENT_ENV} env value: {exc}")
        return None


def _parse_complexity_policy_env():
    """Parse the pinned complexity policy snapshot from ``COMPLEXITY_POLICY``.

    Emitted by ``resolve_config`` (issue #869) at run start for auditability.
    A malformed value is ignored (logged) — the snapshot is provenance only.
    """
    raw = os.environ.get(POLICY_ENV, "").strip()
    if not raw:
        return None
    try:
        from nebuko.engine.lib.config import ComplexityPolicy

        return ComplexityPolicy.model_validate_json(raw)
    except Exception:
        logger.warning(f"Ignoring malformed {POLICY_ENV} env value")
        return None


def _no_action_outcome(diagnostic: str = "") -> TurnOutcome:
    """Synthesize the factual outcome of a run that emitted no verdict (#864).

    An agent that ends its run without a ``finalize`` verdict has stated no
    appreciation at all: that is contract drift, not a completion. The outcome
    is therefore INCOMPLETE/NO_OUTCOME — the router derives the edge from the
    workflow topology and pings a human when nothing matches, instead of
    inventing a navigation status (issue #964).

    ``diagnostic`` is kept as the human-facing note so the reason a verdict is
    missing ("the legacy sentinel could not be parsed") survives on the thread.
    """
    return TurnOutcome.for_incomplete(IncompleteReason.NO_OUTCOME, note=diagnostic)


# @stub-protected
def _load_gated_step_def(
    workflow_name: str,
    workflow_step: str,
) -> bool:
    """Return True if the given step is defined with human_gate: true.

    Loads the workflow YAML via the config package. Any missing/invalid
    reference (no workflow name, missing file, parse error) degrades to
    False — the gate must never crash the run, and a broken YAML should
    fall back to legacy auto-advance rather than fail the whole post-step.

    Resolution goes through the same :class:`WorkflowLoadContext` as
    ``resolve_route`` (issue #1034): plain names resolve by file stem over the
    layered directories (per file, issue #987) and fall back to a declared-name
    scan, because the recorded ``WORKFLOW_NAME`` is the workflow's declared
    ``name:`` and need not match its file stem.

    The search roots come from :func:`default_paths.workflow_dirs`, which
    honours ``WORKFLOWS_DIR`` / ``LOCAL_WORKFLOWS_DIR``. The resolver exports
    both for every step (issue #889), so the gate loads the workflow from the
    same directories the run resolved it in — not from this process's ``cwd``.
    """
    if not workflow_name or not workflow_step:
        return False
    try:
        import nebuko.engine.lib.default_paths as default_paths
        from nebuko.engine.lib.resolve_workflow import WorkflowLoadContext

        shipped_dir, local_dir = default_paths.workflow_dirs()
        ctx = WorkflowLoadContext(shipped_dir, local_dir)
        if workflow_name.lower().endswith((".yaml", ".yml")) and not workflow_name.startswith(
            "workflows/"
        ):
            ref = resolve_workflow_reference(workflow_name, shipped_dir)
            wf_def = load_workflow(str(ref))
        else:
            name = workflow_name.removeprefix("workflows/")
            for suffix in (".yaml", ".yml"):
                name = name.removesuffix(suffix)
            wf_def = ctx.load(name) or ctx.load_by_name(name)
            if wf_def is None:
                raise FileNotFoundError(
                    f"Workflow '{name}' not found by file stem or declared name"
                )
    except Exception as e:
        logger.warning(f"Human gate check: could not load workflow '{workflow_name}': {e}")
        return False
    for step in wf_def.steps:
        if step.name == workflow_step:
            return bool(step.human_gate)
    return False


def is_adhoc_run(run_kind: str, running_agent: str, step_agent: str) -> bool:
    """True when this run is an ad-hoc human run beside the workflow (issue #1649).

    ``agent`` (``/nebuko run agent``) is always ad-hoc. ``mention`` (a human
    ``@@agent``) is ad-hoc only when it names an agent other than the step's own,
    so a reply to an ``awaiting_input`` hold stays a continuation of the step.
    Any other origin is engine-dispatched and never ad-hoc.
    """
    if run_kind == "agent":
        return True
    if run_kind == "mention":
        return bool(running_agent and step_agent) and running_agent != step_agent
    return False


def _is_human_gate_hold(outcome: Optional[TurnOutcome]) -> bool:
    """True when an outcome parks the step on an engine-owned human gate.

    Legacy compatibility only (issue #1033): the engine no longer *produces*
    such an outcome — a gate is the root :class:`GateLock` — but a state
    persisted before the migration still carries the old shape, so the mirror
    is kept for reading it back.
    """
    return bool(
        outcome is not None
        and outcome.appreciation is Appreciation.HOLD
        and outcome.hold_kind is HoldKind.AWAITING_INPUT
        and (outcome.note or "").startswith("human_gate:")
    )


def apply_gate_lock(
    outcome: Optional[TurnOutcome],
    workflow_name: str,
    workflow_step: str,
    gate: Optional[GateLock] = None,
) -> tuple[Optional[TurnOutcome], Optional[GateLock]]:
    """Raise the engine-owned gate lock; never touch the agent's verdict (#1033).

    A step marked ``human_gate: true`` in the workflow YAML may never advance
    on its own, but that is a fact about **run state**, not about the agent's
    turn: the lock is raised at the root of the workflow state and the routing
    layer refuses to advance while it is armed (issues #506, #648, #1003,
    #1033). The only way past the gate is a recorded :class:`GateDecision`
    written by an identity-verified ``/nebuko approve gate`` /
    ``/nebuko reject gate`` command — never by a re-invocation of the agent.

    The outcome is returned **unchanged**: fabricating an
    ``awaiting_approval`` hold here was what made an approval gate an
    agent-visible verdict, and it destroyed the agent's real appreciation.
    The lock is raised independently of the turn outcome and of the workflow
    position, and it blocks the workflow advance only — an ``agent_call``
    hand-off from the gated step stays legal (its pending ``function_call`` is
    resolved first).

    Args:
        outcome: Turn outcome resolved from the agent run (may be None).
        workflow_name: Active workflow name (WORKFLOW_NAME env).
        workflow_step: Step just executed (WORKFLOW_STEP env).
        gate: The previous root-level lock carried by the workflow state, if
            any (issue #1003).

    Returns:
        The ``(outcome, gate)`` pair: the untouched TurnOutcome and the
        root-level :class:`GateLock` (``None`` when this step is not gated).
    """
    if not _load_gated_step_def(workflow_name, workflow_step):
        # Moving off the gated step resolves its lock (issue #1301): a lock
        # armed for another step must not survive into an ungated one, where
        # it would park a step that declares no gate and carry the consult
        # budget across steps. ``None`` would not clear it: the state writer
        # carries the previous lock forward on ``None``, so the lock is
        # returned released (issue #1507).
        if gate is not None and gate.armed():
            return outcome, gate.model_copy(update={"status": GateStatus.RELEASED})
        return outcome, None
    if gate is not None and gate.step == workflow_step and gate.armed():
        # A lock already armed for this step is preserved verbatim so a re-run
        # cannot reset the consult budget; a *released* lock (the human's
        # decision consumed) is re-armed below: the step is still gated, so
        # entering it raises the lock again.
        return outcome, gate
    logger.info(f"Human gate: step '{workflow_step}' requires approval — arming gate lock")
    return outcome, GateLock(step=workflow_step)


def _load_prev_state() -> WorkflowState | None:
    """Load previous workflow state from the ``$RUNNER_TEMP`` disk hand-off.

    Disk-only by design so the core builder stays pure and unit-testable. The
    production entry point (``agent_script.main``) supplies the recovered state
    via :func:`load_prev_state_or_recover`, which adds the comments fallback for
    a missing hand-off (issue #671, anomaly B of #648).
    """
    load = WorkflowStateCodec().load_prev()
    if load.status == "ok":
        return load.state
    # A fresh run legitimately has no hand-off; only an unreadable or
    # undecodable file (``invalid``) is worth a warning.
    log = logger.debug if load.status == "absent" else logger.warning
    log(f"Previous workflow state hand-off {load.status}: {load.detail}")
    return None


def load_prev_state_or_recover(fetch_comments=None) -> WorkflowState | None:
    """Load previous state from disk, recovering from issue comments on miss.

    The ``$RUNNER_TEMP`` hand-off written by ``query_context`` is the fast path.
    When it is absent or invalid (e.g. a container boundary hides the file) the
    state is re-extracted from the issue comments — the same authority
    ``query_context`` reads — so a missing hand-off no longer silently resets the
    version/history (issue #671, anomaly B of #648).
    """
    state = _load_prev_state()
    if state is not None:
        return state
    return _load_prev_state_from_comments(fetch_comments)


def _load_prev_state_from_comments(fetch_comments=None) -> WorkflowState | None:
    """Re-extract the latest workflow state from the issue comments."""
    repo = os.environ.get("REPO_NAME", "")
    issue_number = os.environ.get("TARGET_NUMBER", "")
    if not repo or not issue_number.isdigit():
        return None
    try:
        if fetch_comments is not None:
            comments = fetch_comments(repo, int(issue_number))
        else:
            # A bounded tail read (single page) is enough to recover the state
            # without re-paginating the whole thread (issue #805, Pillar C).
            from nebuko.engine.lib.thread_snapshot import state_tail_limit

            comments = get_issue_comments(
                repo, int(issue_number), limit=state_tail_limit()
            )
        return extract_latest_state_from_comments(comments)
    except Exception as e:
        logger.warning(f"Failed to recover workflow state from comments: {e}")
        return None


def _derive_phase(workflow_step: str) -> str:
    """Derive phase name from workflow step using keyword matching."""
    if not workflow_step:
        return ""
    tokens = set(re.split(r"[_\-]", workflow_step.lower()))
    if tokens & {"analyze", "context"}:
        return "analysis"
    if "plan" in tokens:
        return "planning"
    if tokens & {"stub", "human_approval"}:
        return "stub"
    if "implement" in tokens:
        return "execution"
    if "review" in tokens:
        return "review"
    return ""


def _started_by_from_env() -> Optional[str]:
    """The workflow starter's login, ignoring a bot trigger (issue #1295).

    ``TRIGGER_AUTHOR`` is only exported by the legacy normalizer step, so a
    chained run on the engine path carries just ``TRIGGER_AUTHOR_LOGIN``. Both
    are read, and a bot login is never recorded: the field is the target of the
    engine's human notices, so capturing the bot there would ping it forever
    (issue #1295).
    """
    from nebuko.engine.lib.resolve_config.sub_domains.author_identity.author_identity import (
        is_bot_login,
    )

    for key in ("TRIGGER_AUTHOR", "TRIGGER_AUTHOR_LOGIN"):
        login = (os.environ.get(key) or "").strip()
        if login and not is_bot_login(login):
            return login
    return None


def _build_issue_info() -> IssueInfo | None:
    """Build IssueInfo from environment variables."""
    issue_number_str = os.environ.get("TARGET_NUMBER")
    issue_url = os.environ.get("ISSUE_URL")
    issue_title = os.environ.get("ISSUE_TITLE")
    issue_author = os.environ.get("ISSUE_AUTHOR")
    issue_repo = os.environ.get("REPO_NAME")

    if not (issue_number_str and issue_url and issue_title):
        return None

    return IssueInfo(
        number=int(issue_number_str),
        url=issue_url,
        title=issue_title,
        author=issue_author or "",
        repo=issue_repo or "",
    )


def _build_pr_info() -> PullRequestInfo | None:
    """Build PullRequestInfo from environment variables."""
    pr_number_str = os.environ.get("PR_NUMBER")
    pr_url = os.environ.get("PR_URL")
    pr_title = os.environ.get("PR_TITLE")
    pr_author = os.environ.get("PR_AUTHOR")
    pr_repo = os.environ.get("REPO_NAME")

    if not (pr_number_str and pr_url and pr_title):
        return None

    return PullRequestInfo(
        number=int(pr_number_str),
        url=pr_url,
        title=pr_title,
        author=pr_author or "",
        repo=pr_repo or "",
    )


def _build_resolution() -> StepResolution:
    """Build StepResolution from resolve_config environment variables."""
    return StepResolution(
        task=os.environ.get("TASK", ""),
        input_workflow=os.environ.get("WORKFLOW_NAME", ""),
        input_step=os.environ.get("WORKFLOW_STEP", ""),
        input_complexity=os.environ.get("COMPLEXITY", ""),
        role_name=os.environ.get("ROLE_NAME", ""),
        prompt_location=os.environ.get("PROMPT_LOCATION", ""),
        agent_selected=os.environ.get("AGENT_SELECTED", "false"),
        selected_workflow=os.environ.get("WORKFLOW_NAME", ""),
        selected_step=os.environ.get("WORKFLOW_STEP", ""),
        next_step=os.environ.get("WORKFLOW_NEXT", ""),
        skip_agent=os.environ.get("SKIP_AGENT", "false"),
        config_model=os.environ.get("CONFIG_MODEL", ""),
        config_temperature=os.environ.get("CONFIG_TEMPERATURE", ""),
        config_top_p=os.environ.get("CONFIG_TOP_P", ""),
        config_top_k=os.environ.get("CONFIG_TOP_K", ""),
        config_repetition_penalty=os.environ.get("CONFIG_REPETITION_PENALTY", ""),
        agent_round=os.environ.get("AGENT_ROUND", ""),
        agent_skills=os.environ.get("AGENT_SKILLS", ""),
        step_skills=os.environ.get("STEP_SKILLS", ""),
        step_tools=os.environ.get("STEP_TOOLS", ""),
        reasoning=os.environ.get("LLM_REASONING", ""),
        matched_rule=os.environ.get("MATCHED_RULE", ""),
        parent_workflow=os.environ.get("PARENT_WORKFLOW", ""),
        parent_workflow_step=os.environ.get("PARENT_WORKFLOW_STEP", ""),
        timestamp=datetime.now(timezone.utc).isoformat(),
    )


def _parse_position_env() -> Optional[dict]:
    """Parse the flat v3 position from the WORKFLOW_POSITION env var.

    The resolver emits a single-line v3 JSON (``WorkflowPosition.
    to_state_dict`` shape) when the run is inside (or on) a sub-workflow
    (issue #638; legacy v2 JSON is converted by the same reader). Returns
    the block for ``build_state``, or ``None`` when the var is
    unset/empty/malformed (v1 states stay position-less). Delegates to the
    shared ``config.parse_position_env`` so the script path
    (``run_script``) behaves identically.
    """
    return parse_position_env(os.environ.get("WORKFLOW_POSITION", ""))


def _comment_split_length() -> int:
    """The part-splitting threshold, from the shared comment-size policy (#913).

    Single source of truth with the publish seam
    (``run_loop.Engine._comment_size_policy``): the debug part files here and
    the multi-comment post there share one ``max_comment_chars``, so they can
    never disagree about where an answer gets split.
    """
    return CommentSizePolicy().resolved_max_comment_chars()


def _write_output_files(final_message: str, message_parts: list[str], new_state: WorkflowState) -> None:
    """Write final message parts and workflow state JSON to output files."""
    if not message_parts:
        logger.warning("No final agent message found in events")
        with open("workflow_state.json", "w", encoding="utf-8") as f:
            f.write(state_to_json(new_state))
        with open("final_message.txt", "w", encoding="utf-8") as f:
            f.write("__NO_FINAL_MESSAGE__\n")
        logger.info("Saved sentinel (no final message)")
        return

    # Add part indicators for multi-part messages
    if len(message_parts) > 1:
        total = len(message_parts)
        for i in range(total):
            message_parts[i] = f"*(Part {i + 1}/{total})*\n\n{message_parts[i]}"

    # Write part 1
    with open("final_message.txt", "w", encoding="utf-8") as f:
        f.write(message_parts[0])
    logger.info(f"Saved first message part ({len(message_parts[0])} characters)")

    # Save workflow state
    with open("workflow_state.json", "w", encoding="utf-8") as f:
        f.write(state_to_json(new_state))

    # Write additional parts if split
    if len(message_parts) > 1:
        with open("final_message_parts_count.txt", "w", encoding="utf-8") as f:
            f.write(str(len(message_parts)))

        for i, part in enumerate(message_parts[1:], start=2):
            filename = f"final_message_part_{i}.txt"
            with open(filename, "w", encoding="utf-8") as f:
                f.write(part)
            logger.info(f"Saved message part {i} ({len(part)} characters)")

        logger.info(f"Message split into {len(message_parts)} parts (was {len(final_message)} characters)")
    else:
        logger.info(f"Final agent message saved ({len(message_parts[0])} characters, no splitting needed)")


def _terminal_turn_answer(event, tool_name: str) -> str:
    """Return the answer text of a terminal (control-plane) turn's action event.

    When the LLM emits the full answer and a control-plane tool call in the
    same turn (the issue #553/#555 regression path), the SDK
    stores the text in ``ActionEvent.thought`` and emits no standalone
    ``MessageEvent``. Where the deliverable lives differs by tool:

      * ``finish`` — the typed ``message`` argument is the deliverable (issue
        #822/#830: the wind-down contract and the engine-elicited report turn
        put the full report there, while the turn text is a one-line lead-in).
        The turn text is only a fallback for a finish call whose action or
        message is absent/empty (the #553 shape, and ``get_agent_final_response``'s
        own guard).
      * a step without an ``output:`` shape ends through the same ``finalize``
        turn, whose turn text *is* the deliverable. A legacy ``dispatch_next``
        turn's arguments were one-sentence routing metadata, so its turn text
        stood in for the deliverable (the #555 shape).

    Action events of any other tool return ``""`` so mid-run commentary
    attached to other tool calls is never mistaken for the answer.
    """
    if not isinstance(event, ActionEvent) or event.tool_name != tool_name:
        return ""
    if _is_engine_finalize_turn(event):
        # The finalize turn's text is the engine's own prompt (it embeds the
        # section skeleton), never a deliverable (issue #1020).
        return ""
    if tool_name == FINISH_TOOL_NAME:
        typed = _typed_finish_message(event)
        if typed:
            return typed
    return "".join(content_to_str(event.thought)).strip()


def _is_engine_finalize_turn(event) -> bool:
    """Whether a terminal turn is the engine's ``finalize`` turn (issue #1020).

    Every step is driven by one engine-elicited finalize turn (issue #1033):
    the engine prompts it, hides every tool but the terminal gate, and takes the
    report from the turn's text. The prompt
    embeds the section skeleton, so when the model answers with no text of its
    own — or when an engine prompt from an earlier turn is replayed into a recall
    turn — the only text left on that turn is the engine's own prompt. The event
    shape (a bare ``ActionEvent`` with a non-empty ``thought``) is otherwise
    indistinguishable from a bygone control turn whose text *was* the
    deliverable, so the engine prompt would be harvested as the answer and the
    posted comment would be the template.

    The finalize action declares no field, so the turn is recognized by its tool
    name or by the ``workflow`` attribute the action serializer carries — both
    survive the extensionless ``Action`` model's ``extra="allow"``.
    """
    if getattr(event, "tool_name", None) == FINALIZE_TOOL_NAME:
        return True
    return isinstance(getattr(getattr(event, "action", None), "workflow", None), str)


def _typed_finish_message(event) -> str:
    """The typed ``finish.message`` of a terminal turn, or ``""`` (issue #830).

    The control plane is classified declaratively by
    :data:`~nebuko.engine.engine_tools.DEFAULT_ENGINE_TOOLS`: ``finish``'s
    ``message`` argument is the canonical final message (the engine-elicited
    report turn fills it). Reading the typed payload structurally — instead of
    guessing from prose placement — is what makes the posted answer
    deterministic (the #822 truncation bug was a report left in
    ``finish.message`` while the extractor read the one-line turn text).
    """
    if not isinstance(event, ActionEvent) or event.tool_name != FINISH_TOOL_NAME:
        return ""
    payload = DEFAULT_ENGINE_TOOLS.harvest(event.tool_name, getattr(event, "action", None))
    if payload is None or payload.payload_kind != "final_message":
        return ""
    return (payload.fields.get("message") or "").strip()


def extract_latest_answer(
    events: list, *, classify_event: Callable[[object], bool] | None = None
) -> str:
    # @stub-protected: signature defined by architect — do not modify
    """Extract the agent's latest full text answer from conversation events.

    Contract (capture layer, issue #522; regression fixes for issues #553,
    #555 and #830):
      * **Latest-wins scan** — the text of the last assistant
        ``MessageEvent`` with non-empty content, or the answer of the agent's
        control-plane turns. When the full answer and one of
        those tool calls share a turn, the SDK emits no standalone
        ``MessageEvent`` for it — previously such answers were lost and
        posting fell back to the short finish message.
      * **``finish`` turns answer with their typed ``finish.message``
        (issues #822/#830).** The wind-down contract and the engine-elicited
        report turn put the full deliverable in that argument while the turn
        text is a one-line lead-in; reading the argument is what stops the
        posted answer being truncated. The turn text is used only when the
        action or its message is absent/empty.
      * **control turns answer with their turn text** — a routing argument is
        metadata and must never be posted as the answer.
      * All other tool actions are ignored — their accompanying text is
        mid-run commentary, not a deliverable.
      * Return ``""`` when no agent text answer exists; callers then fall
        back to the finish message (byte-identical legacy behavior).

    Args:
        events: Conversation event list (``conversation.state.events``).
        classify_event: Optional run-scoped classifier for a *recall* turn
            (issues #558/#1020). The callable is ``event -> bool``: when it
            returns ``True`` for a control turn, that turn's text is the
            engine-injected recall prompt rather than an agent answer, so it must
            not replace the work-loop answer. Injected by the caller so this leaf
            module never imports the recall machinery.

    Returns:
        The latest agent text answer, or ``""`` if none.
    """
    # Scan forward with latest-wins: every newer agent answer replaces the
    # previous one, so the last non-empty answer is kept. Control-plane turns
    # are candidates like any other answer — under the posting-contract skill
    # agents may post the deliverable before calling them, and the report must
    # still be captured then.
    latest = ""
    for event in events or []:
        if not isinstance(event, (MessageEvent, ActionEvent)):
            continue
        if isinstance(event, MessageEvent):
            if event.source != "agent":
                continue
            text = "".join(content_to_str(event.llm_message.content)).strip()
        else:
            text = (
                _terminal_turn_answer(event, FINISH_TOOL_NAME)
                or _terminal_turn_answer(event, DISPATCH_NEXT_TOOL_NAME)
            )
            if text and classify_event is not None and classify_event(event):
                # This control turn is the engine's recall pass: its text is the
                # engine prompt, not the agent's answer (issues #558/#1020).
                continue
        if text:
            latest = text
    return latest


def extract_standalone_answer(events: list) -> str:
    """The agent's latest standalone text answer (latest-wins), or ``""``.

    Unlike :func:`extract_latest_answer`, control-plane turns are ignored: this
    is the prose channel the scaffold-plan skill historically writes the
    ``SCAFFOLD_BRANCH`` marker on. It is kept as its own source so the marker
    fallback keeps seeing that turn even though ``extract_latest_answer`` now
    prefers a terminator's typed message (issues #822/#636).
    """
    latest = ""
    for event in events or []:
        if not isinstance(event, MessageEvent) or event.source != "agent":
            continue
        text = "".join(content_to_str(event.llm_message.content)).strip()
        if text:
            latest = text
    return latest


def _is_recall_pass_turn(event) -> bool:
    """Whether a control turn's text is an engine-injected recall prompt (#1020).

    :func:`_recall_aware_events` uses the recorded pre-recall offset, but that
    offset is only meaningful once the recall actually fired (and is absent
    entirely when it did not). This is the event-level test for the same
    property: the injected prompt is replayed into the conversation as the
    turn's text, so a control turn whose text *is* the recall prompt carries no
    agent answer.
    """
    thought = getattr(event, "thought", None)
    if thought is None:
        return False
    text = "".join(content_to_str(thought)).strip()
    return bool(text) and text == DISPATCH_RECALL_PROMPT.strip()


def _recall_aware_events(events: list, run_outcome) -> list:
    """Exclude engine-injected recall-turn events from answer selection (#558).

    When ``run_agent`` recorded a pre-recall event offset, everything from
    that index onward belongs to the recall pass — its short routing/status
    text must not overwrite the agent's real deliverable. Without a recall
    the full list is returned unchanged (byte-identical legacy behavior,
    keeping the #553/#555 regression suite green).

    Turn-outcome resolution intentionally does NOT use this: the recall turn is
    exactly where the missing verdict is supplied.
    """
    offset = _first_recall_offset(run_outcome)
    if offset is None:
        return events
    logger.info(
        f"Recall-aware capture: excluding {len(events) - offset} "
        f"post-recall events (offset={offset})"
    )
    return events[:offset]


def _work_loop_events(events: list, conversation) -> list:
    """Exclude the engine's closing finalize turn from answer selection (#1038).

    The host records where the closing turn starts on the conversation. Its
    report is harvested from that turn by the host, and the agent's replies to
    it ("Report posted above") are acknowledgements: left in, the latest-wins
    scan would post them in place of the work-loop answer. Without a closing
    turn the full list is returned unchanged.
    """
    offset = getattr(conversation, "nebuko_report_event_offset", None)
    if not isinstance(offset, int):
        return events
    return events[:offset]


def _first_recall_offset(run_outcome) -> int | None:
    """Engine-injected recall boundary on the run outcome (#558).

    A dispatch recall injects turns whose text is an engine prompt, never an
    agent answer, so its offset is the boundary every answer must sit before.
    """
    offset = getattr(run_outcome, "dispatch_recall_event_offset", None)
    return offset if isinstance(offset, int) else None


def _write_latest_answer_file(text: str) -> None:
    """Persist the latest-answer artifact consumed by prepare_comment.py.

    Writes ``text`` to ``LATEST_ANSWER_FILE`` in the current working
    directory. An empty string still writes the (empty) file so the ETL
    layer distinguishes "no answer captured" via content, not presence.
    """
    with open(LATEST_ANSWER_FILE, "w", encoding="utf-8") as f:
        f.write(text)
    logger.info("Wrote latest answer artifact (%d chars)", len(text))

def _typed_function_call(conversation) -> Optional[FunctionCall]:
    """The run's recorded typed agent-to-agent hand-off, if one was named.

    The single imperative hand-off channel (issues #876, #1033): ``finalize``
    records ``turn_outcome.agent_call`` here. Returns ``None`` when no hand-off
    was named, so resolution keeps the plain turn outcome.
    """
    conv_id = getattr(conversation, "id", None)
    if conv_id is None:
        return None
    return get_recorded_function_call(conv_id)


def _resolve_outcome(
    conversation,
) -> tuple[TurnOutcome, RunPrefs, Optional[FunctionCall]]:
    """Resolve the run's factual turn outcome, run prefs and typed hand-off.

    Resolution priority (issue #524, extended by #876/#964):
      1. The ``finalize`` tool call's recorded ``turn_outcome`` — a boolean
         check on structured data. Its payload carries the agent-supplied
         verdict; the engine-measured status comes from the run outcome
         (:func:`_observed_status`).
      2. A recorded agent-to-agent hand-off with no outcome (a partial tool
         write) — itself a decision.
      3. Neither — no verdict was stated: INCOMPLETE/NO_OUTCOME.

    The legacy ``<!-- AGENT_RUN_CONFIG ... -->`` sentinel is **not** read
    (issue #964): it is prose the agent rendered, and routing is now engine
    truth. A stale echo of one is inert.

    Returns:
        The ``(turn_outcome, prefs, function_call)`` triple for this run. The
        prefs are the non-routing knobs recorded with the outcome (issue #964);
        they are empty when no tool call stated them.
    """
    function_call: Optional[FunctionCall] = None
    prefs = RunPrefs()
    conv_id = getattr(conversation, "id", None)
    outcome = (
        get_recorded_turn_outcome(conv_id) if conv_id is not None else None
    )
    typed_function_call = _typed_function_call(conversation)

    if outcome is not None:
        recorded_prefs = (
            get_recorded_run_prefs(conv_id) if conv_id is not None else None
        )
        if recorded_prefs is not None:
            prefs = recorded_prefs
        # The typed hand-off (finalize's ``turn_outcome.agent_call``, issue
        # #1033) is the single imperative-channel source: it is recorded into
        # the function-call registry and consumed here.
        function_call = typed_function_call
        logger.info(
            "Turn outcome resolved via finalize turn_outcome: "
            f"status={outcome.status.value}, "
            f"appreciation={outcome.appreciation or '-'}"
        )
    elif typed_function_call is not None:
        # Defensive: a hand-off recorded without its outcome (a partial tool
        # write) is itself the turn's verdict — the caller approved the routed
        # work. A successful finalize always records both.
        outcome = TurnOutcome(
            status=TurnStatus.COMPLETED,
            appreciation=Appreciation.APPROVED,
        )
        prefs = RunPrefs(complexity=typed_function_call.complexity or "")
        function_call = typed_function_call
        logger.info(
            "Turn outcome resolved via typed agent_call: "
            f"agent={typed_function_call.agent_name}"
        )
    else:
        # No-action default (issue #765, #864): a run that emitted neither a
        # verdict nor a hand-off is not a completion. The engine records the
        # absence as a fact and lets the router ping a human when topology
        # matches nothing (issue #964).
        outcome = _no_action_outcome()
        logger.warning(
            "No turn outcome emitted — recording "
            f"{outcome.status.value}/{outcome.incomplete_reason.value}"
        )

    return _observed_status(conversation, outcome), prefs, function_call


def _observed_status(conversation, outcome: TurnOutcome) -> TurnOutcome:
    """Fold the engine-measured run status into the recorded outcome (#964).

    A run that timed out, crashed, was interrupted, or folded itself into a
    session handoff did not complete, whatever the agent said: the verdict is
    replaced by the measured INCOMPLETE reason. ``from_agent_payload`` owns
    that precedence; a completed run keeps its verdict untouched.
    """
    run_outcome = _get_run_outcome(conversation)
    observed = run_outcome.status if run_outcome is not None else OutcomeStatus.SUCCESS
    if observed is OutcomeStatus.SUCCESS:
        return outcome
    return TurnOutcome.from_agent_payload(
        {"appreciation": outcome.appreciation}, observed=observed
    )


def _neutralize_self_and_pin(
    outcome: TurnOutcome,
    prefs: RunPrefs,
    function_call: Optional[FunctionCall],
    role_name: str,
) -> tuple[TurnOutcome, RunPrefs, Optional[FunctionCall]]:
    """Neutralize a self hand-off and force the PO escalation pin (issue #876).

    Two pure decisions applied to the resolved ``(outcome, prefs, function_call)``:

    1. **Self hand-off (issue #618, defect 2a):** when the ``function_call``
       targets the running agent it must not outrank the plain outcome /
       workflow-next routing, so the ``function_call`` is dropped (issue #1033:
       the hand-off has no second copy on the outcome).
    2. **PO escalation pin (issue #876 review):** the hand-off exposes no
       ``pin`` field, so an imperatively escalating PO would lose the verbatim
       pin its spec-comment contract requires. Force ``prefs.pin`` engine-side
       on a PO hand-off.

    Returns the possibly-updated triple; no input is mutated (``model_copy``).
    """
    if function_call is not None and is_self_function_call(function_call, role_name):
        logger.info(
            f"Self function_call neutralized (agent={role_name}); "
            f"keeping plain outcome for workflow-next routing"
        )
        function_call = None

    if (
        role_name == "po"
        and function_call is not None
        and function_call.function == "call_agent"
    ):
        logger.info("PO imperative hand-off — forcing the pin preference (issue #876)")
        prefs = prefs.model_copy(update={"pin": True})

    return outcome, prefs, function_call


def _resolve_pin(prefs: Optional[RunPrefs]) -> bool:
    """Resolve whether this step's output comment(s) should be pinned.

    Two sources, both opt-in:
      * ``PIN_COMMENT`` env — a workflow-level override mirroring the
        ``INJECT_CONTEXT`` knob. Parsed with an allow-list (empty/unset ⇒
        False) because the flag defaults to off.
      * ``prefs.pin`` — a per-run request from the agent's ``finalize``
        turn outcome, used to pin this very step's output.
    """
    pin_str = (os.environ.get("PIN_COMMENT") or "false").strip().lower()
    pin_from_env = pin_str in ("true", "1", "yes")
    return pin_from_env or bool(prefs and prefs.pin)


def build_output(
    conversation,
    metrics: Metrics,
    args=None,
    prev_state: WorkflowState | None = None,
    scaffold_branch: str | None = None,
) -> dict:
    """
    Build workflow state and write output files.

    Orchestrates: final response extraction, phase derivation, issue/PR info
    building, WorkflowState creation, message splitting, and output file
    writing.

    Args:
        conversation: The completed OpenHands Conversation object.
        metrics: Collected Metrics object.
        args: Parsed argparse namespace (unused, retained for compatibility).
        prev_state: Previous WorkflowState, or None to load from disk.
        scaffold_branch: Pre-extracted scaffold branch ref (issue #604), or
            None to extract the SCAFFOLD_BRANCH marker from the message.

    Returns:
        Dict with keys: 'workflow_state', 'final_message', 'scaffold_branch'.
    """
    # ── Final response ───────────────────────────────────────────
    final_message = get_agent_final_response(conversation.state.events)

    # ── Latest-answer capture (issue #522) ────────────────────────
    # The full deliverable is the agent's last answer: a standalone message,
    # or — for a ``finish`` terminator — its typed ``finish.message`` (only the
    # fallback source after #1033; the closing turn's text is the report).
    # Recall-aware capture (issue #558): events after the recorded
    # pre-recall offset belong to the engine-injected recall turns and are
    # excluded so their short routing/status text cannot clobber the
    # pre-recall deliverable. Dispatch resolution below intentionally
    # keeps the FULL event stream: the recall turn is exactly where the
    # missing dispatch decision is supplied, and hiding it would
    # re-introduce the stall.
    # The file write is deferred until after SCAFFOLD_BRANCH stripping
    # (issue #636) so the persisted answer contains clean text.
    run_outcome = _get_run_outcome(conversation)
    recall_events = _recall_aware_events(conversation.state.events, run_outcome)
    latest_answer = extract_latest_answer(
        _work_loop_events(recall_events, conversation),
        classify_event=_is_recall_pass_turn,
    )
    # The ``SCAFFOLD_BRANCH`` prose marker is written on a standalone text turn
    # (the scaffold-plan skill's channel), which the deliverable above may no
    # longer represent once the finish terminator's typed message takes
    # precedence — keep that turn as its own source so the marker fallback
    # stays intact (issue #636).
    standalone_answer = extract_standalone_answer(recall_events)
    # Prose marker source for the SCAFFOLD_BRANCH search/strip below: the
    # standalone turn when present, else the deliverable.
    marker_answer = standalone_answer or latest_answer

    # ── Scaffold branch marker (issue #604; dual-source since #636) ─
    # The marker contract targets the agent's latest answer, but the
    # finish message is checked first to preserve #604 behavior. A
    # malformed marker in one source never blocks a valid marker in
    # the other. Extracted before build_state so the value can be
    # persisted this run.
    # (None when pre-extracted by the caller; otherwise extracted here.)
    if scaffold_branch is None:
        # Primary source: the report_scaffold_branch tool registry (validated
        # at call time by the executor). Marker parsing stays as fallback so
        # legacy/in-flight runs keep working (issue #636).
        tool_branch = get_recorded_scaffold_branch(
            getattr(conversation, "id", None)
        )
        result = extract_scaffold_branch_any(
            final_message, marker_answer, tool_branch=tool_branch
        )
        scaffold_branch = result.branch
        if scaffold_branch:
            logger.info(
                f"SCAFFOLD_BRANCH persisted from {result.source}: {scaffold_branch}"
            )
        elif "SCAFFOLD_BRANCH:" in (final_message or "") or "SCAFFOLD_BRANCH:" in (
            marker_answer or ""
        ):
            # Marker present but malformed in every source — warn, never
            # crash the run.
            logger.warning("SCAFFOLD_BRANCH marker found but is malformed; not persisted")

    # ── Graceful timeout handling (issue #489) ────────────────────
    is_graceful_timeout = (
        run_outcome is not None
        and run_outcome.status is OutcomeStatus.GRACEFULLY_TIMED_OUT
    )
    context_updates: dict[str, str] = {}
    if run_outcome is not None:
        context_updates["last_run_status"] = run_outcome.status.value

    # The checkpoint itself (commit, push, PR) is the engine's publisher's
    # job after the run (``PrFinalizer``); only the summary is built here.
    if is_graceful_timeout and not final_message:
        # The wind-down did not finish its work — synthesize a clear
        # summary so downstream doesn't treat this as a crashed run.
        final_message = _build_timeout_summary()

    # ── Failure handling (issue #668, #978) ───────────────────────
    # A run that crashed with no output would otherwise reach the opaque
    # "__NO_FINAL_MESSAGE__" sentinel. Sanity: never override a real answer.
    # A crashed run *is* a failure even when it left partial prose behind: the
    # prose is not a deliverable, so the notification summary replaces it
    # rather than the other way round (issue #978).
    is_failure = (
        run_outcome is not None and run_outcome.status is OutcomeStatus.FAILURE
    )
    if is_failure:
        logger.info("Failure detected — synthesizing failure notification")
        final_message = _build_failure_summary(run_outcome)

    # ── Review fix request counting ──────────────────────────────
    review_fix_requests = final_message.count("@@dev fix this") if final_message else 0
    metrics.review_fix_requests = review_fix_requests

    # ── Load previous state if not provided ───────────────────────
    # A caller-supplied state is authoritative and never overwritten. The
    # production entry point (``agent_script.main``) supplies the state after
    # :func:`load_prev_state_or_recover` (disk hand-off → issue comments, issue
    # #671 / anomaly B of #648); the disk-only fallback below keeps the builder
    # pure and unit-testable for direct callers.
    if prev_state is None:
        prev_state = _load_prev_state()

    # ── Environment-derived fields ───────────────────────────────
    role_name = os.environ.get("ROLE_NAME", "")
    workflow_name = os.environ.get("WORKFLOW_NAME", "")
    workflow_step = os.environ.get("WORKFLOW_STEP", "")
    parent_workflow = os.environ.get("PARENT_WORKFLOW", "") or None
    parent_workflow_step = os.environ.get("PARENT_WORKFLOW_STEP", "") or None
    # Callback return address (issue #765): set by the resolver when this run
    # was reached through a caller's function_call, so a callee that finishes
    # with no decision of its own routes back to the caller.
    callback = os.environ.get("CONFIG_CALLBACK", "").strip() or None
    position = _parse_position_env()
    phase = _derive_phase(workflow_step)

    # ── Issue / PR info ──────────────────────────────────────────
    issue_info = _build_issue_info()
    pr_info = _build_pr_info()
    resolution = _build_resolution()

    # ── Extract the turn outcome + function_call from agent output ─────
    turn_outcome, prefs, function_call = _resolve_outcome(conversation)
    warn_if_hold_means_done(
        workflow_step, os.environ.get("CONFIG_MODEL", ""), turn_outcome
    )

    # Failure is engine-measured (issue #978): a crashed run stated nothing, so
    # the no-action default above (INCOMPLETE/NO_OUTCOME) must not stand in for
    # it — that reason keeps the workflow forward edge. Override here, before
    # the self-hand-off neutralization below, so the recorded outcome is the
    # measured FAILURE. The failure comment is then a notification: it carries
    # no dispatch information and the router performs no action on it.
    if is_failure:
        turn_outcome = TurnOutcome.for_incomplete(IncompleteReason.FAILURE)
        prefs = RunPrefs()
        function_call = None

    # Self function_call neutralization (issue #618, defect 2a) + PO escalation
    # pin (issue #876 review): both decisions live in the pure helper so they
    # are directly unit-testable.
    turn_outcome, prefs, function_call = _neutralize_self_and_pin(
        turn_outcome, prefs, function_call, role_name
    )

    # Clear the run-scoped dispatch registry on every exit path (issue #524):
    # build_output runs exactly once per agent run, so this must not leak into
    # the next run in a long-lived process.
    clear_run(getattr(conversation, "id", None))
    # Typed call_agent hand-off registry (issue #876) — same lifecycle.
    clear_call_agent_run(getattr(conversation, "id", None))
    clear_scaffold_branch_run(getattr(conversation, "id", None))
    # Complexity review request recorded by the agent this run (issue #869).
    # Captured before clearing the registry so it lands on this step's entry.
    complexity_review_request = get_recorded_review_request(
        getattr(conversation, "id", None)
    )
    clear_complexity_review_run(getattr(conversation, "id", None))

    # ── Soft-kill error status (issue #704) ──────────────────────
    # A gracefully timed-out run was interrupted mid-step, so it is an error
    # outcome, not a completion. Override whatever dispatch the agent emitted
    # with the explicit ``soft_kill`` status so the router retries this step in
    # place (bounded by MAX_SOFT_RETRIES) instead of advancing to the next one.
    # Applied before the human-gate intercept so a gated step still holds.
    if is_graceful_timeout:
        turn_outcome = _soft_kill_outcome()
        # The interrupted step re-runs in place; the agent's run preferences
        # belonged to the turn that never completed (parity with the legacy
        # soft-kill dispatch, which carried none).
        prefs = RunPrefs()
        logger.info("Graceful timeout — outcome overridden with SOFT_TIMEOUT")

    # ── Agent-checkpoint status (issue #965) ─────────────────────
    # A folded run (the ``handoff`` tool called with ``fold: true``) saved its
    # document and asked for a fresh start: it is an incomplete checkpoint, not
    # a completion. Override the agent's own dispatch with the explicit
    # ``agent_checkpoint`` status, which the router treats exactly like
    # ``soft_kill`` (re-run the step in place, bounded by MAX_SOFT_RETRIES).
    if (
        run_outcome is not None
        and run_outcome.status is OutcomeStatus.AGENT_CHECKPOINT
    ):
        turn_outcome = _agent_checkpoint_outcome()
        prefs = RunPrefs()
        logger.info("Handoff fold — outcome overridden with AGENT_CHECKPOINT")

    # ── Human gate lock (issues #506, #648, #1003, #1033) ────────
    # A gated step may never advance on its own: the engine raises the
    # root-level GateLock and the routing layer refuses to advance while it is
    # armed (``resolve_route._gate_pending``). The gate is released ONLY by an
    # engine-owned GateDecision recorded from an identity-verified
    # `/nebuko approve gate` / `/nebuko reject gate`; the run's trigger source
    # is not an authorization input, so an agent (or a human-echoed command)
    # can never release the gate here. The agent's own verdict is left intact —
    # the lock is workflow metadata, independent of the turn outcome and of the
    # position, and it blocks the workflow *advance* only: an ``agent_call``
    # from the gated step stays legal.
    is_human_resume = bool(os.environ.get("HUMAN_RESUME_INPUT", "").strip())
    # Engine soft-kill retry marker (issue #704): emitted only by the
    # soft-kill retry resolution. Forwarded to build_state so the per-step
    # retry budget is consumed for genuine retries and never for a human or
    # manual trigger (which carries no marker).
    soft_retry_attempt = (
        os.environ.get("SOFT_RETRY_ATTEMPT", "").strip().lower()
        in ("true", "1", "yes")
    )
    # A crashed run has nothing to approve: it carries the previous lock forward
    # but never arms a new one, so `/nebuko resume` can re-run the step.
    # An ad-hoc run (issue #1649) is recorded beside a paused workflow: it takes
    # no gate side effect, so the lock and its notice stay exactly as they were.
    step_agent = (
        prev_state.agent
        if prev_state is not None and prev_state.step == workflow_step
        else ""
    )
    adhoc = bool(
        prev_state is not None
        and workflow_step
        and is_adhoc_run(
            os.environ.get("RUN_KIND", "").strip().lower(), role_name, step_agent
        )
    )
    gate_consult = _parse_gate_consult_env()
    if adhoc or (run_outcome is not None and run_outcome.status is OutcomeStatus.FAILURE):
        gate = prev_state.gate if prev_state is not None else None
    elif gate_consult:
        # This run is the delegated consult (issue #1003): it executes at the
        # callee's step, so the caller's lock is carried forward untouched —
        # dropping it here would let the workflow advance past the gate.
        gate = prev_state.gate if prev_state is not None else None
    else:
        turn_outcome, gate = apply_gate_lock(
            turn_outcome,
            workflow_name=workflow_name,
            workflow_step=workflow_step,
            gate=prev_state.gate if prev_state is not None else None,
        )
    # The release is folded into ``resolve_post_decision_gate`` (issue #1178):
    # it is the single authority over the lock, so a rejected-with-feedback
    # decision re-arms a fresh gate even though ``resolve_route`` sets
    # ``config_gate_released=true`` on the re-run path too. An unconditional
    # release here used to flip the fresh lock straight back to RELEASED and
    # let the workflow advance without a new human approval.
    if not adhoc:
        gate = resolve_post_decision_gate(
            gate,
            workflow_step,
            _parse_gate_decision_env(),
            _parse_gate_released_env(),
        )
    if gate_consult and not adhoc and gate is not None:
        # This run is the delegated consult (issue #1003): spend one round from
        # the root lock so the persisted ``consult_rounds`` actually counts the
        # delegation and ``MAX_CONSULT_ROUNDS`` bounds the fan-out.
        gate = gate.consume_consult(gate_consult)
    # Consistency fix (issues #887, #1033): a step that parks on an armed gate
    # must not keep advertising the ungated forward edge (``next_step`` from
    # WORKFLOW_NEXT) — no reader may follow it while the lock blocks the
    # advance. The agent's imperative hand-off is untouched (issue #1003): the
    # resolver routes it first and returns to the gated step with the gate
    # still armed.
    if gate is not None and gate.armed() and gate.step == workflow_step:
        resolution = resolution.model_copy(update={"next_step": ""})
        # ``call_agent`` is orthogonal to the outcome, so a gated agent that
        # consults another agent keeps its ``function_call``. The resolver
        # routes the consult and returns to the gated step with the gate armed.

    # ── Recovery log: capture execution trace on failure ──────────
    if is_graceful_timeout or not final_message or is_malformed_final_message(final_message):
        trace = extract_recovery_trace(conversation)
        if trace:
            recovery_md = recovery_trace_to_markdown(trace)
            context_updates["recovery_log"] = recovery_md
            logger.info(f"Captured recovery trace ({trace.total_tool_calls} tool calls) for next run")
    elif prev_state and prev_state.current_context and "recovery_log" in prev_state.current_context:
        # Agent succeeded — clear stale recovery log so it doesn't persist forward
        context_updates["recovery_log"] = ""
        logger.info("Cleared stale recovery log from previous failed run")

    # Engine-failure facts (issue #1288): a green run clears the previous
    # run's failure record, the same way the recovery log is cleared — a
    # stale entry would otherwise ride ``build_state`` into every later
    # step's state and keep marking healthy runs as failed.
    if not is_graceful_timeout and final_message and not is_malformed_final_message(final_message):
        if prev_state and prev_state.current_context and "engine_failure" in prev_state.current_context:
            context_updates["engine_failure"] = ""
            logger.info("Cleared stale engine-failure record from previous failed run")

    # ── Build workflow state ─────────────────────────────────────
    inject_context_str = os.environ.get("INJECT_CONTEXT", "true")
    inject_context = inject_context_str.lower() not in ("false", "0", "no")

    pin = _resolve_pin(prefs)

    lane, credential_owner = lane_binding_from_env(
        os.environ, dispatch_actor_from_event(os.environ)
    )
    if lane is None and is_fresh_run(os.environ):
        # A new /nebuko run workflow starts a workflow of its own: record the
        # shared lane explicitly so build_state does not inherit the old one.
        lane = SHARED_LANE
    new_state = build_state(
        prev_state,
        workflow=workflow_name,
        step=workflow_step,
        agent=role_name,
        phase=phase,
        summary=final_message[:300] if final_message else "",
        metrics_dict=metrics.to_dict(),
        context_updates=context_updates or None,
        parent_workflow=parent_workflow,
        parent_workflow_step=parent_workflow_step,
        issue=issue_info,
        pull_request=pr_info,
        resolution=resolution,
        turn_outcome=turn_outcome,
        prefs=prefs,
        function_call=function_call,
        callback=callback,
        started_by=_started_by_from_env(),
        inject_context=inject_context,
        pin=pin,
        scaffold_branch=scaffold_branch,
        position=position,
        soft_retry_attempt=soft_retry_attempt,
        is_human_resume=is_human_resume,
        gate_decision=_parse_gate_decision_env(),
        gate=gate,
        workflow_ref=workflow_ref_from_env(os.environ),
        agent_config=agent_config_from_env(os.environ),
        lane=lane,
        credential_owner=credential_owner,
        agent_config_announced=_carried_config_announced(
            turn_outcome, run_outcome, gate, _parse_gate_decision_env()
        ),
        complexity_adjustment=_parse_complexity_adjustment_env(),
        complexity_review_request=complexity_review_request,
        complexity_policy=_parse_complexity_policy_env(),
        inputs=_parse_step_input_records_env(),
        adhoc=adhoc,
    )
    logger.info(f"Built workflow state run {new_state.run_id} for step={workflow_step}")

    # ── Scaffold branch marker strip (issue #604; #636) ──────────
    # Strip the raw marker from both the posted comment and the
    # latest-answer file so users never see it. The summary line
    # replaces a stripped marker — when the branch came from the
    # report_scaffold_branch tool (no marker in the prose), there is
    # nothing to strip and nothing to append.
    if scaffold_branch:
        marker_in_prose = (
            "SCAFFOLD_BRANCH:" in (final_message or "")
            or "SCAFFOLD_BRANCH:" in (marker_answer or "")
        )
        latest_answer = strip_scaffold_branch(latest_answer)
        final_message = strip_scaffold_branch(final_message)
        if marker_in_prose and final_message:
            final_message = final_message.rstrip() + f"\n\n{scaffold_branch_summary(scaffold_branch)}\n"
        logger.info(f"Persisted scaffold_branch={scaffold_branch}")

    _write_latest_answer_file(latest_answer)

    # ── Message splitting ────────────────────────────────────────
    # The posted answer is split at the publish seam into up to
    # ``CommentSizePolicy.max_parts`` comments (issue #913); these part files
    # are debug artifacts only. Their threshold is driven by the same policy so
    # the two stages cannot drift — a long context report is no longer reduced
    # to a single 60k comment here, and no role gets a smaller 10k split.
    max_split_length = _comment_split_length()
    message_parts = split_message(final_message, max_split_length) if final_message else []

    # ── Write output files ───────────────────────────────────────
    _write_output_files(final_message, message_parts, new_state)

    logger.info("Task completed successfully")

    return {
        "workflow_state": new_state,
        "scaffold_branch": scaffold_branch,
        "final_message": final_message,
    }
