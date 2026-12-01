"""A script step's comment that cannot be posted falls back to a short notice (#1522).

The notice keeps the workflow-state block, because a restart loads the latest
valid state comment; a failed notice raises a clear ``PublishError``.
"""

from types import SimpleNamespace

import pytest

from nebuko.adapters.github import PublishError
from nebuko.engine.lib.workflow_state import WorkflowState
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
    big_body = wrap_script_comment("git_diff", state, "x" * 200_000)

    saved = engine._post_script_output(state, big_body, result)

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
        engine._post_script_output(state, "body", result)

    assert len(adapter.bodies) == 2
