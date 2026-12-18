"""Create one child issue per project-repo task of the approved ``<epicPlan>``.

Usage: ``python -m nebuko.engine.lib.epic.create_issues [--epic N] [--repo owner/repo]``.

Prints text proposals for tasks outside the project repo, then the JSON map
``{task id: "owner/repo#N" or null}`` as the last line. Re-running with the
same plan creates nothing new: tasks already found by marker are skipped. A
plan that fails validation exits 1 before any issue is created.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, NamedTuple, Optional

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.issues import ScanError, build_body, find_existing, neutralise
from nebuko.engine.lib.epic.plan import PlanInvalid, PlanTask, parse_plan, plan_digest, topo_order
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.epic.target import add_target_args, resolve_target
from nebuko.engine.lib.github_client import create_issue, fetch_issue_comments, get_issue
from nebuko.engine.lib.prepare_comment import ANSWER_CONTINUATION_TOKEN
from nebuko.engine.lib.replay import load_state_from_issue
from nebuko.engine.lib.workflow_state.step_output_record import StepOutputRecord

PLAN_STEP = "plan"
# The splitter's ``*(Part i/N)*`` header that opens every part of a long comment.
PART_HEADER_PATTERN = re.compile(r"\*\(Part (\d+)/(\d+)\)\*\n\n")


class IssueWriteError(RuntimeError):
    """A child issue could not be created."""


class RecordedPlan(NamedTuple):
    """The plan text and the login of the account that posted the ``plan`` comment."""

    text: str
    author: str


def _part(body: str) -> tuple[int, int, str]:
    """``(index, total, text)`` of one comment; a single-part comment is ``(1, 1, body)``."""
    match = PART_HEADER_PATTERN.search(body)
    if match is None:
        return 1, 1, body
    return int(match.group(1)), int(match.group(2)), body[match.end():]


def read_plan(repo: str, number: int, *, transport: Any = None) -> RecordedPlan:
    """Return the plan text of the recorded ``plan`` output, joining its split parts.

    Only comments by the same author as the first part, carrying the continuation
    token, in order ``Part 2/N`` .. ``Part N/N``, are read. Anything else in the
    thread (human or third-party comments) is ignored.
    """
    state = load_state_from_issue(number, repo, transport=transport)
    context = state.current_context if state is not None else {}
    record = StepOutputRecord.index(context).get(PLAN_STEP)
    if record is None or not record.comment_id:
        raise LookupError(f"no {PLAN_STEP} output is recorded on epic {repo}#{number}")

    thread = fetch_issue_comments(repo, number, transport=transport)
    if not thread.ok:
        raise LookupError(f"could not read the comment thread of {repo}#{number}")
    comments = list(thread.comments)
    start = next(
        (i for i, c in enumerate(comments) if str(c.get("id")) == str(record.comment_id)), None
    )
    if start is None:
        raise LookupError(f"the {PLAN_STEP} comment {record.comment_id} is not in the thread")

    first = comments[start]
    index, total, text = _part(first.get("body") or "")
    if index != 1:
        raise LookupError(f"the recorded {PLAN_STEP} comment is part {index}/{total}, not part 1")
    author = str((first.get("user") or {}).get("login") or "")
    chunks = [text]
    position = start + 1
    for expected in range(2, total + 1):
        match_at = next(
            (
                i
                for i in range(position, len(comments))
                if (comments[i].get("user") or {}).get("login") == author
                and ANSWER_CONTINUATION_TOKEN in (comments[i].get("body") or "")
                and _part(comments[i].get("body") or "")[:2] == (expected, total)
            ),
            None,
        )
        if match_at is None:
            raise LookupError(f"the {PLAN_STEP} output is missing part {expected}/{total}")
        chunks.append(_part(comments[match_at].get("body") or "")[2])
        position = match_at + 1
    return RecordedPlan("".join(chunks), author)


def _dep_label(dep: str, refs: dict[str, Optional[str]], by_id: dict[str, PlanTask]) -> str:
    """The dependency as written in a child body: its issue ref, or a note if it is not created."""
    ref = refs.get(dep)
    if ref is not None:
        return ref
    return f"{dep} ({by_id[dep].repo}, proposal, not created)"


def recorded_state(repo: str, number: int, *, transport: Any = None) -> Optional[EpicState]:
    """The dashboard state of the epic, or None when the epic has none yet."""
    epic = get_issue(repo, number, transport=transport)
    if epic is None:
        raise LookupError(f"could not read epic {repo}#{number}")
    return region.extract(epic.get("body") or "")


def run(
    repo: str,
    number: int,
    *,
    docs: Optional[EpicDocLinks] = None,
    transport: Any = None,
) -> tuple[dict[str, Optional[str]], list[PlanTask]]:
    """Create the missing project-repo issues. Returns ``(refs, proposals)``.

    ``docs`` (the epic's recorded document links) is written into each new issue body;
    ``None`` leaves the bodies as they were before epic docs existed.

    Raises :class:`PlanInvalid` before any write when the plan is invalid, and
    :class:`ScanError` or :class:`IssueWriteError` when GitHub cannot be read or
    written.
    """
    recorded = read_plan(repo, number, transport=transport)
    # Printed before parsing so a refused plan still carries its digest (#1559).
    digest = plan_digest(recorded.text)
    if digest is not None:
        print(f"plan digest: {digest}", file=sys.stderr)
    plan = parse_plan(recorded.text, epic=number, default_repo=repo)
    existing = find_existing(repo, number, author=recorded.author, transport=transport)

    by_id = {task.id: task for task in plan.tasks}
    refs: dict[str, Optional[str]] = {}
    proposals: list[PlanTask] = []
    for task in topo_order(plan):
        if task.repo.lower() != repo.lower():
            refs[task.id] = None
            proposals.append(task)
            continue
        if task.id in existing:
            refs[task.id] = existing[task.id]
            continue
        dep_refs = [_dep_label(dep, refs, by_id) for dep in task.depends_on]
        created = create_issue(
            repo,
            neutralise(task.title),
            build_body(task, repo, number, dep_refs, docs),
            transport=transport,
        )
        if created is None or created.get("number") is None:
            raise IssueWriteError(f"could not create the issue for task {task.id}")
        refs[task.id] = f"{repo}#{created['number']}"
    return refs, proposals


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_target_args(parser)
    args = parser.parse_args(argv)
    try:
        repo, number = resolve_target(args)
        state = recorded_state(repo, number)
        # Fail closed: a failed docs publish must not create issues without their docs (#1616).
        if state is not None and state.docs_error:
            raise LookupError(state.docs_error)
        refs, proposals = run(repo, number, docs=state.docs if state is not None else None)
    except PlanInvalid as exc:
        print("epic create_issues: the plan is invalid; nothing was created:", file=sys.stderr)
        for error in exc.errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    except (ValueError, LookupError, ScanError, IssueWriteError) as exc:
        print(f"epic create_issues: {exc}", file=sys.stderr)
        return 1
    for task in proposals:
        title = neutralise(task.title)
        print(f"Proposal, not created (repo {task.repo} is outside the project repo): {task.id} {title}")
    print(json.dumps(refs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
