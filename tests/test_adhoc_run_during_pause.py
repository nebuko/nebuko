"""An ad-hoc run during a pause never replaces the paused step's record (issue #1649).

A human ``/nebuko run agent`` (or a ``@@agent`` mention of another agent) that
lands while a workflow is held at a gate or at ``awaiting_input`` is recorded
under its own ``adhoc:<agent>`` label and never moves the workflow. The real
path under test is ``_backfill_workflow_identity`` (the #739 back-fill the run
applies before the agent) followed by ``build_output``.
"""

from types import SimpleNamespace

import pytest
from nebuko.engine.lib.agent_script.features.build_output.build_output import build_output, is_adhoc_run
from nebuko.engine.lib.metrics_schema import Metrics
from nebuko.engine.lib.resolve_config.resolve_config import _run_kind
from nebuko.engine.run_loop import _backfill_workflow_identity
from nebuko.engine.lib.workflow_state import (
    Appreciation,
    GateLock,
    HoldKind,
    TurnOutcome,
    TurnStatus,
)
from nebuko.engine.lib.workflow_state.features.build_state.build_state import build_state
from nebuko.engine.lib.workflow_state.step_output_record import (
    StepOutputRecord,
    adhoc_label,
)
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import Message


def _locators(state):
    return {
        record.step: record.comment_id
        for record in StepOutputRecord.load_all(dict(state.current_context))
    }


def _paused(step, agent, *, plan_comment="100", outcome=None, gate=None):
    """A workflow paused at ``step`` whose output is posted as ``plan_comment``."""
    state = build_state(
        None,
        workflow="epic",
        step=step,
        agent=agent,
        summary="architect plan",
        turn_outcome=outcome,
        gate=gate,
    )
    context = dict(state.current_context)
    StepOutputRecord(step=step, comment_id=plan_comment).upsert_into(context)
    return state.model_copy(update={"current_context": context})


def _conversation(text):
    event = MessageEvent(llm_message=Message(role="assistant", content=text), source="agent")
    conv = SimpleNamespace(id=None)
    conv.state = SimpleNamespace(events=[event])
    conv.run_outcome = None
    return conv


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("WORKFLOWS_DIR", str(tmp_path))
    # The ambient hand-off of a live gate decision must not leak into the run.
    for key in ("GATE_DECISION", "GATE_RELEASED", "GATE_CONSULT", "HUMAN_RESUME_INPUT", "RUN_KIND"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def _run_as(monkeypatch, prev, *, role, run_kind):
    """The env a run receives: the resolver hand-off plus the #739 back-fill."""
    env = _backfill_workflow_identity(
        {"ROLE_NAME": role, "WORKFLOW_NAME": "epic", "RUN_KIND": run_kind},
        prev,
    )
    for key in ("WORKFLOW_STEP", "WORKFLOW_NAME", "ROLE_NAME", "RUN_KIND"):
        monkeypatch.setenv(key, env.get(key, ""))
    return env


class TestIsAdhocRun:
    @pytest.mark.parametrize(
        ("run_kind", "running", "step_agent", "expected"),
        [
            ("agent", "session", "architect", True),
            ("agent", "architect", "architect", True),
            ("mention", "session", "architect", True),
            ("mention", "architect", "architect", False),
            ("mention", "session", "", False),
            ("", "reviewer", "architect", False),
            ("", "session", "", False),
        ],
    )
    def test_truth_table(self, run_kind, running, step_agent, expected):
        assert is_adhoc_run(run_kind, running, step_agent) is expected


class TestRunKind:
    def test_run_agent_command_is_agent(self):
        cmd = SimpleNamespace(action="run", resource="agent")
        assert _run_kind(False, cmd, None) == "agent"

    def test_human_mention_is_mention(self):
        assert _run_kind(False, None, "po") == "mention"

    def test_engine_dispatch_and_bots_carry_no_origin(self):
        assert _run_kind(False, None, None) == ""
        assert _run_kind(True, None, "po") == ""
        assert _run_kind(False, SimpleNamespace(action="run", resource="workflow"), None) == ""


class TestBuildStateAdhoc:
    def test_gate_locator_and_routing_are_carried_forward(self):
        gate = GateLock(step="plan")
        prev = _paused("plan", "architect", gate=gate)

        state = build_state(
            prev,
            workflow="epic",
            step="plan",
            agent="session",
            summary="reply",
            turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
            adhoc=True,
        )

        assert _locators(state)["plan"] == "100"
        assert adhoc_label("session") in _locators(state)
        assert state.step == "plan"
        assert state.agent == "architect"
        assert state.gate == gate
        assert state.turn_outcome is None
        assert state.history[-1].step == adhoc_label("session")
        assert state.history[-1].agent == "session"

    def test_awaiting_input_hold_and_position_are_unchanged(self):
        hold = TurnOutcome(
            status=TurnStatus.COMPLETED,
            appreciation=Appreciation.HOLD,
            hold_kind=HoldKind.AWAITING_INPUT,
            note="need input",
        )
        prev = _paused("po", "po", plan_comment="200", outcome=hold)

        state = build_state(prev, workflow="epic", step="po", agent="session", adhoc=True)

        assert state.turn_outcome == hold
        assert state.step == "po"
        assert state.position == prev.position
        assert _locators(state)["po"] == "200"


class TestAdhocRunThroughBuildOutput:
    def test_gate_held_at_plan_keeps_the_architect_output(self, sandbox, monkeypatch):
        gate = GateLock(step="plan")
        prev = _paused("plan", "architect", gate=gate)
        _run_as(monkeypatch, prev, role="session", run_kind="agent")

        state = build_output(
            _conversation("Reply to the review comments."),
            Metrics(agent_role="session"),
            None,
            prev_state=prev,
        )["workflow_state"]

        locators = _locators(state)
        assert locators["plan"] == "100"
        assert adhoc_label("session") in locators
        assert state.step == "plan"
        assert state.gate is not None and state.gate.armed()
        assert state.gate.step == "plan"

    def test_adhoc_run_followed_by_a_normal_step_is_not_adhoc(self, sandbox, monkeypatch):
        prev = _paused("plan", "architect")
        _run_as(monkeypatch, prev, role="session", run_kind="agent")
        adhoc_state = build_output(
            _conversation("Reply."), Metrics(agent_role="session"), None, prev_state=prev
        )["workflow_state"]

        # The next step of the same job: the resolver writes RUN_KIND explicitly.
        _run_as(monkeypatch, adhoc_state, role="architect", run_kind="")
        state = build_output(
            _conversation("Plan v2."), Metrics(agent_role="architect"), None, prev_state=adhoc_state
        )["workflow_state"]

        assert adhoc_label("architect") not in _locators(state)
        assert _locators(state)["plan"] is None
        assert state.agent == "architect"

    def test_engine_dispatched_foreign_agent_records_under_its_step(self, sandbox, monkeypatch):
        prev = _paused("plan", "architect")
        _run_as(monkeypatch, prev, role="reviewer", run_kind="")

        state = build_output(
            _conversation("Consulted answer."),
            Metrics(agent_role="reviewer"),
            None,
            prev_state=prev,
        )["workflow_state"]

        locators = _locators(state)
        assert adhoc_label("reviewer") not in locators
        assert state.history[-1].step == "plan"
        assert state.step == "plan"
        assert state.agent == "reviewer"

    def test_adhoc_run_during_awaiting_input_hold_does_not_move_the_workflow(
        self, sandbox, monkeypatch
    ):
        hold = TurnOutcome(
            status=TurnStatus.COMPLETED,
            appreciation=Appreciation.HOLD,
            hold_kind=HoldKind.AWAITING_INPUT,
            note="need input",
        )
        prev = _paused("sync", "po", plan_comment="300", outcome=hold)
        _run_as(monkeypatch, prev, role="session", run_kind="agent")

        state = build_output(
            _conversation("Ad-hoc answer."), Metrics(agent_role="session"), None, prev_state=prev
        )["workflow_state"]

        assert state.turn_outcome == hold
        assert state.step == "sync"
        assert state.position == prev.position
        locators = _locators(state)
        assert locators["sync"] == "300"
        assert adhoc_label("session") in locators
