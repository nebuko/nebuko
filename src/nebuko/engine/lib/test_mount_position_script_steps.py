"""Issue #1543: a mounted sub-workflow keeps its full position across script steps.

The #1543 fixture is the run-21 state: a ``run_tests`` script entry written
with an empty position, after ``implement`` (run 19) carried the full mount
chain ``plan-orchestration/sub_impl > tmp-impl/step_2 > dev-review-loop``.
"""

from __future__ import annotations

from pathlib import Path

from nebuko.engine.lib import replay
from nebuko.engine.lib.workflow_state import Appreciation, TurnOutcome
from nebuko.engine.lib.workflow_state.features.build_state.build_state import (
    build_state,
    position_base,
    script_position,
)
from nebuko.engine.lib.workflow_state.sub_domains.turn_outcome.turn_outcome import TurnStatus
from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

ROOT = ("plan-orchestration", "sub_impl")
PARENT = ("tmp-impl", "step_2")
LOOP = "dev-review-loop"


def _fixture() -> WorkflowState:
    path = Path(replay.__file__).parent / "fixtures" / "workflow_state_issue1543_mount_frame_lost.json"
    state = replay.load_state_from_text(path.read_text())
    assert state is not None
    return state


def _frames(refs) -> list[tuple[str, str]]:
    return [(r.workflow, r.step) for r in refs]


def _implement_state(state: WorkflowState) -> WorkflowState:
    entry = next(h for h in reversed(state.history) if h.position)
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
        implement = _implement_state(_fixture())

        git_diff = _script_hop(implement, "git_diff")

        assert _frames(git_diff.position) == [*(ROOT, PARENT), (LOOP, "git_diff")]
        _assert_entry_matches_state(git_diff, "git_diff")

    def test_mounted_step_keeps_all_frames_through_implement_git_diff_run_tests_review(self):
        implement = _implement_state(_fixture())

        git_diff = _script_hop(implement, "git_diff")
        run_tests = _script_hop(git_diff, "run_tests")

        assert _frames(run_tests.position) == [*(ROOT, PARENT), (LOOP, "run_tests")]
        _assert_entry_matches_state(run_tests, "run_tests")
        review_base = position_base(run_tests)
        assert _frames(review_base) == [*(ROOT, PARENT), (LOOP, "run_tests")]

    def test_resume_between_implement_and_git_diff_keeps_all_frames(self):
        implement = _implement_state(_fixture())
        resumed = WorkflowState.model_validate_json(implement.model_dump_json())

        git_diff = _script_hop(resumed, "git_diff")
        run_tests = _script_hop(git_diff, "run_tests")

        assert _frames(git_diff.position) == [*(ROOT, PARENT), (LOOP, "git_diff")]
        assert _frames(run_tests.position) == [*(ROOT, PARENT), (LOOP, "run_tests")]


class TestEmptyPositionHealing:
    def test_recorded_empty_script_state_recovers_chain_frame_by_frame(self):
        # Run 21 was written with an empty position; the chain comes from run 19's implement entry.
        state = _fixture()
        assert not state.position

        base = position_base(state)

        assert len(base) == 3
        assert (base[0].workflow, base[0].step) == ROOT
        assert (base[1].workflow, base[1].step) == PARENT
        assert (base[2].workflow, base[2].step) == (LOOP, "run_tests")

    def test_healed_chain_is_used_for_the_next_agent_hop_after_run_tests(self):
        base = position_base(_fixture())

        assert _frames(base)[:2] == [ROOT, PARENT]
        assert base[-1].step == "run_tests"

    def test_no_history_position_yields_empty_base(self):
        state = _fixture().model_copy(update={"position": [], "history": []})

        assert position_base(state) == []
