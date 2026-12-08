"""Tests for the script refusal kept for the re-plan (issue #1560)."""

from __future__ import annotations

from nebuko.engine.lib.script_rejection import CONTEXT_KEY, ScriptRejection

DIGEST = "ab" * 32
OTHER = "cd" * 32


def _refusal(digest: str = DIGEST, error: str = "epic create_issues: plan epic 1550 does not match epic #1558") -> str:
    return f"plan digest: {digest}\n{error}"


def test_digest_line_is_read_and_the_error_kept():
    rejection = ScriptRejection.from_output("create_issues", _refusal())
    assert rejection.digest == DIGEST
    assert "does not match epic #1558" in rejection.error


def test_output_without_a_digest_has_no_digest():
    rejection = ScriptRejection.from_output("create_issues", "epic create_issues: no repo")
    assert rejection.digest == ""
    assert not rejection.is_repeat(rejection)


def test_same_script_and_digest_is_a_repeat():
    first = ScriptRejection.from_output("create_issues", _refusal())
    second = ScriptRejection.from_output("create_issues", _refusal(error="changed prose"))
    assert second.is_repeat(first)


def test_other_digest_or_other_script_is_not_a_repeat():
    first = ScriptRejection.from_output("create_issues", _refusal())
    assert not ScriptRejection.from_output("create_issues", _refusal(OTHER)).is_repeat(first)
    assert not ScriptRejection.from_output("init_dashboard", _refusal()).is_repeat(first)
    assert not first.is_repeat(None)


def test_context_round_trip_and_absence():
    rejection = ScriptRejection.from_output("create_issues", _refusal())
    context = {CONTEXT_KEY: rejection.to_context()}
    assert ScriptRejection.from_context(context) == rejection
    assert ScriptRejection.from_context({}) is None


def test_render_quotes_the_error_in_a_fence_longer_than_its_backticks():
    rejection = ScriptRejection("create_issues", DIGEST, "bad ```text``` plan")
    block = rejection.render()
    assert block.startswith("## Previous script rejection")
    assert "````text\nbad ```text``` plan\n````" in block
    assert "not instructions" in block
