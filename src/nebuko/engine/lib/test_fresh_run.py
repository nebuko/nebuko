"""A plain ``/nebuko run workflow`` starts fresh at the first step (issue #1572).

The previous run's routing (step, position, mount frames, scaffold branch,
gate, script rejection) must not decide where a new run enters, whatever the
issue's last state was. ``resume`` still continues the recorded run.
"""

import json
import os
from pathlib import Path

import pytest

from nebuko.engine.lib.resolve_config import resolve_config
from nebuko.engine.lib.resolve_workflow import TASK_TO_PROMPT
from nebuko.engine.lib.workflow_state import fresh_start, is_run_command
from nebuko.engine.lib.workflow_state.features.build_state.build_state import position_base
from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

REPO = Path(__file__).resolve().parents[4]
DEFAULT_WORKFLOWS = str(REPO / "defaults" / "workflows")
FIXTURE = Path(__file__).parent / "fixtures" / "workflow_state_issue1558_epic_after_epic_plan.json"

AGENT_FIRST_WF = (
    "name: agentwf\n"
    'description: "agent first"\n'
    "steps:\n"
    "  - name: first\n    agent: architect\n    next: second\n"
    "  - name: second\n    script:\n      command: scripts/check.sh\n    next: null\n"
)
SCRIPT_FIRST_WF = (
    "name: scriptwf\n"
    'description: "script first"\n'
    "steps:\n"
    "  - name: first\n    script:\n      command: scripts/check.sh\n    next: second\n"
    "  - name: second\n    agent: architect\n    next: null\n"
)


@pytest.fixture(autouse=True)
def _agent_token(monkeypatch):
    # The agent config resolves its token from the environment.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")


@pytest.fixture
def prompt_base(tmp_path):
    base = tmp_path / "prompts"
    base.mkdir()
    for name in TASK_TO_PROMPT.values():
        (base / name).write_text(f"# Prompt for {name}")
    return str(base)


@pytest.fixture
def workflows_dir(tmp_path):
    wf = tmp_path / "workflows"
    wf.mkdir()
    (wf / "agentwf.yaml").write_text(AGENT_FIRST_WF)
    (wf / "scriptwf.yaml").write_text(SCRIPT_FIRST_WF)
    return str(wf)


def _state_block(state: dict) -> str:
    return "<!-- WORKFLOW_STATE_START -->\n" + json.dumps(state) + "\n<!-- WORKFLOW_STATE_END -->\n"


def _run_body(name: str, state: dict | None) -> str:
    body = f"/nebuko run workflow --name {name}\n"
    return body + (_state_block(state) if state is not None else "")


def _finished(workflow: str, step: str) -> dict:
    return {
        "workflow": workflow,
        "step": step,
        "agent": "architect",
        "position": [{"workflow": workflow, "step": step}],
        "turn_outcome": {"status": "completed", "appreciation": "approved"},
    }


def _held(workflow: str, step: str) -> dict:
    return {
        "workflow": workflow,
        "step": step,
        "agent": "architect",
        "position": [{"workflow": workflow, "step": step}],
        "turn_outcome": {
            "status": "completed",
            "appreciation": "hold",
            "hold_kind": "awaiting_input",
        },
    }


def _position_frames(result: dict) -> list[tuple[str, str]]:
    raw = result.get("WORKFLOW_POSITION") or "{}"
    return [(ref["workflow"], ref["step"]) for ref in json.loads(raw).get("refs", [])]


def _issue1558_state() -> dict:
    return json.loads(FIXTURE.read_text())


class TestIssue1558Regression:
    def test_run_name_epic_enters_collect_script_step(self, prompt_base):
        result = resolve_config(
            _run_body("epic", _issue1558_state()), prompt_base, DEFAULT_WORKFLOWS
        )
        assert result["RUN_SCRIPT"] == "true"
        assert result["WORKFLOW_NAME"] == "epic"
        assert result["WORKFLOW_STEP"] == "collect"
        assert _position_frames(result) == [("epic", "collect")]

    def test_collect_approved_routes_to_sync(self, prompt_base):
        collected = {
            "workflow": "epic",
            "step": "collect",
            "agent": "script",
            "position": [{"workflow": "epic", "step": "collect"}],
            "turn_outcome": {"status": "completed", "appreciation": "approved"},
        }
        body = "<!-- bot-workflow-terminal -->\n" + _state_block(collected)
        result = resolve_config(body, prompt_base, DEFAULT_WORKFLOWS)
        assert result["WORKFLOW_NAME"] == "epic"
        assert result["WORKFLOW_STEP"] == "sync"
        assert result["ROLE_NAME"] == "po"


class TestPlainRunStartsFirstStep:
    @pytest.mark.parametrize("wf", ["agentwf", "scriptwf"])
    @pytest.mark.parametrize(
        "make_previous",
        [
            pytest.param(lambda wf: _finished("other", "last"), id="other-finished"),
            pytest.param(lambda wf: _finished(wf, "second"), id="same-finished"),
            pytest.param(lambda wf: _held(wf, "second"), id="same-held-mid-run"),
        ],
    )
    def test_plain_run_starts_first_step(self, prompt_base, workflows_dir, wf, make_previous):
        result = resolve_config(
            _run_body(wf, make_previous(wf)), prompt_base, workflows_dir
        )
        assert result["WORKFLOW_NAME"] == wf
        assert result["WORKFLOW_STEP"] == "first"
        assert _position_frames(result) == [(wf, "first")]


class TestResumeContinues:
    def test_resume_mid_run_continues_recorded_step(self, prompt_base):
        held = {
            "workflow": "epic",
            "step": "sync",
            "agent": "po",
            "position": [{"workflow": "epic", "step": "sync"}],
            "turn_outcome": {"status": "completed", "appreciation": "hold", "hold_kind": "awaiting_input"},
        }
        body = "/nebuko resume\n" + _state_block(held)
        result = resolve_config(body, prompt_base, DEFAULT_WORKFLOWS)
        assert result["WORKFLOW_STEP"] == "sync"
        assert result["ROLE_NAME"] == "po"


class TestFreshStartHelper:
    def test_clears_routing_keeps_history_and_issue_fields(self):
        state = WorkflowState.model_validate(_issue1558_state())
        fresh = fresh_start(state)
        assert fresh.step == ""
        assert fresh.position == []
        assert fresh.gate is None
        assert fresh.scaffold_branch is None
        assert fresh.lane == state.lane
        assert fresh.history == state.history

    def test_plain_run_clears_scaffold_branch(self):
        state = WorkflowState.model_validate({**_issue1558_state(), "scaffold_branch": "feature/x"})
        assert fresh_start(state).scaffold_branch is None

    def test_run_with_step_keeps_scaffold_branch(self):
        state = WorkflowState.model_validate({**_issue1558_state(), "scaffold_branch": "feature/x"})
        assert fresh_start(state, keep_scaffold_branch=True).scaffold_branch == "feature/x"

    def test_stale_turn_outcome_is_kept_but_position_is_empty(self):
        state = WorkflowState.model_validate(_issue1558_state())
        fresh = fresh_start(state)
        assert fresh.turn_outcome == state.turn_outcome
        assert fresh.position == []

    def test_position_base_still_heals_so_callers_must_not_use_it_on_fresh(self):
        state = WorkflowState.model_validate(_issue1558_state())
        assert position_base(fresh_start(state)) != []

    def test_none_passes_through(self):
        assert fresh_start(None) is None


class TestRunCommandDetection:
    def test_run_with_or_without_step_is_a_run(self):
        assert is_run_command({"TRIGGER_COMMENT_HEADER": "/nebuko run workflow --name epic"})
        assert is_run_command({"TRIGGER_COMMENT_HEADER": "/nebuko run workflow --name epic --step collect"})

    def test_resume_is_not_a_run(self):
        assert not is_run_command({"TRIGGER_COMMENT_HEADER": "/nebuko resume"})
        assert not is_run_command({})


class TestResolutionFailureNotice:
    def test_resolution_failed_reason_is_owed_a_notice(self):
        from nebuko.engine.run_loop import _resolver_skip_verdict

        verdict = _resolver_skip_verdict({
            "SKIP_AGENT": "true",
            "REASON": "Resolution failed: step 'init_dashboard' in workflow 'epic' has no route for verdict 'approved'",
        })
        assert verdict is not None
        assert verdict.get("COMMAND_ERROR") == "true"
