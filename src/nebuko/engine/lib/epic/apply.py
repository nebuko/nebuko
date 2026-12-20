"""Validate the PO's dashboard ops and write them into the epic dashboard.

Usage: ``python -m nebuko.engine.lib.epic.apply [--epic N] [--repo owner/repo]``.

The ops come from the ``dashboard_ops`` section of the ``sync`` step's comment.
A rejected list exits 1 (verdict ``rejected``), so the workflow routes back to
``sync`` with the errors in its context. Nothing is written unless every op applies.
"""

from __future__ import annotations

import argparse
import re
import sys
from typing import Any, Optional

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.ops import OpApplier, OpRejected, parse_ops
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.epic.target import add_target_args, resolve_target
from nebuko.engine.lib.github_client import fetch_issue_comments, get_issue, update_issue_body
from nebuko.engine.lib.replay import load_state_from_issue
from nebuko.engine.lib.thread_snapshot import join_answer_parts
from nebuko.engine.lib.workflow_state.step_output_record import StepOutputRecord

SYNC_STEP = "sync"
OPS_SECTION = "dashboard_ops"


class EpicWriteError(RuntimeError):
    """The epic body could not be written back."""


def extract_section(body: str, name: str) -> Optional[str]:
    """Return the text of ``<!-- nebuko:section NAME -->`` in ``body``, or None."""
    pattern = (
        rf"<!-- nebuko:section {re.escape(name)} -->(.*?)<!-- /nebuko:section -->"
    )
    match = re.search(pattern, body or "", re.S)
    return match.group(1).strip() if match else None


def read_sync_ops(repo: str, number: int, *, transport: Any = None) -> str:
    """Fetch the ``dashboard_ops`` text from the comment of the ``sync`` step."""
    state = load_state_from_issue(number, repo, transport=transport)
    context = state.current_context if state is not None else {}
    record = StepOutputRecord.index(context).get(SYNC_STEP)
    if record is None or not record.comment_id:
        raise LookupError(f"no {SYNC_STEP} output is recorded on epic {repo}#{number}")
    thread = fetch_issue_comments(repo, number, transport=transport)
    if not thread.ok:
        raise LookupError(f"could not read the comment thread of {repo}#{number}")
    joined = join_answer_parts(thread.comments, str(record.comment_id))
    if joined is None:
        raise LookupError(f"could not read the {SYNC_STEP} comment {record.comment_id}")
    section = extract_section(joined[0], OPS_SECTION)
    if section is None:
        raise LookupError(f"the {SYNC_STEP} comment has no {OPS_SECTION} section")
    return section


def apply_to_epic(repo: str, number: int, ops_text: str, *, transport: Any = None) -> list:
    """Validate ``ops_text`` and write the result. Returns the applied ops.

    Raises OpRejected before any write when a rule fails.
    """
    ops = parse_ops(ops_text)
    # Read the body again right before writing: humans may have edited it since
    # the sync step ran, and the new region must be built from that text.
    epic = get_issue(repo, number, transport=transport)
    if epic is None:
        raise EpicWriteError(f"could not read epic {repo}#{number}")
    body = epic.get("body") or ""
    state = region.extract(body) or EpicState()
    updated = OpApplier().apply(state, ops)
    if not update_issue_body(
        repo, number, region.replace(body, updated), transport=transport
    ):
        raise EpicWriteError(f"could not write the dashboard to epic {repo}#{number}")
    return ops


def _summary(ops: list) -> str:
    lines = [f"Applied {len(ops)} dashboard op(s):"]
    for op in ops:
        details = op.model_dump(exclude={"op", "id"}, exclude_none=True)
        suffix = f" {details}" if details else ""
        lines.append(f"- {op.op} {op.id}{suffix}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_target_args(parser)
    args = parser.parse_args(argv)
    try:
        repo, number = resolve_target(args)
        ops_text = read_sync_ops(repo, number)
        ops = apply_to_epic(repo, number, ops_text)
    except OpRejected as exc:
        print("epic apply rejected:", file=sys.stderr)
        for error in exc.errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    except (ValueError, LookupError, EpicWriteError) as exc:
        print(f"epic apply: {exc}", file=sys.stderr)
        return 1
    print(_summary(ops))
    return 0


if __name__ == "__main__":
    sys.exit(main())
