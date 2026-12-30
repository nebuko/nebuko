"""SDK tool definitions for the review-thread tools (see reply_review_comment_tool.py).

The executors resolve the run's review PR at call time (``review_target_from_env``), so a
refusal (no bound PR, another PR, a file outside the path prefix) reaches the agent as an
error observation it can correct.
"""

import json
import os
from collections.abc import Sequence
from typing import Any, Optional, Self

from openhands.sdk.tool.tool import (
    Action,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    ToolExecutor,
)
from pydantic import Field
from rich.text import Text

from nebuko.engine.lib.agent_script.features.reply_review_comment_tool.reply_review_comment_tool import (
    DEFAULT_LIMIT,
    ReplyRefused,
    list_pending_review_comments,
    reply_review_comment,
    review_target_from_env,
)


class ReplyReviewCommentAction(Action):
    """Reply in one review thread of the run's PR."""

    comment_url: str = Field(
        description="URL of the review comment to reply to: `https://github.com/<o>/<r>/pull/<n>#discussion_r<id>`.",
    )
    body: str = Field(description="The reply, in Markdown. A ```suggestion block replaces the commented lines.")


class ListPendingReviewCommentsAction(Action):
    """List the open review threads on the run's PR."""


class ReviewThreadObservation(Observation):
    """The reply id or the listing, or the refusal the architect can correct."""

    @property
    def visualize(self) -> Text:
        return Text("Review thread tool.", style="bold green")


REPLY_REVIEW_COMMENT_DESCRIPTION = """Reply in a review thread on this run's PR (the PR bound to the run: the epic's docs PR in epic-doc-update, otherwise TARGET_NUMBER).

Parameters:
- comment_url: the review comment's URL (`…/pull/N#discussion_rID`). It must be on the bound PR; in epic-doc-update it must also be on a file under `.nebuko/epics/`.
- body: your remarks, an optional follow-up question, and a ```suggestion block covering exactly the commented lines. Never write a file."""  # noqa: E501

LIST_PENDING_REVIEW_COMMENTS_DESCRIPTION = f"""List the open review threads on this run's PR whose latest message is from a human (at most {DEFAULT_LIMIT}).

Each item has path, start_line, line, side, body, diff_hunk, current_text (the commented lines at the PR head) and comment_url (the thread to reply to)."""  # noqa: E501


def _rejected(exc: Exception, tool: str) -> ReviewThreadObservation:
    return ReviewThreadObservation.from_text(
        text=f"{tool} rejected: {exc}. Correct the input and call it again.",
        is_error=True,
    )


class ReplyReviewCommentExecutor(ToolExecutor):
    def __call__(
        self, action: ReplyReviewCommentAction, conversation: "object | None" = None
    ) -> ReviewThreadObservation:
        try:
            target = review_target_from_env(os.environ)
            reply = reply_review_comment(
                action.comment_url, action.body, docs_pr=target.pr, path_prefix=target.path_prefix
            )
        except (ReplyRefused, ValueError, OSError) as exc:
            return _rejected(exc, "reply_review_comment")
        return ReviewThreadObservation.from_text(text=f"Reply posted: {reply.strip()[:200]}")


class ListPendingReviewCommentsExecutor(ToolExecutor):
    def __call__(
        self, action: ListPendingReviewCommentsAction, conversation: "object | None" = None
    ) -> ReviewThreadObservation:
        try:
            target = review_target_from_env(os.environ)
            items = list_pending_review_comments(
                docs_pr=target.pr, path_prefix=target.path_prefix, environ=os.environ
            )
        except (ReplyRefused, ValueError, OSError) as exc:
            return _rejected(exc, "list_pending_review_comments")
        return ReviewThreadObservation.from_text(text=json.dumps(items, ensure_ascii=False, indent=2) or "[]")


_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)


class ReplyReviewCommentTool(ToolDefinition[ReplyReviewCommentAction, ReviewThreadObservation]):
    """Reply in a review thread of the run's PR."""

    @classmethod
    def create(cls, conv_state: "object | None" = None, **params: Any) -> Sequence[Self]:
        if params:
            raise ValueError("ReplyReviewCommentTool doesn't accept parameters")
        return [
            cls(
                description=REPLY_REVIEW_COMMENT_DESCRIPTION,
                action_type=ReplyReviewCommentAction,
                observation_type=ReviewThreadObservation,
                executor=ReplyReviewCommentExecutor(),
                annotations=_ANNOTATIONS,
            )
        ]


class ListPendingReviewCommentsTool(ToolDefinition[ListPendingReviewCommentsAction, ReviewThreadObservation]):
    """List the open human-last review threads on the run's PR."""

    @classmethod
    def create(cls, conv_state: "object | None" = None, **params: Any) -> Sequence[Self]:
        if params:
            raise ValueError("ListPendingReviewCommentsTool doesn't accept parameters")
        return [
            cls(
                description=LIST_PENDING_REVIEW_COMMENTS_DESCRIPTION,
                action_type=ListPendingReviewCommentsAction,
                observation_type=ReviewThreadObservation,
                executor=ListPendingReviewCommentsExecutor(),
                annotations=_ANNOTATIONS,
            )
        ]
