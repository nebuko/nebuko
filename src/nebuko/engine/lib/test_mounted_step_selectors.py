"""Mounted-step selectors resolve from the run's outermost workflow (issue #1553).

A dotted selector (``sub_impl.step_3``) names steps of the outermost workflow
and descends into a branch-mounted child carried by the state's scaffold
branch. Inside a mounted run the innermost workflow is ``dev-review-loop``,
so the selector must not be resolved there.
"""

import subprocess
from pathlib import Path

import pytest

from nebuko.engine.harness.credentials import USER_REPO_LANE, decide_lane
from nebuko.engine.lib.config.sub_domains.step_ref.step_ref import StepRef
from nebuko.engine.lib.default_paths import config_dir
from nebuko.engine.lib.resolve_config.features.resolve_route.resolve_route import (
    _outermost_workflow,
    _resolve_human_path,
)
from nebuko.engine.lib.resolve_config.sub_domains.workflow_command.workflow_command import (
    classify_comment,
    lane_flag_of,
    parse_command,
    parse_workflow_command,
)
from nebuko.engine.lib.workflow_state.sub_domains.history_entry.history_entry import (
    HistoryEntry,
)
from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

BRANCH = "scaffold/issue-1543"
# ``config_position_path`` encoding: ``workflow/step`` frames joined by ``|``.
POSITION_PATH = "plan-orchestration/sub_impl|tmp-impl/step_3|dev-review-loop/implement"

CHILD_YAML = """\
name: tmp-impl
description: Branch-mounted child
steps:
  - name: step_1
    agent: dev
    next: step_2
  - name: step_2
    agent: dev
    next: step_3
  - name: step_3
    workflow: dev-review-loop
    next: null
"""


def _git(args, cwd):
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    )


@pytest.fixture
def scaffold_worktree(tmp_path, monkeypatch):
    """A checkout of ``main`` whose origin carries ``tmp_impl`` only on the branch."""
    seed, bare, worktree = tmp_path / "seed", tmp_path / "origin.git", tmp_path / "wt"
    _git(["init", "-q", "-b", "main", str(seed)], tmp_path)
    (seed / "README.md").write_text("base\n")
    _git(["add", "-A"], seed)
    _git(["commit", "-q", "-m", "base"], seed)
    _git(["checkout", "-q", "-b", BRANCH], seed)
    (seed / "tmp_impl").mkdir()
    (seed / "tmp_impl" / "workflow.yaml").write_text(CHILD_YAML)
    _git(["add", "-A"], seed)
    _git(["commit", "-q", "-m", "scaffold child"], seed)
    _git(["init", "-q", "--bare", str(bare)], tmp_path)
    _git(["remote", "add", "origin", str(bare)], seed)
    _git(["push", "-q", "origin", "main", BRANCH], seed)
    _git(["clone", "-q", "-b", "main", str(bare), str(worktree)], tmp_path)
    assert not (worktree / "tmp_impl" / "workflow.yaml").exists()
    monkeypatch.setenv("WORKFLOW_CACHE_DIR", str(tmp_path / "wf-cache"))
    monkeypatch.chdir(worktree)
    return worktree


def _ref(workflow, step):
    return StepRef(workflow=workflow, step=step)


def _run22_state(scaffold_branch=BRANCH, lane=None):
    """Trimmed run-22 shape: the latest stack lost its root (#1552)."""
    history = [
        HistoryEntry.model_construct(
            step="architect", agent="architect",
            position=[_ref("plan-orchestration", "architect")],
        ),
        HistoryEntry.model_construct(
            step="step_1", agent="dev",
            position=[
                _ref("plan-orchestration", "sub_impl"),
                _ref("tmp-impl", "step_1"),
                _ref("dev-review-loop", "implement"),
            ],
        ),
    ]
    return WorkflowState(
        workflow="dev-review-loop",
        step="review",
        agent="review",
        scaffold_branch=scaffold_branch,
        lane=lane,
        position=[_ref("tmp-impl", "step_2"), _ref("dev-review-loop", "review")],
        history=history,
    )


def _resolve(body, state, tmp_path, scaffold_branch=None):
    prompt_base = tmp_path / "prompts"
    prompt_base.mkdir(exist_ok=True)
    return _resolve_human_path(
        body, None, None, config_dir("workflows"),
        prev_state=state,
        prompt_base=str(prompt_base),
        scaffold_branch=scaffold_branch,
        workflow_command=parse_workflow_command(body.split("\n", 1)[0]),
    )


class TestOutermostWorkflow:
    def test_first_history_entry_names_the_root_over_a_rootless_latest_position(self):
        state = _run22_state()
        assert state.position[0].workflow == "tmp-impl"
        assert _outermost_workflow(state) == "plan-orchestration"

    def test_latest_root_wins_over_older_seeds_of_another_workflow(self):
        history = [
            HistoryEntry.model_construct(
                step="implement", agent="dev", position=[_ref("default", "implement")]
            ),
            HistoryEntry.model_construct(
                step="architect", agent="architect",
                position=[_ref("plan-orchestration", "architect")],
            ),
            HistoryEntry.model_construct(
                step="step_1", agent="dev",
                position=[
                    _ref("plan-orchestration", "sub_impl"),
                    _ref("tmp-impl", "step_1"),
                    _ref("dev-review-loop", "implement"),
                ],
            ),
        ]
        state = WorkflowState(
            workflow="dev-review-loop",
            position=[_ref("tmp-impl", "step_2"), _ref("dev-review-loop", "review")],
            history=history,
        )
        assert _outermost_workflow(state) == "plan-orchestration"

    def test_latest_position_is_the_fallback_without_positioned_history(self):
        state = WorkflowState(
            workflow="plan-orchestration",
            position=[_ref("plan-orchestration", "sub_impl")],
        )
        assert _outermost_workflow(state) == "plan-orchestration"

    def test_none_without_any_position(self):
        assert _outermost_workflow(None) is None
        assert _outermost_workflow(WorkflowState(workflow="x")) is None


class TestForceStepLane:
    def test_force_step_accepts_lane_flag(self):
        result = parse_command("/nebuko force-step step --name sub_impl.step_3 --personal")
        assert result.status == "valid"
        assert result.command.lane_flag == "personal"
        assert lane_flag_of("/nebuko force-step step --name x --project") == "project"

    def test_force_step_personal_routes_like_resume(self):
        force = "/nebuko force-step step --name sub_impl.step_3 --personal"
        resume = "/nebuko resume --personal"
        assert classify_comment(force).kind == "personal_dispatch"
        assert classify_comment(resume).kind == "personal_dispatch"
        assert lane_flag_of(force) == lane_flag_of(resume) == "personal"
        for owner_actor in ("alice", "bob"):
            assert decide_lane(USER_REPO_LANE, "alice", lane_flag_of(force), owner_actor) == (
                decide_lane(USER_REPO_LANE, "alice", lane_flag_of(resume), owner_actor)
            )

    def test_malformed_flag_reply_names_the_flag(self):
        result = parse_command("/nebuko force-step step --name x --bogus")
        assert result.status == "malformed"
        assert result.detail == "unknown_flag"
        assert "'--bogus'" in result.usage
        assert "/nebuko force-step step --name" in result.usage

    def test_missing_required_flag_reply_names_it(self):
        result = parse_command("/nebuko force-step step --personal")
        assert result.detail == "missing_required_flag"
        assert "'--name'" in result.usage


class TestForceStepOutermost:
    def test_dotted_selector_descends_from_outermost_on_scaffold_branch(
        self, scaffold_worktree, tmp_path
    ):
        state = _run22_state()
        body = "/nebuko force-step step --name sub_impl.step_3 --personal"
        result = _resolve(body, state, tmp_path)
        assert result.get("SKIP_AGENT") != "true", result.get("REASON")
        assert result["config_position_path"] == (
            POSITION_PATH
        )


class TestRunStepMountedMiss:
    def test_no_scaffold_posts_reason_with_next_command(self, scaffold_worktree, tmp_path):
        body = "/nebuko run workflow --name plan-orchestration --step sub_impl.step_3"
        result = _resolve(body, None, tmp_path)
        reason = result["config_skip_reason"]
        assert reason.startswith("/nebuko 'plan-orchestration':")
        assert "Sub-workflow not found" in reason
        assert "scaffold" in reason
        assert "force-step" not in reason

    def test_state_with_scaffold_suggests_personal_force_step(self, scaffold_worktree, tmp_path):
        state = _run22_state(scaffold_branch="scaffold/missing", lane="user-repo")
        body = "/nebuko run workflow --name plan-orchestration --step sub_impl.step_3 --personal"
        result = _resolve(body, state, tmp_path)
        reason = result["config_skip_reason"]
        assert "Next: /nebuko force-step step --name sub_impl.step_3 --personal" in reason

    def test_state_with_scaffold_suggests_project_form_off_personal_lane(
        self, scaffold_worktree, tmp_path
    ):
        state = _run22_state(scaffold_branch="scaffold/missing", lane="project")
        body = "/nebuko run workflow --name plan-orchestration --step sub_impl.step_3"
        result = _resolve(body, state, tmp_path)
        assert "--step sub_impl.step_3 --project" not in result["config_skip_reason"]
        assert "force-step step --name sub_impl.step_3 --project" in result["config_skip_reason"]

    def test_state_scaffold_branch_resolves_the_child(self, scaffold_worktree, tmp_path):
        state = _run22_state()
        body = "/nebuko run workflow --name plan-orchestration --step sub_impl.step_3"
        result = _resolve(body, state, tmp_path)
        assert result.get("SKIP_AGENT") != "true", result.get("config_skip_reason")
        assert result["config_position_path"] == (
            POSITION_PATH
        )
