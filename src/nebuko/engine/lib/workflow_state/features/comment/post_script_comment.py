"""Post a script step's output as one or more comments, shrinking only on GitHub's too-long rejection.

The output is chunked at ``MAX_OUTPUT_CHARS`` per comment when it does not fit
in one: part 1 rides in the workflow-state comment (``wrap_script_comment``,
so the state stays on the first message), and the continuation parts are
state-less comments carrying the evidence marker
(``bot-command-<step>-evidence``) and a ``*(Part k/N)*`` header, so the
existing ledger grouping recognises them (issue #1595).

Only a 422 that classifies as ``BODY_TOO_LONG`` shrinks the bodies: when GitHub
states its maximum, the per-comment output limit is fitted in one step to that
maximum; otherwise it is halved. If even the floor cannot hold part 1 beside the
state, the output goes in its own state-less comment(s) and the workflow-state
comment is posted last, as the only comment carrying the continue token and the
state.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional

from nebuko.adapters.base import PostedComment
from nebuko.adapters.github import PublishError
from nebuko.engine.lib.github_client import ApiErrorKind, reported_body_limit
from ....config.sub_domains.script_step_report.script_step_report import (
    MAX_OUTPUT_CHARS,
    omitted_chars,
)
from ...workflow_state import WorkflowState
from .to_git_comment import script_evidence_marker, wrap_script_comment

#: Smallest per-comment output kept when GitHub rejects the body; below it the
#: output moves to its own comment(s).
EVIDENCE_FLOOR_CHARS = 8_000

# Headroom under GitHub's reported maximum, so an exact fit is not rejected by a
# few characters of drift in the note or the omitted-characters marker.
_FIT_MARGIN_CHARS = 64

# Room a continuation part spends on its own framing (evidence marker, part
# header, details section and fence), so its output budget leaves the body
# within the per-comment limit.
_CONTINUATION_OVERHEAD_CHARS = 256

# ``(output_limit, evidence_note) -> ordered comment bodies``; the note is
# ``None`` unless output was dropped.
ReportFor = Callable[[int, Optional[str]], list[str]]


class StatePublishError(PublishError):
    """The workflow-state comment could not be posted; the run stops before the next step."""


@dataclass(frozen=True)
class ScriptPostOutcome:
    """Where a script step's output landed and whether it was cut."""

    comment_id: str
    kept_chars: int
    total_chars: int
    evidence_truncated: bool
    separate_evidence: bool


def _evidence_note(kept: int, total: int) -> Optional[str]:
    if kept >= total:
        return None
    return f"evidence truncated: {kept} of {total} characters kept"


class ScriptCommentPoster:
    """Post a script output comment, fitting its output to what GitHub accepts.

    ``post`` is the transport: it raises :class:`PublishError` (with
    ``error_kind``) when GitHub rejects a body.
    """

    def __init__(
        self,
        post: Callable[[str], PostedComment],
        floor: int = EVIDENCE_FLOOR_CHARS,
    ) -> None:
        self._post = post
        self._floor = floor

    def post(
        self,
        step: str,
        state: WorkflowState,
        report_for: ReportFor,
        total_chars: int,
    ) -> ScriptPostOutcome:
        """Post the step's output with its state; the state block is never cut."""
        limit = MAX_OUTPUT_CHARS
        while True:
            parts = self._render_parts(report_for, limit, total_chars)
            if len(parts) > 1:
                return self._post_parts(step, state, report_for, total_chars)
            body = wrap_script_comment(step, state, parts[0])
            try:
                posted = self._post(body)
            except PublishError as exc:
                if getattr(exc, "error_kind", None) != ApiErrorKind.BODY_TOO_LONG:
                    raise
                if limit <= self._floor:
                    return self._post_separately(step, state, report_for, total_chars)
                limit = self._next_limit(exc, body, limit, total_chars)
                continue
            return self._outcome(posted, parts, total_chars, separate_evidence=False)

    def _post_parts(
        self,
        step: str,
        state: WorkflowState,
        report_for: ReportFor,
        total_chars: int,
    ) -> ScriptPostOutcome:
        """Part 1 rides in the state comment; the continuations follow it, state-less."""
        limit = MAX_OUTPUT_CHARS
        while True:
            part_limit = max(1, limit - _CONTINUATION_OVERHEAD_CHARS)
            parts = self._render_parts(report_for, part_limit, total_chars)
            body = wrap_script_comment(step, state, parts[0])
            try:
                first = self._post(body)
            except PublishError as exc:
                if getattr(exc, "error_kind", None) != ApiErrorKind.BODY_TOO_LONG:
                    raise
                if limit <= self._floor:
                    return self._post_separately(step, state, report_for, total_chars)
                limit = self._next_limit(exc, body, limit, total_chars)
                continue
            self._post_continuations(step, parts[1:])
            return self._outcome(first, parts, total_chars, separate_evidence=True)

    def _post_continuations(self, step: str, parts: list[str]) -> None:
        for part in parts:
            self._post(f"{script_evidence_marker(step)}\n{part}")

    def _post_separately(
        self,
        step: str,
        state: WorkflowState,
        report_for: ReportFor,
        total_chars: int,
    ) -> ScriptPostOutcome:
        """Output in its own comment(s) first, then the short state comment last."""
        limit = MAX_OUTPUT_CHARS
        evidence: Optional[PostedComment] = None
        parts: list[str] = []
        while True:
            part_limit = max(1, limit - _CONTINUATION_OVERHEAD_CHARS)
            parts = self._render_parts(report_for, part_limit, total_chars)
            body = f"{script_evidence_marker(step)}\n{parts[0]}"
            try:
                evidence = self._post(body)
                break
            except PublishError as exc:
                if getattr(exc, "error_kind", None) != ApiErrorKind.BODY_TOO_LONG:
                    raise
                if limit <= self._floor:
                    break
                limit = self._next_limit(exc, body, limit, total_chars)
        if evidence is not None:
            self._post_continuations(step, parts[1:])
            kept = total_chars - omitted_chars(parts)
            pointer = (
                f"The output of `{step}` did not fit beside the workflow state, "
                "so it is posted in its own comment above."
            )
            locator = str(evidence.comment_id)
        else:
            kept = 0
            pointer = (
                f"The output of `{step}` could not be posted: GitHub rejected it "
                f"at the smallest size kept ({self._floor} characters). "
                "The step result is kept in the workflow state above."
            )
            locator = None
        try:
            state_posted = self._post(wrap_script_comment(step, state, pointer))
        except PublishError as exc:
            raise StatePublishError(
                f"step {step}: its workflow state comment could not be posted "
                f"({exc}); the run stops so no next step starts without its state",
                getattr(exc, "error_kind", None),
            ) from exc
        return ScriptPostOutcome(
            comment_id=locator or str(state_posted.comment_id),
            kept_chars=kept,
            total_chars=total_chars,
            evidence_truncated=evidence is None or kept < total_chars,
            separate_evidence=True,
        )

    def _outcome(
        self,
        posted: PostedComment,
        parts: list[str],
        total_chars: int,
        *,
        separate_evidence: bool,
    ) -> ScriptPostOutcome:
        kept = total_chars - omitted_chars(parts)
        return ScriptPostOutcome(
            comment_id=str(posted.comment_id),
            kept_chars=kept,
            total_chars=total_chars,
            evidence_truncated=kept < total_chars,
            separate_evidence=separate_evidence,
        )

    def _render_parts(
        self, report_for: ReportFor, limit: int, total_chars: int
    ) -> list[str]:
        """The bodies at ``limit``, with the truncation note when output was dropped.

        The note is added only when the parts really report omitted characters
        (the ``MAX_OUTPUT_PARTS`` fold), not merely because the output is spread
        over several comments.
        """
        parts = report_for(limit, None)
        omitted = omitted_chars(parts)
        if omitted:
            note = _evidence_note(total_chars - omitted, total_chars)
            if note:
                parts = report_for(limit, note)
        return parts

    def _next_limit(
        self, exc: PublishError, body: str, limit: int, total_chars: int
    ) -> int:
        """The next output limit: fitted to GitHub's stated maximum, else halved.

        The result is strictly below ``limit`` and never below the floor, so every
        retry makes progress and the loop ends.
        """
        maximum = reported_body_limit(str(exc))
        if maximum is None:
            candidate = limit // 2
        else:
            overhead = len(body) - min(limit, total_chars)
            candidate = maximum - _FIT_MARGIN_CHARS - overhead
        return max(min(candidate, limit - 1), self._floor)
