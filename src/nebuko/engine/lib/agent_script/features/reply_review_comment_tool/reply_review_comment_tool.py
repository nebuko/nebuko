"""Review-thread tools: read the open review threads of a PR and reply in them (R3/R4/R5).

In ``epic-doc-update`` the tools work on the epic's docs PR (``EPIC_STATE.docs_pr``) and
files under ``.nebuko/epics/``. In any other workflow they work on the run's own PR
(``TARGET_NUMBER``) and on any file in it. Either way a run can only touch the one PR
its resolver returns: there is no PR argument.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.github_client import get_issue
from nebuko.engine.lib.prepare_comment import escape_agent_triggers
from nebuko.engine.lib.run_context import target_number_from_env, target_repo_from_env

#: Only files under this folder may be discussed or suggested on (R3).
EPICS_PREFIX = ".nebuko/epics/"

#: The workflow whose review tools are bound to the epic's docs PR and ``EPICS_PREFIX``.
EPIC_DOC_UPDATE_WORKFLOW = "epic-doc-update"

#: Most threads one ``list_pending_review_comments`` call returns.
DEFAULT_LIMIT = 10

_COMMENT_URL = re.compile(
    r"^https://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(?P<pr>\d+)"
    r"(?:/[^#]*)?#(?:discussion_)?r(?P<id>\d+)$"
)

# A ```suggestion fence, from its opening line to the closing fence. Its content is the
# replacement for the commented lines, so it is posted verbatim (R5).
_SUGGESTION_FENCE = re.compile(r"^```suggestion[^\n]*\n.*?^```[ \t]*$", re.MULTILINE | re.DOTALL)

Runner = Callable[[list[str]], str]


class ReplyRefused(Exception):
    """The reply or listing is not allowed: wrong PR, file outside the path prefix, or bad URL."""


@dataclass(frozen=True)
class ReviewCommentRef:
    pr: int
    comment_id: int
    repo: str


@dataclass(frozen=True)
class ReviewTarget:
    pr: Optional[int]
    path_prefix: Optional[str]  # None = any path (generic mode)


def _gh(argv: list[str]) -> str:
    completed = subprocess.run(["gh", *argv], capture_output=True, text=True, check=True)
    return completed.stdout


def parse_review_comment_url(url: str) -> ReviewCommentRef:
    """``https://github.com/o/r/pull/N#discussion_rID`` -> PR number, comment id and repo."""
    match = _COMMENT_URL.match((url or "").strip())
    if match is None:
        raise ReplyRefused(f"not a pull request review comment URL: {url!r}")
    return ReviewCommentRef(
        pr=int(match.group("pr")), comment_id=int(match.group("id")), repo=match.group("repo")
    )


def escape_except_suggestion_fences(body: str) -> str:
    """Neutralize agent triggers outside ``suggestion`` fences; fences are kept verbatim.

    Other fenced text (a ``/nebuko`` command, an ``@@agent`` mention) is still escaped,
    so a reply cannot re-trigger a run through a code block it did not need to suggest.
    """
    parts: list[str] = []
    cursor = 0
    for match in _SUGGESTION_FENCE.finditer(body):
        parts.append(escape_agent_triggers(body[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    parts.append(escape_agent_triggers(body[cursor:]))
    return "".join(parts)


def author_is_bot(user: Mapping[str, Any] | None) -> bool:
    """True for a GitHub App / bot author. Exclusion is by author, never by body text (R5)."""
    if not user:
        return False
    login = str(user.get("login") or "")
    return str(user.get("type") or "") == "Bot" or login.endswith("[bot]")


def _check_path(path: str, prefix: Optional[str] = EPICS_PREFIX) -> None:
    if prefix is not None and not path.startswith(prefix):
        raise ReplyRefused(f"{path!r} is outside {prefix}")
    if not path or ".." in path.split("/"):
        raise ReplyRefused(f"{path!r} is not a repository file path")


def _env_repo(environ: Mapping[str, str]) -> str:
    repo = target_repo_from_env(environ)
    if not repo:
        raise ReplyRefused("the repo is unknown: REPO_NAME or GITHUB_REPOSITORY must be set")
    return repo


def reply_review_comment(
    comment_url: str,
    body: str,
    *,
    docs_pr: Optional[int],
    path_prefix: Optional[str] = EPICS_PREFIX,
    environ: Optional[Mapping[str, str]] = None,
    runner: Optional[Runner] = None,
) -> str:
    """Reply in a review thread on the bound PR and return the API's reply id text.

    Refuses a comment on any other PR than ``docs_pr`` and a comment on a file outside
    ``path_prefix`` (``None`` allows any file). The body goes through
    :func:`escape_except_suggestion_fences`.
    """
    ref = parse_review_comment_url(comment_url)
    if docs_pr is None or ref.pr != docs_pr:
        raise ReplyRefused(f"PR #{ref.pr} is not the run's review PR (#{docs_pr})")
    run = runner or _gh
    comment = json.loads(run(["api", f"/repos/{ref.repo}/pulls/comments/{ref.comment_id}"]))
    _check_path(str(comment.get("path") or ""), path_prefix)
    escaped = escape_except_suggestion_fences(body)
    endpoint = f"/repos/{ref.repo}/pulls/{ref.pr}/comments/{ref.comment_id}/replies"
    return run(["api", "--method", "POST", endpoint, "-f", f"body={escaped}"])


def _pages(raw: str) -> list[dict[str, Any]]:
    """Flatten ``gh api --paginate --slurp`` output (a list of pages) into comments."""
    data = json.loads(raw)
    items: list[dict[str, Any]] = []
    for page in data if isinstance(data, list) else []:
        if isinstance(page, list):
            items.extend(item for item in page if isinstance(item, dict))
        elif isinstance(page, dict):
            items.append(page)
    return items


def _lines_at(text: str, start: Optional[int], end: Optional[int]) -> Optional[str]:
    if not end:
        return None
    lines = text.splitlines()
    first = start or end
    return "\n".join(lines[first - 1 : end])


def list_pending_review_comments(
    *,
    docs_pr: Optional[int],
    path_prefix: Optional[str] = EPICS_PREFIX,
    limit: int = DEFAULT_LIMIT,
    environ: Optional[Mapping[str, str]] = None,
    runner: Optional[Runner] = None,
) -> list[dict[str, Any]]:
    """Open review threads on the bound PR whose latest message is from a human.

    Each item carries ``path``, ``start_line``, ``line``, ``side``, ``body`` (the latest
    human message), ``diff_hunk``, ``current_text`` (the lines it covers at the PR head,
    ``None`` for a deleted line) and ``comment_url`` / ``comment_id`` (the thread root,
    the id to reply to). At most ``limit`` threads are returned.
    """
    if docs_pr is None:
        raise ReplyRefused("no pull request is bound to this run")
    env = {} if environ is None else environ
    repo = _env_repo(env)
    run = runner or _gh
    comments = _pages(run(["api", "--paginate", "--slurp", f"/repos/{repo}/pulls/{docs_pr}/comments"]))
    threads: dict[int, list[dict[str, Any]]] = {}
    for comment in comments:
        root = int(comment.get("in_reply_to_id") or comment.get("id") or 0)
        threads.setdefault(root, []).append(comment)
    pull = json.loads(run(["api", f"/repos/{repo}/pulls/{docs_pr}"]))
    head_sha = str((pull.get("head") or {}).get("sha") or "")
    file_cache: dict[str, str] = {}
    pending: list[dict[str, Any]] = []
    for root_id, messages in sorted(threads.items()):
        messages.sort(key=lambda item: int(item.get("id") or 0))
        latest = messages[-1]
        if author_is_bot(latest.get("user")):
            continue
        path = str(latest.get("path") or "")
        try:
            _check_path(path, path_prefix)
        except ReplyRefused:
            continue
        if path not in file_cache:
            file_cache[path] = run(
                ["api", "-H", "Accept: application/vnd.github.raw", f"/repos/{repo}/contents/{path}?ref={head_sha}"]
            )
        start = latest.get("start_line")
        line = latest.get("line") or latest.get("original_line")
        side = str(latest.get("side") or "RIGHT")
        current = None if side == "LEFT" else _lines_at(file_cache[path], start, line)
        pending.append(
            {
                "path": path,
                "start_line": start,
                "line": line,
                "side": side,
                "body": str(latest.get("body") or ""),
                "diff_hunk": str(latest.get("diff_hunk") or ""),
                "current_text": current,
                "comment_id": root_id,
                "comment_url": f"https://github.com/{repo}/pull/{docs_pr}#discussion_r{root_id}",
            }
        )
        if len(pending) >= limit:
            break
    return pending


def review_target_from_env(environ: Mapping[str, str], runner: Optional[Runner] = None) -> ReviewTarget:
    """The PR the review tools act on for this run.

    ``epic-doc-update`` keeps its epic binding (``EPIC_STATE.docs_pr``, ``.nebuko/epics/``).
    Any other workflow, including ``session`` and unset, binds to ``TARGET_NUMBER``, which
    must be a pull request. The PR is confirmed through the pulls API.
    """
    if (environ.get("WORKFLOW_NAME") or "").strip() == EPIC_DOC_UPDATE_WORKFLOW:
        return ReviewTarget(pr=docs_pr_from_env(environ), path_prefix=EPICS_PREFIX)
    number = target_number_from_env(environ)
    if number is None:
        raise ReplyRefused("no pull request is bound to this run (TARGET_NUMBER is missing or not a number)")
    repo = _env_repo(environ)
    run = runner or _gh
    try:
        run(["api", f"/repos/{repo}/pulls/{number}"])
    except (subprocess.CalledProcessError, ValueError, OSError) as exc:
        raise ReplyRefused(f"no pull request is bound to this run (TARGET_NUMBER={number}): {exc}") from exc
    return ReviewTarget(pr=number, path_prefix=None)


def docs_pr_from_env(environ: Mapping[str, str]) -> Optional[int]:
    """``EPIC_STATE.docs_pr`` of the run's epic; only the epic-doc-update workflow may ask."""
    workflow = (environ.get("WORKFLOW_NAME") or "").strip()
    if workflow != EPIC_DOC_UPDATE_WORKFLOW:
        raise ReplyRefused(
            f"review-thread tools are only available in '{EPIC_DOC_UPDATE_WORKFLOW}' "
            f"(this run is '{workflow or 'unset'}')"
        )
    number = target_number_from_env(environ)
    if number is None:
        raise ReplyRefused("the epic number is unknown: TARGET_NUMBER is missing or not a number")
    repo = _env_repo(environ)
    issue = get_issue(repo, number)
    if issue is None:
        raise ReplyRefused(f"could not read epic {repo}#{number}")
    state = region.extract(issue.get("body") or "")
    return state.docs_pr if state is not None else None
