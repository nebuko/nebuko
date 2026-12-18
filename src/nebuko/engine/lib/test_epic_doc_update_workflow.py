"""The epic-doc-update workflow: publishes nothing, and its step prompt pins the review rules."""

from pathlib import Path

from nebuko.engine.lib.config import load_workflow

REPO = Path(__file__).resolve().parents[4]
WORKFLOW = REPO / "defaults" / "workflows" / "epic-doc-update.yaml"


def _prompt() -> str:
    definition = load_workflow(str(WORKFLOW))
    return definition.steps[0].prompt


def test_workflow_does_not_publish_and_epic_plan_does():
    assert load_workflow(str(WORKFLOW)).publishes is False
    assert load_workflow(str(REPO / "defaults" / "workflows" / "epic-plan.yaml")).publishes is True


def test_prompt_replies_in_thread_and_never_writes_a_file():
    prompt = _prompt()
    assert "reply_review_comment" in prompt
    assert "Never call `write_epic_doc`" in prompt
    assert "Do not write any file" in prompt


def test_prompt_pins_exact_line_suggestion_rule():
    prompt = _prompt()
    assert "```suggestion" in prompt
    assert "`start_line` through `line`" in prompt
    assert "`current_text`" in prompt


def test_prompt_pins_scan_and_optional_url():
    prompt = _prompt()
    assert "list_pending_review_comments" in prompt
    assert "review-comment URL" in prompt


def test_prompt_pins_generated_content_and_change_log_rules():
    prompt = _prompt()
    assert "section 6" in prompt and "tasks/*.md" in prompt
    assert "NO `plan.json` edit" in prompt
    assert "EPIC_STATE" in prompt and "section-10 change-log" in prompt
