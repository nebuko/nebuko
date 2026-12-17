"""Deterministic markdown rendering of an approved epic plan (epic artifacts).

The same plan always renders byte-identical output: no timestamps, plan order throughout.
``render_all`` writes ``plan.json`` and one ``tasks/<id>-<slug>.md`` per task.

CLI (plan JSON from a file or stdin)::

    python -m nebuko.engine.lib.epic.render_plan plan.json --out DIR [--repo owner/name] [--summary FILE]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from nebuko.engine.lib.epic.artifacts import slugify
from nebuko.engine.lib.epic.plan import EpicPlan, PlanInvalid, PlanTask, parse_plan

PLAN_FILE = "plan.json"
TASKS_DIR = "tasks"


def task_file_name(task: PlanTask) -> str:
    """``<id>-<slug>.md``: the task id keeps names unique and sortable, the slug stays readable."""
    return f"{task.id}-{slugify(task.title) or 'task'}.md"


def _cell(text: str) -> str:
    """Make ``text`` safe inside one markdown table cell."""
    return " ".join(text.split()).replace("|", "\\|")


def _task_section(task: PlanTask, level: int) -> str:
    hashes = "#" * level
    depends = ", ".join(task.depends_on) or "none"
    lines = [
        f"{hashes} {task.id} — {task.title}",
        "",
        f"- **Repo:** `{task.repo or 'not set'}`",
        f"- **Complexity:** {task.complexity}",
        f"- **Depends on:** {depends}",
        "",
        task.body.rstrip(),
    ]
    return "\n".join(lines) + "\n"


def render_task(task: PlanTask) -> str:
    """One task as a standalone markdown document."""
    return _task_section(task, 1)


def render_summary(plan: EpicPlan) -> str:
    """The whole plan in one markdown document: a task table, then every task."""
    lines = [
        "# Epic plan",
        "",
        "| ID | Title | Repo | Complexity | Depends on |",
        "|---|---|---|---|---|",
    ]
    for task, name in zip(plan.tasks, map(task_file_name, plan.tasks)):
        title = f"[{_cell(task.title)}]({TASKS_DIR}/{name})"
        depends = ", ".join(task.depends_on) or "none"
        lines.append(
            f"| {_cell(task.id)} | {title} | `{_cell(task.repo or 'not set')}` "
            f"| {task.complexity} | {_cell(depends)} |"
        )
    sections = [_task_section(task, 2) for task in plan.tasks]
    return "\n".join(lines) + "\n\n" + "\n".join(sections)


def render_all(plan: EpicPlan, out_dir: Path) -> list[Path]:
    """Write ``plan.json`` and ``tasks/*.md`` under ``out_dir``; stale task files are removed.

    Returns the written paths: ``plan.json`` first, then the tasks in plan order.

    Raises:
        ValueError: Two tasks would share a file name (their ids and titles collide).
    """
    names = [task_file_name(task) for task in plan.tasks]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"task files would collide: {', '.join(duplicates)}")

    out_dir = Path(out_dir)
    tasks_dir = out_dir / TASKS_DIR
    tasks_dir.mkdir(parents=True, exist_ok=True)

    plan_path = out_dir / PLAN_FILE
    payload = plan.model_dump(mode="json", exclude_none=True)
    plan_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    for stale in tasks_dir.glob("*.md"):
        if stale.name not in names:
            stale.unlink()

    written = [plan_path]
    for task, name in zip(plan.tasks, names):
        path = tasks_dir / name
        path.write_text(render_task(task), encoding="utf-8")
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render an epic plan JSON as markdown.")
    parser.add_argument("plan", nargs="?", default="-", help="plan JSON file (default: stdin)")
    parser.add_argument("--out", required=True, type=Path, help="directory for plan.json and tasks/")
    parser.add_argument("--repo", help="owner/name for tasks that omit repo")
    parser.add_argument("--summary", type=Path, help="also write the all-in-one markdown here")
    args = parser.parse_args(argv)

    raw = sys.stdin.read() if args.plan == "-" else Path(args.plan).read_text(encoding="utf-8")
    try:
        # Wrapped so the plan is validated exactly as the epic-plan gate validates it.
        plan = parse_plan(f"<epicPlan>{raw}</epicPlan>", default_repo=args.repo)
    except PlanInvalid as exc:
        print("\n".join(exc.errors), file=sys.stderr)
        return 1
    render_all(plan, args.out)
    if args.summary is not None:
        args.summary.write_text(render_summary(plan), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
