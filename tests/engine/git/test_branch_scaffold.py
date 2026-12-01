"""Tests for the engine-owned branch scaffold (issue #1138).

Real git against a local bare remote: the scaffold must create the feature
branch from the fetched base, leave an existing one as-is unless the base
conflicts (issue #1242), return a merge conflict as data (fix-first note, branch restored), skip benignly and
fail closed. Also covers the bounded git subprocess env (oversized session
env must not reach the subprocess, E2BIG regression).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from nebuko.engine.lib.git.branch_scaffold import (
    BranchScaffold,
    ScaffoldResult,
    git_subprocess_env,
    branch_slug,
    feature_branch_name,
    issue_title_from_payload,
)

ISSUE_NUMBER = 1138
ISSUE_TITLE = "Reduce the dev prompt size"
BRANCH = "feature/issue-1138-reduce-the-dev-prompt-size"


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
def checkout(tmp_path: Path) -> Path:
    """A work checkout on ``main``, tracking a local bare remote with ``main``."""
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
    _git(work, "checkout", "-q", "-B", "main", "origin/main")
    return work


@pytest.fixture()
def detached_checkout(tmp_path: Path) -> Path:
    """A pinned-SHA checkout: detached at the base SHA, no remote-tracking refs.

    ``actions/checkout@v5`` with ``ref: <sha>`` (this repo's own trigger
    workflow) leaves neither ``origin/main`` nor any other remote-tracking
    ref behind.
    """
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
    subprocess.run(["git", "clone", "-q", remote.as_uri(), str(work)], check=True)
    _git(work, "config", "user.name", "t")
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "update-ref", "-d", "refs/remotes/origin/main")
    _git(work, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
    _git(work, "checkout", "-q", "--detach", "HEAD")
    return work


def _scaffold(checkout: Path, **kwargs) -> ScaffoldResult:
    return BranchScaffold(
        checkout,
        kwargs.pop("env", {}),
        issue_number=kwargs.pop("issue_number", ISSUE_NUMBER),
        issue_title=kwargs.pop("issue_title", ISSUE_TITLE),
        **kwargs,
    ).scaffold()


class TestNaming:
    def test_slug_is_lowercase_hyphenated(self):
        assert branch_slug("Fix the Big Thing! (v2)") == "fix-the-big-thing-v2"

    def test_slug_is_capped(self):
        assert len(branch_slug("x" * 200)) <= 50

    def test_feature_branch_name(self):
        assert feature_branch_name(1234, "Reduce prompt size") == (
            "feature/issue-1234-reduce-prompt-size"
        )

    def test_issue_title_from_payload(self):
        assert issue_title_from_payload({"issue": {"title": "T"}}) == "T"
        assert issue_title_from_payload({}) == ""


class TestScaffold:
    def test_creates_the_branch_from_the_base(self, checkout):
        result = _scaffold(checkout)

        assert result.ok and not result.skipped
        assert result.created
        assert result.branch == BRANCH
        assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH
        # The branch starts at the fetched base, not at the old HEAD.
        assert _git(checkout, "rev-parse", "HEAD") == _git(
            checkout, "rev-parse", "origin/main"
        )

    def test_an_up_to_date_branch_skips_the_merge(self, checkout):
        """Issue #1194: a branch that already contains the base must not be
        re-merged — the redundant merge made committed work look absent and
        the agent re-applied it."""
        _git(checkout, "checkout", "-q", "-b", BRANCH)
        _commit(checkout, "work.txt", "work\n", "work")
        head_before = _git(checkout, "rev-parse", "HEAD")

        result = _scaffold(checkout)

        assert result.ok and not result.conflict
        assert result.already_up_to_date
        assert result.base_contained
        assert result.branch == BRANCH
        assert "already contains origin/main" in result.detail
        # No merge commit was created: the branch head is untouched.
        assert _git(checkout, "rev-parse", "HEAD") == head_before

    def test_a_conflict_is_data_with_a_fix_first_note(self, checkout):
        _git(checkout, "checkout", "-q", "-b", BRANCH)
        _commit(checkout, "base.txt", "branch version\n", "branch edit")
        seed = checkout.parent / "seed"
        _commit(seed, "base.txt", "main version\n", "main edit")
        _git(seed, "push", "-q", "origin", "main")

        result = _scaffold(checkout)

        assert result.ok and result.conflict
        assert "FIRST" in result.note
        assert "`base.txt`" in result.note
        assert "base.txt" in result.detail
        # The merge is left in progress for the agent to resolve in place;
        # the publisher concludes it with the engine commit.
        assert (checkout / ".git" / "MERGE_HEAD").exists()
        assert _git(checkout, "diff", "--name-only", "--diff-filter=U") == "base.txt"
        assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH

    def test_a_conflict_is_aborted_when_the_engine_runs_from_the_checkout(
        self, checkout, monkeypatch
    ):
        """nebuko on its own repository imports its modules from the checkout:
        markers left on disk would crash the engine mid-run."""
        monkeypatch.setattr(BranchScaffold, "_engine_runs_from_checkout", lambda self: True)
        _git(checkout, "checkout", "-q", "-b", BRANCH)
        _commit(checkout, "base.txt", "branch version\n", "branch edit")
        seed = checkout.parent / "seed"
        _commit(seed, "base.txt", "main version\n", "main edit")
        _git(seed, "push", "-q", "origin", "main")

        result = _scaffold(checkout)

        assert result.ok and result.conflict
        assert "base.txt" in result.detail
        assert "run `git merge origin/main`" in result.note
        # The tree stays clean: no merge in progress, no markers on disk.
        assert not (checkout / ".git" / "MERGE_HEAD").exists()
        assert _git(checkout, "status", "--porcelain") == ""

    def test_detects_an_engine_running_from_the_checkout(self, tmp_path):
        import nebuko.engine.lib.git.branch_scaffold as module

        engine_tree = Path(module.__file__).resolve().parents[3]
        assert BranchScaffold(engine_tree, {})._engine_runs_from_checkout()
        assert not BranchScaffold(tmp_path, {})._engine_runs_from_checkout()

    def test_a_non_conflict_merge_failure_fails_the_scaffold(self, checkout):
        """A merge git refuses outright is not a conflict the agent can fix."""
        _git(checkout, "checkout", "-q", "-b", BRANCH)
        _commit(checkout, "work.txt", "work\n", "work")
        _commit(checkout, "base.txt", "branch\n", "branch changes base.txt")
        seed = checkout.parent / "seed"
        # A real conflict, so the probe sends the scaffold to the merge
        # (issue #1242: a clean probe never merges).
        _commit(seed, "base.txt", "main\n", "main changes base.txt")
        _commit(seed, "new.txt", "from main\n", "main adds new.txt")
        _git(seed, "push", "-q", "origin", "main")
        # An untracked file the merge would overwrite: git aborts the merge
        # before it starts, with no unmerged path.
        (checkout / "new.txt").write_text("local\n", encoding="utf-8")

        result = _scaffold(checkout)

        assert not result.ok and not result.conflict
        assert "merge of origin/main" in result.detail
        assert not (checkout / ".git" / "MERGE_HEAD").exists()

    def test_continues_a_previous_round_from_a_shallow_checkout(self, tmp_path):
        """``actions/checkout`` clones at depth 1: without the unshallow the
        conflict probe of a previous round's branch has no merge base to work
        from, and the fallback merge fails with "unrelated histories"."""
        remote = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        seed = tmp_path / "seed"
        subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
        _git(seed, "config", "user.name", "t")
        _git(seed, "config", "user.email", "t@example.com")
        _git(seed, "remote", "add", "origin", remote.as_uri())
        _commit(seed, "base.txt", "base\n", "base")
        _git(seed, "checkout", "-q", "-b", BRANCH)
        _commit(seed, "work.txt", "work\n", "round 1")
        _git(seed, "checkout", "-q", "main")
        _commit(seed, "base.txt", "base\nmore\n", "main moves")
        _commit(seed, "other.txt", "other\n", "main moves again")
        _git(seed, "push", "-q", "origin", "main", BRANCH)

        work = tmp_path / "work"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", remote.as_uri(), str(work)],
            check=True,
        )
        _git(work, "checkout", "-q", "--detach", "HEAD")
        assert _git(work, "rev-parse", "--is-shallow-repository") == "true"

        env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        result = _scaffold(work, env=env)

        assert result.ok and not result.conflict, result.detail
        assert result.branch == BRANCH
        assert _git(work, "rev-parse", "--is-shallow-repository") == "false"
        assert (work / "work.txt").exists()
        # A clean probe leaves the branch as-is: main's changes stay out of it.
        assert not (work / "other.txt").exists()
        assert not _git(work, "log", "--merges", "--oneline")

    def test_installs_a_hook_refusing_workflow_commits(self, checkout):
        result = _scaffold(checkout)
        assert result.ok

        workflows = checkout / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yaml").write_text("on: [push]\n", encoding="utf-8")
        (checkout / "code.txt").write_text("code\n", encoding="utf-8")
        _git(checkout, "add", "-A")
        refused = subprocess.run(
            ["git", "-C", str(checkout), "commit", "-qm", "with workflow"],
            capture_output=True,
            text=True,
        )

        assert refused.returncode != 0
        assert ".github/workflows/ci.yaml" in refused.stderr
        _git(checkout, "restore", "--staged", ".github/workflows/")
        _git(checkout, "commit", "-qm", "code only")
        assert _git(checkout, "show", "--name-only", "--format=") == "code.txt"

    def test_skips_without_a_remote(self, tmp_path):
        work = tmp_path / "work"
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)

        result = _scaffold(work)

        assert result.ok and result.skipped
        assert result.detail == "no git remote"

    def test_scaffolds_from_a_detached_head(self, checkout):
        # A pinned-SHA checkout (this repo's own trigger workflow) is
        # detached: the feature branch is still created, from HEAD.
        head = _git(checkout, "rev-parse", "HEAD")
        _git(checkout, "checkout", "-q", "--detach", head)

        result = _scaffold(checkout)

        assert result.ok and not result.skipped
        assert result.branch == BRANCH
        assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH
        assert _git(checkout, "rev-parse", "HEAD") == head

    def test_scaffolds_from_a_detached_head_without_remote_refs(
        self, detached_checkout
    ):
        # The real pinned-SHA condition: detached at the base SHA with no
        # remote-tracking refs at all. The base must be fetched before the
        # branch can be created from it (issue #1138 round 8).
        assert not _git(detached_checkout, "branch", "-r")

        result = _scaffold(detached_checkout)

        assert result.ok and not result.skipped
        assert result.branch == BRANCH
        assert _git(detached_checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH
        assert _git(detached_checkout, "rev-parse", "HEAD") == _git(
            detached_checkout, "rev-parse", "origin/main"
        )

    def test_continues_a_remote_only_branch_from_a_detached_head(
        self, detached_checkout
    ):
        # Round 2 on the same issue: the remote branch carries round 1's
        # commits, the fresh checkout is detached at the base. The branch
        # must be continued (merged onto the base), never reset by
        # ``checkout -B``.
        base = _git(detached_checkout, "rev-parse", "HEAD")
        _git(detached_checkout, "checkout", "-q", "-b", BRANCH)
        _commit(detached_checkout, "work.txt", "work\n", "round 1")
        _git(detached_checkout, "push", "-q", "origin", BRANCH)
        round1 = _git(detached_checkout, "rev-parse", "HEAD")
        _git(detached_checkout, "checkout", "-q", "--detach", base)
        _git(detached_checkout, "update-ref", "-d", f"refs/remotes/origin/{BRANCH}")
        _git(detached_checkout, "branch", "-qD", BRANCH)

        result = _scaffold(detached_checkout)

        assert result.ok and not result.skipped
        assert result.branch == BRANCH
        assert _git(detached_checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH
        # Round 1's commit is still reachable: the branch was not reset.
        _git(detached_checkout, "merge-base", "--is-ancestor", round1, "HEAD")

    def test_skips_on_an_unborn_head(self, tmp_path):
        # A checkout with a remote but no commits has nothing to branch from.
        remote = tmp_path / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True
        )
        work = tmp_path / "work"
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
        _git(work, "remote", "add", "origin", remote.as_uri())

        result = _scaffold(work)

        assert result.ok and result.skipped
        assert result.detail == "unborn HEAD"

    def test_skips_without_an_issue_number(self, checkout):
        result = _scaffold(checkout, issue_number=0)

        assert result.ok and result.skipped

    def test_fails_closed_when_the_base_cannot_be_fetched(self, checkout):
        # The remote exposes no ``main`` (the fixture's remote does, so point
        # the scaffold at a base that does not exist).
        result = _scaffold(checkout, env={"GITHUB_BASE_REF": "nope"})

        assert not result.ok
        assert "could not fetch origin/nope" in result.detail

    def test_the_env_overrides_the_base_branch(self, checkout):
        seed = checkout.parent / "seed"
        _git(seed, "checkout", "-q", "-b", "trunk")
        _git(seed, "push", "-q", "origin", "trunk")

        result = _scaffold(checkout, env={"GITHUB_BASE_REF": "trunk"})

        assert result.ok
        assert "from origin/trunk (base " in result.detail
        assert _git(checkout, "rev-parse", "HEAD") == _git(
            checkout, "rev-parse", "origin/trunk"
        )

    def test_defaults_to_the_remote_head_symref(self, checkout):
        # A checkout whose ``origin/HEAD`` symref points elsewhere (a local
        # mirror of the remote's HEAD) scaffolds from that branch.
        seed = checkout.parent / "seed"
        _git(seed, "checkout", "-q", "-b", "develop")
        _git(seed, "push", "-q", "origin", "develop")
        _git(checkout, "fetch", "-q", "origin", "develop")
        _git(
            checkout,
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/develop",
        )

        result = _scaffold(checkout)

        assert result.ok
        assert "from origin/develop (base " in result.detail

    def test_defaults_to_main_without_a_remote_head_symref(self, checkout):
        # CI checkouts carry no ``origin/HEAD`` symref: the default base is
        # ``main``.
        result = _scaffold(checkout)

        assert result.ok
        assert "from origin/main (base " in result.detail

    def test_fails_closed_outside_a_git_checkout(self, tmp_path):
        result = _scaffold(tmp_path)

        assert not result.ok
        assert "is not a git checkout" in result.detail


class TestContinuationChecksOutTheBranch:
    """Issue #1268: a continuation round must land on the feature branch.

    ``actions/checkout`` leaves the runner on ``main`` (not detached) and the
    previous round's branch exists only on the remote. The early returns of
    the conflict-only scaffold (#1242) reported the branch as ready without
    checking it out, so the agent committed on ``main``.
    """

    @staticmethod
    def _round_one_on_the_remote(checkout: Path) -> str:
        _git(checkout, "checkout", "-q", "-b", BRANCH)
        _commit(checkout, "work.txt", "work\n", "round 1")
        _git(checkout, "push", "-q", "origin", BRANCH)
        round1 = _git(checkout, "rev-parse", "HEAD")
        # Fresh runner for round 2: on main, no local or tracking branch.
        _git(checkout, "checkout", "-q", "main")
        _git(checkout, "branch", "-qD", BRANCH)
        _git(checkout, "update-ref", "-d", f"refs/remotes/origin/{BRANCH}")
        return round1

    def test_an_up_to_date_remote_branch_is_checked_out(self, checkout):
        round1 = self._round_one_on_the_remote(checkout)

        result = _scaffold(checkout)

        assert result.ok and result.already_up_to_date
        assert "already contains origin/main" in result.detail
        assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH
        assert _git(checkout, "rev-parse", "HEAD") == round1

    def test_a_clean_probe_remote_branch_is_checked_out_unmerged(self, checkout):
        round1 = self._round_one_on_the_remote(checkout)
        seed = checkout.parent / "seed"
        _commit(seed, "main-only.txt", "main\n", "main moves on")
        _git(seed, "push", "-q", "origin", "main")

        result = _scaffold(checkout)

        assert result.ok and result.already_up_to_date
        assert "no conflicts" in result.detail
        assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH
        # Conflict-only (#1242): the clean base advance is not merged in.
        assert _git(checkout, "rev-parse", "HEAD") == round1

    def test_a_local_branch_is_checked_out_from_main(self, checkout):
        _git(checkout, "checkout", "-q", "-b", BRANCH)
        _commit(checkout, "work.txt", "work\n", "round 1")
        _git(checkout, "checkout", "-q", "main")

        result = _scaffold(checkout)

        assert result.ok
        assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH

    def test_a_scaffold_that_leaves_head_elsewhere_fails_closed(self, checkout):
        self._round_one_on_the_remote(checkout)
        scaffold = BranchScaffold(
            checkout, {}, issue_number=ISSUE_NUMBER, issue_title=ISSUE_TITLE
        )
        # A regression that reports the branch without checking it out.
        lying = ScaffoldResult(
            ok=True, already_up_to_date=True, detail="up to date", branch=BRANCH
        )
        with mock.patch.object(scaffold, "_prepare_branch", return_value=lying):
            result = scaffold.scaffold()

        assert not result.ok
        assert BRANCH in result.detail and "'main'" in result.detail


class TestStaleBaseIsVisible:
    """A branch left on an old base must not look current.

    A branch with no commits of its own follows origin/<base>; a branch with
    commits keeps its base (#1242) and says how far behind it is. Every note
    carries the base and head SHAs.
    """

    @staticmethod
    def _advance_main(checkout: Path, name: str) -> str:
        seed = checkout.parent / "seed"
        _commit(seed, name, f"{name}\n", f"main: {name}")
        _git(seed, "push", "-q", "origin", "main")
        return _git(seed, "rev-parse", "HEAD")

    @staticmethod
    def _workless_branch_on_the_remote(checkout: Path) -> None:
        """A branch cut from the current main with no commits of its own."""
        _git(checkout, "checkout", "-q", "-b", BRANCH)
        _git(checkout, "push", "-q", "origin", BRANCH)
        _git(checkout, "checkout", "-q", "main")
        _git(checkout, "branch", "-qD", BRANCH)
        _git(checkout, "update-ref", "-d", f"refs/remotes/origin/{BRANCH}")

    def test_workless_stale_branch_fast_forwards_to_origin_base(self, checkout):
        self._workless_branch_on_the_remote(checkout)
        new_main = self._advance_main(checkout, "main-2.txt")

        result = _scaffold(checkout)

        assert result.ok and result.fast_forwarded
        assert not result.already_up_to_date and not result.base_contained
        assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH
        assert _git(checkout, "rev-parse", "HEAD") == new_main
        assert result.base_sha == new_main
        assert result.head_sha == new_main
        assert result.behind == 0
        assert f"(base {new_main[:7]}, head {new_main[:7]})" in result.detail

    def test_create_path_starts_from_the_fetched_base(self, checkout):
        new_main = self._advance_main(checkout, "main-2.txt")
        # The work checkout still points at the old origin/main tip.
        assert _git(checkout, "rev-parse", "origin/main") != new_main

        result = _scaffold(checkout)

        assert result.ok and result.created
        assert _git(checkout, "rev-parse", "HEAD") == new_main
        assert result.base_sha == new_main
        assert f"created {BRANCH} from origin/main (base {new_main[:7]}" in result.detail

    def test_branch_with_own_commits_is_left_on_its_base_and_says_how_far_behind(
        self, checkout
    ):
        round1 = TestContinuationChecksOutTheBranch._round_one_on_the_remote(checkout)
        self._advance_main(checkout, "main-2.txt")

        result = _scaffold(checkout)

        assert result.ok and not result.fast_forwarded
        assert _git(checkout, "rev-parse", "HEAD") == round1
        assert result.behind == 1
        assert (
            "This branch is 1 commit behind the base; rebase or merge before "
            "applying a delivered workflow patch or opening the pull request."
        ) in result.detail

    def test_a_failed_base_refetch_is_noted_and_blocks_the_fast_forward(
        self, checkout, monkeypatch
    ):
        self._workless_branch_on_the_remote(checkout)
        self._advance_main(checkout, "main-2.txt")
        real_fetch = BranchScaffold._fetch_base
        calls: list[str] = []

        def fetch_once(scaffold, base):
            calls.append(base)
            return real_fetch(scaffold, base) if len(calls) == 1 else False

        monkeypatch.setattr(BranchScaffold, "_fetch_base", fetch_once)

        result = _scaffold(checkout)

        assert result.ok and not result.fast_forwarded
        assert "base re-fetch failed, origin/main may be stale" in result.detail
        assert _git(checkout, "rev-parse", "HEAD") != _git(checkout, "rev-parse", "origin/main")

    def test_a_long_scaffold_note_is_kept_whole_in_the_run_state(self):
        from nebuko.engine.run_loop import Engine

        long_detail = (
            "no conflicts merging origin/main into feature/issue-1407-multiple-repo-access"
            " (base 1234567, head 89abcde). "
            + (
                "This branch is 3 commits behind the base; rebase or merge before "
                "applying a delivered workflow patch or opening the pull request. "
            )
            * 40
        )
        full_sha = "a" * 40
        result = ScaffoldResult(
            ok=True,
            already_up_to_date=True,
            detail=long_detail,
            branch=BRANCH,
            base_sha=full_sha,
            head_sha="b" * 40,
            behind=3,
        )

        class _State:
            def __init__(self, current_context):
                self.current_context = current_context

            def model_copy(self, update):
                return _State(**{"current_context": update["current_context"]})

        recorded: dict = {}

        def record_git_action(state, status, **kwargs):
            recorded.update(kwargs)
            return state

        engine = SimpleNamespace(
            _scaffold_state={"result": result, "head_before": "b" * 40},
            env={},
            _record_git_action=record_git_action,
        )

        state = Engine._record_scaffold_branch(engine, _State({}))

        assert len(long_detail) > 5000
        assert recorded["detail"] == long_detail
        assert state.current_context["dev_branch_note"] == long_detail
        assert state.current_context["dev_branch_base_sha"] == full_sha
        assert state.current_context["dev_branch_head_sha"] == "b" * 40


    def test_a_fast_forwarded_branch_is_not_recorded_as_up_to_date(self):
        # Nothing committed was present: the dev step must not be told it is,
        # and the git action must not read as already applied.
        from nebuko.engine.lib.workflow_state.sub_domains.git_info.git_info import (
            GitActionStatus,
        )
        from nebuko.engine.run_loop import Engine

        result = ScaffoldResult(
            ok=True,
            fast_forwarded=True,
            detail="fast-forwarded dev to origin/main: it had no commits of its own",
            branch=BRANCH,
            base_sha="a" * 40,
            head_sha="a" * 40,
        )

        class _State:
            def __init__(self, current_context):
                self.current_context = current_context

            def model_copy(self, update):
                return _State(**{"current_context": update["current_context"]})

        recorded: dict = {}

        def record_git_action(state, status, **kwargs):
            recorded["status"] = status
            return state

        engine = SimpleNamespace(
            _scaffold_state={"result": result, "head_before": "b" * 40},
            env={},
            _record_git_action=record_git_action,
        )

        state = Engine._record_scaffold_branch(engine, _State({}))

        assert "dev_branch_up_to_date" not in state.current_context
        assert state.current_context["dev_branch_head_sha"] == "a" * 40
        assert recorded["status"] != GitActionStatus.ALREADY_APPLIED


class TestGitSubprocessEnv:
    """The git subprocess env must be bounded (E2BIG regression)."""

    def testgit_subprocess_env_drops_payload_vars(self):
        # An isolated ambient env: on a CI runner the real GITHUB_TOKEN would
        # otherwise differ from the overlaid value checked below.
        ambient = {"PATH": os.environ.get("PATH", ""), "AMBIENT_ONLY": "kept"}
        with mock.patch.dict(os.environ, ambient, clear=True):
            env = git_subprocess_env(
                {
                    "CONTEXT_BODIES": "x" * (1 << 21),
                    "STEP_INPUT_RESULTS": "...",
                    "GITHUB_TOKEN": "t",
                    "GIT_AUTHOR_NAME": "n",
                }
            )

        assert "CONTEXT_BODIES" not in env
        assert "STEP_INPUT_RESULTS" not in env
        assert env["GITHUB_TOKEN"] == "t"
        assert env["GIT_AUTHOR_NAME"] == "n"
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        # Based on the ambient environment, not the passed mapping.
        assert env["AMBIENT_ONLY"] == "kept"
        assert env["PATH"] == ambient["PATH"]

    def test_scaffold_succeeds_with_oversized_env(self, checkout):
        captured_env = {}
        real_run = subprocess.run

        def capturing_run(*args, **kwargs):
            if "env" in kwargs:
                captured_env.update(kwargs["env"])
            return real_run(*args, **kwargs)

        with mock.patch(
            "nebuko.engine.lib.git.branch_scaffold.subprocess.run",
            side_effect=capturing_run,
        ):
            result = _scaffold(
                checkout,
                env={"CONTEXT_BODIES": "x" * (2 << 20)},
            )

        assert result.ok
        assert "CONTEXT_BODIES" not in captured_env

    def test_scaffold_env_carries_token_keys(self, checkout):
        captured_env = {}
        real_run = subprocess.run

        def capturing_run(*args, **kwargs):
            if "env" in kwargs:
                captured_env.update(kwargs["env"])
            return real_run(*args, **kwargs)

        with mock.patch(
            "nebuko.engine.lib.git.branch_scaffold.subprocess.run",
            side_effect=capturing_run,
        ):
            result = _scaffold(
                checkout,
                env={"GITHUB_TOKEN": "tok"},
            )

        assert result.ok
        assert captured_env.get("GITHUB_TOKEN") == "tok"
