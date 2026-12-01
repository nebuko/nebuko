"""Engine-owned PR finalizer: open the PR and hand its metadata to the engine.

The ``git-pr-workflow`` skill used to make the agent open its own PR (issue
#1138). The engine now guarantees it after the agent phase: the deterministic
:func:`agent_script.features.ensure_pr.ensure_pr` flow already commits, pushes
and opens a PR idempotently — the finalizer wraps it and returns the PR's
metadata as data, which the engine persists into workflow state
(:class:`PullRequestInfo`).

The agent's own PR wins: ``ensure_pr`` looks the branch's PR up first and is a
no-op when one exists, so an agent that opened a PR itself keeps its branch
name, commit messages and PR body.

Like :class:`nebuko.engine.lib.git.git_session.GitSessionGuard`, the finalizer never
raises: a failure is returned as data and the caller turns it into a run
error — a session whose PR could not be opened must not look green.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

# Plain stdlib logger: ``openhands.sdk.get_logger`` is ``logging.getLogger`` plus
# ``propagate = True`` (the default), and importing it at module top dragged the
# whole SDK (~5s) onto the engine's pre-first-log path (issue #1266).
logger = logging.getLogger(__name__)


def branch_publish_note(
    branch: str, *, base: str = "", head: str = "HEAD", timeout: int = 120
) -> str:
    """Notice line for a branch with commits ahead of base and no open PR, else ``""``."""
    from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr

    return ensure_pr.unpublished_branch_note(branch, base=base, head=head, timeout=timeout)


@dataclass(frozen=True)
class PrFinalizeResult:
    """Outcome of one PR finalize pass.

    ``ok`` is the pass/fail verdict; ``skipped`` marks the benign case where
    there was nothing to finalize (``ok`` is then True and ``detail`` explains
    why); ``detail`` is actionable prose; ``pr_url`` is the opened or found
    PR, empty when none was opened.
    """

    ok: bool
    skipped: bool = False
    detail: str = ""
    pr_url: str = ""


class PrFinalizer:
    """Open the session's PR through the deterministic fallback flow.

    ``issue_title`` names the commit and the PR (``<title> (#N)``); when empty
    ``ensure_pr`` looks it up on GitHub, then falls back to the branch name.
    ``interrupted`` marks a gracefully timed-out run in the commit and PR body.
    ``issue_number``, ``repo`` and ``issue_repo`` come from the engine's trigger
    so the PR links its issue without relying on ``TARGET_NUMBER``.
    """

    def __init__(
        self,
        issue_title: str = "",
        *,
        interrupted: bool = False,
        issue_number: int | None = None,
        repo: str = "",
        issue_repo: str = "",
        session_base: str = "",
    ) -> None:
        self.issue_title = issue_title
        self.interrupted = interrupted
        self.issue_number = issue_number
        self.repo = repo
        self.issue_repo = issue_repo
        self.session_base = session_base

    # @stub-protected
    def finalize(self) -> PrFinalizeResult:
        """Run the deterministic PR flow and return its outcome as data.

        Returns:
            ``ok=True`` with ``pr_url`` when a PR is open for the branch, a
            benign skip when there was nothing to finalize (no remote,
            detached HEAD, workflow-only delta), and ``ok=False`` with
            actionable detail when the PR could not be opened.
        """
        # Imported lazily: the frozen runtime modules are importable only once
        # the lib modules are ordinary package members.

        from nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr import ensure_pr

        try:
            result = ensure_pr(
                dry_run=False,
                issue_title=self.issue_title,
                interrupted=self.interrupted,
                issue_number=self.issue_number,
                repo=self.repo,
                issue_repo=self.issue_repo,
                session_base=self.session_base,
            )
        except Exception as exc:  # noqa: BLE001 - never crash the host
            logger.error("pr finalize: ensure_pr crashed: %s", exc)
            return PrFinalizeResult(ok=False, detail=f"ensure_pr crashed: {exc}")

        if result.error:
            return PrFinalizeResult(ok=False, detail=result.message)
        if result.skipped:
            return PrFinalizeResult(ok=True, skipped=True, detail=result.message)
        if not result.pr_url:
            # A workflow-only delta publishes as a patch comment instead of a
            # PR (issue #1080): nothing to record, not a failure.
            return PrFinalizeResult(
                ok=True, skipped=True, detail=result.message or "no PR opened"
            )

        logger.info("pr finalize: %s", result.message or result.pr_url)
        return PrFinalizeResult(ok=True, detail=result.message, pr_url=result.pr_url)


def pr_number_from_url(pr_url: str) -> int | None:
    """The PR number out of a ``…/pull/<n>`` URL, or ``None``."""
    head, sep, tail = pr_url.rstrip("/").rpartition("/pull/")
    if not (sep and tail.isdigit()):
        return None
    return int(tail)
