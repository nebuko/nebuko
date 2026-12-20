#!/usr/bin/env python3
"""Per-run bounded view of an issue's comment thread (issue #805, Pillar C).

A single engine run reads the same issue thread several times — prompt context,
workflow-state recovery, resolver fallbacks. :class:`ThreadSnapshot` is one
*bounded* read that carries both the comments and the latest workflow state, so
callers share a fetch instead of re-paginating the whole history each time.

The read is tail-bounded: :func:`load_thread_snapshot` delegates to
``github_client.fetch_issue_comments`` which jumps straight to the last page, so
its cost is a constant number of REST requests regardless of thread length.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping, Optional, Sequence, Tuple

from nebuko.engine.lib.github_client import fetch_issue_comments
from nebuko.engine.lib.prepare_comment import ANSWER_CONTINUATION_TOKEN
from nebuko.engine.lib.workflow_state import extract_latest_state_from_comments

if TYPE_CHECKING:  # pragma: no cover - typing only
    from nebuko.engine.lib.github_client import GitHubTransport
    from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

__all__ = [
    "ThreadSnapshot",
    "STATE_TAIL_FLOOR",
    "build_answer_index",
    "build_comment_index",
    "join_answer_parts",
    "build_snapshot",
    "load_thread_snapshot",
    "state_tail_limit",
]

HISTORY_COMMENT_COUNT_ENV = "HISTORY_COMMENT_COUNT"

#: The splitter's ``*(Part i/N)*`` header that opens every part of a long comment.
PART_HEADER_PATTERN = re.compile(r"\*\(Part (\d+)/(\d+)\)\*\n\n")

# A state lookup must never miss the newest state comment, which is posted at
# the end of the previous run. Reserving a fixed tail keeps that read to a
# single page even when the prompt-context limit is set very low.
STATE_TAIL_FLOOR = 50


@dataclass(frozen=True)
class ThreadSnapshot:
    """One bounded read of an issue's comment thread.

    ``fetch_error`` records a failed read so it can never be mistaken for a
    legitimately empty thread (issue #805): callers can tell "no state yet"
    apart from "could not read the thread".
    """

    comments: Tuple[dict, ...] = ()
    state: Optional["WorkflowState"] = None
    fetched_at: float = 0.0
    fetch_error: Optional[str] = None
    #: Only untrusted (non-bot) state comments exist; the guard fails closed.
    untrusted_state_only: bool = False


def _state_view(comments: Sequence[Mapping[str, Any]]) -> list:
    """Project raw comment dicts to the shape state extraction reads.

    The ``id`` rides along so the latest state can backfill its step-output
    locators with the comment ids that carried each step (issue #756).
    """
    return [
        {"body": (comment.get("body") or ""), "id": comment.get("id")}
        for comment in comments
    ]


def build_comment_index(
    comments: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """Map comment id -> agent-facing body for step-output resolution.

    The body is stripped of its workflow-state block and bot routing markers,
    delegating to ``to_git_comment.strip_state_section`` so an output value is
    byte-identical to what ``_agent_facing_body`` shows agents. Both the raw
    ``id`` and the ``html_url`` (when present) key the same body, because the
    GitHub adapter's ``post`` returns a URL while raw comments carry a numeric
    id (issue #756).
    """
    from nebuko.engine.lib.workflow_state.features.comment.to_git_comment import strip_state_section

    index: dict[str, str] = {}
    for comment in comments:
        identifier = comment.get("id")
        if identifier is None:
            continue
        body = strip_state_section(comment.get("body") or "")
        index[str(identifier)] = body
        url = comment.get("html_url")
        if url:
            index[str(url)] = body
    return index


def _part(body: str) -> tuple[int, int, str]:
    """``(index, total, text)`` of one comment; a single-part comment is ``(1, 1, body)``."""
    match = PART_HEADER_PATTERN.search(body)
    if match is None:
        return 1, 1, body
    return int(match.group(1)), int(match.group(2)), body[match.end():]


def join_answer_parts(
    thread: Sequence[Mapping[str, Any]], comment_id: str
) -> Optional[tuple[str, str]]:
    """Return ``(text, author)`` of the split answer whose part 1 is ``comment_id``.

    Continuation parts are joined in order ``Part 2/N`` .. ``Part N/N``. Only
    comments by the same author as part 1, carrying the continuation token, are
    read; anything else in the thread is ignored. Returns None when the comment is
    not in ``thread``. Raises LookupError when part 1 is not part 1 or a part is
    missing.
    """
    comments = list(thread)
    start = next(
        (i for i, c in enumerate(comments) if str(c.get("id")) == str(comment_id)), None
    )
    if start is None:
        return None
    first = comments[start]
    index, total, text = _part(first.get("body") or "")
    if index != 1:
        raise LookupError(f"comment {comment_id} is part {index}/{total}, not part 1")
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
            raise LookupError(f"the answer in comment {comment_id} is missing part {expected}/{total}")
        chunks.append(_part(comments[match_at].get("body") or "")[2])
        position = match_at + 1
    return "".join(chunks), author


def build_answer_index(
    thread: Sequence[Mapping[str, Any]], comment_ids: Sequence[str]
) -> dict[str, str]:
    """Map each recorded answer's part-1 comment id to its joined, state-stripped body.

    Used alongside :func:`build_comment_index` so a split step output resolves to
    all of its parts, not only the head that carries the step-output locator. An
    id whose split answer cannot be joined is left out, so its single-comment body
    stays the fallback.
    """
    from nebuko.engine.lib.workflow_state.features.comment.to_git_comment import strip_state_section

    index: dict[str, str] = {}
    for comment_id in comment_ids:
        try:
            joined = join_answer_parts(thread, comment_id)
        except LookupError:
            continue
        if joined is not None:
            index[str(comment_id)] = strip_state_section(joined[0])
    return index


def build_snapshot(
    comments: Sequence[Mapping[str, Any]],
    *,
    fetch_error: Optional[str] = None,
    engine_actor: Optional[tuple[int, str]] = None,
) -> ThreadSnapshot:
    """Wrap already-fetched comments into a snapshot, extracting state once.

    Only bot-authored state comments are adopted (ADR 0017): a state comment
    typed by a human could otherwise lower the lane guard. ``engine_actor`` is
    the engine's own ``(user_id, login)``; ``None`` skips the filter (legacy).
    """
    from nebuko.engine.lib.workflow_state.features.reconcile_thread.reconcile_thread import (  # noqa: PLC0415
        is_bot_authored,
    )

    fetched_at = time.time()
    if fetch_error is not None:
        return ThreadSnapshot(fetched_at=fetched_at, fetch_error=fetch_error)
    ordered = tuple(comments)
    if engine_actor is None:
        trusted, untrusted = ordered, ()
    else:
        actor_id, actor_login = engine_actor
        trusted = tuple(
            c for c in ordered if is_bot_authored(c, actor_id, actor_login)
        )
        untrusted = tuple(
            c for c in ordered if not is_bot_authored(c, actor_id, actor_login)
        )
    state = extract_latest_state_from_comments(_state_view(trusted))
    untrusted_only = state is None and (
        extract_latest_state_from_comments(_state_view(untrusted)) is not None
    )
    return ThreadSnapshot(
        comments=ordered,
        state=state,
        fetched_at=fetched_at,
        untrusted_state_only=untrusted_only,
    )


def state_tail_limit(env: Optional[Mapping[str, str]] = None) -> int:
    """Bound a state-only thread read to the tail that can carry the state.

    A resolver/recovery fallback only needs the latest state comment, which is
    posted near the end of the thread. The ``HISTORY_COMMENT_COUNT`` bound is
    honoured when it is larger than :data:`STATE_TAIL_FLOOR`, so every such read
    stays a single request instead of re-paginating the whole thread (issue #805,
    Pillar C).
    """
    raw = (env if env is not None else os.environ).get(HISTORY_COMMENT_COUNT_ENV)
    limit: Optional[int] = None
    if raw is not None and str(raw).strip():
        try:
            limit = int(str(raw).strip())
        except ValueError:
            limit = None
    if limit is None or limit <= 0:
        return STATE_TAIL_FLOOR
    return max(limit, STATE_TAIL_FLOOR)


def load_thread_snapshot(
    repo: str,
    issue_number: int,
    *,
    limit: Optional[int] = None,
    token: Optional[str] = None,
    transport: Optional["GitHubTransport"] = None,
) -> ThreadSnapshot:
    """Fetch (tail-bounded) the thread and extract its latest workflow state.

    Args:
        repo: Repository in ``owner/name`` format.
        issue_number: Issue/PR number.
        limit: Keep only the last ``limit`` comments (``None`` = whole thread).
        token: Optional explicit token (falls back to the environment).
        transport: Optional injected transport (tests/unification).
    """
    result = fetch_issue_comments(
        repo, issue_number, token, limit=limit, transport=transport
    )
    if not result.ok:
        return build_snapshot((), fetch_error=result.detail or "comment fetch failed")
    return build_snapshot(result.comments)
