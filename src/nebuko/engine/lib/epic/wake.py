"""Wake the epic whose dashboard tracks a merged PR, engine-side (#1585, R3).

Usage: ``python -m nebuko.engine.lib.epic.wake --pr N [--repo owner/repo] [--reason merged]``.

Run by ``.github/workflows/nebuko-epic-merge-wake.yaml`` on ``pull_request.closed``
with ``merged == true``. It reads the merged PR, finds the open epic dashboard
whose tasks track that PR (directly, or through the issue the PR closes), and
posts one ``repository_dispatch`` of type ``nebuko-run`` with ``wake: "epic"`` —
the same payload the epic safety net sends. The dispatched epic run then starts
the dependent task, whose dependency is now merged.

Nothing here is human-facing: no comment, no ``/nebuko`` command. A PR no epic
tracks wakes nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Optional

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.target import EpicRef
from nebuko.engine.lib.github_client import ApiCallResult, GitHubTransport, get_issue, list_issues

EVENT_TYPE = "nebuko-run"
#: The command the dispatched run consumes (identical to the safety net's).
WAKE_PROMPT = "/nebuko run workflow --name epic"
#: Default ``wake_reason``; the reusable workflow treats it as diagnostic only.
DEFAULT_REASON = "merged"
PAGE_SIZE = 100
MAX_PAGES = 20

_CLOSING_RE = re.compile(
    r"\b(?:closes|fixes|resolves):?\s+(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(\d+)\b",
    re.IGNORECASE,
)


class WakeError(RuntimeError):
    """The wake dispatch could not be posted."""


def _ref(repo: str, number: int) -> str:
    return f"{repo}#{int(number)}"


def closed_refs(repo: str, pr_number: int, *, transport: Any = None) -> list[str]:
    """The refs a PR releases when merged: itself, then the issues it closes.

    Dashboard rows keep the task issue's ref: ``sync`` may set a row's state and
    evidence but never its ``ref`` (``SetOp`` has no ``ref`` field), so a task
    row names the issue, not the child PR. The PR's ``Closes #N`` line is what
    ties the two together.
    """
    refs = [_ref(repo, pr_number)]
    pr = get_issue(repo, pr_number, transport=transport)
    for match in _CLOSING_RE.finditer((pr or {}).get("body") or ""):
        closing_repo = match.group(1) or repo
        if closing_repo.lower() == repo.lower():
            refs.append(_ref(repo, int(match.group(2))))
    return refs


def _tracked_refs(issue: dict) -> list[str]:
    """The task refs of an epic issue's dashboard, or an empty list when it has none."""
    try:
        state = region.extract(issue.get("body") or "")
    except ValueError:
        return []
    return [task.ref.strip() for task in state.tasks] if state is not None else []


def find_epic_for_ref(repo: str, ref: str, *, transport: Any = None) -> Optional[EpicRef]:
    """The open epic whose dashboard tracks ``ref``, or None.

    ``ref`` is ``owner/repo#N``; the epic must live in ``repo`` and the scan is
    bounded to the first :data:`MAX_PAGES` pages of open issues. Epics are
    compared case-insensitively and returned in issue-number order, so the
    answer is deterministic when two dashboards track the same PR.
    """
    target = ref.strip().lower()
    found: list[EpicRef] = []
    for page in range(1, MAX_PAGES + 1):
        issues = list_issues(repo, state="open", page=page, transport=transport)
        if issues is None:
            break
        for issue in issues:
            if "pull_request" in issue:
                continue
            if target not in {tracked.lower() for tracked in _tracked_refs(issue)}:
                continue
            found.append(EpicRef(repo, int(issue.get("number") or 0)))
        if len(issues) < PAGE_SIZE:
            break
    return min(found, key=lambda epic: epic.number) if found else None


def wake_payload(epic: EpicRef, reason: str = DEFAULT_REASON) -> dict:
    """The ``client_payload`` of the epic wake dispatch (safety-net shape)."""
    return {
        "prompt_body": WAKE_PROMPT,
        "actor": epic.repo.split("/", 1)[0],
        "org_repo": epic.repo,
        "issue_number": epic.number,
        "wake": "epic",
        "wake_reason": reason,
    }


def post_dispatch(
    repo: str, event_type: str, payload: dict, *, transport: Any = None
) -> None:
    """Post one ``repository_dispatch``; raise :class:`WakeError` when it fails."""
    transport = transport or GitHubTransport()
    result: ApiCallResult = transport.call(
        ["api", "--method", "POST", f"/repos/{repo}/dispatches", "--input", "-"],
        mutative=True,
        input_data=json.dumps({"event_type": event_type, "client_payload": payload}),
    )
    if not result.ok:
        raise WakeError(result.detail or "could not post the wake dispatch")


def _parse(argv: Optional[list[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=None, help="owner/repo (default: GITHUB_REPOSITORY)")
    parser.add_argument("--pr", type=int, required=True, help="Number of the merged PR")
    parser.add_argument("--reason", default=DEFAULT_REASON, help="wake_reason, diagnostic only")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse(argv)
    repo = (args.repo or os.environ.get("REPO_NAME") or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if not repo:
        print("epic wake: no repo: pass --repo or set GITHUB_REPOSITORY", file=sys.stderr)
        return 1
    epic = None
    for ref in closed_refs(repo, args.pr):
        epic = find_epic_for_ref(repo, ref)
        if epic is not None:
            break
    if epic is None:
        print(f"epic wake: no open epic tracks {repo}#{args.pr}")
        return 0
    try:
        post_dispatch(repo, EVENT_TYPE, wake_payload(epic, args.reason))
    except WakeError as exc:
        print(f"epic wake: {exc}", file=sys.stderr)
        return 1
    print(f"epic wake: dispatched the epic run for {epic}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
