"""Collect the live status of every ref tracked in the epic dashboard.

Usage: ``python -m nebuko.engine.lib.epic.collect [--epic N] [--repo owner/repo]``.
Prints a JSON document; the PO reasons over it, so it never invents evidence.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Optional

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.state import EpicTask
from nebuko.engine.lib.epic.target import add_target_args, resolve_target
from nebuko.engine.lib.github_client import get_issue

_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")
_PROPOSAL_SUFFIX = "(proposal)"


def _ref_status(task: EpicTask, transport: Any = None) -> dict:
    row = {"id": task.id, "ref": task.ref, "tracked": task.state}
    if task.ref.strip().endswith(_PROPOSAL_SUFFIX):
        # Text proposals (other-repo tasks) are never created, so there is nothing to read.
        row.update(kind="proposal", status="not_tracked")
        return row
    match = _REF_RE.match(task.ref.strip())
    if match is None:
        row.update(kind="unknown", status="invalid_ref")
        return row
    repo, number = match.group(1), int(match.group(2))
    issue = get_issue(repo, number, transport=transport)
    if issue is None:
        row.update(kind="unknown", status="unavailable")
        return row
    if issue.get("pull_request"):
        # The issues endpoint marks PRs with ``pull_request``; ``merged_at`` tells
        # a merged PR apart from one that was only closed.
        merged = bool((issue.get("pull_request") or {}).get("merged_at"))
        row.update(kind="pr", status="merged" if merged else issue.get("state", "unknown"))
    else:
        row.update(kind="issue", status=issue.get("state", "unknown"))
    return row


def collect_status(repo: str, number: int, *, transport: Any = None) -> dict:
    """Return ``{"epic": ..., "refs": [...]}`` for the epic's dashboard rows."""
    epic = get_issue(repo, number, transport=transport)
    if epic is None:
        raise LookupError(f"could not read epic {repo}#{number}")
    state = region.extract(epic.get("body") or "")
    tasks = state.tasks if state is not None else []
    return {
        "epic": f"{repo}#{number}",
        "refs": [_ref_status(task, transport) for task in tasks],
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_target_args(parser)
    args = parser.parse_args(argv)
    try:
        repo, number = resolve_target(args)
        status = collect_status(repo, number)
    except (ValueError, LookupError) as exc:
        print(f"epic collect: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(status, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
