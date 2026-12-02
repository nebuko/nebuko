"""Post a script step's output comment in full, shrinking it only on GitHub's too-long rejection (issue #1528).

The output is posted at the usual cap (``MAX_OUTPUT_CHARS``). Only a 422 that
classifies as ``BODY_TOO_LONG`` shrinks it: when GitHub states its maximum, the
output limit is fitted in one step to that maximum; otherwise it is halved. The
output never drops below ``EVIDENCE_FLOOR_CHARS``. If even the floor is
rejected, the output goes in its own state-less comment (marker
``bot-command-<step>-evidence``) and the workflow-state comment is posted last,
as the only comment carrying the continue token and the state.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional

from nebuko.adapters.base import PostedComment
from nebuko.adapters.github import PublishError
from nebuko.engine.lib.github_client import ApiErrorKind, reported_body_limit
from ....config.sub_domains.script_step_report.script_step_report import MAX_OUTPUT_CHARS
from ...workflow_state import WorkflowState
from .to_git_comment import script_evidence_marker, wrap_script_comment

#: Smallest output kept when GitHub rejects the body; below it the output moves
#: to its own comment.
EVIDENCE_FLOOR_CHARS = 8_000

# Headroom under GitHub's reported maximum, so an exact fit is not rejected by a
# few characters of drift in the note or the omitted-characters marker.
_FIT_MARGIN_CHARS = 64

# ``(output_limit, evidence_note) -> report body``; the note is ``None`` unless
# the output was cut.
ReportFor = Callable[[int, Optional[str]], str]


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
        fitted = self._post_fitted(
            lambda limit, note: wrap_script_comment(step, state, report_for(limit, note)),
            total_chars,
        )
        if fitted is not None:
            posted, limit = fitted
            kept = min(limit, total_chars)
            return ScriptPostOutcome(
                comment_id=str(posted.comment_id),
                kept_chars=kept,
                total_chars=total_chars,
                evidence_truncated=kept < total_chars,
                separate_evidence=False,
            )
        return self._post_separately(step, state, report_for, total_chars)

    def _post_separately(
        self,
        step: str,
        state: WorkflowState,
        report_for: ReportFor,
        total_chars: int,
    ) -> ScriptPostOutcome:
        """Output in its own comment first, then the short state comment last."""
        evidence = self._post_fitted(
            lambda limit, note: f"{script_evidence_marker(step)}\n{report_for(limit, note)}",
            total_chars,
        )
        if evidence is not None:
            evidence_posted, limit = evidence
            kept = min(limit, total_chars)
            pointer = (
                f"The output of `{step}` did not fit beside the workflow state, "
                "so it is posted in its own comment above."
            )
            locator = str(evidence_posted.comment_id)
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

    def _post_fitted(
        self,
        render: Callable[[int, Optional[str]], str],
        total_chars: int,
    ) -> Optional[tuple[PostedComment, int]]:
        """Post ``render`` at the largest output limit GitHub accepts.

        Returns ``None`` when the floor itself is rejected as too long. Any other
        rejection is re-raised unchanged.
        """
        limit = MAX_OUTPUT_CHARS
        while True:
            body = render(limit, _evidence_note(min(limit, total_chars), total_chars))
            try:
                return self._post(body), limit
            except PublishError as exc:
                if getattr(exc, "error_kind", None) != ApiErrorKind.BODY_TOO_LONG:
                    raise
                if limit <= self._floor:
                    return None
                limit = self._next_limit(exc, body, limit, total_chars)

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
