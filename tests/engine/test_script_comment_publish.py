"""A script step's comment that cannot be posted falls back to a short notice (#1522).

The notice keeps the workflow-state block, because a restart loads the latest
valid state comment; a failed notice raises a clear ``PublishError``.
"""

from types import SimpleNamespace

import pytest

from nebuko.adapters.github import PublishError
from nebuko.engine.lib.workflow_state import WorkflowState
from nebuko.engine.lib.github_client import ApiErrorKind
from nebuko.engine.lib.workflow_state.features.comment.post_script_comment import StatePublishError
from nebuko.engine.lib.workflow_state.features.comment.to_git_comment import wrap_script_comment
from nebuko.engine.run_loop import Engine


class _ScriptedAdapter:
    """Fails the first ``fail_first`` posts (or all of them when ``fail_first`` is None)."""

    def __init__(self, fail_first=None):
        self.fail_first = fail_first
        self.bodies: list[str] = []
        self.saved: list[WorkflowState] = []

    def post(self, body):
        self.bodies.append(body)
        if self.fail_first is None or len(self.bodies) <= self.fail_first:
            raise PublishError("gh api failed: Argument list too long", None)
        return SimpleNamespace(comment_id="42")

    def save_state(self, state):
        self.saved.append(state)


def _engine(tmp_path, adapter) -> Engine:
    return Engine(adapter=adapter, repo_root=tmp_path, env={})


def _state() -> WorkflowState:
    return WorkflowState(workflow="default", step="git_diff", agent="script")


def test_failed_post_posts_a_short_notice_that_keeps_the_state_block(tmp_path):
    adapter = _ScriptedAdapter(fail_first=1)
    engine = _engine(tmp_path, adapter)
    state = _state()
    result = SimpleNamespace(ok=True, branch="", head_sha="")

    saved = engine._post_script_output(state, lambda limit, note: ["x" * 200_000], 200_000, result)

    assert len(adapter.bodies) == 2
    notice = adapter.bodies[1]
    assert "git_diff command succeeded" in notice
    assert "could not be posted" in notice
    assert "WORKFLOW_STATE_START" in notice
    assert len(notice) < 10_000
    assert saved.step == "git_diff"
    assert adapter.saved, "the state is still saved after the fallback"


def test_failed_notice_raises_a_clear_publish_error_naming_the_step(tmp_path):
    adapter = _ScriptedAdapter(fail_first=None)
    engine = _engine(tmp_path, adapter)
    state = _state()
    result = SimpleNamespace(ok=False, branch="", head_sha="")

    with pytest.raises(PublishError, match="step git_diff: its report could not be posted"):
        engine._post_script_output(state, lambda limit, note: ["body"], 4, result)

    assert len(adapter.bodies) == 2


class _SizedAdapter:
    """Rejects bodies over ``limit`` as too long; rejects bodies containing ``fail_on`` non-size."""

    def __init__(self, limit=None, fail_on=None):
        self.limit = limit
        self.fail_on = fail_on
        self.bodies: list[str] = []
        self.saved: list[WorkflowState] = []

    def post(self, body):
        self.bodies.append(body)
        if self.fail_on and self.fail_on in body:
            raise PublishError("HTTP 500: server error", ApiErrorKind.TRANSIENT)
        if self.limit is not None and len(body) > self.limit:
            raise PublishError(
                f"HTTP 422: Body is too long (maximum is {self.limit} characters)",
                ApiErrorKind.BODY_TOO_LONG,
            )
        return SimpleNamespace(comment_id=str(len(self.bodies)))

    def save_state(self, state):
        self.saved.append(state)


def test_1407_shape_posts_the_whole_output_in_one_comment(tmp_path):
    from nebuko.engine.lib.config import ScriptStepReport

    adapter = _SizedAdapter()
    engine = _engine(tmp_path, adapter)
    state = WorkflowState(
        workflow="default", step="run_tests", agent="script",
        current_context={"pad": "p" * 114_000},
    )
    output = "T" * 10_726
    report = ScriptStepReport(step="run_tests", ok=True, exit_code=0, output=output)
    result = SimpleNamespace(ok=True, branch="", head_sha="")

    saved = engine._post_script_output(
        state, lambda limit, note: report.render_parts(output_limit=limit, evidence_note=note),
        len(output), result,
    )

    assert len(adapter.bodies) == 1
    assert output in adapter.bodies[0]
    assert "evidence truncated" not in adapter.bodies[0]
    assert saved.step == "run_tests"


def test_state_comment_failure_after_separate_output_raises_and_posts_nothing_more(tmp_path):
    adapter = _SizedAdapter(limit=8_000 + 1_000, fail_on="did not fit beside")
    engine = _engine(tmp_path, adapter)
    # A 5 KB state keeps the state comment over the limit even at the floor.
    state = WorkflowState(
        workflow="default", step="git_diff", agent="script",
        current_context={"pad": "p" * 5_000},
    )
    result = SimpleNamespace(ok=True, branch="", head_sha="")

    with pytest.raises(StatePublishError, match="workflow state comment could not be posted"):
        engine._post_script_output(
            state, lambda limit, note: ["r" * min(limit, 40_000)], 40_000, result
        )

    assert "did not fit beside" in adapter.bodies[-1]
    assert not adapter.saved, "no state is saved past a failed state comment"

