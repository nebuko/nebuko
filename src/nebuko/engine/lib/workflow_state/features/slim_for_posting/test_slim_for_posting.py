import json
from datetime import datetime, timezone
from pathlib import Path

from nebuko.engine.lib.agent_metrics import deduplicate_metrics, extract_metrics_from_comment
from nebuko.engine.lib.agent_script.sub_domains.message_splitter.message_splitter import (
    split_comment_body,
)
from nebuko.engine.lib.complexity_governor.complexity_governor import ComplexityAdjustment
from nebuko.engine.lib.complexity_governor.evidence import EvidenceBundle
from nebuko.engine.lib.config import CommentSizePolicy
from nebuko.engine.lib.prepare_comment import build_comment_body_parts
from nebuko.engine.lib.replay import replay_entries
from nebuko.engine.lib.workflow_state import WorkflowState
from nebuko.engine.lib.workflow_state.features.build_state.build_state import build_state
from nebuko.engine.lib.workflow_state.features.comment.to_git_comment import (
    format_collapsed_section,
)
from nebuko.engine.lib.workflow_state.features.get_last_state.get_last_state import (
    extract_state_from_body,
)
from nebuko.engine.lib.workflow_state.features.slim_for_posting.slim_for_posting import (
    POSTED_THREAD_KEEP,
    slim_for_posting,
)
from nebuko.engine.lib.workflow_state.features.state_size_report.state_size_report import (
    state_size_report,
)
from nebuko.engine.lib.workflow_state.sub_domains.thread_record.thread_record import (
    ThreadRecord,
    ThreadRecordKind,
)

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures"
FIXTURE = FIXTURES / "workflow_state_issue1627_sync_7864036165.json"
STEP_BUDGET = 60_000
PROMPT_BASE = "defaults/prompts"
DEFAULTS_WORKFLOWS = Path(__file__).resolve().parents[7] / "defaults" / "workflows"


def _load() -> WorkflowState:
    return WorkflowState.model_validate(json.loads(FIXTURE.read_text(encoding="utf-8")))


def _posted_block(state: WorkflowState) -> str:
    body = format_collapsed_section(state)
    start = body.index("<!-- WORKFLOW_STATE_START -->") + len("<!-- WORKFLOW_STATE_START -->")
    end = body.index("<!-- WORKFLOW_STATE_END -->")
    return body[start:end].strip()


def _metrics_dict(n: int) -> dict:
    return {
        "run_id": f"run-{n}",
        "agent_role": "dev",
        "complexity": "medium",
        "input_tokens": 1000 + n,
        "output_tokens": 50,
        "start_time": "2026-01-01T00:00:00Z",
        "end_time": "2026-01-01T00:05:00Z",
        "agent_runtimes_per_call_ms": [12.5] * 50,
        "tool_calls_per_tool": {"bash": 10},
        "tokens_per_tool": {"bash": {"input": 1, "output": 2}},
    }


def _next_step(prev: WorkflowState, n: int, thread=None) -> WorkflowState:
    adjustment = ComplexityAdjustment(
        delta=1,
        trigger="evidence-drift",
        evidence=EvidenceBundle(llm={"input_tokens": 150000.0}),
        rationale=f"step {n}",
    )
    return build_state(
        prev,
        workflow=prev.workflow,
        step=f"step-{n}",
        agent="dev",
        summary=f"summary {n}",
        metrics_dict=_metrics_dict(n),
        complexity_adjustment=adjustment,
        thread=thread,
    )


def _record(n: int) -> ThreadRecord:
    return ThreadRecord(
        kind=ThreadRecordKind.AGENT_OUTPUT,
        id=900_000 + n,
        user_login="nebuko-bot",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
    )


def _parts(state: WorkflowState) -> int:
    header, body = build_comment_body_parts(
        latest_answer="dashboard_ops: []", final_message="", state=state
    )
    return len(split_comment_body(body, CommentSizePolicy(), head=header))


def test_epic_sync_fixture_7864036165_is_single_part():
    state = _load()
    header, body = build_comment_body_parts(
        latest_answer="dashboard_ops: []", final_message="", state=state
    )

    assert len(header) + len(body) < STEP_BUDGET
    assert _parts(state) == 1


def test_posted_block_is_compact_json():
    block = _posted_block(_load())

    assert "\n" not in block
    assert json.loads(block)["run_id"] == _load().run_id


def test_slim_does_not_mutate_input():
    state = _load()
    before = state.model_dump(mode="json")

    slim_for_posting(state)

    assert state.model_dump(mode="json") == before


def test_older_metrics_keep_identity_and_tier_only_and_latest_is_full():
    state = _load()
    slim = slim_for_posting(state)

    for original, projected in zip(state.history[:-1], slim.history[:-1]):
        if original.metrics is None:
            continue
        assert projected.metrics.complexity == original.metrics.complexity
        assert projected.metrics.run_id == original.metrics.run_id
        assert projected.metrics.input_tokens == 0
        assert projected.metrics.agent_runtimes_per_call_ms == []
    assert slim.history[-1].metrics == state.history[-1].metrics


def test_older_adjustments_keep_delta_trigger_rationale_and_drop_evidence():
    state = _load()
    slim = slim_for_posting(state)

    for original, projected in zip(state.history[:-1], slim.history[:-1]):
        if original.complexity_adjustment is None:
            continue
        assert projected.complexity_adjustment.delta == original.complexity_adjustment.delta
        assert projected.complexity_adjustment.trigger == original.complexity_adjustment.trigger
        assert projected.complexity_adjustment.rationale == original.complexity_adjustment.rationale
        assert projected.complexity_adjustment.evidence == EvidenceBundle()


def test_metrics_aggregation_is_lossless_across_posted_comments():
    state = _load()
    collected = []
    for index in range(len(state.history)):
        prefix = state.model_copy(update={"history": state.history[: index + 1]})
        collected.extend(extract_metrics_from_comment(format_collapsed_section(prefix)))

    unique = deduplicate_metrics(collected)
    expected = [entry.metrics for entry in state.history if entry.metrics is not None]

    assert [(m.run_id, m.input_tokens, m.complexity) for m in unique] == [
        (m.run_id, m.input_tokens, m.complexity) for m in expected
    ]


def test_thread_keeps_tail_and_issue_body_and_counts_the_rest():
    state = _load()
    slim = slim_for_posting(state)

    assert slim.thread[0].kind == ThreadRecordKind.ISSUE_BODY
    assert slim.thread[1:] == state.thread[-POSTED_THREAD_KEEP:]
    assert slim.thread_omitted == len(state.thread) - len(slim.thread)


def test_git_history_keeps_latest_entries():
    state = _load()
    slim = slim_for_posting(state)

    assert len(slim.git.history) == 10
    assert slim.git.history == state.git.history[-10:]


def test_input_values_are_capped_when_long():
    from nebuko.engine.lib.workflow_state.sub_domains.step_input_record.step_input_record import (
        StepInputRecord,
    )

    state = _load()
    long_input = StepInputRecord(name="collect", binding="ref", value="x" * 1500)
    entry = state.history[-1].model_copy(update={"inputs": [long_input]})
    capped = slim_for_posting(state.model_copy(update={"history": [entry]}))

    assert len(capped.history[0].inputs[0].value) == 200
    assert capped.history[0].inputs[0].truncated is True


def test_state_size_report_breaks_down_fields():
    report = state_size_report(_load())

    assert report["thread"] > 0
    assert report["history.metrics"] > 0
    assert report["history.complexity_adjustment"] > 0


def test_posted_state_round_trip_30_steps_stays_bounded_and_keeps_recovery_fields():
    prev = _load()
    full_thread = list(prev.thread)
    omitted_seen = []

    for n in range(30):
        full_thread.append(_record(n))
        nxt = _next_step(prev, n, thread=full_thread)
        body = format_collapsed_section(nxt)
        reloaded = extract_state_from_body(body)

        assert reloaded is not None
        assert len(body) < STEP_BUDGET
        assert _parts(nxt) == 1
        assert reloaded.thread_omitted == len(full_thread) - len(reloaded.thread)
        assert reloaded.complexity_policy == prev.complexity_policy
        assert reloaded.gate == prev.gate
        assert reloaded.current_context["step_outputs"] == nxt.current_context["step_outputs"]
        omitted_seen.append(reloaded.thread_omitted)
        prev = reloaded

    assert all(b - a == 1 for a, b in zip(omitted_seen, omitted_seen[1:]))


def test_thread_omitted_carries_forward_without_reconciled_ledger():
    posted = slim_for_posting(_load())
    prev = extract_state_from_body(format_collapsed_section(posted))

    for n in range(3):
        nxt = _next_step(prev, n, thread=None)
        prev = extract_state_from_body(format_collapsed_section(nxt))

    assert prev.thread_omitted == posted.thread_omitted


def test_replay_all_entries_matches_on_slimmed_state():
    state = _load()
    slim = extract_state_from_body(format_collapsed_section(state))

    def decisions(replayed):
        return [
            (r.base_tier, r.recorded_delta, r.replay_delta, r.config_complexity)
            for r in replayed
        ]

    full_rows = replay_entries(
        state, workflows_dir=str(DEFAULTS_WORKFLOWS), prompt_base=PROMPT_BASE
    )
    slim_rows = replay_entries(
        slim, workflows_dir=str(DEFAULTS_WORKFLOWS), prompt_base=PROMPT_BASE
    )

    assert decisions(slim_rows) == decisions(full_rows)
