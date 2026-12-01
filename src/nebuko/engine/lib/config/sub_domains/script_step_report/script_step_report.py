"""Script-step outcome report entity (issue #885).

A deterministic ``script`` step's output *is* the comment it posts (ADR-0013),
exactly like an agent step's. This value object renders that comment body from
one execution's captured result: a succeeded/failed banner plus a collapsed,
fenced copy of the command output. It never echoes the command line — script
args/env may carry secrets and the repo has no redaction utility — and it
truncates oversized output to stay under GitHub's comment-size limit.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict

from ..brand import brand

# GitHub caps a comment at 65,536 characters; the state block and framing add a
# little on top, so the raw output is capped well below the limit. Head+tail is
# kept (with a marker) because a failure's cause is often at either end.
MAX_OUTPUT_CHARS = 30_000

_EMPTY_OUTPUT = "_(no output)_"


def _truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Cap ``text`` at ``limit`` chars, keeping the head and tail."""
    if len(text) <= limit:
        return text
    half = max(limit, 0) // 2
    removed = len(text) - 2 * half
    # Generic wording: the comment does not promise where the rest is kept.
    marker = f"\n… [{removed} characters omitted to fit the comment size limit] …\n"
    tail = text[len(text) - half :] if half else ""
    return text[:half] + marker + tail


def _code_fence(text: str) -> str:
    """A backtick fence longer than any run inside ``text`` (collision-proof)."""
    longest = max((len(match) for match in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


class ScriptStepReport(BaseModel):
    """One script execution's outcome, plus its canonical rendering.

    Attributes:
        step: Workflow step name that ran the command.
        ok: Whether the command exited successfully.
        exit_code: Process exit code, or ``None`` when it was killed by timeout.
        duration_seconds: Wall-clock execution time.
        output: Captured combined stdout/stderr (as-is).
    """

    step: str
    ok: bool
    exit_code: int | None = None
    duration_seconds: float = 0.0
    output: str = ""
    # The commit the command ran on (issue #1327): the session branch checked
    # out for evidence, empty when it ran on the workflow ref.
    branch: str = ""
    head_sha: str = ""
    # The tree the command saw (issue #1344): "merge of <head> into <base>"
    # when the base was merged in, "branch head <sha>" otherwise.
    tested: str = ""

    # Frozen: a report describes one already-finished execution (functional-first
    # value object).
    model_config = ConfigDict(frozen=True)

    def render(self, *, output_limit: int = MAX_OUTPUT_CHARS) -> str:
        """Canonical Markdown body posted as the step's output comment.

        The banner carries the step name, exit code, and duration — never the
        command line. The command output is wrapped in a collision-proof fenced
        code block inside a collapsed ``<details>`` section, so trigger-like
        strings in the output stay inert and the thread stays scannable.
        ``output_limit`` caps the output (head and tail kept) so the caller can
        fit the whole comment under its size budget.
        """
        return "\n".join(
            [
                self._banner(),
                "",
                self._commit_line(),
                "<details>",
                "<summary>command output</summary>",
                "",
                self._output_block(output_limit),
                "",
                "</details>",
            ]
        )

    def _commit_line(self) -> str:
        """Which commit the command ran on (issue #1327).

        Always rendered, so a step that ran on the workflow ref says so
        explicitly (``branch: none``) instead of leaving the reader to guess.
        """
        branch = self.branch or "none"
        head = f"`{self.head_sha[:12]}`" if self.head_sha else "unknown"
        line = f"branch: `{branch}` · head: {head}"
        if self.tested:
            # Which tree the command saw (issue #1344): CI tests the PR merge
            # commit, so a run that tested the bare branch head must say so.
            line = f"{line} · {self.tested}"
        return line

    def _banner(self) -> str:
        status = "succeeded" if self.ok else "failed"
        parts = []
        if self.exit_code is not None:
            parts.append(f"exit code {self.exit_code}")
        parts.append(f"{self.duration_seconds:.1f}s")
        return (
            f"{brand().logo_mark()} **{self.step} command {status}** "
            f"({', '.join(parts)})"
        )

    def _output_block(self, limit: int = MAX_OUTPUT_CHARS) -> str:
        text = self.output if self.output.strip() else _EMPTY_OUTPUT
        fence = _code_fence(text)
        return f"{fence}\n{_truncate_output(text, limit)}\n{fence}"
