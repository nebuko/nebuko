"""Unit tests for the step-scoped tool union helpers (issue #1630)."""

from nebuko.engine.step_tools import merge_tools, parse_step_tools


def test_parse_step_tools_splits_and_strips():
    assert parse_step_tools(" write_epic_doc , ,finalize ") == ("write_epic_doc", "finalize")


def test_parse_step_tools_empty_is_empty():
    assert parse_step_tools("") == ()


def test_merge_tools_is_additive_and_agent_first():
    assert merge_tools(["a", "b"], ["c"]) == ["a", "b", "c"]


def test_merge_tools_deduplicates_without_dropping_agent_tools():
    assert merge_tools(["a", "b"], ["b", "c", "c"]) == ["a", "b", "c"]
    assert merge_tools(["a", "b"], []) == ["a", "b"]
