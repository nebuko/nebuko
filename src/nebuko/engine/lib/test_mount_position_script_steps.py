"""Issue #1543: a mounted sub-workflow keeps its full position across script steps.

The #1543 fixture is the run-21 state: a ``run_tests`` script entry written
with an empty position, after ``implement`` (run 19) carried the full mount
chain ``plan-orchestration/sub_impl > tmp-impl/step_2 > dev-review-loop``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from nebuko.engine.lib import replay
from nebuko.engine.lib.config import StepRef
from nebuko.engine.lib.resolve_config import resolve_config
from nebuko.engine.lib.resolve_workflow import TASK_TO_PROMPT
from nebuko.engine.lib.test_full_state_routing import (
    _dev_review_loop,
    _plan_orchestration,
    _tmp_impl_three,
)
from nebuko.engine.lib.workflow_state import Appreciation, TurnOutcome
from nebuko.engine.lib.workflow_state.features.build_state.build_state import (
    build_state,
    position_base,
    restore_mount_root,
    script_position,
)
from nebuko.engine.lib.workflow_state.sub_domains.history_entry.history_entry import HistoryEntry
from nebuko.engine.lib.workflow_state.sub_domains.turn_outcome.turn_outcome import TurnStatus
from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

ROOT = ("plan-orchestration", "sub_impl")
PARENT = ("tmp-impl", "step_2")
LOOP = "dev-review-loop"
MOUNT = "tmp-impl"


def _fixture() -> WorkflowState:
    path = Path(replay.__file__).parent / "fixtures" / "workflow_state_issue1543_mount_frame_lost.json"
    state = replay.load_state_from_text(path.read_text())
    assert state is not None
    return state


def _run21() -> WorkflowState:
    """The state before the rootless run-22 review (history entries 1-21)."""
    state = _fixture()
    history = state.history[:21]
    return state.model_copy(
        update={"history": history, "position": [], "step": "run_tests", "agent": "script"},
    )


def _frames(refs) -> list[tuple[str, str]]:
    return [(r.workflow, r.step) for r in refs]


def _implement_state(state: WorkflowState) -> WorkflowState:
    entry = next(h for h in reversed(state.history) if h.step == "implement" and h.position)
    return state.model_copy(update={"position": list(entry.position), "step": "implement", "agent": "dev"})


def _script_hop(prev: WorkflowState, step: str) -> WorkflowState:
    return build_state(
        prev,
        workflow=LOOP,
        step=step,
        agent="script",
        phase="action",
        turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
        position=script_position(prev, step),
    )


def _assert_entry_matches_state(state: WorkflowState, step: str) -> None:
    assert state.history[-1].position == state.position
    assert state.position[-1].step == step == state.step


class TestMountFramesAcrossScriptSteps:
    def test_script_entry_keeps_outer_frames_and_moves_innermost_step(self):
        implement = _implement_state(_run21())

        git_diff = _script_hop(implement, "git_diff")

        assert _frames(git_diff.position) == [*(ROOT, PARENT), (LOOP, "git_diff")]
        _assert_entry_matches_state(git_diff, "git_diff")

    def test_mounted_step_keeps_all_frames_through_implement_git_diff_run_tests_review(self):
        implement = _implement_state(_run21())

        git_diff = _script_hop(implement, "git_diff")
        run_tests = _script_hop(git_diff, "run_tests")

        assert _frames(run_tests.position) == [*(ROOT, PARENT), (LOOP, "run_tests")]
        _assert_entry_matches_state(run_tests, "run_tests")
        review_base = position_base(run_tests)
        assert _frames(review_base) == [*(ROOT, PARENT), (LOOP, "run_tests")]

    def test_resume_between_implement_and_git_diff_keeps_all_frames(self):
        implement = _implement_state(_run21())
        resumed = WorkflowState.model_validate_json(implement.model_dump_json())

        git_diff = _script_hop(resumed, "git_diff")
        run_tests = _script_hop(git_diff, "run_tests")

        assert _frames(git_diff.position) == [*(ROOT, PARENT), (LOOP, "git_diff")]
        assert _frames(run_tests.position) == [*(ROOT, PARENT), (LOOP, "run_tests")]


class TestEmptyPositionHealing:
    def test_recorded_empty_script_state_recovers_chain_frame_by_frame(self):
        # Run 21 was written with an empty position; the chain comes from run 19's implement entry.
        state = _run21()
        assert not state.position

        base = position_base(state)

        assert len(base) == 3
        assert (base[0].workflow, base[0].step) == ROOT
        assert (base[1].workflow, base[1].step) == PARENT
        assert (base[2].workflow, base[2].step) == (LOOP, "run_tests")

    def test_healed_chain_is_used_for_the_next_agent_hop_after_run_tests(self):
        base = position_base(_run21())

        assert _frames(base) == [*(ROOT, PARENT), (LOOP, "run_tests")]

    def test_no_history_position_yields_empty_base(self):
        state = _run21().model_copy(update={"position": [], "history": []})

        assert position_base(state) == []

    def test_empty_position_after_a_mount_returned_stays_top_level(self):
        # An agent entry written with an empty position is a top-level state: the
        # mount has been popped, so the earlier mounted position must not come back.
        implement = _implement_state(_run21())
        returned = build_state(
            implement,
            workflow="plan-orchestration",
            step="sub_clean",
            agent="dev",
            phase="action",
            turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
            position=[],
        )

        assert returned.position == []
        assert position_base(returned) == []
        assert script_position(returned, "git_diff") == []

    def test_top_level_two_frame_position_after_a_mount_returned_is_not_healed(self):
        # A mount returned (empty agent position), then a top-level two-frame
        # position that shares the mounted parent's outer frame must not pick up
        # the earlier mount's root.
        implement = _implement_state(_run21())
        returned = build_state(
            implement,
            workflow="plan-orchestration",
            step="sub_clean",
            agent="dev",
            phase="action",
            turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
            position=[],
        )
        top_level = build_state(
            returned,
            workflow=LOOP,
            step="review",
            agent="review",
            phase="action",
            turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
            position=[
                {"workflow": MOUNT, "step": "step_2"},
                {"workflow": LOOP, "step": "review"},
            ],
        )

        assert _frames(position_base(top_level)) == [(MOUNT, "step_2"), (LOOP, "review")]

    def test_empty_script_hop_after_a_mount_returned_stays_top_level(self):
        implement = _implement_state(_run21())
        returned = build_state(
            implement,
            workflow="plan-orchestration",
            step="sub_clean",
            agent="dev",
            phase="action",
            turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
            position=[],
        )

        cleanup = build_state(
            returned,
            workflow="plan-orchestration",
            step="sub_clean",
            agent="script",
            phase="action",
            turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
            position=script_position(returned, "sub_clean"),
        )

        assert cleanup.position == []
        assert position_base(cleanup) == []


def _mounted_workflows_dir(tmp_path: Path) -> Path:
    """plan-orchestration -> tmp_impl/workflow.yaml (three steps) -> dev-review-loop."""
    (tmp_path / "dev-review-loop.yaml").write_text(yaml.dump(_dev_review_loop()))
    (tmp_path / "plan-orchestration.yaml").write_text(yaml.dump(_plan_orchestration()))
    (tmp_path / "tmp_impl").mkdir()
    (tmp_path / "tmp_impl" / "workflow.yaml").write_text(yaml.dump(_tmp_impl_three()))
    return tmp_path


@pytest.fixture
def mounted_workflows_dir(tmp_path: Path) -> Path:
    return _mounted_workflows_dir(tmp_path)


@pytest.fixture
def prompt_base(tmp_path: Path) -> str:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in TASK_TO_PROMPT.values():
        (prompts / name).write_text(f"# Prompt for {name}")
    return str(prompts)


def _review_approved(prev: WorkflowState, mount_step: str) -> WorkflowState:
    """The review entry of ``tmp-impl/<mount_step>`` recorded as approved."""
    return build_state(
        prev,
        workflow=LOOP,
        step="review",
        agent="review",
        phase="action",
        turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
        parent_workflow=MOUNT,
        parent_workflow_step=mount_step,
        position=[
            {"workflow": "plan-orchestration", "step": "sub_impl"},
            {"workflow": MOUNT, "step": mount_step},
            {"workflow": LOOP, "step": "review"},
        ],
    )


def _route(state: WorkflowState, workflows_dir: Path, prompt_base: str) -> dict:
    """Route a recorded state through the real ``resolve_config`` path."""
    with replay._no_secret_preflight():
        return resolve_config(
            replay.trigger_body_for(state), prompt_base, str(workflows_dir), is_bot=True,
        )


class TestMountedRoutingAfterScriptSteps:
    def test_approving_a_non_last_mounted_step_moves_to_the_next_step(
        self, mounted_workflows_dir: Path, prompt_base: str,
    ):
        approved = _review_approved(_run21(), "step_2")

        result = _route(approved, mounted_workflows_dir, prompt_base)

        assert result["TASK"] == "dev"
        assert result["WORKFLOW_NAME"] == LOOP
        assert result["WORKFLOW_STEP"] == "implement"
        assert f"{MOUNT}/step_3|{LOOP}/implement" in result.get("WORKFLOW_POSITION_PATH", "")

    def test_approving_the_last_mounted_step_returns_to_the_parent_next_step(
        self, mounted_workflows_dir: Path, prompt_base: str,
    ):
        approved = _review_approved(_run21(), "step_3")

        result = _route(approved, mounted_workflows_dir, prompt_base)

        assert result["WORKFLOW_NAME"] == "plan-orchestration"
        assert result["WORKFLOW_STEP"] == "sub_clean"

    def test_recorded_rootless_review_of_a_mounted_step_routes_to_the_next_step(
        self, mounted_workflows_dir: Path, prompt_base: str,
    ):
        # The run-22 review of #1543: recorded as ``tmp-impl/step_2 >
        # dev-review-loop/review`` with the mount root dropped. Approving it
        # must still continue with step_3, not end the run.
        result = _route(_fixture(), mounted_workflows_dir, prompt_base)

        assert result["WORKFLOW_STEP"] == "implement"
        assert result["WORKFLOW_NAME"] == LOOP
        assert f"plan-orchestration/sub_impl|{MOUNT}/step_3|{LOOP}/implement" in result.get("WORKFLOW_POSITION_PATH", "")


class TestMountRootHealIsScopedToEarlierHistory:
    def test_early_rootless_entry_is_not_healed_from_a_later_mount_instance(self):
        # Two instances of ``tmp-impl/step_2``: the later one carries the root
        # ``plan-orchestration/sub_impl``. The earlier rootless review must not
        # take that root, because the heal only reads entries before it.
        review = [StepRef(workflow=MOUNT, step="step_2"), StepRef(workflow=LOOP, step="review")]
        root = [StepRef(workflow=ROOT[0], step=ROOT[1])]
        later = [*root, *review]
        history = [
            _entry(review),
            _entry([StepRef(workflow="plan-orchestration", step="sub_clean")], agent="script"),
            _entry(later),
        ]

        assert restore_mount_root(history[0].position, history[:0]) == review
        assert restore_mount_root(history[0].position, history) == later


def _entry(position: list[StepRef], agent: str = "dev") -> HistoryEntry:
    return HistoryEntry(
        step=position[-1].step,
        agent=agent,
        position=position,
        turn_outcome=TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED),
    )
