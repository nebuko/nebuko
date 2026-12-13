"""Script-step outcome report entity (issue #885).

A deterministic ``script`` step's output *is* the comment it posts (ADR-0013),
exactly like an agent step's. This value object renders that comment body from
one execution's captured result: a succeeded/failed banner plus a collapsed,
fenced copy of the command output. It never echoes the command line — script
args/env may carry secrets and the repo has no redaction utility. Output that
does not fit one comment is chunked across up to ``MAX_OUTPUT_PARTS`` comments
(issue #1595); each part still truncates head+tail when it alone is oversized.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict

from ..brand import brand

# The per-comment output budget. It is not a GitHub limit: an output that does
# not fit is posted in more comments (``render_parts``), and the whole set
# shrinks only when GitHub rejects a body as too long (``ScriptCommentPoster``).
# A single part still truncates head+tail (with a marker) because a failure's
# cause is often at either end.
MAX_OUTPUT_CHARS = 30_000

#: Total comments one script step's output may span (the state-bearing part
#: included). Beyond it the tail is folded into the last part with a marker.
MAX_OUTPUT_PARTS = 4

_EMPTY_OUTPUT = "_(no output)_"

_OMITTED_CHARS_RE = re.compile(r"\[(\d+) characters omitted")


def omitted_chars(bodies: Iterable[str]) -> int:
    """Characters the rendered bodies report as omitted (0 when nothing was cut)."""
    return sum(int(match) for body in bodies for match in _OMITTED_CHARS_RE.findall(body))


def _truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Cap ``text`` at exactly ``limit`` chars (head and tail), or keep it whole."""
    if len(text) <= limit:
        return text
    limit = max(limit, 0)
    head = (limit + 1) // 2
    tail = limit - head
    removed = len(text) - limit
    # Generic wording: the comment does not promise where the rest is kept.
    marker = f"\n… [{removed} characters omitted to fit the comment size limit] …\n"
    tail_text = text[len(text) - tail :] if tail else ""
    return text[:head] + marker + tail_text


def _code_fence(text: str) -> str:
    """A backtick fence longer than any run inside ``text`` (collision-proof)."""
    longest = max((len(match) for match in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


#: Room reserved for the omitted-characters marker when the last part is filled.
_FOLD_MARKER_RESERVE = 120


def _chunk_output(text: str, limit: int, max_parts: int) -> list[str]:
    """Split ``text`` into at most ``max_parts`` chunks of ``limit`` chars each.

    Chunks break on a line boundary when one is available, so a diff never
    loses a line's denotation. Output past the last part's budget is folded
    into the last chunk with an omitted-characters marker (head kept).
    """
    if limit <= 0:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining and len(chunks) < max_parts:
        if len(remaining) <= limit:
            chunks.append(remaining)
            remaining = ""
            break
        if len(chunks) == max_parts - 1:
            room = max(1, limit - _FOLD_MARKER_RESERVE)
            kept = remaining[:room]
            break_at = kept.rfind("\n")
            if break_at > 0:
                kept = kept[: break_at + 1]
            chunks.append(kept)
            remaining = remaining[len(kept) :]
            break
        cut = remaining.rfind("\n", 0, limit) + 1
        if cut < limit // 2:
            # No usable line boundary near the budget (a long single line): hard cut.
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        omitted = len(remaining)
        chunks[-1] = (
            f"{chunks[-1]}\n"
            f"… [{omitted} characters omitted to fit the comment size limit] …"
        )
    return chunks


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

    def render_parts(
        self,
        *,
        output_limit: int = MAX_OUTPUT_CHARS,
        evidence_note: str | None = None,
        max_parts: int = MAX_OUTPUT_PARTS,
    ) -> list[str]:
        """The comment bodies this report is posted as, in order.

        An output that fits ``output_limit`` is posted as the single ``render``
        body (the fast path is byte-identical). A larger one is chunked, one
        self-contained body per comment: part 1 keeps the banner and commit
        line, every part carries a ``*(Part k/N)*`` header and its own fenced
        block, and output past ``max_parts`` is folded into the last part with
        a marker rather than dropped silently. The first part rides in the
        workflow-state comment; the continuation parts are posted state-less
        with the evidence marker (``post_script_comment``).
        """
        if len(self.output) <= output_limit:
            return [self.render(output_limit=output_limit, evidence_note=evidence_note)]
        chunks = _chunk_output(self.output, output_limit, max(max_parts, 1))
        total = len(chunks)
        bodies: list[str] = []
        for index, chunk in enumerate(chunks, start=1):
            header = f"*(Part {index}/{total})*"
            section = "\n".join(
                [
                    "<details>",
                    "<summary>command output</summary>",
                    "",
                    self._fenced(chunk),
                    "",
                    "</details>",
                ]
            )
            if index == 1:
                note = [evidence_note, ""] if evidence_note else []
                bodies.append(
                    "\n".join(
                        note
                        + [self._banner(), "", self._commit_line(), "", header, "", section]
                    )
                )
            else:
                bodies.append("\n".join([header, "", section]))
        return bodies

    def render(
        self, *, output_limit: int = MAX_OUTPUT_CHARS, evidence_note: str | None = None
    ) -> str:
        """Canonical Markdown body posted as the step's output comment.

        The banner carries the step name, exit code, and duration — never the
        command line. The command output is wrapped in a collision-proof fenced
        code block inside a collapsed ``<details>`` section, so trigger-like
        strings in the output stay inert and the thread stays scannable.
        ``output_limit`` caps the output (head and tail kept). ``evidence_note``
        is the first line of the body when the output was cut, so a reader of
        the comment (the review step included) sees that the evidence is partial.
        """
        note = [evidence_note, ""] if evidence_note else []
        return "\n".join(
            note
            + [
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
        return self._fenced(_truncate_output(text, limit))

    @staticmethod
    def _fenced(text: str) -> str:
        fence = _code_fence(text)
        return f"{fence}\n{text}\n{fence}"
