"""Render-time projection of the workflow state written into a posted comment.

The posted ``WORKFLOW_STATE`` block is the persisted state: the next run reloads
``prev_state`` from it. So every field dropped here must be one that no reader
needs from an *older* entry or from the posted copy. The audit behind each rule:

* ``thread`` — reloaded, then rebuilt from the full comment list by
  ``reconcile_thread``; the tail plus the issue body is enough, the rest is
  counted in ``thread_omitted``.
* ``history[].metrics`` — ``agent_metrics`` reads every comment's own latest
  entry (oldest first, first copy per ``run_id`` wins), and ``prepare_comment``
  reads only ``history[-1]``. Older entries keep the identity keys (for the
  dedup) and the tier (``replay`` and the complexity governor read it).
* ``history[].complexity_adjustment`` — the governor reads ``delta`` and
  ``replay`` reads ``delta``/``trigger``/``rationale``; only ``evidence`` is bulk.
* ``history[].inputs`` — no reader consumes the recorded values; they are capped.
* ``git.history`` — no reader; only appended to, so the tail is kept.

Pure: returns a copy and never mutates the input state.
"""

from dataclasses import replace

from nebuko.engine.lib.complexity_governor.evidence import EvidenceBundle

from ...workflow_state import WorkflowState
from ...sub_domains.history_entry.history_entry import HistoryEntry
from ...sub_domains.state_metrics.state_metrics import StateMetrics
from ...sub_domains.step_input_record.step_input_record import StepInputRecord
from ...sub_domains.thread_record.thread_record import ThreadRecord, ThreadRecordKind

# Thread records kept verbatim in the posted block (the issue body is always kept).
POSTED_THREAD_KEEP = 20
# Latest git actions kept in the posted block.
POSTED_GIT_HISTORY_KEEP = 10
# Recorded step-input values longer than this are cut in the posted block.
POSTED_VALUE_CHARS = 200


def slim_for_posting(state: WorkflowState) -> WorkflowState:
    """Return the posted projection of ``state`` (see the module docstring)."""
    thread = list(state.thread)
    tail_start = max(0, len(thread) - POSTED_THREAD_KEEP)
    kept_thread = [
        record
        for index, record in enumerate(thread)
        if index >= tail_start or record.kind == ThreadRecordKind.ISSUE_BODY
    ]
    dropped = len(thread) - len(kept_thread)

    last_index = len(state.history) - 1
    history = [
        _slim_entry(entry, latest=index == last_index)
        for index, entry in enumerate(state.history)
    ]

    git = state.git
    if git is not None and len(git.history) > POSTED_GIT_HISTORY_KEEP:
        git = git.model_copy(
            update={"history": git.history[-POSTED_GIT_HISTORY_KEEP:]}
        )

    return state.model_copy(
        update={
            "thread": kept_thread,
            "thread_omitted": state.thread_omitted + dropped,
            "history": history,
            "git": git,
        }
    )


def _slim_entry(entry: HistoryEntry, *, latest: bool) -> HistoryEntry:
    update: dict = {}
    if entry.metrics is not None and not latest:
        update["metrics"] = _metrics_stub(entry.metrics)
    if entry.complexity_adjustment is not None and not latest:
        update["complexity_adjustment"] = replace(
            entry.complexity_adjustment, evidence=EvidenceBundle()
        )
    if any(len(record.value) > POSTED_VALUE_CHARS for record in entry.inputs):
        update["inputs"] = [_slim_input(record) for record in entry.inputs]
    return entry.model_copy(update=update) if update else entry


def _metrics_stub(metrics: StateMetrics) -> StateMetrics:
    """Identity keys and tier only: the dedup key and ``replay`` read these."""
    return StateMetrics(
        run_id=metrics.run_id,
        agent_role=metrics.agent_role,
        complexity=metrics.complexity,
        start_time=metrics.start_time,
        end_time=metrics.end_time,
    )


def _slim_input(record: StepInputRecord) -> StepInputRecord:
    if len(record.value) <= POSTED_VALUE_CHARS:
        return record
    return record.model_copy(
        update={"value": record.value[:POSTED_VALUE_CHARS], "truncated": True}
    )
