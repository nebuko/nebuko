"""A run triggered on issue E that acts on issue N (issue #1606).

The epic runs its child workflows in-process; ``target_issue`` makes the
adapter, the agent child's identity, the branch and the PR follow the child
issue N, while the epic issue E stays untouched.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nebuko.adapters.github import GitHubAdapter
from nebuko.engine.lib.workflow_state import extract_latest_state_from_comments
from nebuko.engine.models import Trigger
from nebuko.engine.run_loop import Engine, _ensure_child_identity

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO = "olivier-norture/git-flow-ai"
EPIC, CHILD = 1606, 912

EVENT = {
    "action": "created",
    "comment": {
        "id": 1,
        "body": "/nebuko run workflow --name epic-task",
        "created_at": "2026-10-01T07:47:47Z",
        "user": {"login": "olivier-norture"},
    },
    "issue": {"number": EPIC, "title": "Epic", "body": "epic", "user": {"login": "olivier-norture"}},
    "repository": {"full_name": REPO},
}


class RecordingClient:
    """Records every write by ``(repo, issue)`` and serves the threads back."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.comments: dict[int, list[dict]] = {}

    def get_issue_comments(self, repo, issue_number, token=None, dry_run=False, limit=None):
        self.calls.append(("get_issue_comments", repo, issue_number))
        comments = list(self.comments.get(issue_number, []))
        return comments[-limit:] if limit else comments

    def get_issue(self, repo, issue_number, token=None, dry_run=False):
        self.calls.append(("get_issue", repo, issue_number))
        return {"number": issue_number, "title": f"issue {issue_number}", "body": ""}

    def post_comment(self, repo, issue_number, body, token=None, dry_run=False):
        self.calls.append(("post_comment", repo, issue_number))
        comment = {"id": 9000 + len(self.comments.get(issue_number, [])), "body": body}
        self.comments.setdefault(issue_number, []).append(comment)
        return {"id": 4242, "html_url": f"https://example.test/{issue_number}/4242"}

    def get_authenticated_user(self, token=None, dry_run=False):
        return {"id": 7, "login": "nebuko-engine", "type": "Bot"}

    def ensure_label(self, repo, name, color=None, token=None, dry_run=False):
        self.calls.append(("ensure_label", repo, name))
        return True

    def add_label_to_issue(self, repo, issue_number, name, token=None, dry_run=False):
        self.calls.append(("add_label_to_issue", repo, issue_number, name))
        return True

    def remove_label_from_issue(self, repo, issue_number, name, token=None, dry_run=False):
        self.calls.append(("remove_label_from_issue", repo, issue_number, name))
        return True

    def unsubscribe_issue(self, repo, issue_number, token=None, dry_run=False):
        self.calls.append(("unsubscribe_issue", repo, issue_number))
        return True

    def writes(self) -> list[tuple]:
        """Every call naming an issue number (reads included)."""
        return [call for call in self.calls if isinstance(call[-1], int)]

    def writes_on(self, issue_number: int) -> list[tuple]:
        return [call for call in self.writes() if call[2] == issue_number]

    def posted_on(self, issue_number: int) -> list[tuple]:
        return [
            call
            for call in self.writes_on(issue_number)
            if call[0] == "post_comment"
        ]


def _event_file(tmp_path: Path) -> Path:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(EVENT), encoding="utf-8")
    return path


def _trigger() -> Trigger:
    return Trigger(
        author="olivier-norture",
        body="@@dev do it",
        type="issue_comment",
        number=EPIC,
        payload={"issue": {"number": EPIC, "title": "Epic"}, "repository": {"full_name": REPO}},
    )


def _stub_resolved(monkeypatch, resolved: dict) -> None:
    import sys

    import nebuko.engine.lib.resolve_config  # noqa: F401

    monkeypatch.setattr(
        sys.modules["nebuko.engine.lib.resolve_config.resolve_config"],
        "resolve_config",
        lambda **_: resolved,
    )


@pytest.fixture()
def client() -> RecordingClient:
    return RecordingClient()


def _engine(tmp_path: Path, monkeypatch, client, *, target_issue: int | None = CHILD,
            env: dict | None = None, stub_scaffold: bool = True,
            repo_root: Path = REPO_ROOT) -> Engine:
    from nebuko.engine.lib.git import branch_scaffold, git_session, pr_finalize

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(
        Engine, "_git_session_preflight", lambda self: git_session.GuardResult(ok=True, skipped=True)
    )
    if stub_scaffold:
        monkeypatch.setattr(
            Engine,
            "_branch_scaffold",
            lambda self: branch_scaffold.ScaffoldResult(ok=True, skipped=True),
        )
    monkeypatch.setattr(
        Engine, "_git_session_finalize", lambda self: git_session.GuardResult(ok=True, skipped=True)
    )
    monkeypatch.setattr(
        pr_finalize.PrFinalizer,
        "finalize",
        lambda self: pr_finalize.PrFinalizeResult(ok=True, skipped=True),
    )
    base_env = {
        "CIRCUIT_BREAKER_THRESHOLD": "3",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_RUN_ID": "1",
    }
    base_env.update(env or {})
    (tmp_path / "repo").mkdir(exist_ok=True)
    return Engine(
        adapter=GitHubAdapter(
            repo=REPO,
            event_path=_event_file(tmp_path),
            client=client,
            target_issue=target_issue,
        ),
        repo_root=repo_root,
        env=base_env,
    )


def _agent_result() -> dict:
    from nebuko.engine.lib.workflow_state import WorkflowState

    return {
        "answer": "## headline\n\nDid the work.",
        "turn_outcome": {"appreciation": "approved"},
        "state": WorkflowState(
            workflow="epic-task",
            step="implement",
            agent="dev",
            position=[{"workflow": "epic-task", "step": "implement"}],
        ),
    }


_RESOLVED = {
    "SKIP_AGENT": "false",
    "TASK": "dev",
    "WORKFLOW_NAME": "epic-task",
    "WORKFLOW_STEP": "implement",
}


class TestTargetIssueRun:
    def test_the_state_comment_lands_on_the_child_and_not_the_trigger(
        self, tmp_path, monkeypatch, client
    ):
        _stub_resolved(monkeypatch, dict(_RESOLVED))
        monkeypatch.setattr(Engine, "invoke_agent", lambda self, prompt: _agent_result())

        outcome = _engine(tmp_path, monkeypatch, client).run()

        assert outcome.exit_code.value == 0
        assert client.posted_on(CHILD), "the run wrote nothing on the child issue"
        assert client.writes_on(EPIC) == [], "the run wrote on the triggering (epic) issue"


    def test_the_posted_state_is_extractable_from_the_child_thread(
        self, tmp_path, monkeypatch, client
    ):
        _stub_resolved(monkeypatch, dict(_RESOLVED))
        monkeypatch.setattr(Engine, "invoke_agent", lambda self, prompt: _agent_result())

        _engine(tmp_path, monkeypatch, client).run()

        state = extract_latest_state_from_comments(client.comments[CHILD])
        assert state is not None
        assert (state.workflow, state.step) == ("epic-task", "implement")
        assert EPIC not in client.comments

    def test_without_a_target_issue_the_trigger_is_the_target(
        self, tmp_path, monkeypatch, client
    ):
        """``target_issue=None`` is today's behavior, byte for byte."""
        _stub_resolved(monkeypatch, dict(_RESOLVED))
        monkeypatch.setattr(Engine, "invoke_agent", lambda self, prompt: _agent_result())

        _engine(tmp_path, monkeypatch, client, target_issue=None).run()

        assert client.posted_on(EPIC)
        assert CHILD not in client.comments


class TestTargetIssueFollowsTheSubIssue:
    """The gate feedback: branch, PR and child identity follow the child issue."""

    def test_the_branch_is_named_after_the_child_issue(self, tmp_path, monkeypatch, client):
        seen: list[tuple[int, str]] = []
        from nebuko.engine.lib.git import branch_scaffold

        class _Scaffold:
            def __init__(self, *args, issue_number=0, issue_title=""):
                seen.append((issue_number, issue_title))

            def scaffold(self):
                return branch_scaffold.ScaffoldResult(ok=True, branch="feature/x")

        monkeypatch.setattr(branch_scaffold, "BranchScaffold", _Scaffold)
        monkeypatch.setattr(
            "nebuko.engine.lib.github_client.get_issue",
            lambda repo, number, **kw: {"title": f"Child {number}"},
        )
        engine = _engine(
            tmp_path,
            monkeypatch,
            client,
            stub_scaffold=False,
            repo_root=tmp_path / "repo",
            env={"GITHUB_WORKSPACE": str(tmp_path / "repo")},
        )

        assert engine._branch_scaffold().ok
        assert seen == [(CHILD, f"Child {CHILD}")]

    def test_the_pr_links_the_child_issue(self, tmp_path, monkeypatch, client):
        seen: dict = {}
        from nebuko.engine.lib.git import pr_finalize

        class _Finalizer:
            def __init__(self, issue_title="", *, interrupted=False, issue_number=None,
                         repo="", issue_repo="", session_base=""):
                seen.update(
                    issue_number=issue_number, repo=repo, issue_repo=issue_repo
                )

            def finalize(self):
                return pr_finalize.PrFinalizeResult(ok=True, skipped=True)

        monkeypatch.setattr(pr_finalize, "PrFinalizer", _Finalizer)
        engine = _engine(
            tmp_path,
            monkeypatch,
            client,
            repo_root=tmp_path / "repo",
            env={"GITHUB_WORKSPACE": str(tmp_path / "repo")},
        )

        engine._pr_finalize()

        assert seen["issue_number"] == CHILD
        assert (seen["repo"], seen["issue_repo"]) == (REPO, REPO)

    def test_the_child_identity_names_the_target_issue(self):
        env = _ensure_child_identity({"REPO_NAME": REPO, "TARGET_NUMBER": str(EPIC)}, _trigger(), CHILD)

        assert env["TARGET_NUMBER"] == str(CHILD)

    def test_the_child_identity_keeps_the_trigger_without_a_target(self):
        env = _ensure_child_identity({"REPO_NAME": REPO}, _trigger())

        assert env["TARGET_NUMBER"] == str(EPIC)
