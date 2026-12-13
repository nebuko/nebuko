"""Lane stickiness, personal manifest and the personal secret check (issue #1479)."""

from nebuko.engine.harness.credentials import (
    USER_REPO_LANE,
    check_personal_secrets,
    decide_lane,
)
from nebuko.engine.models import PersonalManifest

#: Engine marker literals must never reach a refusal or notice (the #1459 lesson).
MARKER_LITERALS = ("<!--", "-->", "nebuko:refused", "bot-trigger", "bot-human-action")


def _clean(text):
    return not any(token in text for token in MARKER_LITERALS)


class TestDecideLane:
    def test_flagless_comment_on_personal_thread_is_refused_for_the_owner_too(self):
        owner = decide_lane(USER_REPO_LANE, "alice", None, "alice")
        other = decide_lane(USER_REPO_LANE, "alice", None, "bob")
        assert owner.action == other.action == "refuse"
        assert "--personal" in owner.message and "--project" in owner.message
        assert _clean(owner.message)

    def test_personal_by_the_owner_continues(self):
        assert decide_lane(USER_REPO_LANE, "alice", "personal", "alice").action == "allow"

    def test_personal_by_another_person_is_a_takeover_with_notice(self):
        decision = decide_lane(USER_REPO_LANE, "alice", "personal", "bob")
        assert decision.action == "takeover"
        assert decision.notice == "credential owner changed from alice to bob"
        assert _clean(decision.notice)

    def test_project_flag_moves_the_run_back(self):
        assert decide_lane(USER_REPO_LANE, "alice", "project", "bob").action == "move_to_project"

    def test_personal_flag_on_project_run_switches(self):
        assert decide_lane(None, None, "personal", "alice").action == "switch_to_personal"

    def test_flagless_project_comment_is_allowed(self):
        assert decide_lane(None, None, None, "alice").action == "allow"


class TestPersonalSecrets:
    def test_missing_secret_names_config_and_secret(self):
        message = check_personal_secrets("agent-config-x.yaml", ["TOKEN_X"], {})
        assert message == (
            "config agent-config-x.yaml needs secret TOKEN_X, not available in the personal lane"
        )

    def test_present_secret_passes(self):
        assert check_personal_secrets("c.yaml", ["TOKEN_X"], {"TOKEN_X": "t"}) is None


class TestPersonalManifest:
    def test_only_agent_config_is_read_and_other_keys_are_reported(self, tmp_path):
        path = tmp_path / "nebuko.yaml"
        path.write_text(
            "agent_config: agent-config-x.yaml\nbase_branch: dev\ntest_command: make\n",
            encoding="utf-8",
        )
        manifest, ignored = PersonalManifest.load(path)
        assert manifest.agent_config == "agent-config-x.yaml"
        assert ignored == ["base_branch", "test_command"]

    def test_access_is_read_and_not_reported_as_ignored(self, tmp_path):
        path = tmp_path / "nebuko.yaml"
        path.write_text("access:\n  - acme/app\n  - acme/docs\n", encoding="utf-8")
        manifest, ignored = PersonalManifest.load(path)
        assert manifest.access == ["acme/app", "acme/docs"]
        assert ignored == []

    def test_absent_file_is_empty(self, tmp_path):
        manifest, ignored = PersonalManifest.load(tmp_path / "missing.yaml")
        assert manifest.agent_config is None
        assert manifest.access == []
        assert ignored == []


def test_project_side_skips_a_personal_command_without_a_reply(tmp_path, monkeypatch):
    from nebuko.engine.lib.resolve_config.resolve_config import resolve_config

    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/app")
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    result = resolve_config(
        trigger_body="/nebuko approve gate --personal",
        prompt_base="",
        workflows_dir=str(tmp_path),
        is_bot=False,
    )
    assert result["SKIP_AGENT"] == "true"
    assert result.get("COMMAND_ERROR") != "true"


class _RecordingAdapter:
    def __init__(self):
        self.bodies = []

    def post(self, body):
        self.bodies.append(body)
        return body


class TestRunNoticesReachTheThread:
    """The lane and config notices are posted, not just carried (issue #1479)."""

    def _engine(self, tmp_path, adapter):
        from nebuko.engine.run_loop import Engine

        return Engine(adapter=adapter, repo_root=tmp_path, env={})

    def test_takeover_notice_is_posted_as_the_first_comment(self, tmp_path, monkeypatch):
        from nebuko.engine import run_loop

        monkeypatch.setattr(run_loop, "_is_bot_trigger", lambda trigger: False)
        adapter = _RecordingAdapter()
        engine = self._engine(tmp_path, adapter)
        decision = decide_lane(USER_REPO_LANE, "alice", "personal", "bob")
        posted = engine._post_run_notices({"LANE_NOTICE": decision.notice}, object())

        assert adapter.bodies == [posted]
        assert "- credential owner changed from alice to bob" in posted
        assert _clean(posted.replace("<!-- bot-workflow-terminal -->", ""))

    def test_config_line_names_layer_and_file_for_a_human_run(self, tmp_path, monkeypatch):
        from nebuko.engine import run_loop
        from nebuko.engine.lib.resolve_config.features.build_result.build_result import (
            _agent_config_notice,
        )

        monkeypatch.setattr(run_loop, "_is_bot_trigger", lambda trigger: False)
        adapter = _RecordingAdapter()
        engine = self._engine(tmp_path, adapter)
        notice = _agent_config_notice(
            "fast", "personal", "/checkout/personal/.nebuko/agents/fast.yaml"
        )
        posted = engine._post_run_notices({"AGENT_CONFIG_NOTICE": notice}, object())

        assert "agent config 'fast' from the personal layer (file fast.yaml)" in posted

    def test_missing_checkout_is_named_in_the_first_comment(self, tmp_path, monkeypatch):
        from nebuko.engine import run_loop

        monkeypatch.setattr(run_loop, "_is_bot_trigger", lambda trigger: False)
        adapter = _RecordingAdapter()
        engine = self._engine(tmp_path, adapter)
        posted = engine._post_run_notices(
            {"CHECKOUT_NOTICE": "the personal repo checkout (.nebuko-personal) was not found"},
            object(),
        )

        assert "- the personal repo checkout (.nebuko-personal) was not found" in posted

    def test_config_line_is_not_posted_for_a_bot_continuation(self, tmp_path, monkeypatch):
        from nebuko.engine import run_loop

        monkeypatch.setattr(run_loop, "_is_bot_trigger", lambda trigger: True)
        adapter = _RecordingAdapter()
        engine = self._engine(tmp_path, adapter)
        posted = engine._post_run_notices(
            {"AGENT_CONFIG_NOTICE": "agent config 'x' from the project layer (file x.yaml)"},
            object(),
        )

        assert posted is None
        assert adapter.bodies == []


class _StateAdapter(_RecordingAdapter):
    def __init__(self, state):
        super().__init__()
        self._state = state

    def load_state(self):
        return self._state


class TestConfigLineOncePerRun:
    """The config line posts once per run, not at every step (issue #1493)."""

    LINE = "agent config 'fast' from the personal layer (file fast.yaml)"

    def _post(self, tmp_path, monkeypatch, announced, env=None, line=LINE):
        from nebuko.engine import run_loop
        from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState
        from nebuko.engine.run_loop import Engine

        monkeypatch.setattr(run_loop, "_is_bot_trigger", lambda trigger: False)
        monkeypatch.setattr(run_loop, "handed_over_state", lambda: None)
        state = WorkflowState(
            workflow="default", step="plan", agent="architect",
            agent_config_announced=announced,
        )
        adapter = _StateAdapter(state)
        engine = Engine(adapter=adapter, repo_root=tmp_path, env=env or {})
        return engine._post_run_notices({"AGENT_CONFIG_NOTICE": line}, object())

    def test_a_later_step_of_the_same_run_stays_quiet(self, tmp_path, monkeypatch):
        assert self._post(tmp_path, monkeypatch, announced=self.LINE) is None

    def test_a_fresh_run_command_announces_again(self, tmp_path, monkeypatch):
        posted = self._post(
            tmp_path, monkeypatch, announced=self.LINE,
            env={"TRIGGER_COMMENT_HEADER": "/nebuko run workflow"},
        )
        assert posted is not None and self.LINE in posted

    def test_a_changed_layer_or_file_announces_again(self, tmp_path, monkeypatch):
        posted = self._post(
            tmp_path, monkeypatch,
            announced="agent config 'fast' from the project layer (file fast.yaml)",
        )
        assert posted is not None and self.LINE in posted

    def test_the_first_step_of_a_run_announces(self, tmp_path, monkeypatch):
        posted = self._post(tmp_path, monkeypatch, announced="")
        assert posted is not None and self.LINE in posted

    def test_a_legacy_state_without_the_field_loads_empty(self):
        from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

        state = WorkflowState.model_validate({"workflow": "default", "step": "plan"})
        assert state.agent_config_announced == ""

    def test_a_hold_clears_the_line_so_a_resume_announces_again(self, monkeypatch):
        from types import SimpleNamespace

        from nebuko.engine.lib.agent_script.features.build_output.build_output import (
            _carried_config_announced,
        )
        from nebuko.engine.lib.agent_script.features.run_agent.run_outcome import OutcomeStatus
        from nebuko.engine.lib.workflow_state import Appreciation, HoldKind, TurnOutcome

        monkeypatch.setenv("AGENT_CONFIG_ANNOUNCED", self.LINE)
        hold = TurnOutcome(
            status="completed", appreciation=Appreciation.HOLD,
            hold_kind=HoldKind.AWAITING_INPUT, note="",
        )
        failed = SimpleNamespace(status=OutcomeStatus.FAILURE)
        advanced = TurnOutcome(status="completed", appreciation=Appreciation.APPROVED, note="")

        assert _carried_config_announced(hold, None, None, None) == ""
        assert _carried_config_announced(advanced, failed, None, None) == ""
        assert _carried_config_announced(advanced, None, None, None) == self.LINE

    def test_a_review_rejection_keeps_the_line_for_the_next_step(self, monkeypatch):
        from nebuko.engine.lib.agent_script.features.build_output.build_output import (
            _carried_config_announced,
        )
        from nebuko.engine.lib.workflow_state import Appreciation, TurnOutcome

        monkeypatch.setenv("AGENT_CONFIG_ANNOUNCED", self.LINE)
        rejected = TurnOutcome(
            status="completed", appreciation=Appreciation.REJECTED, note="",
        )

        assert _carried_config_announced(rejected, None, None, None) == self.LINE

    def test_a_gate_refusal_clears_the_line_so_the_resume_announces_again(self, monkeypatch):
        from types import SimpleNamespace

        from nebuko.engine.lib.agent_script.features.build_output.build_output import (
            _carried_config_announced,
        )
        from nebuko.engine.lib.workflow_state import Appreciation, TurnOutcome

        monkeypatch.setenv("AGENT_CONFIG_ANNOUNCED", self.LINE)
        advanced = TurnOutcome(status="completed", appreciation=Appreciation.APPROVED, note="")
        refusal = SimpleNamespace(status="rejected", feedback="", target_step="plan")

        assert _carried_config_announced(advanced, None, None, refusal) == ""

    def test_a_bot_triggered_first_step_leaves_the_line_unannounced(self, tmp_path, monkeypatch):
        from nebuko.engine import run_loop
        from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState
        from nebuko.engine.run_loop import Engine

        monkeypatch.setattr(run_loop, "_is_bot_trigger", lambda trigger: True)
        monkeypatch.setattr(run_loop, "handed_over_state", lambda: None)
        adapter = _StateAdapter(WorkflowState(workflow="default", step="plan"))
        engine = Engine(adapter=adapter, repo_root=tmp_path, env={})
        resolved = {"AGENT_CONFIG_NOTICE": self.LINE}

        assert engine._post_run_notices(resolved, object()) is None
        assert resolved["AGENT_CONFIG_ANNOUNCED"] == ""
        assert adapter.bodies == []

    def test_a_posted_line_is_the_one_the_agent_child_carries(self, tmp_path, monkeypatch):
        from nebuko.engine import run_loop
        from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState
        from nebuko.engine.run_loop import Engine

        monkeypatch.setattr(run_loop, "_is_bot_trigger", lambda trigger: False)
        monkeypatch.setattr(run_loop, "handed_over_state", lambda: None)
        adapter = _StateAdapter(WorkflowState(workflow="default", step="plan"))
        engine = Engine(adapter=adapter, repo_root=tmp_path, env={})
        resolved = {"AGENT_CONFIG_NOTICE": self.LINE}

        assert engine._post_run_notices(resolved, object()) is not None
        assert resolved["AGENT_CONFIG_ANNOUNCED"] == self.LINE


class TestStaleGateNoticeIsSilent:
    """A decided or moved-past gate owes no approval notice (issue #1493, item 3).

    Both paths are covered: the released lock (what ``approve gate`` leaves) and
    the armed lock the workflow has since moved past (issue #1301, #1507).
    """

    def _notice(self, state):
        from nebuko.engine.lib.config import HumanActionNotice
        from nebuko.engine.lib.workflow_state import Appreciation, TurnOutcome
        from nebuko.engine.run_loop import Engine

        outcome = TurnOutcome(
            status="completed", appreciation=Appreciation.APPROVED, note="",
        )
        return HumanActionNotice.classify(
            outcome,
            terminal=False,
            agent_ran=True,
            target="olivier-norture",
            step=state.step,
            workflow=state.workflow,
            gate_pending=Engine._gate_pending(state),
            personal=state.lane == "user-repo",
        )

    def test_a_released_gate_at_the_step_owes_nothing(self):
        from nebuko.engine.lib.workflow_state.sub_domains.gate_lock.gate_lock import (
            GateLock,
            GateStatus,
        )
        from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

        state = WorkflowState(
            workflow="default", step="plan", lane="user-repo",
            gate=GateLock(step="plan", status=GateStatus.RELEASED),
        )

        assert self._notice(state) is None

    def test_an_armed_gate_the_workflow_moved_past_owes_nothing(self):
        from nebuko.engine.lib.workflow_state.sub_domains.gate_lock.gate_lock import GateLock
        from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

        state = WorkflowState(
            workflow="default", step="dev", lane="user-repo",
            gate=GateLock(step="plan"),
        )

        assert self._notice(state) is None


class TestStaleGateFixturesAreSilent:
    """The two persisted states from the #1493 personal run, replayed offline.

    Run 4 (end of ``implement``) still carries the armed ``plan`` lock, and run 7
    (``review``) has none. Neither may owe an approval notice; the lock that
    owes one is the one armed on the step the workflow is held at.
    """

    def _load(self, name):
        from pathlib import Path

        from nebuko.engine.lib import replay

        path = Path(replay.__file__).parent / "fixtures" / name
        return replay.load_state_from_text(path.read_text())

    def _notice(self, state):
        return TestStaleGateNoticeIsSilent()._notice(state)

    def test_run4_armed_plan_lock_at_implement_owes_nothing(self):
        from nebuko.engine.lib.resolve_config.features.resolve_route.resolve_route import (
            _gate_pending,
        )

        state = self._load("workflow_state_issue1493_stale_gate_run4.json")

        assert state.step == "implement"
        assert state.gate is not None and state.gate.armed()
        assert _gate_pending(state) is False
        assert self._notice(state) is None

    def test_run7_without_a_lock_owes_nothing(self):
        state = self._load("workflow_state_issue1493_stale_gate_run7.json")

        assert state.gate is None
        assert self._notice(state) is None

    def test_a_gate_re_armed_at_its_step_after_a_decision_still_notifies(self):
        from nebuko.engine.lib.workflow_state.sub_domains.gate_decision.gate_decision import (
            GateDecision,
        )
        from nebuko.engine.lib.workflow_state.sub_domains.gate_lock.gate_lock import GateLock
        from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

        rejected = GateDecision(
            status="rejected", workflow="default", target_step="plan",
            decided_by="olivier-norture", decided_at="2026-11-29T07:50:31Z",
        )
        state = WorkflowState(
            workflow="default", step="plan", lane="user-repo",
            gate=GateLock(step="plan"), gate_decision=rejected,
            gate_history=[rejected],
        )

        notice = self._notice(state)
        assert notice is not None and notice.gate_pending
        assert notice.step == "plan"
        assert "approve gate --personal" in notice.render()

    def test_run4_implement_state_with_approved_plan_decision_owes_nothing(self):
        from pathlib import Path

        from nebuko.engine.lib import replay
        from nebuko.engine.lib.workflow_state.sub_domains.gate_decision.gate_decision import (
            GateDecision,
        )

        path = Path(replay.__file__).parent / "fixtures" / "workflow_state_issue1493_stale_gate_run4.json"
        state = replay.load_state_from_text(path.read_text())
        decision = GateDecision(
            status="approved", workflow="default", target_step="plan",
            decided_by="olivier-norture", decided_at="2026-11-29T07:50:31Z",
        )
        state = state.model_copy(update={"gate_decision": decision, "gate_history": [decision]})

        assert self._notice(state) is None

    def test_armed_plan_lock_held_at_plan_still_names_plan(self):
        from nebuko.engine.lib.workflow_state.sub_domains.gate_lock.gate_lock import GateLock
        from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

        state = WorkflowState(
            workflow="default", step="plan", lane="user-repo",
            gate=GateLock(step="plan"),
        )
        notice = self._notice(state)

        assert notice is not None
        assert notice.step == "plan"
        assert "approve gate --personal" in notice.render()
