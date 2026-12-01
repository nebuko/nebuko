"""The conflict-only publish flow (issue #1242).

The publish-time base sync (#1219) is removed: ensure_pr pushes the agent's
commits plainly, probes the base read-only, and comments on the PR when main
moved into a conflict — it never merges.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr as ep
from nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr import (
    EnsurePrResult,
    _base_conflict_paths,
    ensure_pr,
)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _commit(repo: Path, filename: str, content: str, message: str) -> None:
    (repo / filename).write_text(content, encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture()
def publish_repo(tmp_path: Path, monkeypatch) -> Path:
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    _git(seed, "config", "user.name", "t")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "remote", "add", "origin", remote.as_uri())
    _commit(seed, "base.txt", "base\n", "base")
    _git(seed, "push", "-q", "origin", "main")

    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "config", "user.name", "t")
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "remote", "add", "origin", remote.as_uri())
    _git(work, "fetch", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", "feature/issue-1242", "origin/main")
    _commit(work, "work.txt", "work\n", "agent work")
    monkeypatch.setenv("GFA_REPO_ROOT", str(work))
    monkeypatch.delenv("REPO_NAME", raising=False)
    return work


def _stub_gh(monkeypatch) -> list[list[str]]:
    """Stub the gh seam so no PR is opened: returns the gh argv recorded."""
    calls: list[list[str]] = []

    def _fake_gh(args, **kw):
        # A comment body arrives on stdin (input_data); record it after argv.
        calls.append(list(args) + ([kw["input_data"]] if kw.get("input_data") else []))
        if args[:2] == ["pr", "list"]:
            return ""
        if args[:1] == ["api"]:
            return "main"
        return "https://github.com/o/r/pull/1"

    monkeypatch.setattr(ep, "_run_gh", _fake_gh)
    return calls


class TestBaseConflictPaths:
    def test_reports_the_conflicting_paths_read_only(self, publish_repo: Path):
        # given: a branch that conflicts with an advanced main
        _git(publish_repo, "checkout", "-q", "feature/issue-1242")
        _git(publish_repo, "checkout", "-q", "-b", "conflicting", "origin/main")
        _commit(publish_repo, "base.txt", "branch\n", "branch side")
        seed = publish_repo.parent / "seed"
        _git(seed, "checkout", "-q", "main")
        _commit(seed, "base.txt", "main\n", "main side")
        _git(seed, "push", "-q", "origin", "main")
        _git(publish_repo, "fetch", "-q", "origin", "main")
        _git(publish_repo, "checkout", "-q", "conflicting")

        # when: the read-only probe runs
        paths = _base_conflict_paths("conflicting", "main")

        # then: the conflict is reported and nothing on disk changed
        assert paths == ["base.txt"]
        assert _git(publish_repo, "status", "--porcelain") == ""
        assert not (publish_repo / ".git" / "MERGE_HEAD").exists()

    def test_returns_an_empty_list_when_the_merge_is_clean(self, publish_repo: Path):
        # given: the base never moved since the branch was cut
        # when: the read-only probe runs
        paths = _base_conflict_paths("feature/issue-1242", "main")

        # then: clean
        assert paths == []


class TestPublishNeverMerges:
    def test_a_clean_base_advance_is_not_merged_into_the_branch(
        self, publish_repo: Path, monkeypatch
    ):
        # given: main advanced on the remote with unrelated work
        seed = publish_repo.parent / "seed"
        _git(seed, "checkout", "-q", "main")
        _commit(seed, "main-only.txt", "main\n", "advance main")
        _git(seed, "push", "-q", "origin", "main")
        _stub_gh(monkeypatch)

        # when: the publish flow runs
        result = ensure_pr(issue_title="no merge")

        # then: the push succeeds and the branch carries NO merge commit
        assert not result.error, result.message
        assert result.pushed
        assert not _git(publish_repo, "log", "--merges", "--oneline"), (
            "publish must not merge the base"
        )

    def test_a_conflicting_base_advance_pushes_and_comments_not_blocks(
        self, publish_repo: Path, monkeypatch
    ):
        # given: the branch conflicts with an advanced main
        _git(publish_repo, "checkout", "-q", "feature/issue-1242")
        _git(publish_repo, "checkout", "-q", "-b", "feature/issue-1242-c", "origin/main")
        _commit(publish_repo, "base.txt", "branch\n", "branch side")
        seed = publish_repo.parent / "seed"
        _git(seed, "checkout", "-q", "main")
        _commit(seed, "base.txt", "main\n", "main side")
        _git(seed, "push", "-q", "origin", "main")
        calls = _stub_gh(monkeypatch)
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
        monkeypatch.setenv("TARGET_NUMBER", "1242")

        # when: the publish flow runs
        result = ensure_pr(issue_title="comment not block")

        # then: the publish is NOT blocked by the conflict — the agent's
        # commits are pushed and a comment asks a human to re-call the agent
        assert not result.error, result.message
        assert result.pushed
        comments = [a for a in calls if "/repos/o/r/issues/1/comments" in " ".join(a)]
        assert len(comments) == 1, "the PR must get one comment about the conflict"
        body = " ".join(comments[0])
        assert "conflict" in body.lower()
        assert "`base.txt`" in body
        # and: nothing was merged into the branch
        assert not _git(publish_repo, "log", "--merges", "--oneline")

    def test_the_probe_sees_a_base_that_moved_after_the_last_fetch(
        self, publish_repo: Path, monkeypatch
    ):
        # given: the local origin/main predates the conflicting commit
        _git(publish_repo, "checkout", "-q", "-b", "feature/issue-1242-s", "origin/main")
        _commit(publish_repo, "base.txt", "branch\n", "branch side")
        before = _git(publish_repo, "rev-parse", "origin/main")
        seed = publish_repo.parent / "seed"
        _git(seed, "checkout", "-q", "main")
        _commit(seed, "base.txt", "main\n", "main side")
        _git(seed, "push", "-q", "origin", "main")
        calls = _stub_gh(monkeypatch)
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
        assert _git(publish_repo, "rev-parse", "origin/main") == before

        # when: the publish flow runs
        ensure_pr(issue_title="moved")

        # then: the conflict is still reported
        assert any("conflict" in " ".join(a).lower() for a in calls)

    def test_a_clean_base_advance_posts_no_comment(self, publish_repo: Path, monkeypatch):
        # given: main moved, without touching what the branch changed
        seed = publish_repo.parent / "seed"
        _git(seed, "checkout", "-q", "main")
        _commit(seed, "main-only.txt", "main\n", "advance main")
        _git(seed, "push", "-q", "origin", "main")
        calls = _stub_gh(monkeypatch)
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")

        # when: the publish flow runs
        result = ensure_pr(issue_title="clean")

        # then: pushed, with no comment
        assert result.pushed
        assert not [a for a in calls if "/comments" in " ".join(a)]

    def test_a_failed_comment_does_not_fail_the_publish(
        self, publish_repo: Path, monkeypatch
    ):
        # given: a real conflict, and GitHub refuses the comment
        _git(publish_repo, "checkout", "-q", "-b", "feature/issue-1242-f", "origin/main")
        _commit(publish_repo, "base.txt", "branch\n", "branch side")
        seed = publish_repo.parent / "seed"
        _git(seed, "checkout", "-q", "main")
        _commit(seed, "base.txt", "main\n", "main side")
        _git(seed, "push", "-q", "origin", "main")
        _stub_gh(monkeypatch)
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")

        def _refuse(*args, **kwargs):
            raise RuntimeError("github down")

        monkeypatch.setattr(ep, "_post_patch_comment", _refuse)

        # when: the publish flow runs
        result = ensure_pr(issue_title="refused")

        # then: the publish still succeeds
        assert not result.error, result.message
        assert result.pushed
