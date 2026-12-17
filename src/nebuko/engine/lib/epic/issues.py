"""Child-issue bodies and the idempotency scan for the ``epic-plan`` workflow.

Every child issue carries a hidden marker naming its epic and task. The scan
finds issues the engine already created so a re-run never duplicates them.
"""

from __future__ import annotations

import os
import re
from typing import Any, Optional

from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.plan import PlanTask
from nebuko.engine.lib.epic.render_plan import task_file_name
from nebuko.engine.lib.github_client import get_issue, list_issues

PAGE_SIZE = 100
MAX_PAGES = 20
BOT_LOGIN_ENV = "GH_BOT_LOGIN"

MARKER_PATTERN = re.compile(
    r"<!-- nebuko:epic:(?P<repo>[^\s#]+)#(?P<epic>\d+) task:(?P<task>\S+) -->"
)


class ScanError(RuntimeError):
    """The existing-issue scan could not complete; the caller must not create issues."""


def marker(repo: str, epic: int, task_id: str) -> str:
    return f"<!-- nebuko:epic:{repo}#{epic} task:{task_id} -->"


def neutralise(text: str) -> str:
    """Break ``@`` mentions and ``/nebuko`` commands with a zero-width space.

    The plan is LLM output and can be steered by issue text, so nothing agent-written
    reaches a bot-created issue or the step output with a live ping or command.
    """
    return text.replace("@", "@​").replace("/nebuko", "/​nebuko")


def build_body(
    task: PlanTask,
    repo: str,
    epic: int,
    dep_refs: list[str],
    docs: Optional[EpicDocLinks] = None,
) -> str:
    """The task body neutralised, then the epic back-link, dependencies, epic docs and marker.

    ``docs`` (the epic's document links) adds the architecture and this task's file; ``None``
    leaves the body unchanged.
    """
    lines = [neutralise(task.body), "", f"Part of {repo}#{epic}"]
    if dep_refs:
        lines.append(f"Depends on: {', '.join(dep_refs)}")
    if docs is not None:
        lines.append(f"Epic architecture: {docs.blob_url('architecture.md')}")
        lines.append(f"Epic task file: {docs.blob_url(f'tasks/{task_file_name(task)}')}")
    lines.extend(["", marker(repo, epic, task.id)])
    return "\n".join(lines)


def _bot_login(author: str) -> str:
    """The login the engine posts as: ``GH_BOT_LOGIN`` if set, else the recorded plan author.

    The plan author comes from the trusted ``plan`` comment, read with the same token that
    creates the issues. ``GET /user`` is not used: GitHub refuses it for installation tokens.
    """
    login = os.environ.get(BOT_LOGIN_ENV, "").strip() or author.strip()
    if not login:
        raise ScanError("could not resolve the bot login to scan for existing issues")
    return login


def find_existing(repo: str, epic: int, *, author: str, transport: Any = None) -> dict[str, str]:
    """Map task id -> ``owner/repo#N`` for bot-authored child issues of ``epic``.

    ``author`` is the login of the recorded plan comment. Pull requests and issues
    authored by anyone else are ignored. Raises :class:`ScanError` when a page fails or
    the scan reaches ``MAX_PAGES`` (the listing may be truncated, so the caller must fail
    closed).
    """
    epic_issue = get_issue(repo, epic, transport=transport)
    if epic_issue is None:
        raise ScanError(f"could not read epic {repo}#{epic}")
    since = epic_issue.get("created_at")
    bot = _bot_login(author)

    found: dict[str, str] = {}
    for page in range(1, MAX_PAGES + 1):
        issues = list_issues(repo, state="all", since=since, page=page, transport=transport)
        if issues is None:
            raise ScanError(f"could not list issues of {repo} (page {page})")
        for issue in issues:
            if "pull_request" in issue or (issue.get("user") or {}).get("login") != bot:
                continue
            match = MARKER_PATTERN.search(issue.get("body") or "")
            if (
                match is None
                or match.group("repo").lower() != repo.lower()
                or int(match.group("epic")) != epic
            ):
                continue
            found.setdefault(match.group("task"), f"{repo}#{issue.get('number')}")
        if len(issues) < PAGE_SIZE:
            return found
    raise ScanError(f"issue scan of {repo} reached {MAX_PAGES} pages; the result may be incomplete")
