"""Tests for the run's target facts (issue #1560)."""

from __future__ import annotations

from nebuko.engine.lib.run_context import RunContext

PERSONAL = {
    "GITHUB_REPOSITORY": "olivier-norture/nebuko-personal",
    "REPO_NAME": "nebuko/nebuko",
    "TARGET_NUMBER": "1558",
}


def test_personal_lane_resolves_the_project_repo_and_keeps_the_runner_repo():
    ctx = RunContext.from_env(PERSONAL)
    assert ctx == RunContext("nebuko/nebuko", 1558, "olivier-norture/nebuko-personal")
    assert ctx.target_ref() == "nebuko/nebuko#1558"


def test_repo_falls_back_to_github_repository_and_no_runner_off_the_personal_lane():
    ctx = RunContext.from_env({"GITHUB_REPOSITORY": "nebuko/nebuko", "TARGET_NUMBER": "7"})
    assert ctx == RunContext("nebuko/nebuko", 7, None)


def test_missing_target_number_is_none_and_ref_is_the_repo():
    ctx = RunContext.from_env({"GITHUB_REPOSITORY": "nebuko/nebuko"})
    assert ctx.target_number is None
    assert ctx.target_ref() == "nebuko/nebuko"


def test_facts_name_the_target_project_repo_and_forbid_the_runner_repo():
    facts = RunContext.from_env(PERSONAL).facts_block()
    assert "`nebuko/nebuko#1558`" in facts
    assert "`olivier-norture/nebuko-personal`" in facts
    assert "never a task repo" in facts
