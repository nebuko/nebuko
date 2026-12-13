"""Script output comments post in full and shrink only on GitHub's too-long rejection (issue #1528)."""

import pytest

from nebuko.adapters.base import PostedComment
from nebuko.adapters.github import PublishError
from nebuko.engine.lib.config import ScriptStepReport
from nebuko.engine.lib.github_client import ApiErrorKind, reported_body_limit
from nebuko.engine.lib.prepare_comment import CONTINUE_TOKEN
from nebuko.engine.lib.workflow_state import WorkflowState
from nebuko.engine.lib.workflow_state.features.comment.post_script_comment import (
    EVIDENCE_FLOOR_CHARS,
    ScriptCommentPoster,
    StatePublishError,
)
from nebuko.engine.lib.workflow_state.features.comment.to_git_comment import (
    script_evidence_marker,
    script_evidence_step,
)
from nebuko.engine.lib.workflow_state.features.resolve_step_output.resolve_step_output import (
    resolve_step_output,
)
from nebuko.engine.lib.workflow_state.step_output_record import StepOutputRecord
from nebuko.engine.lib.thread_snapshot import build_comment_index


class FakeTransport:
    """Accepts bodies up to ``limit`` characters; rejects longer ones like GitHub's 422.

    ``reject`` maps a substring to a non-size error raised for matching bodies.
    """

    def __init__(self, limit=None, stated=True, reject=None):
        self.limit = limit
        self.stated = stated
        self.reject = reject or {}
        self.bodies: list[str] = []
        #: ``(comment_id, body)`` for accepted posts only (rejected attempts omitted).
        self.accepted: list[tuple[str, str]] = []

    def post(self, body):
        self.bodies.append(body)
        for needle, error in self.reject.items():
            if needle in body:
                raise PublishError(error, ApiErrorKind.TRANSIENT)
        if self.limit is not None and len(body) > self.limit:
            text = f"HTTP 422: Body is too long (maximum is {self.limit} characters)"
            if not self.stated:
                text = "HTTP 422: Body is too long"
            raise PublishError(text, ApiErrorKind.BODY_TOO_LONG)
        comment_id = str(len(self.bodies))
        self.accepted.append((comment_id, body))
        return PostedComment(comment_id=comment_id)


def _state(pad: int = 0) -> WorkflowState:
    context = {"pad": "p" * pad} if pad else {}
    return WorkflowState(
        workflow="default", step="git_diff", agent="script", current_context=context
    )


def _report_for(output: str):
    def render(limit, note):
        return ScriptStepReport(
            step="git_diff", ok=True, exit_code=0, output=output
        ).render_parts(output_limit=limit, evidence_note=note)

    return render


def _post(transport, state, output, **kwargs):
    poster = ScriptCommentPoster(transport.post, **kwargs)
    return poster.post("git_diff", state, _report_for(output), len(output))


def test_reported_limit_is_parsed_from_the_422_text():
    assert reported_body_limit("Body is too long (maximum is 65536 characters)") == 65536
    assert reported_body_limit("maximum is 1,200,000 characters") == 1_200_000
    assert reported_body_limit("Body is too long") is None


def test_1407_shape_posts_the_whole_output():
    # The #1407 shape: state 114,000 characters plus a 10,726-character output.
    state = _state(pad=114_000)
    output = "OUT-HEAD\n" + "o" * 10_700 + "\nOUT-TAIL"
    transport = FakeTransport()

    outcome = _post(transport, state, output)

    assert len(transport.bodies) == 1
    assert output in transport.bodies[0]
    assert len(transport.bodies[0]) > 60_000
    assert outcome.evidence_truncated is False
    assert outcome.separate_evidence is False


def test_state_120k_output_10k_keeps_the_whole_output():
    state = _state(pad=120_000)
    output = "z" * 10_000
    transport = FakeTransport()

    outcome = _post(transport, state, output)

    assert output in transport.bodies[0]
    assert outcome.kept_chars == 10_000


def test_422_with_stated_maximum_splits_the_output_instead_of_truncating():
    state = _state(pad=100_000)
    output = "q" * 40_000
    transport = FakeTransport(limit=120_000)

    outcome = _post(transport, state, output)

    accepted = transport.bodies[1:]
    assert len(accepted) > 1
    assert all(len(body) <= 120_000 for body in accepted)
    assert "evidence truncated" not in accepted[0]
    assert "WORKFLOW_STATE_START" in accepted[0]
    assert "*(Part 1/" in accepted[0]
    assert "*(Part 2/" in accepted[1]
    assert sum(body.count("q") for body in accepted) == 40_000
    assert outcome.evidence_truncated is False


def test_422_without_a_parsable_number_halves_the_output_until_the_parts_fit():
    state = _state()
    output = "z" * 40_000
    transport = FakeTransport(limit=20_000, stated=False)

    outcome = _post(transport, state, output)

    accepted = transport.bodies[1:]
    assert len(accepted) > 1
    assert all(len(body) <= 20_000 for body in accepted)
    assert sum(body.count("z") for body in accepted) == 40_000
    assert "evidence truncated" not in accepted[0]
    assert outcome.evidence_truncated is False


def test_non_size_error_is_not_retried():
    state = _state()
    transport = FakeTransport(reject={"q" * 10: "HTTP 500: server error"})

    with pytest.raises(PublishError, match="server error"):
        _post(transport, state, "q" * 10_000)

    assert len(transport.bodies) == 1


def test_head_and_tail_span_the_parts_when_the_output_is_split():
    state = _state()
    output = "HEAD-LINE\n" + "m" * 40_000 + "\nTAIL-LINE"
    transport = FakeTransport(limit=20_000, stated=False)

    _post(transport, state, output)

    assert "HEAD-LINE" in transport.bodies[1]
    assert "TAIL-LINE" in transport.bodies[-1]


def test_floor_rejection_puts_output_in_a_stateless_comment_then_state_last():
    # The state alone fits, but the state plus even the floor-sized part 1 does
    # not, so the output is posted alone first and the state comment last.
    state = _state(pad=5_000)
    limit = EVIDENCE_FLOOR_CHARS + 1_000
    transport = FakeTransport(limit=limit)

    outcome = _post(transport, state, "r" * 40_000)

    evidence_bodies = [
        body
        for _, body in transport.accepted
        if script_evidence_marker("git_diff") in body and "*(Part 1/" in body
    ]
    assert evidence_bodies, "the output is posted in its own comment"
    evidence = evidence_bodies[0]
    assert "WORKFLOW_STATE_START" not in evidence
    assert CONTINUE_TOKEN not in evidence
    last = transport.bodies[-1]
    assert CONTINUE_TOKEN in last
    assert "WORKFLOW_STATE_START" in last
    assert script_evidence_marker("git_diff") not in last
    assert outcome.separate_evidence is True
    accepted = {cid: body for cid, body in transport.accepted}
    assert accepted[outcome.comment_id] is evidence


def test_state_comment_failure_stops_the_run_and_continues_nothing():
    state = _state(pad=5_000)
    limit = EVIDENCE_FLOOR_CHARS + 1_000
    transport = FakeTransport(
        limit=limit,
        reject={"did not fit beside the workflow state": "HTTP 500: server error"},
    )

    with pytest.raises(StatePublishError, match="workflow state comment could not be posted"):
        _post(transport, state, "r" * 40_000)

    # The rejected state comment is the last attempt: nothing is posted after it.
    assert "did not fit beside" in transport.bodies[-1]
    assert CONTINUE_TOKEN in transport.bodies[-1]


def test_evidence_comment_identity_and_step_output_resolution():
    state = _state(pad=5_000)
    limit = EVIDENCE_FLOOR_CHARS + 1_000
    transport = FakeTransport(limit=limit)
    outcome = _post(transport, state, "s" * 40_000)

    evidence = next(
        b for b in transport.bodies if script_evidence_marker("git_diff") in b and "*(Part 1/" in b
    )
    assert script_evidence_step(evidence) == "git_diff"
    assert script_evidence_step(transport.bodies[-1]) is None

    comments = [
        {"id": index, "body": body}
        for index, body in enumerate(transport.bodies, start=1)
    ]
    context: dict = {}
    StepOutputRecord(step="git_diff", comment_id=outcome.comment_id).upsert_into(context)
    resolved = resolve_step_output(
        StepOutputRecord.index(context),
        build_comment_index(comments),
        "git_diff",
    )

    assert resolved.ok
    assert "s" * 100 in resolved.body
    assert "WORKFLOW_STATE" not in resolved.body
    assert "*(Part 1/" in resolved.body
