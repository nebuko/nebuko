"""Tests for the ScriptStepReport sub-domain (issue #885)."""

import sys
from pathlib import Path

from nebuko.engine.lib.config import ScriptStepReport, brand
from nebuko.engine.lib.config.sub_domains.script_step_report.script_step_report import (
    MAX_OUTPUT_CHARS,
    MAX_OUTPUT_PARTS,
)


class TestScriptStepReport:
    def test_success_banner_names_the_step_exit_code_and_duration(self):
        report = ScriptStepReport(
            step="run_tests", ok=True, exit_code=0, duration_seconds=12.34, output="ok"
        )
        body = report.render()
        assert body.splitlines()[0] == (
            f"{brand().logo_mark()} **run_tests command succeeded** (exit code 0, 12.3s)"
        )

    def test_failure_banner_says_failed(self):
        report = ScriptStepReport(step="run_tests", ok=False, exit_code=1)
        assert "**run_tests command failed** (exit code 1, 0.0s)" in report.render()

    def test_timeout_without_exit_code_omits_it(self):
        report = ScriptStepReport(step="run_tests", ok=False, exit_code=None)
        assert "(0.0s)" in report.render()
        assert "exit code" not in report.render()

    def test_output_is_wrapped_in_a_collapsed_fenced_block(self):
        report = ScriptStepReport(step="git_diff", ok=True, exit_code=0, output="+new line")
        body = report.render()
        assert "<details>" in body
        assert "<summary>command output</summary>" in body
        assert "</details>" in body
        assert "```\n+new line\n```" in body

    def test_empty_output_renders_a_placeholder(self):
        report = ScriptStepReport(step="git_diff", ok=True, exit_code=0, output="   ")
        assert "_(no output)_" in report.render()

    def test_fence_outlives_backticks_in_the_output(self):
        report = ScriptStepReport(
            step="git_diff", ok=True, exit_code=0, output="```\ninner fence\n```"
        )
        body = report.render()
        assert "````\n" in body  # a 4-backtick fence, longer than the inner run

    def test_oversized_output_is_truncated_with_a_marker(self):
        report = ScriptStepReport(
            step="run_tests",
            ok=False,
            exit_code=1,
            output="a" * (MAX_OUTPUT_CHARS + 5_000),
        )
        body = report.render()
        assert "characters omitted" in body
        assert len(body) < MAX_OUTPUT_CHARS + 1_000

    def test_the_report_never_carries_a_command_line(self):
        # The value object has no command/args field at all; only the step name
        # is echoed (issue #885 secret-lean).
        report = ScriptStepReport(step="git_diff", ok=True, exit_code=0, output="x")
        assert "git diff" not in report.render()

    def test_is_immutable(self):
        report = ScriptStepReport(step="git_diff", ok=True)
        try:
            report.ok = False
        except Exception as exc:  # pydantic raises ValidationError on frozen models
            assert "frozen" in str(exc).lower()
        else:  # pragma: no cover - frozen models never reach this branch
            raise AssertionError("ScriptStepReport should be immutable")

    def test_round_trips_through_model_dump(self):
        report = ScriptStepReport(
            step="run_tests", ok=True, exit_code=0, duration_seconds=1.5, output="out"
        )
        assert ScriptStepReport.model_validate(report.model_dump()) == report

    def test_the_commit_line_names_the_branch_and_short_sha(self):
        report = ScriptStepReport(
            step="run_tests",
            ok=True,
            branch="feature/issue-1327-x",
            head_sha="0123456789abcdef",
        )
        assert "branch: `feature/issue-1327-x` · head: `0123456789ab`" in report.render()

    def test_the_commit_line_says_none_on_the_workflow_ref(self):
        report = ScriptStepReport(step="run_tests", ok=True, head_sha="0123456789abcdef")
        body = report.render()
        assert "branch: `none`" in body
        assert "head: `0123456789ab`" in body

    def test_an_unknown_commit_says_unknown(self):
        assert "head: unknown" in ScriptStepReport(step="run_tests", ok=True).render()

    def test_the_commit_line_names_the_tree_it_tested(self):
        """Issue #1344: review must see whether the base was merged in."""
        report = ScriptStepReport(
            step="run_tests",
            ok=True,
            branch="feature/issue-1344-x",
            head_sha="0123456789abcdef",
            tested="merge of 0123456789abcdef into fedcba987654",
        )

        assert (
            "branch: `feature/issue-1344-x` · head: `0123456789ab` · "
            "merge of 0123456789abcdef into fedcba987654"
        ) in report.render()

    def test_the_commit_line_omits_an_unknown_tree(self):
        report = ScriptStepReport(step="run_tests", ok=True, head_sha="0123456789abcdef")

        assert report.render().count(" · ") == 1

    def test_output_limit_caps_the_output_with_head_and_tail(self):
        report = ScriptStepReport(
            step="git_diff",
            ok=True,
            exit_code=0,
            output="HEAD" + "m" * 5_000 + "TAIL",
        )
        body = report.render(output_limit=100)
        assert "HEAD" in body
        assert "TAIL" in body
        assert "characters omitted to fit the comment size limit" in body
        assert "m" * 200 not in body

    def test_zero_output_limit_keeps_only_the_marker(self):
        report = ScriptStepReport(step="s", ok=True, output="a" * 1_000)
        body = report.render(output_limit=0)
        assert "1000 characters omitted" in body
        assert "aaa" not in body


class TestRenderParts:
    """Issue #1595: oversized output is posted as ordered part comments, not cut."""

    def test_output_that_fits_is_the_single_render_body(self):
        report = ScriptStepReport(step="git_diff", ok=True, exit_code=0, output="short")

        assert report.render_parts(output_limit=100) == [report.render(output_limit=100)]

    def test_oversized_output_spans_several_self_contained_parts(self):
        output = "line\n" * 8_000
        report = ScriptStepReport(step="git_diff", ok=True, exit_code=0, output=output)

        parts = report.render_parts(output_limit=20_000)

        assert 1 < len(parts) <= MAX_OUTPUT_PARTS
        assert "**git_diff command succeeded**" in parts[0]
        for index, part in enumerate(parts, start=1):
            assert f"*(Part {index}/{len(parts)})*" in part
            assert "<summary>command output</summary>" in part
        # Every output line survives across the parts: nothing is dropped.
        assert sum(part.count("line\n") for part in parts) == 8_000
        assert "characters omitted" not in "".join(parts)

    def test_a_new_line_never_straddles_two_parts(self):
        output = "\n".join(f"diff-line-{index}" for index in range(2_000))
        report = ScriptStepReport(step="git_diff", ok=True, exit_code=0, output=output)

        parts = report.render_parts(output_limit=10_000)
        joined = "".join(part.split("```\n", 1)[1].rsplit("\n```", 1)[0] for part in parts)

        assert 1 < len(parts) < MAX_OUTPUT_PARTS
        assert joined.count("diff-line-") == 2_000

    def test_output_past_the_part_ceiling_is_folded_with_a_marker(self):
        output = "tail-marker\n" + "x" * (MAX_OUTPUT_CHARS * 5)
        report = ScriptStepReport(step="git_diff", ok=True, exit_code=0, output=output)

        parts = report.render_parts()

        assert len(parts) == MAX_OUTPUT_PARTS
        assert "characters omitted to fit the comment size limit" in parts[-1]

    def test_the_evidence_note_rides_on_the_first_part_only(self):
        output = "y" * (MAX_OUTPUT_CHARS + 5_000)
        report = ScriptStepReport(step="git_diff", ok=True, exit_code=0, output=output)

        parts = report.render_parts(evidence_note="evidence truncated: 1 of 2 characters kept")

        assert parts[0].startswith("evidence truncated: 1 of 2 characters kept")
        assert all("evidence truncated" not in part for part in parts[1:])

    def test_the_commit_line_rides_on_the_first_part_only(self):
        output = "z" * (MAX_OUTPUT_CHARS + 5_000)
        report = ScriptStepReport(
            step="git_diff",
            ok=True,
            output=output,
            branch="feature/x",
            head_sha="0123456789abcdef",
        )

        parts = report.render_parts()

        assert "branch: `feature/x`" in parts[0]
        assert all("branch:" not in part for part in parts[1:])

