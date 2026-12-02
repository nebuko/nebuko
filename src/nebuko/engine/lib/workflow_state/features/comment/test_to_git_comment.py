import os
import sys
import unittest
from unittest.mock import patch

from nebuko.engine.lib.config import brand
from nebuko.engine.lib.workflow_state import WorkflowState, HistoryEntry, StateMetrics
from nebuko.engine.lib.config import ScriptStepReport
from nebuko.engine.lib.workflow_state.features.comment.to_git_comment import (
    fit_script_comment,
    format_collapsed_section,
    strip_state_section,
    wrap_comment_with_state,
    wrap_script_comment,
)


def _outcome():
    """A completed/approved outcome — the mandatory routing fact (issue #964)."""
    from nebuko.engine.lib.workflow_state import Appreciation, TurnOutcome, TurnStatus

    return TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED)



def _body(section: str) -> str:
    return (
        "<details>\n"
        f"<summary>{section}</summary>\n"
        "\n"
        "```json\n"
        "<!-- WORKFLOW_STATE_START -->\n"
        "{}\n"
        "<!-- WORKFLOW_STATE_END -->\n"
        "```\n"
        "\n"
        "</details>\n"
    )


class TestFormatCollapsedSection(unittest.TestCase):
    """The state summary label is prefixed by the theme-adaptive brand mark."""

    def test_label_carries_the_brand_logo(self):
        state = WorkflowState(workflow="default", step="analyze", agent="architect")
        section = format_collapsed_section(state)
        self.assertIn(
            f"<summary>{brand().logo_mark()} Workflow State (run 0)</summary>",
            section,
        )
        self.assertNotIn("🤖", section)

    def test_scalar_metrics_array_stays_on_one_line(self):
        """``agent_runtimes_per_call_ms`` must not be exploded across lines
        (issue #845)."""
        state = WorkflowState(
            workflow="dev-review-loop",
            step="implement",
            agent="dev",
            history=[
                HistoryEntry(
                    step="implement",
                    agent="dev",
                    turn_outcome=_outcome(),
                    metrics=StateMetrics(
                        agent_runtimes_per_call_ms=[1000.0, 2000.0, 3000.0]
                    ),
                )
            ],
        )
        section = format_collapsed_section(state)
        self.assertIn(
            '"agent_runtimes_per_call_ms": [1000.0, 2000.0, 3000.0]',
            section,
        )


class TestStripStateSection(unittest.TestCase):
    """Strip tolerates legacy labels, all brands, and bot routing markers."""

    def test_strips_legacy_emoji_labelled_section(self):
        body = _body("🤖 Workflow State (v1)") + "Human content"
        self.assertEqual(strip_state_section(body), "Human content")

    def test_strips_logo_labelled_section(self):
        body = _body(f"{brand().logo_mark()} Workflow State (v1)") + "Human content"
        self.assertEqual(strip_state_section(body), "Human content")

    def test_strips_bare_labelled_section(self):
        body = _body("Workflow State") + "Human content"
        self.assertEqual(strip_state_section(body), "Human content")

    def test_strips_marker_block_with_custom_summary_label(self):
        """Removal anchors on the state markers, not the human label (issue #844)."""
        body = _body("Totally Rebranded State") + "Human content"
        self.assertEqual(strip_state_section(body), "Human content")

    def test_strips_legacy_labelled_block_without_markers(self):
        """Label fallback still handles comments that predate the markers."""
        legacy = (
            "<details>\n"
            "<summary>🤖 Workflow State (v1)</summary>\n"
            "\n"
            "```json\n{}\n```\n"
            "\n"
            "</details>\n"
            "Human content"
        )
        self.assertEqual(strip_state_section(legacy), "Human content")

    def test_preserves_unrelated_details_block(self):
        body = _body("🤖 Workflow State (v1)") + "<details><summary>Other</summary>\nkept\n</details>"
        self.assertEqual(
            strip_state_section(body),
            "<details><summary>Other</summary>\nkept\n</details>",
        )

    def test_preserves_unrelated_blocks_around_the_state_block(self):
        body = (
            "<details><summary>Other</summary>\nkept\n</details>\n"
            + _body(f"{brand().logo_mark()} Workflow State (v2)")
            + "\nHuman content\n"
            "<details><summary>After</summary>\nkept too\n</details>"
        )

        stripped = strip_state_section(body)

        self.assertIn("<details><summary>Other</summary>\nkept\n</details>", stripped)
        self.assertIn("<details><summary>After</summary>\nkept too\n</details>", stripped)
        self.assertIn("Human content", stripped)
        self.assertNotIn("WORKFLOW_STATE", stripped)

    def test_removes_bot_routing_marker_lines(self):
        body = (
            "<!-- bot-workflow-terminal -->\n"
            "<!-- bot-agent-architect -->\n"
            "<!-- workflow-continue -->\n"
            + _body(f"{brand().logo_mark()} Workflow State (v6)")
            + "\n*Architect answer*\n"
        )
        self.assertEqual(strip_state_section(body), "*Architect answer*")

    def test_removes_human_action_marker_line(self):
        body = "<!-- bot-workflow-terminal -->\n<!-- bot-human-action -->\nHuman content"
        self.assertEqual(strip_state_section(body), "Human content")

    def test_clean_body_is_unchanged(self):
        body = "Just a normal comment.\n\nWith a list:\n- one\n- two"
        self.assertEqual(strip_state_section(body), body)

    def test_round_trip_restores_body_for_both_generations(self):
        state = WorkflowState(workflow="default", step="analyze", agent="architect")
        body = "*Architect answer*"
        wrapped = wrap_comment_with_state(state, body)
        self.assertEqual(strip_state_section(wrapped), body)

        legacy = _body("🤖 Workflow State (v1)") + body
        self.assertEqual(strip_state_section(legacy), body)

    def test_removes_bot_command_marker_line(self):
        body = "<!-- bot-command-run_tests -->\nRun tests command output"
        self.assertEqual(strip_state_section(body), "Run tests command output")


class TestWrapScriptComment(unittest.TestCase):
    """The script-step envelope mirrors the agent-answer framing (issue #885)."""

    def test_single_job_mode_drops_the_continue_token_from_line_one(self):
        # Issue #1501: a personal job's script comment must not wake the project side.
        from nebuko.engine.lib.prepare_comment import BOT_MARKER, CONTINUE_TOKEN

        state = WorkflowState(workflow="default", step="run_tests", agent="script")
        with patch.dict(os.environ, {"WORKFLOW_NO_CONTINUE": "1"}):
            wrapped = wrap_script_comment("run_tests", state, "*run_tests*")

        self.assertEqual(wrapped.splitlines()[0], BOT_MARKER)
        self.assertNotIn(CONTINUE_TOKEN, wrapped)
        self.assertIn("<!-- bot-command-run_tests -->", wrapped)

    def test_a_shared_lane_run_keeps_the_continue_token(self):
        from nebuko.engine.lib.prepare_comment import LIVE_HEADER_LINE

        state = WorkflowState(workflow="default", step="run_tests", agent="script")
        with patch.dict(os.environ, {"WORKFLOW_NO_CONTINUE": ""}):
            wrapped = wrap_script_comment("run_tests", state, "*run_tests*")

        self.assertEqual(wrapped.splitlines()[0], LIVE_HEADER_LINE)

    @patch.dict(os.environ, {"WORKFLOW_NO_CONTINUE": ""})
    def test_carries_marker_continue_token_state_and_body(self):
        state = WorkflowState(workflow="default", step="run_tests", agent="script")
        body = "*run_tests command succeeded*"
        wrapped = wrap_script_comment("run_tests", state, body)

        # Marker and token share line 1 (issue #978), so the publish seam's
        # ``ensure_bot_marker`` leaves the body alone and the gate's
        # ``startsWith`` anchor stays reachable.
        self.assertTrue(
            wrapped.startswith(
                "<!-- bot-workflow-terminal --><!-- workflow-continue -->\n"
            )
        )
        self.assertIn("<!-- bot-command-run_tests -->", wrapped)
        self.assertIn("WORKFLOW_STATE_START", wrapped)
        self.assertTrue(wrapped.endswith(body))
        # The bot-command tag is not an agent marker, so it never inflates the
        # circuit breaker's agent-call count.
        self.assertNotIn("<!-- bot-agent-", wrapped)

    def test_round_trip_strips_back_to_the_report_body(self):
        state = WorkflowState(workflow="default", step="run_tests", agent="script")
        body = "*run_tests command succeeded*\n\n```\nhello\n```"
        wrapped = wrap_script_comment("run_tests", state, body)

        self.assertEqual(strip_state_section(wrapped), body)


class TestFitScriptComment(unittest.TestCase):
    BUDGET = 60_000

    def _report_for(self, output: str):
        def render(limit: int) -> str:
            return ScriptStepReport(
                step="git_diff", ok=True, exit_code=0, output=output
            ).render(output_limit=limit)

        return render

    def test_small_comment_is_returned_unchanged(self):
        state = WorkflowState(workflow="default", step="git_diff", agent="script")
        body = fit_script_comment("git_diff", state, self._report_for("tiny"))
        self.assertEqual(body, wrap_script_comment("git_diff", state, self._report_for("tiny")(30_000)))

    def test_huge_diff_is_capped_under_budget_with_head_tail_and_state(self):
        state = WorkflowState(workflow="default", step="git_diff", agent="script")
        diff = "HEAD-LINE\n" + ("+changed line\n" * 25_000) + "TAIL-LINE\n"
        self.assertGreater(len(diff), 300_000)

        body = fit_script_comment("git_diff", state, self._report_for(diff))

        self.assertLessEqual(len(body), self.BUDGET)
        self.assertIn("characters omitted to fit the comment size limit", body)
        self.assertIn("HEAD-LINE", body)
        self.assertIn("TAIL-LINE", body)
        self.assertIn("<!-- bot-command-git_diff -->", body)
        self.assertIn("WORKFLOW_STATE_START", body)
        self.assertIn("WORKFLOW_STATE_END", body)

    def test_state_block_is_kept_whole_when_output_is_cut(self):
        state = WorkflowState(workflow="default", step="git_diff", agent="script")
        expected_state = format_collapsed_section(state)
        body = fit_script_comment("git_diff", state, self._report_for("x" * 200_000))
        self.assertIn(expected_state, body)

