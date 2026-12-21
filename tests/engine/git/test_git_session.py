"""Git session guard: fail closed on credentials and on leftover work.

A credentials-less run used to finish green while every ``git push`` failed
(run 39625740695), and nothing guaranteed a session ended fully committed and
pushed. ``GitSessionGuard`` proves auth before the agent and the published tree
after it (issue #1089); these tests pin both entry points against real git.
"""

from __future__ import annotations

import subprocess

import pytest

from nebuko.engine.lib.git.git_session import (
    BENIGN_SKIPS,
    GIT_IDENTITY_EMAIL,
    GIT_IDENTITY_NAME,
    GitSessionGuard,
    GuardResult,
    git_identity_args,
)


def _git(root, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    """A bare 'github' remote the checkout pushes to."""
    path = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(path)], check=True, capture_output=True)
    return path


@pytest.fixture
def checkout(tmp_path, remote):
    """A local checkout with ``origin`` pointing at the bare remote."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "test")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "remote", "add", "origin", str(remote))
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-m", "initial")
    _git(path, "push", "-u", "origin", "main")
    return path


def _local_guard(path, env=None) -> GitSessionGuard:
    """A guard whose ``origin`` is a local path (never github/HTTPS)."""
    return GitSessionGuard(path, env or {})


# ── preflight ────────────────────────────────────────────────────


def test_preflight_passes_on_a_reachable_remote(checkout, remote):
    result = _local_guard(checkout).preflight()

    assert result.ok and not result.skipped
    # A working auth needs no token installed.
    config = _git(checkout, "config", "--local", "--list")
    assert "extraheader" not in config


def test_preflight_writes_the_repo_local_identity(checkout):
    result = _local_guard(checkout).preflight()

    assert result.ok
    # Literal values, not the module constants: the constants could drift and
    # the test would still pass (tautology flagged in review round 2).
    assert _git(checkout, "config", "--local", "user.name") == "nebuko-agent"
    assert _git(checkout, "config", "--local", "user.email") == (
        "350013676+nebuko-agent@users.noreply.github.com"
    )


def test_identity_args_default_to_the_nebuko_agent_account():
    """Attribution is metadata only: the default identity names nebuko-agent
    (issue #1306), so GitHub links the commit without a new credential."""
    assert git_identity_args({}) == [
        "-c",
        f"user.name={GIT_IDENTITY_NAME}",
        "-c",
        f"user.email={GIT_IDENTITY_EMAIL}",
    ]
    assert GIT_IDENTITY_NAME == "nebuko-agent"
    assert GIT_IDENTITY_EMAIL == "350013676+nebuko-agent@users.noreply.github.com"


def test_identity_args_honour_the_env_override():
    args = git_identity_args(
        {"NEBUKO_GIT_AUTHOR_NAME": "other", "NEBUKO_GIT_AUTHOR_EMAIL": "o@e.com"}
    )

    assert args == ["-c", "user.name=other", "-c", "user.email=o@e.com"]


def test_preflight_skips_without_a_remote(tmp_path):
    path = tmp_path / "norepo"
    path.mkdir()
    _git(path, "init", "-b", "main")

    result = _local_guard(path).preflight()

    assert result.ok and result.skipped
    assert result.detail in BENIGN_SKIPS


def test_preflight_fails_on_a_non_git_directory(tmp_path):
    path = tmp_path / "plain"
    path.mkdir()

    result = _local_guard(path).preflight()

    assert not result.ok and not result.skipped
    assert "not a git checkout" in result.detail


def test_preflight_refuses_a_token_for_a_non_github_remote(checkout, tmp_path):
    """A token extraheader cannot authenticate an arbitrary host."""
    broken = tmp_path / "missing.git"
    _git(checkout, "remote", "set-url", "origin", str(broken))

    result = _local_guard(checkout, {"NEBUKO_GIT_TOKEN": "secret"}).preflight()

    assert not result.ok
    assert "cannot authenticate" in result.detail
    # The token is still installed only for github HTTPS; nothing leaked.
    assert "secret" not in result.detail


def test_preflight_reports_the_env_var_to_set_without_a_token(checkout):
    guard = _local_guard(checkout)
    guard._remote_url = lambda: "https://github.com/acme/repo.git"  # type: ignore[method-assign]
    guard._verify_remote = lambda: "authentication failed"  # type: ignore[method-assign]

    result = guard.preflight()

    assert not result.ok
    assert "NEBUKO_GIT_TOKEN" in result.detail
    assert "https://github.com/acme/repo.git" in result.detail


def test_preflight_names_the_remote_for_a_non_github_failure(checkout):
    guard = _local_guard(checkout)
    guard._verify_remote = lambda: "host unreachable"  # type: ignore[method-assign]

    result = guard.preflight()

    assert not result.ok
    assert "configure credentials for" in result.detail
    assert "host unreachable" in result.detail


def test_preflight_installs_the_token_and_reprobes(checkout):
    installed: list[list[str]] = []
    guard = GitSessionGuard(checkout, {"NEBUKO_GIT_TOKEN": "tok-123"})
    probes = iter(["boom", None])

    guard._configure_identity = lambda: None  # type: ignore[method-assign]
    guard._verify_remote = lambda: next(probes)  # type: ignore[method-assign]
    guard._is_token_remote = lambda url: True  # type: ignore[method-assign]
    guard._install_credentials = lambda: installed.append(["token"]) or True  # type: ignore[method-assign]

    result = guard.preflight()

    assert result.ok
    assert installed == [["token"]]


def test_install_credentials_encodes_the_token(checkout):
    guard = GitSessionGuard(checkout, {"NEBUKO_GIT_TOKEN": "tok-123"})

    assert guard._install_credentials() is True
    header = _git(
        checkout, "config", "--local", "http.https://github.com/.extraheader"
    )
    assert header.startswith("AUTHORIZATION: basic ")
    assert "tok-123" not in header


def test_token_precedence_prefers_the_dedicated_variable(checkout):
    guard = GitSessionGuard(
        checkout, {"GH_TOKEN": "gh", "NEBUKO_GIT_TOKEN": "dedicated"}
    )

    assert guard._resolve_token() == "dedicated"
    assert GitSessionGuard(checkout, {"GITHUB_TOKEN": "g"})._resolve_token() == "g"
    assert GitSessionGuard(checkout, {})._resolve_token() is None


def test_ensure_push_auth_installs_token_after_probe_failure(checkout):
    """A failed probe on a github HTTPS remote installs the env token (#1134)."""
    guard = GitSessionGuard(checkout, {"GH_TOKEN": "tok-1134"})
    guard._remote_url = lambda: "https://github.com/o/r"  # type: ignore[method-assign]
    probes = iter(["authentication failed", None])
    guard._verify_remote = lambda: next(probes)  # type: ignore[method-assign]

    assert guard._ensure_push_auth() is None
    assert guard._token_installed
    header = _git(
        checkout, "config", "--local", "http.https://github.com/.extraheader"
    )
    assert header.startswith("AUTHORIZATION: basic ")
    assert "tok-1134" not in header


# ── finalize ─────────────────────────────────────────────────────


def test_finalize_passes_a_clean_pushed_tree(checkout):
    result = _local_guard(checkout).finalize(expected_branch="main")

    assert result.ok and not result.skipped


def test_finalize_fails_on_a_detached_head_when_a_branch_was_scaffolded(checkout):
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("w\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")
    # Detach at a commit that is not the branch tip: nothing to re-attach to.
    _git(checkout, "checkout", "--detach", "HEAD~1")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert not result.ok
    assert "detached HEAD" in result.detail and "feature/x" in result.detail
    # A diverged HEAD is never forced onto the branch.
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"


def test_finalize_reattaches_a_detached_head_at_the_branch_tip(checkout):
    """Repro of run 42288598222 (issue #1351): a script step runs
    ``use-session-branch.sh``, whose ``git checkout --detach origin/<branch>``
    leaves HEAD at the branch tip. That must not fail the run.
    """
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("w\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")
    _git(checkout, "push", "origin", "feature/x")
    _git(checkout, "checkout", "--detach", "origin/feature/x")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert result.ok, result.detail
    assert "re-attached from detached HEAD" in result.detail
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "feature/x"
    assert _git(checkout, "rev-parse", "HEAD") == _git(
        checkout, "ls-remote", "origin", "refs/heads/feature/x"
    ).split()[0]


def test_finalize_reattaches_at_the_origin_tip_when_local_is_ahead(checkout):
    """Detached at the origin tip while the local branch holds unpushed commits:
    a plain checkout re-attaches it and the local commits are kept (issue #1351)."""
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("w\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")
    _git(checkout, "push", "origin", "feature/x")
    (checkout / "more.txt").write_text("m\n", encoding="utf-8")
    _git(checkout, "add", "more.txt")
    _git(checkout, "commit", "-m", "more")
    local_tip = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "checkout", "--detach", "origin/feature/x")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert result.ok, result.detail
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "feature/x"
    # The local branch keeps its unpushed commit; the checkout is not reset.
    assert _git(checkout, "rev-parse", "feature/x") == local_tip


def test_finalize_reattaches_a_detached_descendant_and_pushes_it(checkout):
    """Detached at the tip, then a new commit made while detached: the branch
    moves up to it, the commit is kept, and it is pushed."""
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("w\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")
    _git(checkout, "push", "origin", "feature/x")
    _git(checkout, "checkout", "--detach", "origin/feature/x")
    (checkout / "fix.txt").write_text("f\n", encoding="utf-8")
    _git(checkout, "add", "fix.txt")
    _git(checkout, "commit", "-m", "fix while detached")
    new_tip = _git(checkout, "rev-parse", "HEAD")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert result.ok, result.detail
    assert "re-attached from detached HEAD" in result.detail
    assert "descendant" in result.detail
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "feature/x"
    assert _git(checkout, "rev-parse", "feature/x") == new_tip
    assert _git(checkout, "ls-remote", "origin", "refs/heads/feature/x").split()[0] == new_tip


def test_finalize_names_the_trigger_in_the_reflog_detail(checkout):
    """The detaching checkout is on record in the detail, so the next
    occurrence names its trigger (issue #1532 diagnostics)."""
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("w\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")
    _git(checkout, "push", "origin", "feature/x")
    _git(checkout, "checkout", "--detach", "origin/feature/x")
    (checkout / "fix.txt").write_text("f\n", encoding="utf-8")
    _git(checkout, "add", "fix.txt")
    _git(checkout, "commit", "-m", "fix while detached")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert result.ok, result.detail
    assert "checkout: moving from feature/x to origin/feature/x" in result.detail


def test_finalize_fails_safe_when_the_ancestry_check_errors(checkout, monkeypatch):
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("w\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")
    _git(checkout, "push", "origin", "feature/x")
    (checkout / "fix.txt").write_text("f\n", encoding="utf-8")
    _git(checkout, "add", "fix.txt")
    _git(checkout, "commit", "-m", "fix")
    _git(checkout, "checkout", "--detach", "feature/x")
    (checkout / "lost.txt").write_text("l\n", encoding="utf-8")
    _git(checkout, "add", "lost.txt")
    _git(checkout, "commit", "-m", "detached work")
    detached = _git(checkout, "rev-parse", "HEAD")

    guard = _local_guard(checkout)
    real_run = guard._run_git

    def broken_ancestry(args, timeout=30):
        if args[:1] == ["merge-base"]:
            raise RuntimeError("git merge-base failed (128): simulated")
        return real_run(args, timeout)

    monkeypatch.setattr(guard, "_run_git", broken_ancestry)
    result = guard.finalize(expected_branch="feature/x")

    assert not result.ok
    assert detached[:12] in result.detail
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(checkout, "rev-parse", "HEAD") == detached


def test_finalize_reattaches_a_remote_only_branch(checkout):
    _git(checkout, "checkout", "-b", "feature/x")
    _git(checkout, "push", "origin", "feature/x")
    _git(checkout, "checkout", "main")
    _git(checkout, "branch", "-D", "feature/x")
    _git(checkout, "checkout", "--detach", "origin/feature/x")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert result.ok, result.detail
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "feature/x"


def test_finalize_fails_when_the_detached_head_diverged_from_the_branch(checkout):
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("w\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")
    _git(checkout, "push", "origin", "feature/x")
    _git(checkout, "checkout", "--detach", "main")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert not result.ok
    assert "detached HEAD" in result.detail and "feature/x" in result.detail
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"


def test_finalize_fails_when_the_session_switched_branch(checkout):
    _git(checkout, "checkout", "-b", "feature/other")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert not result.ok
    assert "feature/other" in result.detail


def test_finalize_abandons_leftovers_when_the_session_switched_branch(checkout):
    """Repro of the code loss in run 41354010528 (issue #1252).

    The agent commits on the scaffolded branch, then a mid-session
    ``git checkout -b`` strands both the commit and a dirty leftover:
    finalize fails on the branch mismatch without recovering either.
    """
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("work\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "session work")
    _git(checkout, "checkout", "-b", "feature/other")
    (checkout / "loose.txt").write_text("uncommitted\n", encoding="utf-8")
    scaffolded_head = _git(checkout, "rev-parse", "feature/x")

    result = _local_guard(checkout).finalize(expected_branch="feature/x")

    assert not result.ok
    assert "feature/other" in result.detail and "feature/x" in result.detail
    # The code-loss assertion: neither branch carries the work forward.
    assert _git(checkout, "rev-parse", "feature/x") == scaffolded_head
    assert _git(checkout, "status", "--porcelain") != ""
    remote_heads = _git(checkout, "ls-remote", "origin")
    assert "feature/x" not in remote_heads and "feature/other" not in remote_heads


def test_finalize_without_expected_branch_still_skips_a_detached_head(checkout):
    _git(checkout, "checkout", "--detach")

    result = _local_guard(checkout).finalize()

    assert result.ok and result.skipped


def test_finalize_reports_when_no_new_commit_was_made(checkout):
    guard = _local_guard(checkout)
    before = guard.head_sha()

    unchanged = guard.finalize(expected_branch="main", head_before=before)
    (checkout / "new.txt").write_text("n\n", encoding="utf-8")
    committed = guard.finalize(expected_branch="main", head_before=before)

    assert "no new commit" in unchanged.detail
    assert committed.ok and "no new commit" not in committed.detail


def test_finalize_commits_and_pushes_leftovers(checkout, remote):
    (checkout / "left.txt").write_text("left\n", encoding="utf-8")
    _git(checkout, "checkout", "-b", "feature/x")

    result = _local_guard(checkout).finalize()

    assert result.ok, result.detail
    assert _git(checkout, "status", "--porcelain") == ""
    assert _git(checkout, "rev-parse", "HEAD") == _git(
        remote, "rev-parse", "feature/x"
    )
    author = _git(checkout, "log", "-1", "--format=%an <%ae>")
    assert author == "nebuko-agent <350013676+nebuko-agent@users.noreply.github.com>"


def test_finalize_respects_gitignore(checkout, remote):
    (checkout / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _git(checkout, "add", ".gitignore")
    _git(checkout, "commit", "-m", "ignore logs")
    _git(checkout, "push", "origin", "main")
    (checkout / "debug.log").write_text("noise\n", encoding="utf-8")
    (checkout / "kept.txt").write_text("keep\n", encoding="utf-8")

    result = _local_guard(checkout).finalize(expected_branch="main")

    assert result.ok, result.detail
    assert (checkout / "debug.log").exists()
    tracked = _git(checkout, "ls-files")
    assert "kept.txt" in tracked and "debug.log" not in tracked


def test_finalize_fails_when_the_push_is_rejected(checkout, remote):
    _git(checkout, "checkout", "-b", "feature/y")
    # Advance the remote branch out of band: a non-fast-forward push fails.
    other = checkout.parent / "other"
    subprocess.run(["git", "clone", str(remote), str(other)], check=True, capture_output=True)
    _git(other, "config", "user.name", "test")
    _git(other, "config", "user.email", "test@example.com")
    _git(other, "checkout", "-b", "feature/y")
    (other / "theirs.txt").write_text("theirs\n", encoding="utf-8")
    _git(other, "add", "theirs.txt")
    _git(other, "commit", "-m", "theirs")
    _git(other, "push", "origin", "feature/y")
    (checkout / "mine.txt").write_text("mine\n", encoding="utf-8")

    result = _local_guard(checkout).finalize()

    assert not result.ok
    assert "could not push feature/y" in result.detail


def test_finalize_skips_without_a_remote(tmp_path):
    path = tmp_path / "norepo"
    path.mkdir()
    _git(path, "init", "-b", "main")

    result = _local_guard(path).finalize()

    assert result.ok and result.skipped


def test_finalize_never_raises_outside_a_checkout(tmp_path):
    path = tmp_path / "plain"
    path.mkdir()

    result = _local_guard(path).finalize()

    assert result.ok and result.skipped


def test_finalize_keeps_the_token_out_of_the_detail(checkout):
    guard = GitSessionGuard(checkout, {"NEBUKO_GIT_TOKEN": "tok-secret"})
    guard._push_branch = lambda branch: "could not push: rejected"  # type: ignore[method-assign]
    (checkout / "left.txt").write_text("left\n", encoding="utf-8")

    result = guard.finalize()

    assert not result.ok
    assert "tok-secret" not in result.detail


def test_finalize_reports_actionable_detail_when_auth_cannot_be_restored(checkout):
    """On a token host an unrestorable probe failure is fatal, before any push."""
    guard = GitSessionGuard(checkout, {"NEBUKO_GIT_TOKEN": "tok-secret"})
    guard._remote_url = lambda: "https://github.com/o/r"  # type: ignore[method-assign]
    guard._verify_remote = lambda: "could not read Username"  # type: ignore[method-assign]
    pushed: list[str] = []
    guard._push_branch = lambda branch: pushed.append(branch) or ""  # type: ignore[method-assign]
    (checkout / "left.txt").write_text("left\n", encoding="utf-8")

    result = guard.finalize(expected_branch="main")

    assert not result.ok
    assert "cannot authenticate" in result.detail
    assert "NEBUKO_GIT_TOKEN" in result.detail
    assert "tok-secret" not in result.detail
    assert pushed == []


def test_guard_result_defaults_are_a_clean_pass():
    result = GuardResult(ok=True)

    assert not result.skipped and result.detail == ""


def test_run_git_disables_terminal_prompt(checkout, monkeypatch):
    """A credentials-less git fails fast instead of blocking on a prompt."""
    captured: dict = {}

    def fake_run(args, **kwargs):
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    GitSessionGuard(checkout, {})._run_git(["status"])

    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_finalize_reports_the_commit_it_made_for_leftovers(checkout):
    (checkout / "leftover.txt").write_text("wip\n", encoding="utf-8")

    result = _local_guard(checkout).finalize(expected_branch="main")

    assert result.ok, result.detail
    assert result.auto_commit
    assert _git(checkout, "rev-parse", "--short", "HEAD").startswith(result.auto_commit)


def test_finalize_reports_no_commit_on_a_clean_tree(checkout):
    result = _local_guard(checkout).finalize(expected_branch="main")

    assert result.ok, result.detail
    assert result.auto_commit == ""


def test_check_branch_passes_on_the_scaffolded_branch(checkout):
    _git(checkout, "checkout", "-b", "feature/x")

    assert _local_guard(checkout).check_branch("feature/x").ok


def test_check_branch_fails_when_the_session_switched_branch(checkout):
    _git(checkout, "checkout", "-b", "feature/other")

    result = _local_guard(checkout).check_branch("feature/x")

    assert not result.ok
    assert "feature/other" in result.detail and "feature/x" in result.detail


def test_check_branch_fails_on_a_detached_head_away_from_the_branch(checkout):
    _git(checkout, "checkout", "-b", "feature/x")
    (checkout / "work.txt").write_text("w\n", encoding="utf-8")
    _git(checkout, "add", "work.txt")
    _git(checkout, "commit", "-m", "work")
    _git(checkout, "checkout", "--detach", "HEAD~1")

    result = _local_guard(checkout).check_branch("feature/x")

    assert not result.ok
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"

