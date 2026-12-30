"""The pr-review-reply workflow: any PR, publishes nothing, replies only, resolves nothing."""

from pathlib import Path

from nebuko.engine.lib.config import load_workflow

REPO = Path(__file__).resolve().parents[4]
WORKFLOW = REPO / "defaults" / "workflows" / "pr-review-reply.yaml"


def _definition():
    return load_workflow(str(WORKFLOW))


def test_workflow_publishes_nothing_and_has_no_path_or_label_filter():
    definition = _definition()
    assert definition.publishes is False
    text = WORKFLOW.read_text()
    assert "paths:" not in text and "labels:" not in text


def test_single_dev_step_that_ends_the_run():
    definition = _definition()
    assert [step.name for step in definition.steps] == ["address"]
    assert definition.steps[0].agent == "dev"
    assert "next: null" in WORKFLOW.read_text()


def test_prompt_replies_in_thread_and_never_writes_or_resolves():
    prompt = _definition().steps[0].prompt
    assert "reply_review_comment" in prompt
    assert "list_pending_review_comments" in prompt
    assert "review-comment URL" in prompt
    assert "Never resolve a thread" in prompt
    assert "never push a commit" in prompt


def test_prompt_pins_exact_line_suggestion_rule():
    prompt = _definition().steps[0].prompt
    assert "```suggestion" in prompt
    assert "`start_line` through `line`" in prompt
    assert "`current_text`" in prompt
