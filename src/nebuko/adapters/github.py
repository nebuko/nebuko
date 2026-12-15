"""GitHub platform adapter (issue #590, Stage A).

Composes the existing ``gh``/REST clients behind the protocol;
:meth:`GitHubAdapter.read_trigger` reads ``GITHUB_EVENT_PATH`` and delegates to
``event_normalizer.normalize_trigger``. No new HTTP code.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from nebuko.adapters.base import PostedComment, PosterCapabilities, RunStatus

if TYPE_CHECKING:  # pragma: no cover - import bootstrap only
    from pathlib import Path

    from nebuko.engine.context_selection import ContextEntry
    from nebuko.engine.models import CommentEntry, Trigger
    from nebuko.engine.lib.workflow_state.workflow_state import WorkflowState

__all__ = ["GitHubAdapter", "PublishError"]

# Staging directory whose files are uploaded as per-file unzipped CI artifacts
# (``console.txt``, ``app.txt``). Kept in sync with the upload-artifact steps in
# ``nebuko-workflow.yaml`` (issues #743, #779, #894).
ARTIFACT_DIR_NAME = "nebuko-task-logs"

# Durable copy of a comment body whose write could not be delivered (issue
# #805), staged next to the run logs by ``run_loop._publish_fallback``. Wiring
# the matching ``upload-artifact`` step into ``nebuko-workflow.yaml`` needs
# ``workflows`` push permission and is tracked as remaining work in PR #814.
COMMENT_BODY_ARTIFACT = "comment-body.md"

# Run-status labels (issue #1336). The engine speaks :class:`RunStatus`; the
# GitHub adapter renders it as one ``nebuko:<status>`` label and removes the
# other status labels so exactly one is ever present.
STATUS_LABEL_PREFIX = "nebuko:"
STATUS_LABEL_COLOR = "5319e7"


def status_label(status: RunStatus) -> str:
    """The GitHub label name for ``status`` (``review_needed`` → ``review-needed``)."""
    return STATUS_LABEL_PREFIX + RunStatus(status).value.replace("_", "-")


STATUS_LABELS: tuple[str, ...] = tuple(status_label(status) for status in RunStatus)


# @stub-protected
class TargetIssueUnreadable(RuntimeError):
    """The run's target issue could not be read from its repo (issue #1388)."""


# @stub-protected
class PublishError(RuntimeError):
    """A comment write could not be delivered after the transport's retries.

    Raised instead of silently returning an empty id, so ``run_loop``'s publish
    phase fails loudly rather than reporting a green run whose deliverable
    vanished (issue #805).
    """

    # @stub-protected
    def __init__(self, detail: str, error_kind: Any | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.error_kind = error_kind


def _github_client() -> Any:
    import nebuko.engine.lib.github_client as github_client

    return github_client


# @stub-protected
class GitHubAdapter:  # structurally satisfies adapters.base.PlatformAdapter
    """Adapter composed of the existing ``gh``/REST clients."""

    # @stub-protected
    def __init__(
        self,
        *,
        event_path: Path | None = None,
        repo: str | None = None,
        client: Any | None = None,
        target_issue: int | None = None,
    ) -> None:
        from pathlib import Path as _Path

        # Bootstrap the legacy ``engine/lib`` import path once, at adapter
        # construction: every method below imports a legacy module, and the
        # repository packaging does not cover that directory (issue #590
        # round-4, finding 1). Doing it here keeps the methods themselves
        # ordering-safe under the production ``python -m nebuko.engine.run`` bootstrap.
        self._event_path = _Path(event_path) if event_path is not None else None
        # Mirror ``run_loop.main``'s default so a bare ``GitHubAdapter()`` still
        # resolves the repo from the runner environment instead of failing with
        # an opaque ``None`` deep in the REST client.
        # REPO_NAME is the dispatch-exported target; it wins over GITHUB_REPOSITORY
        # (the runner's repo) so a dispatch run reads the repo it was aimed at.
        self._repo = (
            repo
            or os.environ.get("REPO_NAME")
            or os.environ.get("GITHUB_REPOSITORY")
            or None
        )
        self._client = client
        self._trigger: Trigger | None = None
        # The issue this run acts on when it is not the trigger's (issue
        # #1606): every read/write below goes through ``_issue_number``, so an
        # in-process epic subcall points one adapter at the child issue while
        # another stays bound to the epic's own trigger.
        self._target_issue = target_issue
        # One bounded read of the thread per adapter instance. ``load_history``
        # and ``load_state`` share it instead of re-paginating the whole issue
        # history several times per run (issue #805, Pillar C).
        self._snapshot: Any | None = None
        self._snapshot_limit: int | None = None
        # Cached ``(id, login)`` the token posts as (issue #872 review); ``None``
        # = not yet resolved, ``(0, "")`` = resolution failed / unavailable.
        self._engine_actor: tuple[int, str] | None = None

    # @stub-protected
    def bound_target_issue(self) -> int | None:
        """The issue this adapter is bound to instead of the trigger's, if any (#1606)."""
        return self._target_issue

    # @stub-protected
    def read_trigger(self) -> Trigger:
        from pathlib import Path as _Path
        # Must precede the legacy import: ``event_normalizer`` only resolves
        # once ``engine/lib`` is on ``sys.path`` (issue #590 round-4,
        # finding 1 — ``__init__`` also bootstraps, this keeps the method
        # correct on its own if it is ever called on a bare instance).
        from nebuko.engine.lib.event_normalizer import normalize_trigger

        path = self._event_path
        if path is None:
            env_path = os.environ.get("GITHUB_EVENT_PATH")
            if not env_path:
                raise RuntimeError("GITHUB_EVENT_PATH is not set")
            path = _Path(env_path)
        payload = json.loads(_Path(path).read_text(encoding="utf-8"))
        trigger = normalize_trigger(payload)
        self._trigger = trigger
        return trigger

    # @stub-protected
    def load_history(self, *, limit: int | None = None) -> Sequence[CommentEntry]:
        if limit is not None:
            # The first explicit bound wins the single fetch; a later
            # ``load_state`` then reuses the same snapshot.
            self._snapshot_limit = limit
        entries = [self._to_entry(comment) for comment in self._thread_snapshot().comments]
        if limit is not None:
            entries = entries[-limit:] if limit > 0 else []
        return entries

    # @stub-protected
    def load_raw_thread(self) -> tuple[Any, Sequence[dict[str, Any]]]:
        """Full ``(issue, comments)`` payloads for the thread ledger (issue #872).

        The ledger reconciles the *whole* thread (so a vanished id is safely
        detected as deleted), not the bounded recency snapshot. The snapshot is
        reused when it was already fetched unbounded; otherwise the full list is
        fetched once. The issue object is best-effort (``None`` on failure).
        """
        client = self._client_handle()
        repo = self._require_repo()
        number = self._issue_number()

        snapshot = self._thread_snapshot()
        comments: Sequence[dict[str, Any]] = snapshot.comments
        if self._snapshot_limit is not None:
            comments = client.get_issue_comments(repo, number)

        getter = getattr(client, "get_issue", None)
        issue = None
        if getter is not None:
            try:
                issue = getter(repo, number)
            except Exception as exc:
                if number:
                    raise TargetIssueUnreadable(
                        f"could not read issue #{number} in {repo}: {exc}"
                    ) from exc
                issue = None
            if issue is None and number:
                raise TargetIssueUnreadable(f"issue #{number} not found in {repo}")
        return issue, comments

    # @stub-protected
    def engine_actor(self) -> tuple[int, str]:
        """``(user_id, login)`` the engine's token posts as (issue #872 review).

        Resolved once via ``GET /user`` (``github_client.get_authenticated_user``)
        and cached, so the ledger can anchor body-marker bot-ness to the engine's
        own account instead of trusting a forgeable marker. Best-effort: returns
        ``(0, "")`` when the client cannot resolve it (the ledger then fails
        closed, treating marked comments as human).
        """
        if self._engine_actor is not None:
            return self._engine_actor
        self._engine_actor = (0, "")
        client = self._client_handle()
        getter = getattr(client, "get_authenticated_user", None)
        if getter is not None:
            try:
                payload = getter()
            except Exception:  # noqa: BLE001 - best-effort identity
                payload = None
            if isinstance(payload, Mapping):
                try:
                    user_id = int(payload.get("id") or 0)
                except (TypeError, ValueError):
                    user_id = 0
                self._engine_actor = (user_id, str(payload.get("login") or ""))
        return self._engine_actor

    # @stub-protected
    def load_context_entries(self) -> "list[ContextEntry]":
        """Typed, forward-ordered thread entries for context selection (#889).

        The engine's posting account anchors bot-ness, as it does for the
        thread ledger (issue #872 review): in this deployment the PAT owner posts
        every comment as ``type == "User"``, so a ``user.type`` check alone would
        classify every agent answer as human and lose the step context. The
        run's initiator anchors human trust; the persisted state's ``history``
        groups a split answer's parts (issue #913).
        """
        from nebuko.engine.context_entries import entries_from_raw_thread

        issue, comments = self.load_raw_thread()
        engine_actor_id, engine_login = self.engine_actor()
        trigger_user_id, trigger_login = self._trigger_identity()
        return entries_from_raw_thread(
            issue,
            comments,
            engine_login=engine_login,
            engine_actor_id=engine_actor_id,
            trigger_user_id=trigger_user_id,
            trigger_login=trigger_login,
            state=self.load_state(),
        )

    def _trigger_identity(self) -> tuple[int, str]:
        """``(user_id, login)`` of the run's initiator, for human trust (#872).

        The login falls back to the workflow's recorded starter, then the
        trigger author, exactly as the engine's thread ledger resolves it: a
        chained run is triggered by a bot comment, but its human on the hook is
        still the trusted commenter. Fails closed (``(0, "")``, so nobody is
        trusted) when nothing resolves.
        """
        raw = os.environ.get("TRIGGER_AUTHOR_ID") or ""
        try:
            user_id = int(raw)
        except (TypeError, ValueError):
            user_id = 0
        login = ""
        state = self.load_state()
        if state is not None:
            login = str(getattr(state, "started_by", "") or "").strip()
        if not login:
            login = (os.environ.get("TRIGGER_AUTHOR_LOGIN") or "").strip()
        if not login:
            trigger = self.read_trigger()
            login = str(getattr(trigger, "author", "") or "").strip()
        return user_id, login

    def _thread_snapshot(self) -> Any:
        """Return the cached per-run snapshot, fetching the thread at most once."""
        if self._snapshot is None:
            from nebuko.engine.lib.thread_snapshot import STATE_TAIL_FLOOR, build_snapshot

            limit = self._snapshot_limit
            if limit is not None:
                limit = max(limit, STATE_TAIL_FLOOR)
            self._snapshot = self._fetch_snapshot(limit, build_snapshot)
        return self._snapshot

    def _fetch_snapshot(self, limit: int | None, build_snapshot: Any) -> Any:
        client = self._client_handle()
        repo = self._require_repo()
        number = self._issue_number()
        actor = self._snapshot_engine_actor()
        typed = getattr(client, "fetch_issue_comments", None)
        if typed is not None:
            result = typed(repo, number, limit=limit)
            if getattr(result, "ok", True):
                return build_snapshot(result.comments, engine_actor=actor)
            return build_snapshot((), fetch_error=getattr(result, "detail", ""))
        # Injected/legacy clients expose only the list-returning function.
        return build_snapshot(
            client.get_issue_comments(repo, number, limit=limit), engine_actor=actor
        )

    def _snapshot_engine_actor(self) -> tuple[int, str]:
        """The engine identity that anchors state-comment trust (ADR 0017).

        Best-effort: ``(0, "")`` makes the engine's own state comments look
        untrusted, which fails the lane guard closed rather than open.
        """
        try:
            user_id, login = self.engine_actor()
        except Exception:  # noqa: BLE001 - identity lookup must not break the read
            return 0, ""
        return int(user_id or 0), str(login or "")

    def has_untrusted_state_only(self) -> bool:
        """True when the thread's only state comments are from untrusted authors."""
        return bool(getattr(self._thread_snapshot(), "untrusted_state_only", False))

    # @stub-protected
    def post(self, body: str) -> PostedComment:
        """Publish ``body``; raise :class:`PublishError` if it cannot be delivered.

        The client already retries transient/rate-limit failures; a remaining
        failure is terminal for the write and must surface, never be coerced to
        an empty id (issue #805).
        """
        result = self._client_handle().post_comment(
            self._require_repo(), self._issue_number(), body
        )
        ok = getattr(result, "ok", None)
        if ok is False:
            raise PublishError(
                str(getattr(result, "detail", "") or "comment write failed"),
                getattr(result, "error_kind", None),
            )
        if isinstance(result, dict):
            comment_id = str(result.get("id") or "")
            permalink = str(result.get("html_url") or "") or None
        else:
            comment_id = str(
                getattr(result, "comment_id", "") or getattr(result, "id", "") or ""
            )
            permalink = str(getattr(result, "comment_url", "") or "") or None
        if not comment_id:
            raise PublishError("comment write returned no comment id", None)
        return PostedComment(comment_id=comment_id, permalink=permalink, anchor=permalink)

    # @stub-protected
    def capabilities(self) -> PosterCapabilities:
        """GitHub renders markdown, details, task lists and comment anchors."""
        return PosterCapabilities(edit_comment=True, reactions=True, history_pagination=True)

    # @stub-protected
    def add_reaction(self, comment_id: str, emoji: str) -> None:
        raise NotImplementedError("add_reaction not supported by this adapter")

    # @stub-protected
    def load_history_page(self, cursor: str | None = None) -> HistoryPage:
        raise NotImplementedError("load_history_page not supported by this adapter")

    # @stub-protected
    def load_state(self) -> WorkflowState | None:
        # Reads the shared snapshot (one bounded fetch per run) instead of
        # re-listing the whole thread a second time (issue #805, Pillar C).
        return self._thread_snapshot().state

    # @stub-protected
    def save_state(self, state: WorkflowState) -> None:
        from nebuko.engine.lib.workflow_state.state_codec import WorkflowStateCodec

        WorkflowStateCodec().save_prev(state)

    # @stub-protected
    def delete_issue_comments(self, issue: str, from_comment: str = "") -> int:
        client = self._client_handle()
        repo = self._require_repo()
        comments = client.get_issue_comments(repo, int(issue))
        boundary = int(from_comment) if str(from_comment).strip().isdigit() else None
        deleted = 0
        for comment in comments:
            comment_id = comment.get("id")
            if comment_id is None:
                continue
            if boundary is not None and int(comment_id) < boundary:
                continue
            if client.delete_comment(repo, int(comment_id)):
                deleted += 1
        return deleted

    # @stub-protected
    def unsubscribe_thread(self) -> bool:
        """Mute the token's notifications on this issue (see ``unsubscribe_issue``)."""
        client = self._client_handle()
        repo = self._require_repo()
        return bool(client.unsubscribe_issue(repo, self._issue_number()))

    # @stub-protected
    def token_login(self) -> str:
        """The login the token acts as, or ``""`` when it cannot be read."""
        return str(self._client_handle().token_login() or "")

    # @stub-protected
    def set_status(self, status: RunStatus) -> None:
        """Apply the run-status label, creating it when the repo lacks it (#1336).

        Exactly one status label is kept: the other ``nebuko:<status>`` labels
        are removed, labels owned by anyone else are untouched. Best-effort —
        the caller logs and swallows a failure, like the notices.
        """
        client = self._client_handle()
        repo = self._require_repo()
        number = self._issue_number()
        target = status_label(status)

        client.ensure_label(repo, target, STATUS_LABEL_COLOR)
        client.add_label_to_issue(repo, number, target)
        for name in STATUS_LABELS:
            if name != target:
                client.remove_label_from_issue(repo, number, name)

    # @stub-protected
    def artifact_dir(self) -> Path:
        from pathlib import Path as _Path

        base = _Path(os.environ.get("RUNNER_TEMP", "/tmp"))
        return base / ARTIFACT_DIR_NAME

    # @stub-protected
    def write_artifact(self, name: str, content: str) -> None:
        directory = self.artifact_dir()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(content, encoding="utf-8")

    # ── internals ────────────────────────────────────────────────────

    def _require_repo(self) -> str:
        if not self._repo:
            raise RuntimeError(
                "GitHubAdapter requires a repository: pass repo=... or set GITHUB_REPOSITORY"
            )
        return self._repo

    def _client_handle(self) -> Any:
        return self._client if self._client is not None else _github_client()

    def _issue_number(self) -> int:
        if self._target_issue is not None:
            return self._target_issue
        if self._trigger is None:
            self.read_trigger()
        assert self._trigger is not None  # read_trigger always sets it
        return self._trigger.number

    @staticmethod
    def _to_entry(comment: dict[str, Any]) -> CommentEntry:
        from nebuko.engine.models import CommentEntry

        raw_id = comment.get("id")
        return CommentEntry(
            author=(comment.get("user") or {}).get("login", ""),
            body=comment.get("body", "") or "",
            created_at=comment.get("created_at", "") or "",
            comment_id=str(raw_id) if raw_id is not None else None,
        )
