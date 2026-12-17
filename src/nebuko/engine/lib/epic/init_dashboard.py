"""Write the dashboard rows of the approved ``<epicPlan>`` into the epic body.

Usage: ``python -m nebuko.engine.lib.epic.init_dashboard [--epic N] [--repo owner/repo]``.

Run after ``create_issues``. Adds one ``todo`` row per plan task that has no row yet:
project-repo tasks point at the issue created for them, other-repo tasks are marked
as text proposals. Rows already in the dashboard are left alone, so a re-run writes
nothing. A project-repo task without a created issue exits 1 before any write.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Optional

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.apply import EpicWriteError, apply_to_epic
from nebuko.engine.lib.epic.artifacts import EpicDocLinks, PublishedDocs
from nebuko.engine.lib.epic.create_issues import read_plan
from nebuko.engine.lib.epic.issues import ScanError, find_existing, neutralise
from nebuko.engine.lib.epic.ops import AddOp, OpRejected
from nebuko.engine.lib.epic.plan import PlanInvalid, parse_plan, plan_digest, topo_order
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.epic.target import add_target_args, resolve_target
from nebuko.engine.lib.github_client import get_issue, update_issue_body


def _record_docs(
    repo: str,
    number: int,
    docs: EpicDocLinks,
    docs_pr: Optional[int],
    *,
    transport: Any = None,
) -> None:
    """Store the epic docs links and PR on the dashboard, unless they are already there."""
    epic = get_issue(repo, number, transport=transport)
    if epic is None:
        raise ScanError(f"could not read epic {repo}#{number}")
    body = epic.get("body") or ""
    state = region.extract(body) or EpicState()
    if state.docs == docs and state.docs_pr == docs_pr:
        return
    updated = state.model_copy(update={"docs": docs, "docs_pr": docs_pr})
    if not update_issue_body(repo, number, region.replace(body, updated), transport=transport):
        raise EpicWriteError(f"could not write the docs links to epic {repo}#{number}")


def run(
    repo: str,
    number: int,
    *,
    docs: Optional[EpicDocLinks] = None,
    docs_pr: Optional[int] = None,
    transport: Any = None,
) -> list[AddOp]:
    """Apply the missing rows and record the epic docs. Returns the row ops applied.

    ``docs`` and ``docs_pr`` (the ``publish_docs`` output) are stored on the dashboard
    even when no row is missing; ``None`` leaves what is stored unchanged.

    Raises :class:`PlanInvalid` or :class:`LookupError` before any write.
    """
    recorded = read_plan(repo, number, transport=transport)
    # Printed before parsing so a refused plan still carries its digest (#1559).
    digest = plan_digest(recorded.text)
    if digest is not None:
        print(f"plan digest: {digest}", file=sys.stderr)
    plan = parse_plan(recorded.text, epic=number, default_repo=repo)
    created = find_existing(repo, number, author=recorded.author, transport=transport)
    epic = get_issue(repo, number, transport=transport)
    if epic is None:
        raise ScanError(f"could not read epic {repo}#{number}")
    state = region.extract(epic.get("body") or "") or EpicState()
    known = {task.id for task in state.tasks} | set(state.dropped)

    pending = [task for task in topo_order(plan) if task.id not in known]
    missing = [
        task.id
        for task in pending
        if task.repo.lower() == repo.lower() and task.id not in created
    ]
    if missing:
        raise LookupError(
            f"no issue was created for task(s) {', '.join(missing)}; run create_issues first"
        )

    ops: list[AddOp] = []
    for task in pending:
        if task.repo.lower() == repo.lower():
            ref = created[task.id]
            next_step = None
        else:
            ref = f"{task.repo} (proposal)"
            next_step = f"Text proposal, not created: repo {task.repo} is outside the project repo"
        ops.append(
            AddOp(
                op="add",
                id=task.id,
                ref=ref,
                title=neutralise(task.title),
                depends_on=list(task.depends_on),
                next=next_step,
            )
        )
    if ops:
        apply_to_epic(
            repo,
            number,
            json.dumps([op.model_dump(exclude_none=True) for op in ops]),
            transport=transport,
        )
    if docs is not None:
        _record_docs(repo, number, docs, docs_pr, transport=transport)
    return ops


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_target_args(parser)
    parser.add_argument(
        "--docs-json", default=None, help="the publish_docs run output, recorded on the dashboard"
    )
    args = parser.parse_args(argv)
    try:
        repo, number = resolve_target(args)
        published = PublishedDocs.model_validate_json(args.docs_json) if args.docs_json else None
        ops = run(
            repo,
            number,
            docs=published.links if published else None,
            docs_pr=published.pr if published else None,
        )
    except PlanInvalid as exc:
        print("epic init_dashboard: the plan is invalid; nothing was written:", file=sys.stderr)
        for error in exc.errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    except OpRejected as exc:
        print("epic init_dashboard rejected:", file=sys.stderr)
        for error in exc.errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    except (ValueError, LookupError, ScanError, EpicWriteError) as exc:
        print(f"epic init_dashboard: {exc}", file=sys.stderr)
        return 1
    if not ops:
        print("Dashboard already has a row for every plan task; nothing written.")
    else:
        print(f"Added {len(ops)} dashboard row(s): {', '.join(op.id for op in ops)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
