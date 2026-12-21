"""Tests for the deterministic PR fallback (graceful interruption, issue #489).

All git/gh interactions are mocked at the subprocess boundary — no network
or real git mutations in unit tests.
"""

import contextlib
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr import (
    ENGINE_OWNED_PATHS,
    EnsurePrResult,
    _append_closes_line,
    _default_base,
    _fetch_pr_body,
    _find_pr_for_branch,
    _issue_number_from_env,
    _pr_number_from_url,
    _dirty_paths,
    _needs_push,
    _prepare_publish,
    _repo_root,
    _run_gh,
    _run_git,
    ensure_issue_link,
    ensure_pr,
    pr_title,
)
from nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr import PublishSplit
from nebuko.engine.lib.agent_script.features.ensure_pr.workflow_patch import (
    PATCH_FILENAME,
    WORKFLOW_DIR,
)


def _porcelain_z(text: str) -> str:
    """Render human porcelain as ``git status --porcelain -z`` does.

    ``-z`` drops the space between the XY columns and the path and uses NUL
    terminators, so ``" M a.py"`` becomes ``" M" + "a.py" + ``\\0``. Text that
    already is in the raw form (it contains a NUL — e.g. a rename block built
    by :func:`_porcelain_z_renames`) is passed through untouched, because the
    ``line[:2] + line[3:]`` rewrite below would eat the first character.
    """
    if "\0" in text:
        return text
    return "".join(line[:2] + line[3:] + "\0" for line in text.splitlines())


def _default_git_response(args, **kwargs):
    """Simulate a git CLI for the common ensure_pr scenarios."""
    joined = " ".join(args)
    if joined.startswith("remote get-url"):
        return "git@github.com:acme/repo.git"
    if joined == "remote":
        return "origin"
    if joined.startswith("rev-parse --abbrev-ref HEAD"):
        return "feature/issue-489-graceful"
    if joined.startswith("status --porcelain"):
        return _porcelain_z(" M some_file.py\n?? new_file.py")
    if joined.startswith("rev-parse") and "@{upstream}" in joined:
        return ""  # no upstream yet → push needs --set-upstream
    if joined.startswith("rev-parse"):
        return "abc123def456"
    if joined.startswith("merge-base --is-ancestor HEAD"):
        raise RuntimeError(f"git {joined} failed (1): ")  # HEAD is ahead of base
    if joined.startswith("diff --name-only") and "@{u}" not in joined:
        return "some_file.py"
    if joined.startswith("ls-remote"):
        return f"abc123def456\trefs/heads/{args[-1]}"
    return ""


def _default_gh_response(args, **kwargs):
    joined = " ".join(args)
    if joined.startswith("pr list"):
        return "https://github.com/acme/repo/pull/101"
    if joined.startswith("pr create"):
        return "https://github.com/acme/repo/pull/102"
    return ""


class TestHelpers(unittest.TestCase):
    def test_issue_number_valid(self):
        with patch.dict("os.environ", {"TARGET_NUMBER": "489"}):
            self.assertEqual(_issue_number_from_env(), 489)

    def test_issue_number_unset(self):
        saved = os.environ.pop("TARGET_NUMBER", None)
        try:
            self.assertIsNone(_issue_number_from_env())
        finally:
            if saved is not None:
                os.environ["TARGET_NUMBER"] = saved

    def test_issue_number_zero_is_treated_as_absent(self):
        # TARGET_NUMBER is normalized to "0" when no target issue exists —
        # a "Closes #0" would be a dangling reference, so treat it as None.
        with patch.dict("os.environ", {"TARGET_NUMBER": "0"}):
            self.assertIsNone(_issue_number_from_env())

    def test_issue_number_invalid(self):
        with patch.dict("os.environ", {"TARGET_NUMBER": "not-an-int"}):
            self.assertIsNone(_issue_number_from_env())

    def test_default_base_prefers_github_base_ref(self):
        with patch.dict("os.environ", {"GITHUB_BASE_REF": "develop"}):
            self.assertEqual(_default_base(), "develop")

    def test_default_base_queries_api_when_base_ref_empty(self):
        # On issues/issue_comment/workflow_call triggers GITHUB_BASE_REF is
        # unset — the repo's default branch must come from the API. ``gh``
        # resolves the repo from the ambient git context, so the call uses
        # the {owner}/{repo} template.
        saved = os.environ.pop("GITHUB_BASE_REF", None)

        def gh_out(args, **k):
            if args[0] == "api":
                return '"develop"'
            return ""

        with patch("nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh",
                   side_effect=gh_out) as gh_mock:
            try:
                self.assertEqual(_default_base(), "develop")
            finally:
                if saved is not None:
                    os.environ["GITHUB_BASE_REF"] = saved
        api_calls = [
            c for c in gh_mock.call_args_list
            if c.args and c.args[0][0] == "api"
        ]
        self.assertEqual(len(api_calls), 1)
        self.assertIn("repos/{owner}/{repo}", " ".join(api_calls[0].args[0]))

    def test_default_base_falls_back_to_main_on_api_failure(self):
        saved = os.environ.pop("GITHUB_BASE_REF", None)
        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh",
            side_effect=RuntimeError("gh api failed"),
        ):
            try:
                self.assertEqual(_default_base(), "main")
            finally:
                if saved is not None:
                    os.environ["GITHUB_BASE_REF"] = saved

    def test_default_base_falls_back_to_main_on_api_timeout(self):
        # A hung gh api query must also degrade to "main" (never escape
        # into the ensure_pr error path), per issue #489 review feedback.
        from subprocess import TimeoutExpired

        saved = os.environ.pop("GITHUB_BASE_REF", None)
        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh",
            side_effect=TimeoutExpired(cmd=["gh", "api"], timeout=120),
        ):
            try:
                self.assertEqual(_default_base(), "main")
            finally:
                if saved is not None:
                    os.environ["GITHUB_BASE_REF"] = saved

    def test_find_pr_for_branch_returns_url(self):
        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh",
            side_effect=_default_gh_response,
        ):
            url = _find_pr_for_branch("feature/x")
        self.assertEqual(url, "https://github.com/acme/repo/pull/101")

    def test_find_pr_for_branch_none_when_empty(self):
        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh",
            return_value="",
        ):
            self.assertIsNone(_find_pr_for_branch("feature/x"))

    def test_repo_root_reads_gfa_repo_root(self):
        with patch.dict("os.environ", {"GFA_REPO_ROOT": "/real/checkout"}):
            self.assertEqual(_repo_root(), "/real/checkout")

    def test_repo_root_absent_or_blank_is_none(self):
        # Absent or blank ⇒ inherit the process cwd (previous behaviour).
        saved = os.environ.pop("GFA_REPO_ROOT", None)
        try:
            self.assertIsNone(_repo_root())
            os.environ["GFA_REPO_ROOT"] = "   "
            self.assertIsNone(_repo_root())
        finally:
            os.environ.pop("GFA_REPO_ROOT", None)
            if saved is not None:
                os.environ["GFA_REPO_ROOT"] = saved

    def test_run_git_runs_in_the_repo_root(self):
        """#766: git must target the checkout, not the host's temporary cwd."""
        fake = subprocess.CompletedProcess(["git", "remote"], 0, "origin\n", "")
        with patch.object(subprocess, "run", return_value=fake) as run_mock, patch.dict(
            "os.environ", {"GFA_REPO_ROOT": "/real/checkout"}
        ):
            self.assertEqual(_run_git(["remote"]), "origin")
        self.assertEqual(run_mock.call_args.kwargs["cwd"], "/real/checkout")

    def test_run_gh_runs_in_the_repo_root(self):
        fake = subprocess.CompletedProcess(["gh", "pr", "list"], 0, "url\n", "")
        with patch.object(subprocess, "run", return_value=fake) as run_mock, patch.dict(
            "os.environ", {"GFA_REPO_ROOT": "/real/checkout"}
        ):
            self.assertEqual(_run_gh(["pr", "list"]), "url")
        self.assertEqual(run_mock.call_args.kwargs["cwd"], "/real/checkout")

    def test_run_git_inherits_cwd_without_repo_root(self):
        saved = os.environ.pop("GFA_REPO_ROOT", None)
        fake = subprocess.CompletedProcess(["git", "remote"], 0, "origin\n", "")
        try:
            with patch.object(subprocess, "run", return_value=fake) as run_mock:
                _run_git(["remote"])
            self.assertIsNone(run_mock.call_args.kwargs["cwd"])
        finally:
            if saved is not None:
                os.environ["GFA_REPO_ROOT"] = saved

    def test_run_git_honours_an_explicit_cwd(self):
        fake = subprocess.CompletedProcess(["git", "remote"], 0, "origin\n", "")
        with patch.object(subprocess, "run", return_value=fake) as run_mock, patch.dict(
            "os.environ", {"GFA_REPO_ROOT": "/real/checkout"}
        ):
            _run_git(["remote"], cwd="/explicit")
        self.assertEqual(run_mock.call_args.kwargs["cwd"], "/explicit")


class TestIssueLinking(unittest.TestCase):
    """Idempotent PR↔issue linking (issue #1280).

    Given a resolved PR URL and a target issue number, when the PR body
    lacks a closing reference, then `gh pr edit` appends `Closes #N`; when
    the link already exists (or there is nothing to link), nothing is edited.
    """

    def test_pr_number_from_url_valid(self):
        self.assertEqual(
            _pr_number_from_url("https://github.com/acme/repo/pull/101"), "101"
        )

    def test_pr_number_from_url_invalid(self):
        self.assertIsNone(_pr_number_from_url("https://github.com/acme/repo"))
        self.assertIsNone(_pr_number_from_url(""))

    def test_append_closes_line_appends_when_missing(self):
        body = _append_closes_line("Work done.", 489)
        self.assertIn("Closes #489", body)
        self.assertTrue(body.startswith("Work done."))

    def test_append_closes_line_idempotent(self):
        body = "Summary text.\n\nCloses #489"
        self.assertEqual(_append_closes_line(body, 489), body)

    def test_ensure_issue_link_skips_without_issue_number(self):
        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh"
        ) as gh_mock:
            result = ensure_issue_link(
                "https://github.com/acme/repo/pull/101", None, repo="acme/repo"
            )
        self.assertFalse(result)
        gh_mock.assert_not_called()

    def test_ensure_issue_link_appends_via_pr_edit(self):
        def gh_out(args, **k):
            if args[:2] == ["pr", "view"]:
                return "Agent-authored body."
            return ""

        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh",
            side_effect=gh_out,
        ) as gh_mock:
            result = ensure_issue_link(
                "https://github.com/acme/repo/pull/101", 489, repo="acme/repo"
            )
        self.assertTrue(result)
        edit_calls = [
            c for c in gh_mock.call_args_list
            if c.args and c.args[0][:2] == ["pr", "edit"]
        ]
        self.assertEqual(len(edit_calls), 1)
        edit_args = edit_calls[0].args[0]
        self.assertEqual(edit_args[edit_args.index("--repo") + 1], "acme/repo")
        body = edit_args[edit_args.index("--body") + 1]
        self.assertIn("Closes #489", body)
        self.assertTrue(edit_calls[0].kwargs.get("mutative"))

    def test_ensure_issue_link_no_edit_when_already_linked(self):
        def gh_out(args, **k):
            if args[:2] == ["pr", "view"]:
                return "Body.\n\nCloses #489"
            return ""

        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh",
            side_effect=gh_out,
        ) as gh_mock:
            result = ensure_issue_link(
                "https://github.com/acme/repo/pull/101", 489, repo="acme/repo"
            )
        self.assertTrue(result)
        self.assertFalse(
            any(
                c.args and c.args[0][:2] == ["pr", "edit"]
                for c in gh_mock.call_args_list
            )
        )

    def test_existing_pr_without_link_gets_patched(self):
        # Full ensure_pr flow: the PR already exists (reused), its body lacks
        # the closing reference → ensure_pr patches it via gh pr edit.
        def gh_out(args, **k):
            joined = " ".join(args)
            if joined.startswith("pr list"):
                return "https://github.com/acme/repo/pull/101"
            if joined.startswith("pr view"):
                return "_Opened by the nebuko engine for the agent's work._"
            return ""

        env = {"TARGET_NUMBER": "489", "GITHUB_BASE_REF": "main"}
        git_p, gh_p = TestEnsurePr._mock_runners(
            unittest.TestCase(), git_out=_default_git_response, gh_out=gh_out
        )
        with git_p, gh_p as gh_mock, patch.dict("os.environ", env):
            result = ensure_pr()
        self.assertFalse(result.error)
        edit_calls = [
            c for c in gh_mock.call_args_list
            if c.args and c.args[0][:2] == ["pr", "edit"]
        ]
        self.assertEqual(len(edit_calls), 1)
        edit_args = edit_calls[0].args[0]
        body = edit_args[edit_args.index("--body") + 1]
        self.assertIn("Closes #489", body)

    def test_existing_pr_with_link_untouched(self):
        # Full flow: the reused PR body already carries Closes #489 → no edit.
        def gh_out(args, **k):
            joined = " ".join(args)
            if joined.startswith("pr list"):
                return "https://github.com/acme/repo/pull/101"
            if joined.startswith("pr view"):
                return "_Opened by the nebuko engine for the agent's work._\n\nCloses #489"
            return ""

        env = {"TARGET_NUMBER": "489", "GITHUB_BASE_REF": "main"}
        git_p, gh_p = TestEnsurePr._mock_runners(
            unittest.TestCase(), git_out=_default_git_response, gh_out=gh_out
        )
        with git_p, gh_p as gh_mock, patch.dict("os.environ", env):
            result = ensure_pr()
        self.assertFalse(result.error)
        self.assertFalse(
            any(
                c.args and c.args[0][:2] == ["pr", "edit"]
                for c in gh_mock.call_args_list
            )
        )

    def test_new_pr_with_link_not_re_edited(self):
        # Full flow: a fresh PR is opened with Closes #489 in its body; the
        # post-resolution link step must not issue a second (edit) mutation.
        def gh_out(args, **k):
            joined = " ".join(args)
            if joined.startswith("pr list"):
                return ""
            if joined.startswith("pr create"):
                return "https://github.com/acme/repo/pull/102"
            if joined.startswith("pr view"):
                return "_Opened by the nebuko engine for the agent's work._\n\nCloses #489"
            return ""

        env = {"TARGET_NUMBER": "489", "GITHUB_BASE_REF": "main"}
        git_p, gh_p = TestEnsurePr._mock_runners(
            unittest.TestCase(), git_out=_default_git_response, gh_out=gh_out
        )
        with git_p, gh_p as gh_mock, patch.dict("os.environ", env):
            result = ensure_pr()
        self.assertFalse(result.error)
        self.assertFalse(
            any(
                c.args and c.args[0][:2] == ["pr", "edit"]
                for c in gh_mock.call_args_list
            )
        )

    def test_engine_issue_number_links_new_pr_without_env(self):
        # The trigger's number reaches ensure_pr directly: TARGET_NUMBER unset.
        def gh_out(args, **k):
            joined = " ".join(args)
            if joined.startswith("pr list"):
                return ""
            if joined.startswith("pr create"):
                return "https://github.com/acme/repo/pull/102"
            return ""

        git_p, gh_p = TestEnsurePr._mock_runners(
            unittest.TestCase(), git_out=_default_git_response, gh_out=gh_out
        )
        with git_p, gh_p as gh_mock, patch.dict("os.environ", {"GITHUB_BASE_REF": "main"}):
            os.environ.pop("TARGET_NUMBER", None)
            result = ensure_pr(issue_number=489, repo="acme/repo")
        self.assertFalse(result.error)
        create = next(c for c in gh_mock.call_args_list if c.args[0][:2] == ["pr", "create"])
        body = create.args[0][create.args[0].index("--body") + 1]
        self.assertIn("Closes #489", body)

    def test_issue_in_another_repo_is_linked_qualified(self):
        def gh_out(args, **k):
            joined = " ".join(args)
            if joined.startswith("pr list"):
                return ""
            if joined.startswith("pr create"):
                return "https://github.com/acme/repo/pull/102"
            return ""

        git_p, gh_p = TestEnsurePr._mock_runners(
            unittest.TestCase(), git_out=_default_git_response, gh_out=gh_out
        )
        with git_p, gh_p as gh_mock, patch.dict("os.environ", {"GITHUB_BASE_REF": "main"}):
            os.environ.pop("TARGET_NUMBER", None)
            ensure_pr(issue_number=489, repo="acme/repo", issue_repo="acme/other")
        create = next(c for c in gh_mock.call_args_list if c.args[0][:2] == ["pr", "create"])
        body = create.args[0][create.args[0].index("--body") + 1]
        self.assertIn("Closes acme/other#489", body)

    def test_existing_pr_without_link_repaired_from_engine_number(self):
        def gh_out(args, **k):
            joined = " ".join(args)
            if joined.startswith("pr list"):
                return "https://github.com/acme/repo/pull/101"
            if joined.startswith("pr view"):
                return "_Opened by the nebuko engine for the agent's work._"
            return ""

        git_p, gh_p = TestEnsurePr._mock_runners(
            unittest.TestCase(), git_out=_default_git_response, gh_out=gh_out
        )
        with git_p, gh_p as gh_mock, patch.dict("os.environ", {"GITHUB_BASE_REF": "main"}):
            os.environ.pop("TARGET_NUMBER", None)
            result = ensure_pr(issue_number=489, repo="acme/repo")
        self.assertFalse(result.error)
        edit = next(c for c in gh_mock.call_args_list if c.args and c.args[0][:2] == ["pr", "edit"])
        body = edit.args[0][edit.args[0].index("--body") + 1]
        self.assertIn("Closes #489", body)


class TestDirtyPaths(unittest.TestCase):
    def test_engine_owned_handoff_path_is_never_agent_work(self):
        self.assertIn(".nebuko/handoff.md", ENGINE_OWNED_PATHS)
        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_git",
            return_value=_porcelain_z("?? .nebuko/handoff.md\n M src/a.py"),
        ):
            self.assertEqual(_dirty_paths(), ("src/a.py",))

    def test_epic_documents_are_never_committed_to_the_run_branch(self):
        porcelain = _porcelain_z("?? .nebuko/epics/7/architecture.md\n?? .nebuko/epics/7/tasks/T1-a.md\n M src/a.py")
        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_git",
            return_value=porcelain,
        ):
            self.assertEqual(_dirty_paths(), ("src/a.py",))


class TestEnsurePr(unittest.TestCase):
    """End-to-end behaviour of ensure_pr with subprocess mocked out."""

    def _mock_runners(self, git_out=None, gh_out=None, git_exc=None):
        """Patch _run_git/_run_gh; git_exc makes _run_git raise."""
        def git_side_effect(*a, **k):
            if git_exc is not None:
                raise git_exc
            return git_out(*a, **k) if git_out is not None else ""

        return (
            patch(
                "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_git",
                side_effect=git_side_effect,
            ),
            patch(
                "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_gh",
                side_effect=gh_out if gh_out is not None else _default_gh_response,
            ),
        )

    def test_no_remote_skips(self):
        git_p, gh_p = self._mock_runners(git_out=lambda *a, **k: "")
        with git_p, gh_p:
            result = ensure_pr()
        self.assertTrue(result.skipped)
        self.assertEqual(result.message, "no git remote")

    def test_detached_head_skips(self):
        def git_out(args, **k):
            joined = " ".join(args)
            if joined == "remote":
                return "origin"
            if joined.startswith("rev-parse --abbrev-ref HEAD"):
                return "HEAD"
            return ""

        git_p, gh_p = self._mock_runners(git_out=git_out)
        with git_p, gh_p:
            result = ensure_pr()
        self.assertTrue(result.skipped)
        self.assertEqual(result.message, "detached HEAD")

    def test_success_path_commits_pushes_and_finds_existing_pr(self):
        git_p, gh_p = self._mock_runners(git_out=_default_git_response)
        with git_p as git_mock, gh_p:
            result = ensure_pr()
        self.assertFalse(result.skipped)
        self.assertFalse(result.error)
        self.assertTrue(result.pushed)
        self.assertEqual(result.pr_url, "https://github.com/acme/repo/pull/101")
        self.assertEqual(result.commit_hash, "abc123def456")
        # Commit was staged & pushed with the upstream flag.
        calls = [str(c) for c in git_mock.call_args_list]
        self.assertTrue(any("add" in c for c in calls))
        self.assertTrue(any("--set-upstream" in c for c in calls))

    def test_opens_new_pr_when_none_exists(self):
        def gh_out(args, **k):
            joined = " ".join(args)
            if joined.startswith("pr list"):
                return ""
            return "https://github.com/acme/repo/pull/102"

        git_p, gh_p = self._mock_runners(
            git_out=_default_git_response, gh_out=gh_out
        )
        env = {"TARGET_NUMBER": "489", "GITHUB_BASE_REF": "main"}
        with git_p, gh_p as gh_mock, patch.dict("os.environ", env):
            result = ensure_pr()
        self.assertFalse(result.error)
        self.assertEqual(result.pr_url, "https://github.com/acme/repo/pull/102")
        create_calls = [
            c
            for c in gh_mock.call_args_list
            if c.args and c.args[0][:2] == ["pr", "create"]
        ]
        self.assertEqual(len(create_calls), 1)
        # The issue link travels via the PR body ("Closes #N").
        create_args = create_calls[0].args[0]
        body = create_args[create_args.index("--body") + 1]
        self.assertIn("Closes #489", body)

    def test_dry_run_makes_no_mutations(self):
        git_p, gh_p = self._mock_runners(git_out=_default_git_response)
        with git_p as git_mock, gh_p as gh_mock:
            result = ensure_pr(dry_run=True)
        self.assertFalse(result.error)
        self.assertEqual(result.message, "[dry run] would open PR")
        git_calls = [str(c) for c in git_mock.call_args_list]
        self.assertFalse(any("push" in c for c in git_calls))
        # "commit" appears in the dry-run *log line* only; inspect the argv.
        self.assertFalse(
            any("commit" in c.args[0] for c in git_mock.call_args_list if c.args)
        )
        self.assertFalse(any("git add" in c for c in git_calls))
        # gh may only *read* (the default-branch lookup); no mutative call.
        mutative = [
            c for c in gh_mock.call_args_list if c.kwargs.get("mutative")
        ]
        self.assertEqual(mutative, [])

    def test_error_is_captured_not_raised(self):
        git_p, gh_p = self._mock_runners(git_exc=RuntimeError("git exploded"))
        with git_p, gh_p:
            result = ensure_pr()
        self.assertTrue(result.error)
        self.assertIn("git exploded", result.message)

    def test_gh_calls_share_one_transport(self):
        """#805: PR lookup and PR creation ride a single transport so the write
        pacing/budget state (and its backoff) is shared across the whole flow."""
        recorded = []

        class _Result:
            ok = True
            status = 200
            detail = ""

            def __init__(self, payload):
                self.payload = payload

        class _FakeTransport:
            def call(self, args, *, mutative=False, input_data=None, cwd=None, timeout=None):
                recorded.append((list(args), mutative))
                if args[:2] == ["pr", "create"]:
                    return _Result("https://github.com/acme/repo/pull/102")
                if args[:1] == ["api"]:
                    return _Result('"main"')
                return _Result("")

        instances = []

        def factory(*a, **k):
            transport = _FakeTransport()
            instances.append(transport)
            return transport

        env = {"TARGET_NUMBER": "805", "GITHUB_BASE_REF": ""}
        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_git",
            side_effect=_default_git_response,
        ), patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr.GitHubTransport",
            side_effect=factory,
        ), patch.dict("os.environ", env):
            result = ensure_pr()

        self.assertFalse(result.error)
        self.assertEqual(result.pr_url, "https://github.com/acme/repo/pull/102")
        # Exactly one transport instance, shared by the lookup and the write.
        self.assertEqual(len(instances), 1)
        by_head = [args[:2] for args, _ in recorded]
        self.assertIn(["pr", "list"], by_head)
        self.assertIn(["pr", "create"], by_head)
        mutative = {tuple(args[:2]): m for args, m in recorded}
        self.assertTrue(mutative[("pr", "create")])
        self.assertFalse(mutative[("pr", "list")])

    def test_run_gh_raises_when_transport_cannot_deliver(self):
        """A dropped content-creation write must surface as a failure, never an
        empty success that silently loses the PR (issue #805)."""

        class _FailedResult:
            ok = False
            status = 403
            detail = "secondary rate limit"
            payload = ""

        class _FailTransport:
            def call(self, *a, **k):
                return _FailedResult()

        with patch(
            "nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr.GitHubTransport",
            return_value=_FailTransport(),
        ):
            with self.assertRaises(RuntimeError):
                _run_gh(["pr", "create"])

    def test_result_is_immutable(self):
        result = EnsurePrResult(skipped=True)
        with self.assertRaises(Exception):
            result.skipped = False


# ── Workflow-patch publication (issue #1080) ───────────────────────────────

_WORKFLOW = ".github/workflows/internal-tests.yaml"
_WORKFLOW_ORIGIN = ".github/workflows/old-checks.yaml"
_CODE = "src/nebuko/engine/lib/thing.py"


def _porcelain_z_renames(*specs: tuple[str, str, str]) -> str:
    """Render rename/copy entries as ``git status --porcelain -z`` does.

    ``specs`` are ``(code, new_path, origin_path)``; the raw form is two
    NUL-separated fields — ``R  new\\0old\\0`` — with no `` -> `` anywhere.
    The origin field carries no status prefix of its own.
    """
    return "".join(f"{code} {new}\0{origin}\0" for code, new, origin in specs)


def _patch_git(
    *,
    status=f" M {_CODE}\n M {_WORKFLOW}\n",
    committed="",
    base_ref="origin/main",
    patch="diff --git a/x b/x\n",
    on_push=None,
    after_rebuild=None,
    unmerged="",
    applies="clean",
    read_tree_error=False,
):
    """Git fake for the path-split publication flow.

    ``status`` is ``git status --porcelain``, ``committed`` the paths touched by
    unpushed commits (both endpoints of a name-only diff), ``patch`` what
    ``git diff --binary`` returns, ``after_rebuild`` what ``git status``
    reports once ``_prepare_publish`` has reset the publish commit, and
    ``applies`` the outcome of the apply check (``clean``, ``three_way`` or
    ``conflict``). Every argv is recorded in ``calls``.
    """
    calls: list[list[str]] = []
    state = {"base": None, "committed": False}

    def run_git(args, **kwargs):
        calls.append(list(args))
        joined = " ".join(args)
        if joined.startswith("remote get-url"):
            return "acme/repo"
        if joined == "remote":
            return "origin"
        if joined.startswith("rev-parse --abbrev-ref HEAD"):
            return "feature/issue-1080"
        if "commit" in args:
            state["committed"] = True
            return ""
        if joined.startswith("rev-parse --verify"):
            return "1" if args[-1].split("^{")[0] == base_ref else ""
        if joined.startswith("status --porcelain"):
            # After a ``reset --mixed`` the working tree holds what the rebuild
            # left behind — explicitly supplied by ``after_rebuild``.
            if state["base"]:
                return _porcelain_z(after_rebuild or "")
            return _porcelain_z(status)
        # The branch is ahead of base once it holds unpushed or freshly
        # committed work; until then HEAD is an ancestor of the base.
        ahead = bool(committed) or state["committed"]
        if joined.startswith("merge-base --is-ancestor HEAD"):
            if ahead:
                raise RuntimeError(f"git {joined} failed (1): ")
            return ""
        if joined.startswith("diff --name-only") and "@{u}" not in joined:
            return "changed.md" if ahead else ""
        if joined.startswith("ls-remote"):
            return f"sha1\trefs/heads/{args[-1]}"
        if joined.startswith("diff --name-only"):
            return committed
        if joined.startswith("ls-files --unmerged"):
            return unmerged
        if joined.startswith("rev-list --count @{u}..HEAD"):
            return "0"
        if joined.startswith("rev-parse -q --verify") and ":" in args[-1]:
            # ``<rev>:<path>`` blob lookup: the agent's copy never equals the
            # base's, so no workflow path reads as carried in by a base merge.
            return f"blob-of-{args[-1]}"
        if joined.startswith("rev-list --count"):
            return "1" if committed else "0"
        if joined.startswith("rev-list --max-parents=0"):
            return "deadbeef"
        if joined.startswith("merge-base"):
            return "base000"
        if joined.startswith("diff --binary"):
            return patch
        if args[0] == "read-tree":
            if read_tree_error:
                raise RuntimeError("git read-tree failed (128): bad object")
            return ""
        if args[0] == "apply":
            # ``--cached --check`` answers only for a plain apply; the retry
            # with ``--3way`` must land on the temporary index, never the tree.
            if "--3way" in args and applies == "conflict":
                raise RuntimeError("git apply --3way failed (1): conflicts")
            if "--check" in args and applies != "clean":
                raise RuntimeError("git apply --check failed (1): does not apply")
            return ""
        if joined.startswith("log --format=%H"):
            return "sha1"
        if joined.startswith("add"):
            return ""
        if joined.startswith("commit"):
            return ""
        if joined.startswith("restore"):
            return ""
        if joined.startswith("clean"):
            return ""
        if args[0] == "push":
            if on_push is not None:
                return on_push(list(args))
            return ""
        if joined.startswith("reset"):
            # ``--mixed`` keeps the work in the working tree while restoring
            # the index to the reset target; the fake switches to
            # ``after_rebuild`` (what the rebuild leaves behind).
            state["base"] = args[-1]
            return ""
        if joined.startswith("rev-parse --short"):
            return "abc1234"
        if joined.startswith("rev-parse"):
            return "sha1"
        if joined.startswith("fetch --no-tags origin +refs/heads/"):
            return ""  # the read-only base-conflict check after the push
        raise AssertionError(f"unexpected git call: {joined}")

    run_git.calls = calls
    return run_git


class _GhRecorder:
    """Route gh api/PR calls; records every argv."""

    def __init__(self, pr_lookup="", pr_create="https://github.com/acme/repo/pull/9"):
        self.pr_lookup = pr_lookup
        self.pr_create = pr_create
        self.recorded: list[tuple[list[str], bool]] = []

    def factory(self, *a, **k):
        return self

    def call(self, args, *, mutative=False, input_data=None, cwd=None, timeout=None):
        # A stdin body rides along as the last element, so argv checks still see it.
        self.recorded.append((list(args) + ([input_data] if input_data else []), mutative))

        class _Result:
            ok = True
            status = 200
            detail = ""

            def __init__(self, payload):
                self.payload = payload

        if args[:2] == ["pr", "list"]:
            return _Result(self.pr_lookup)
        if args[:2] == ["pr", "create"]:
            return _Result(self.pr_create)
        if args[:1] == ["api"]:
            joined = " ".join(args)
            if "/comments" in joined:
                return _Result("https://github.com/acme/repo/issues/1080#issuecomment-1")
            return _Result('"main"')
        return _Result("")


def _patch_ensure_pr(git, gh, env=None, artifact_dir=None):
    """Context manager running ``ensure_pr`` against the patch-flow fakes."""
    patchers = [
        patch("nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_git", git),
        patch("nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr.GitHubTransport", gh.factory),
    ]
    if artifact_dir is not None:
        patchers.append(
            patch(
                "nebuko.engine.lib.agent_script.features.ensure_pr.workflow_patch.PATCH_ARTIFACT_DIR",
                artifact_dir,
            )
        )

    stack = contextlib.ExitStack()
    for p in patchers:
        stack.enter_context(p)
    # The patch comment is posted to this repo; a CI runner sets it, a local run doesn't.
    full_env = {"GITHUB_REPOSITORY": "acme/repo", **(env or {})}
    stack.enter_context(patch.dict("os.environ", full_env, clear=False))
    return stack


class TestWorkflowPatchPublication(unittest.TestCase):
    """A workflow delta is delivered as a patch, never pushed (#1080)."""

    def _run(self, git, gh, env=None, artifact_dir=None):
        with _patch_ensure_pr(git, gh, env, artifact_dir):
            return ensure_pr()

    def test_mixed_diff_opens_the_pr_and_comments_the_patch(self):
        git = _patch_git()
        gh = _GhRecorder()
        result = self._run(git, gh, env={"TARGET_NUMBER": "1080"})

        self.assertFalse(result.error)
        self.assertEqual(result.pr_url, "https://github.com/acme/repo/pull/9")
        self.assertEqual(result.patch_paths, (_WORKFLOW,))
        self.assertIn("issuecomment-1", result.patch_comment_url)
        # The code was committed without the workflow path: staging names the
        # path explicitly (never ``add -A``/``add .``), so a tree carrying both
        # cannot smuggle the workflow file into the commit.
        adds = [c for c in git.calls if c and c[0] == "add"]
        self.assertIn(["add", "--", _CODE], adds)
        # No staging invocation ever names a workflow path, and nothing stages
        # the whole tree (`add -A` / `add .`) which would.
        for add in adds:
            if add[1:2] == ["--"]:
                self.assertNotIn(_WORKFLOW, add, add)
            self.assertNotIn("-A", add)
            self.assertFalse(add[1:2] == ["."], add)
        # The workflow file was reverted and the tree left clean.
        self.assertTrue(any(c[:1] == ["restore"] and _WORKFLOW in c for c in git.calls))
        self.assertTrue(any(c[:1] == ["clean"] and _WORKFLOW in c for c in git.calls))
        # The patch comment was posted mutatively.
        self.assertTrue(
            any("/comments" in " ".join(args) and mutative for args, mutative in gh.recorded)
        )

    def test_no_git_push_or_commit_call_ever_carries_a_workflow_path(self):
        """The token boundary must hold for every mutating invocation."""
        git = _patch_git()
        gh = _GhRecorder()
        result = self._run(git, gh, env={"TARGET_NUMBER": "1080"})

        def workflow_path_in(args):
            return any(str(a).startswith(WORKFLOW_DIR) for a in args)

        for args in git.calls:
            if args and args[0] in {"commit", "push"}:
                self.assertFalse(workflow_path_in(args), args)
            if args[:2] == ["add", "-A"]:
                self.fail("git add -A would stage workflow files")
        # Even the subprocess argv strings shown to a reviewer are clean.
        pushes = [c for c in git.calls if c and c[0] == "push"]
        self.assertTrue(pushes)
        for push in pushes:
            self.assertNotIn(_WORKFLOW, " ".join(push))
        self.assertEqual(result.patch_paths, (_WORKFLOW,))

    def test_workflow_only_diff_posts_on_the_issue_without_a_pr(self):
        git = _patch_git(status=f" M {_WORKFLOW}\n")
        gh = _GhRecorder()
        result = self._run(git, gh, env={"TARGET_NUMBER": "1080"})

        self.assertFalse(result.error)
        self.assertEqual(result.pr_url, "")
        self.assertIn("issuecomment-1", result.patch_comment_url)
        self.assertEqual(result.patch_paths, (_WORKFLOW,))
        # The seam has no real checkout, so the patch is not committed and the
        # message carries the not-committed warning (issue: ignored logs dir).
        self.assertTrue(
            result.message.startswith("workflow patch delivered"), result.message
        )
        # No push and no PR for an all-workflow delta. The empty checkpoint
        # commit is harmless: with no plain delta it is never pushed.
        self.assertEqual([c for c in git.calls if c and c[0] == "push"], [])
        # No PR *write* for an all-workflow delta (the read-only lookup stays).
        self.assertFalse(
            any(args[:2] == ["pr", "create"] for args, _ in gh.recorded)
        )
        # …and the tree is left clean for the guard's dirty-tree check.
        self.assertTrue(any(c[:1] == ["clean"] and _WORKFLOW in c for c in git.calls))

    def test_contaminated_unpushed_commit_is_rebuilt_without_the_workflow_file(self):
        # The agent committed code and a workflow file, staged them, then its
        # push was rejected. ``git diff`` (no HEAD) reports the staged paths;
        # the workflow file is *not* in ``git status`` (it is committed), which
        # is exactly the case that used to slip into the rebuilt commit.
        git = _patch_git(
            status="",
            committed=f"{_CODE}\n{_WORKFLOW}\n",
            after_rebuild=f" M {_CODE}\n",
        )
        gh = _GhRecorder()
        result = self._run(git, gh, env={"TARGET_NUMBER": "1080"})

        self.assertFalse(result.error)
        self.assertEqual(
            [c for c in git.calls if c and c[0] == "reset"],
            [["reset", "--mixed", "base000"]],
        )
        # The index is scrubbed of the workflow path before anything is
        # committed (a staged workflow file would ride along otherwise).
        self.assertIn(
            ["restore", "--staged", "--", _WORKFLOW], git.calls
        )
        commits = [c for c in git.calls if "commit" in c]
        self.assertEqual(len(commits), 1)
        self.assertNotIn(_WORKFLOW, commits[0])
        pushes = [c for c in git.calls if c and c[0] == "push"]
        self.assertTrue(pushes)
        self.assertIn("--force-with-lease", pushes[0])

    def test_oversized_patch_is_staged_as_an_artifact(self):
        big = "diff --git a/x b/x\n" + "+" + "x" * 65_000
        git = _patch_git(status=f" M {_WORKFLOW}\n", patch=big)
        gh = _GhRecorder()
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run(
                git, gh, env={"TARGET_NUMBER": "1080"}, artifact_dir=tmp
            )
            staged = os.path.join(tmp, PATCH_FILENAME)
            self.assertTrue(os.path.exists(staged), os.listdir(tmp))
        self.assertFalse(result.error)
        self.assertEqual(result.patch_artifact, PATCH_FILENAME)
        # The comment links the artifact instead of inlining 65k of diff.
        bodies = [
            " ".join(args) for args, mutative in gh.recorded if mutative
        ]
        self.assertTrue(bodies)
        self.assertIn(PATCH_FILENAME, "\n".join(bodies))
        self.assertNotIn("x" * 1000, "\n".join(bodies))

    def test_patch_delivery_failure_keeps_the_tree_dirty(self):
        """Never discard workflow changes we failed to deliver."""
        git = _patch_git(status=f" M {_WORKFLOW}\n")
        gh = _GhRecorder()

        def boom(*a, **k):
            raise RuntimeError("github down")

        gh.call = boom
        result = self._run(git, gh, env={"TARGET_NUMBER": "1080"})
        self.assertTrue(result.error)
        self.assertFalse(any(c[:1] == ["clean"] for c in git.calls))
        self.assertFalse(any(c[:1] == ["restore"] for c in git.calls))

    def test_workflow_only_rename_is_delivered_as_a_patch_without_a_push(self):
        """A workflow-only rename must not stage nothing and fail the commit."""
        git = _patch_git(
            status=_porcelain_z_renames(("R ", _WORKFLOW, _WORKFLOW_ORIGIN))
        )
        gh = _GhRecorder()
        result = self._run(git, gh, env={"TARGET_NUMBER": "1080"})

        self.assertFalse(result.error, result.message)
        self.assertEqual(set(result.patch_paths), {_WORKFLOW, _WORKFLOW_ORIGIN})
        self.assertIn("issuecomment-1", result.patch_comment_url)
        self.assertEqual(result.pr_url, "")
        self.assertEqual([c for c in git.calls if c and c[0] == "push"], [])
        # Neither endpoint may be pushed or committed as plain work. The
        # ``--intent-to-add`` registration inside ``build_patch`` is exempt: it
        # only teaches git about untracked paths for the diff, never commits.
        for args in git.calls:
            if args and args[0] in {"commit", "push"}:
                self.assertNotIn(_WORKFLOW, args, args)
                self.assertNotIn(_WORKFLOW_ORIGIN, args, args)

    def test_workflow_rename_mixed_with_code_pushes_only_the_code(self):
        git = _patch_git(
            status=_porcelain_z(f" M {_CODE}")
            + _porcelain_z_renames(("R ", _WORKFLOW, _WORKFLOW_ORIGIN))
        )
        gh = _GhRecorder()
        result = self._run(git, gh, env={"TARGET_NUMBER": "1080"})

        self.assertFalse(result.error, result.message)
        self.assertEqual(set(result.patch_paths), {_WORKFLOW, _WORKFLOW_ORIGIN})
        self.assertEqual(result.pr_url, "https://github.com/acme/repo/pull/9")
        adds = [
            c
            for c in git.calls
            if c and c[0] == "add" and c[1:2] != ["--intent-to-add"]
        ]
        self.assertIn(["add", "--", _CODE], adds)
        for add in adds:
            self.assertNotIn(_WORKFLOW, add, add)
            self.assertNotIn(_WORKFLOW_ORIGIN, add, add)

    def test_dry_run_does_not_touch_workflow_files(self):
        git = _patch_git()
        gh = _GhRecorder()
        with _patch_ensure_pr(git, gh, env={"TARGET_NUMBER": "1080"}):
            result = ensure_pr(dry_run=True)
        self.assertFalse(result.error)
        # The plan is reported, nothing is done.
        self.assertEqual(result.patch_paths, (_WORKFLOW,))
        mutating = [
            c
            for c in git.calls
            if c and c[0] in {"commit", "push", "reset", "restore", "clean"}
        ]
        self.assertEqual(mutating, [])
        self.assertFalse(any(mutative for _, mutative in gh.recorded))


class TestPublicationNaming(unittest.TestCase):
    """The commit and the PR are named after the issue, never "WIP checkpoint"."""

    def _run(self, *, env, status=f" M {_CODE}\n", issue_view="", **kwargs):
        git = _patch_git(status=status, **kwargs)
        gh = _GhRecorder()
        original_call = gh.call

        def call(args, **kw):
            if args[:2] == ["issue", "view"]:
                gh.recorded.append((list(args), kw.get("mutative", False)))

                class _R:
                    ok = True
                    status = 200
                    detail = ""
                    payload = issue_view

                return _R()
            return original_call(args, **kw)

        gh.call = call
        with _patch_ensure_pr(git, gh, env):
            result = ensure_pr(**self.ensure_kwargs)
        return result, git, gh

    def setUp(self):
        self.ensure_kwargs = {}

    @staticmethod
    def _commit_message(git):
        commits = [c for c in git.calls if "commit" in c]
        assert len(commits) == 1, commits
        return commits[0][commits[0].index("-m") + 1]

    @staticmethod
    def _created_pr(gh):
        creates = [args for args, _ in gh.recorded if args[:2] == ["pr", "create"]]
        assert len(creates) == 1, creates
        args = creates[0]
        return args[args.index("--title") + 1], args[args.index("--body") + 1]

    def test_the_issue_title_names_the_commit_and_the_pr(self):
        result, git, gh = self._run(
            env={"TARGET_NUMBER": "1080", "ISSUE_TITLE": "Deliver workflow patches"}
        )

        self.assertFalse(result.error, result.message)
        title, body = self._created_pr(gh)
        self.assertEqual(title, "Deliver workflow patches (#1080)")
        self.assertNotIn("WIP", title)
        self.assertNotIn("time budget", body)
        message = self._commit_message(git)
        self.assertTrue(message.startswith("Deliver workflow patches (#1080)"), message)
        self.assertNotIn("WIP", message)

    def test_the_issue_title_is_looked_up_when_not_given(self):
        result, _, gh = self._run(
            env={"TARGET_NUMBER": "1080", "ISSUE_TITLE": ""},
            issue_view="Title from GitHub",
        )

        self.assertFalse(result.error, result.message)
        self.assertEqual(self._created_pr(gh)[0], "Title from GitHub (#1080)")

    def test_the_branch_names_the_pr_without_an_issue_title(self):
        result, _, gh = self._run(env={"TARGET_NUMBER": "1080", "ISSUE_TITLE": ""})

        self.assertFalse(result.error, result.message)
        self.assertEqual(self._created_pr(gh)[0], "feature/issue-1080")

    def test_an_explicit_title_wins(self):
        self.ensure_kwargs = {"issue_title": "Explicit"}
        result, _, gh = self._run(env={"TARGET_NUMBER": "1080", "ISSUE_TITLE": "Env"})

        self.assertFalse(result.error, result.message)
        self.assertEqual(self._created_pr(gh)[0], "Explicit (#1080)")

    def test_an_interrupted_run_says_so_in_the_body_only(self):
        self.ensure_kwargs = {"interrupted": True}
        result, git, gh = self._run(
            env={"TARGET_NUMBER": "1080", "ISSUE_TITLE": "Deliver workflow patches"}
        )

        self.assertFalse(result.error, result.message)
        title, body = self._created_pr(gh)
        self.assertEqual(title, "Deliver workflow patches (#1080)")
        self.assertIn("interrupted", body)
        self.assertIn("interrupted", self._commit_message(git))

    def test_unresolved_conflicts_are_never_published(self):
        result, git, gh = self._run(
            env={"TARGET_NUMBER": "1080", "ISSUE_TITLE": "T"},
            unmerged="100644 abc 1\tsrc/a.py\n100644 def 2\tsrc/a.py\n",
        )

        self.assertTrue(result.error)
        self.assertIn("src/a.py", result.message)
        self.assertFalse(any("commit" in c for c in git.calls))
        self.assertFalse(any(c and c[0] == "push" for c in git.calls))
        self.assertFalse(any(args[:2] == ["pr", "create"] for args, _ in gh.recorded))

    def test_pr_title_helper(self):
        self.assertEqual(pr_title(1153, "Prevent multiple branches"),
                         "Prevent multiple branches (#1153)")
        self.assertEqual(pr_title(None, "No number"), "No number")
        self.assertEqual(pr_title(7, "  "), "")


class TestRealGitTokenBoundary(unittest.TestCase):
    """End-to-end against real git: the pushed tree never holds a workflow file.

    Acceptance criterion 7 — "a test pins that the agent token is never used to
    push .github/workflows/*" — is only meaningful if it runs real ``git``, so
    this drives the actual subprocess argv through a temp repository whose
    ``origin`` is a bare repo we can inspect after the push.
    """

    def _git(self, *args, cwd):
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout

    def test_the_pushed_commit_has_no_workflow_path(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        workflow = ".github/workflows/internal-tests.yaml"
        code = "src/thing.py"

        with tempfile.TemporaryDirectory() as root:
            remote = os.path.join(root, "origin.git")
            work = os.path.join(root, "work")
            os.makedirs(work)
            self._git("init", "-q", "--bare", "-b", "main", remote, cwd=root)
            self._git("init", "-q", "-b", "main", work, cwd=root)
            for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
                self._git("config", key, value, cwd=work)
            self._git("remote", "add", "origin", remote, cwd=work)
            os.makedirs(os.path.join(work, ".github", "workflows"))
            os.makedirs(os.path.join(work, "src"))
            for path, body in (
                (workflow, "on: [push]\n"),
                (code, "x = 1\n"),
            ):
                with open(os.path.join(work, path), "w", encoding="utf-8") as fh:
                    fh.write(body)
            self._git("add", "-A", cwd=work)
            self._git("commit", "-qm", "base", cwd=work)
            self._git("push", "-q", "-u", "origin", "main", cwd=work)
            # Publishing from the base is refused (issue #1268).
            self._git("checkout", "-q", "-b", "feature/issue-1080-x", cwd=work)

            # Agent work: a plain file *and* a workflow file, both left dirty.
            with open(os.path.join(work, code), "w", encoding="utf-8") as fh:
                fh.write("x = 2\n")
            with open(os.path.join(work, workflow), "w", encoding="utf-8") as fh:
                fh.write("on: [push, pull_request]\n")

            posted: list[str] = []
            class _Transport:
                def call(self, args, *, mutative=False, input_data=None, cwd=None, timeout=None):
                    joined = " ".join(args)

                    class _R:
                        ok = True
                        status = 200
                        detail = ""
                        payload = ""

                    if "default_branch" in joined:
                        _R.payload = "main"
                    elif args[:2] == ["pr", "list"]:
                        _R.payload = ""
                    elif args[:2] == ["pr", "create"]:
                        _R.payload = "https://github.com/acme/repo/pull/9"
                    elif "/comments" in joined:
                        _R.payload = "https://github.com/acme/repo/issues/1080#c1"
                        posted.append(f"{joined} {input_data or ''}")
                    return _R()

            real_git = mod._run_git

            def git_here(args, **kwargs):
                # Run every git command in the temp repo.
                return real_git(args, cwd=work, **kwargs)

            with patch.object(mod, "_run_git", git_here), patch.object(
                mod, "GitHubTransport", lambda *a, **k: _Transport()
            ), patch.dict(
                os.environ,
                {
                    "TARGET_NUMBER": "1080",
                    "GITHUB_REPOSITORY": "acme/repo",
                },
                clear=False,
            ):
                result = mod.ensure_pr()


            self.assertFalse(result.error, result.message)
            self.assertTrue(result.patch_paths)

            # The remote really received the code and really did not receive
            # the workflow file — checked against git, not a mock argv. The
            # *pushed commit* is what the token carried: the base commit's
            # workflow file is irrelevant here.
            import subprocess as _sp

            pushed_paths = _sp.run(
                [
                    "git",
                    "-C",
                    remote,
                    "show",
                    "--name-only",
                    "--format=",
                    "feature/issue-1080-x",
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.split()
            self.assertIn(code, pushed_paths)
            self.assertNotIn(workflow, pushed_paths)

            # The patch was posted and applies to a clean checkout.
            self.assertTrue(posted)
            self.assertIn("workflow-patch.diff", " ".join(posted))
            self.assertFalse(
                self._git("status", "--porcelain", cwd=work).strip(),
                "ensure_pr must leave the tree clean",
            )


class TestRealGitNewWorkflowFileBecomesCommittedPatch(unittest.TestCase):
    """Acceptance spec for the post_hook git push engine feature.

    WHEN a new file appears under ``.github/workflows/``
    THEN the engine converts it into a patch
    AND commits the patch and deletes the workflow file.
    """

    def _git(self, *args, cwd):
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout

    def test_new_workflow_file_is_patched_committed_and_deleted(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        workflow = ".github/workflows/new-pipeline.yaml"

        with tempfile.TemporaryDirectory() as root:
            remote = os.path.join(root, "origin.git")
            work = os.path.join(root, "work")
            os.makedirs(work)
            self._git("init", "-q", "--bare", "-b", "main", remote, cwd=root)
            self._git("init", "-q", "-b", "main", work, cwd=root)
            for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
                self._git("config", key, value, cwd=work)
            self._git("remote", "add", "origin", remote, cwd=work)
            os.makedirs(os.path.join(work, "src"))
            with open(os.path.join(work, "src", "a.py"), "w", encoding="utf-8") as fh:
                fh.write("a = 1\n")
            self._git("add", "-A", cwd=work)
            self._git("commit", "-qm", "base", cwd=work)
            self._git("push", "-q", "-u", "origin", "main", cwd=work)
            # Publishing from the base is refused (issue #1268).
            self._git("checkout", "-q", "-b", "feature/issue-1-x", cwd=work)

            # WHEN: a brand-new (untracked) file under .github/workflows/
            os.makedirs(os.path.join(work, ".github", "workflows"))
            with open(os.path.join(work, workflow), "w", encoding="utf-8") as fh:
                fh.write("on: [push]\njobs: {}\n")

            class _Transport:
                def call(self, args, *, mutative=False, input_data=None, cwd=None, timeout=None):
                    joined = " ".join(args)

                    class _R:
                        ok = True
                        status = 200
                        detail = ""
                        payload = ""

                    if "default_branch" in joined:
                        _R.payload = "main"
                    elif args[:2] == ["pr", "list"]:
                        _R.payload = ""
                    elif args[:2] == ["pr", "create"]:
                        _R.payload = "https://github.com/acme/repo/pull/1"
                    elif "/comments" in joined:
                        _R.payload = "https://github.com/acme/repo/issues/1#c1"
                    return _R()

            real_git = mod._run_git

            def git_here(args, **kwargs):
                return real_git(args, cwd=work, **kwargs)

            with patch.object(mod, "_run_git", git_here), patch.object(
                mod, "GitHubTransport", lambda *a, **k: _Transport()
            ), patch.dict(
                os.environ,
                {"TARGET_NUMBER": "1", "GITHUB_REPOSITORY": "acme/repo"},
                clear=False,
            ):
                result = mod.ensure_pr()

            self.assertFalse(result.error, result.message)

            # THEN: the workflow file is converted to a patch ...
            self.assertIn(workflow, result.patch_paths)

            # ... the workflow file is deleted from the worktree ...
            self.assertFalse(
                os.path.exists(os.path.join(work, workflow)),
                "the workflow file must be deleted after the patch is built",
            )

            # ... and the patch is committed in the repository.
            tracked = self._git(
                "ls-files", "--", "nebuko-task-logs/workflow-patch.diff", cwd=work
            ).strip()
            self.assertTrue(
                tracked,
                "the engine must commit the workflow patch ("
                + PATCH_FILENAME
                + ") instead of only delivering it as a comment/artifact",
            )

            # ... and pushed with a PR, so a human can fetch the branch and
            # apply it (degraded delivery): the remote branch carries the
            # patch file, never the workflow file.
            self.assertTrue(result.pushed)
            self.assertEqual(result.pr_url, "https://github.com/acme/repo/pull/1")
            branch = self._git("rev-parse", "--abbrev-ref", "HEAD", cwd=work).strip()
            pushed = self._git(
                "ls-tree", "-r", "--name-only", branch, cwd=remote
            ).split()
            self.assertIn("nebuko-task-logs/workflow-patch.diff", pushed)
            self.assertNotIn(workflow, pushed)


class TestRealGitIgnoredLogsWorkflowPatch(unittest.TestCase):
    """AGENTS.md "Pushing CI workflow files" with ``nebuko-task-logs/`` ignored.

    The patch file is force-added; when it still cannot be committed the dev's
    work is pushed and the patch text is posted where a human can apply it.
    """

    workflow = ".github/workflows/new-pipeline.yaml"
    patch_path = "nebuko-task-logs/workflow-patch.diff"

    def _git(self, *args, cwd):
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout

    def _publish(self, root, *, refuse_patch_commit=False):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        remote = os.path.join(root, "origin.git")
        work = os.path.join(root, "work")
        os.makedirs(work)
        self._git("init", "-q", "--bare", "-b", "main", remote, cwd=root)
        self._git("init", "-q", "-b", "main", work, cwd=root)
        for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
            self._git("config", key, value, cwd=work)
        self._git("remote", "add", "origin", remote, cwd=work)
        os.makedirs(os.path.join(work, "src"))
        with open(os.path.join(work, "src", "a.py"), "w", encoding="utf-8") as fh:
            fh.write("a = 1\n")
        with open(os.path.join(work, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write("nebuko-task-logs/\n")
        self._git("add", "-A", cwd=work)
        self._git("commit", "-qm", "base", cwd=work)
        self._git("push", "-q", "-u", "origin", "main", cwd=work)
        self._git("checkout", "-q", "-b", "feature/issue-1-x", cwd=work)

        with open(os.path.join(work, "src", "b.py"), "w", encoding="utf-8") as fh:
            fh.write("b = 2\n")
        os.makedirs(os.path.join(work, ".github", "workflows"))
        with open(os.path.join(work, self.workflow), "w", encoding="utf-8") as fh:
            fh.write("on: [push]\njobs: {}\n")
        if refuse_patch_commit:
            # A commit that carries the logs directory is refused; the retry
            # without the patch goes through.
            hook = os.path.join(work, ".git", "hooks", "pre-commit")
            with open(hook, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\n"
                    "if git diff --cached --name-only | grep -q '^nebuko-task-logs/'; then\n"
                    "  echo refused >&2\n  exit 1\nfi\n"
                )
            os.chmod(hook, 0o755)

        calls: list[list[str]] = []
        stdin_bodies: list[str] = []
        self.stdin_bodies = stdin_bodies

        class _Transport:
            def call(self, args, *, mutative=False, input_data=None, cwd=None, timeout=None):
                calls.append(list(args))
                if input_data:
                    stdin_bodies.append(input_data)
                joined = " ".join(args)

                class _R:
                    ok = True
                    status = 200
                    detail = ""
                    payload = ""

                if "default_branch" in joined:
                    _R.payload = "main"
                elif args[:2] == ["pr", "list"]:
                    _R.payload = ""
                elif args[:2] == ["pr", "create"]:
                    _R.payload = "https://github.com/acme/repo/pull/1"
                elif "/comments" in joined:
                    _R.payload = "https://github.com/acme/repo/issues/1#c1"
                return _R()

        real_git = mod._run_git
        real_render = mod.render_patch_comment

        def git_here(args, **kwargs):
            return real_git(args, cwd=work, **kwargs)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(mod, "_run_git", git_here))
            stack.enter_context(
                patch.object(mod, "GitHubTransport", lambda *a, **k: _Transport())
            )
            stack.enter_context(
                patch.dict(
                    os.environ,
                    {"TARGET_NUMBER": "1", "GITHUB_REPOSITORY": "acme/repo"},
                    clear=False,
                )
            )
            if refuse_patch_commit:
                # Oversized delivery: the inline diff is absent, so only the
                # fallback comment can carry the patch text.
                stack.enter_context(
                    patch.object(
                        mod,
                        "render_patch_comment",
                        lambda **kw: real_render(**{**kw, "max_chars": 200}),
                    )
                )
            result = mod.ensure_pr()
        return result, calls, remote, work

    def _pushed(self, remote):
        return self._git(
            "ls-tree", "-r", "--name-only", "feature/issue-1-x", cwd=remote
        ).split()

    def test_ignored_logs_dir_patch_is_force_added_and_pushed(self):
        with tempfile.TemporaryDirectory() as root:
            result, _, remote, _ = self._publish(root)

            self.assertFalse(result.error, result.message)
            self.assertEqual(result.pr_url, "https://github.com/acme/repo/pull/1")
            pushed = self._pushed(remote)
            self.assertIn(self.patch_path, pushed)
            self.assertIn("src/b.py", pushed)
            self.assertNotIn(self.workflow, pushed)

    def test_refused_patch_commit_keeps_the_work_and_posts_the_patch_text(self):
        with tempfile.TemporaryDirectory() as root:
            result, calls, remote, work = self._publish(
                root, refuse_patch_commit=True
            )

            self.assertFalse(result.error, result.message)
            self.assertIn("WARNING", result.message)
            pushed = self._pushed(remote)
            self.assertIn("src/b.py", pushed, "the dev's work must be pushed")
            self.assertNotIn(self.patch_path, pushed)
            self.assertNotIn(self.workflow, pushed)

            # The PR body names the missing change and where its text is.
            create = next(c for c in calls if c[:2] == ["pr", "create"])
            pr_body = create[create.index("--body") + 1]
            self.assertIn("NOT committed", pr_body)

            # The patch text is what was posted: it applies to a clean checkout.
            # Comment bodies travel as JSON on stdin, never as argv (E2BIG).
            self.assertFalse(
                [a for c in calls for a in c if a.startswith("body=")],
                "no comment body may be passed in argv",
            )
            bodies = [json.loads(s)["body"] for s in self.stdin_bodies]
            notices = [b for b in bodies if "NOT committed" in b]
            self.assertEqual(len(notices), 1)
            start = notices[0].index("```diff\n") + len("```diff\n")
            diff = notices[0][start : notices[0].index("\n```", start)] + "\n"
            self.assertIn("+on: [push]", diff)
            recovered = os.path.join(root, "recovered.diff")
            with open(recovered, "w", encoding="utf-8") as fh:
                fh.write(diff)
            self._git("apply", recovered, cwd=work)
            with open(os.path.join(work, self.workflow), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "on: [push]\njobs: {}\n")

    def test_only_the_named_path_is_force_added(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        with tempfile.TemporaryDirectory() as root:
            work = os.path.join(root, "work")
            self._git("init", "-q", "-b", "main", work, cwd=root)
            for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
                self._git("config", key, value, cwd=work)
            with open(os.path.join(work, ".gitignore"), "w", encoding="utf-8") as fh:
                fh.write("nebuko-task-logs/\nsecret.log\n")
            self._git("add", "-A", cwd=work)
            self._git("commit", "-qm", "base", cwd=work)
            os.makedirs(os.path.join(work, "nebuko-task-logs"))
            for rel in (self.patch_path, "secret.log", "src/c.py"):
                os.makedirs(os.path.dirname(os.path.join(work, rel)), exist_ok=True)
                with open(os.path.join(work, rel), "w", encoding="utf-8") as fh:
                    fh.write("x\n")

            real_git = mod._run_git
            with patch.object(
                mod, "_run_git", lambda args, **kw: real_git(args, cwd=work, **kw)
            ):
                with self.assertRaises(RuntimeError):
                    mod._commit_pending_changes(["secret.log"], "m")
                mod._commit_pending_changes(
                    ["src/c.py"], "m", force_paths=[self.patch_path]
                )

            tracked = self._git("ls-files", cwd=work).split()
            self.assertIn(self.patch_path, tracked)
            self.assertIn("src/c.py", tracked)
            self.assertNotIn("secret.log", tracked)

    def test_unlanded_patch_raises_when_the_comment_is_refused(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        with patch.object(mod, "_post_patch_comment", return_value=""):
            with self.assertRaises(RuntimeError):
                mod._post_unlanded_patch(
                    "diff --git a/x b/x\n", [self.workflow], "main"
                )

    def test_unlanded_comment_truncates_with_a_note(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr.workflow_patch import (
            render_unlanded_patch_comment,
        )

        body = render_unlanded_patch_comment(
            diff="+line\n" * 2000,
            workflow_paths=[self.workflow],
            base_name="main",
            max_chars=3000,
        )
        self.assertIn("TRUNCATED", body)
        self.assertLessEqual(len(body), 3000)


class TestRealGitMissingLocalBase(unittest.TestCase):
    """#1058/#1084: a checkout with no local base branch must not look clean.

    The guard compared against the base *name* (``main``). When only
    ``origin/main`` exists that diff fails, and the failure used to be read as
    "nothing unpushed" — so committed workflow paths were pushed with the
    token that GitHub rejects, which is exactly how #1058 lost its push.
    """

    def _git(self, *args, cwd):
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout

    def _repo_without_local_main(self, root):
        """Bare origin + work clone on a feature branch with committed work."""
        remote = os.path.join(root, "origin.git")
        work = os.path.join(root, "work")
        os.makedirs(work)
        self._git("init", "-q", "--bare", "-b", "main", remote, cwd=root)
        self._git("clone", "-q", remote, work, cwd=root)
        for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
            self._git("config", key, value, cwd=work)
        os.makedirs(os.path.join(work, ".github", "workflows"))
        os.makedirs(os.path.join(work, "src"))
        for path, body in (
            (self.WORKFLOW, "on: [push]\n"),
            (self.CODE, "x = 1\n"),
        ):
            with open(os.path.join(work, path), "w", encoding="utf-8") as fh:
                fh.write(body)
        self._git("add", "-A", cwd=work)
        self._git("commit", "-qm", "base", cwd=work)
        self._git("push", "-q", "origin", "main", cwd=work)

        # Only origin/main survives: the repro's `fatal: ambiguous argument
        # 'main'` needs no local main in the checkout.
        self._git("checkout", "-q", "-b", "feature/issue-1058", cwd=work)
        self._git("branch", "-D", "main", cwd=work)
        with self.assertRaises(subprocess.CalledProcessError):
            self._git("rev-parse", "--verify", "main^{commit}", cwd=work)

        # The agent *committed* its work before its own push — no upstream.
        with open(os.path.join(work, self.WORKFLOW), "w", encoding="utf-8") as fh:
            fh.write("on: [push, pull_request]\n")
        with open(os.path.join(work, self.CODE), "w", encoding="utf-8") as fh:
            fh.write("x = 2\n")
        self._git("add", "-A", cwd=work)
        self._git("commit", "-qm", "agent work", cwd=work)
        return remote, work

    WORKFLOW = ".github/workflows/internal-tests.yaml"
    CODE = "src/thing.py"

    def _transport(self, posted):
        class _Transport:
            def call(self, args, *, mutative=False, input_data=None, cwd=None, timeout=None):
                class _R:
                    ok = True
                    status = 200
                    detail = ""
                    payload = ""

                joined = " ".join(args)
                if "default_branch" in joined:
                    # The name is unresolvable in this checkout on purpose.
                    _R.payload = "main"
                elif args[:2] == ["pr", "list"]:
                    _R.payload = ""
                elif args[:2] == ["pr", "create"]:
                    _R.payload = "https://github.com/acme/repo/pull/9"
                elif "/comments" in joined:
                    _R.payload = "https://github.com/acme/repo/issues/1058#c1"
                    posted.append(joined)
                return _R()

        return _Transport()

    def test_ensure_pr_keeps_the_committed_workflow_path_out_of_the_push(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        with tempfile.TemporaryDirectory() as root:
            remote, work = self._repo_without_local_main(root)
            real_git = mod._run_git

            def git_here(args, **kwargs):
                return real_git(args, cwd=work, **kwargs)

            posted: list[str] = []
            with patch.object(mod, "_run_git", git_here), patch.object(
                mod, "GitHubTransport", lambda *a, **k: self._transport(posted)
            ), patch.dict(
                os.environ,
                {"TARGET_NUMBER": "1058", "GITHUB_REPOSITORY": "acme/repo"},
                clear=False,
            ):
                result = mod.ensure_pr()
                self.assertFalse(result.error, result.message)

            self.assertTrue(result.patch_paths)
            self.assertTrue(posted)
            pushed = subprocess.run(
                ["git", "-C", remote, "show", "--name-only", "--format=",
                 "feature/issue-1058"],
                capture_output=True, text=True, check=True,
            ).stdout.split()
            self.assertIn(self.CODE, pushed)
            self.assertNotIn(self.WORKFLOW, pushed)


class TestRealGitBaseRefResolution(unittest.TestCase):
    """Unit-level contract of the shared base-ref resolver and the guard."""

    def test_resolve_base_ref_prefers_the_remote_tracking_ref(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        calls: list[str] = []

        def git(args, **kwargs):
            calls.append(" ".join(args))
            return "sha"

        with patch.object(mod, "_run_git", git):
            self.assertEqual(mod._resolve_base_ref("main", "origin"), "origin/main")
        self.assertEqual(calls, ["rev-parse --verify origin/main^{commit}"])

    def test_resolve_base_ref_falls_back_then_raises(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        seen: list[str] = []

        def git(args, **kwargs):
            ref = args[-1]
            seen.append(ref)
            if "HEAD" not in ref:
                raise RuntimeError(f"unknown ref {ref}")
            return "sha"

        with patch.object(mod, "_run_git", git):
            self.assertEqual(mod._resolve_base_ref("main", "origin"), "origin/HEAD")
        self.assertEqual(
            seen,
            ["origin/main^{commit}", "main^{commit}", "origin/HEAD^{commit}"],
        )

        def nothing(args, **kwargs):
            raise RuntimeError("unknown ref")

        with patch.object(mod, "_run_git", nothing):
            with self.assertRaises(RuntimeError):
                mod._resolve_base_ref("main", "origin")

    def test_unpushed_commit_paths_raises_when_the_diff_fails(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        def git(args, **kwargs):
            raise RuntimeError("fatal: ambiguous argument 'main'")

        with patch.object(mod, "_run_git", git):
            with self.assertRaises(RuntimeError):
                mod._unpushed_commit_paths("main", "feature/x")

if __name__ == "__main__":
    unittest.main()


class TestCommittedOnlyPublication(unittest.TestCase):
    """Committed-but-unpushed plain work is published as-is (issue #1180).

    The guard saw ``unpushed_commits`` + ``missing_pr`` with a clean tree and
    ``ensure_pr`` answered ``"workflow patch delivered"`` without pushing or
    opening anything. These tests lock the fix: committed plain paths are
    published by pushing the branch as-is and opening the PR.
    """

    COMMITTED = "src/x.py"

    def _git(self, committed=COMMITTED):
        # Clean tree (no dirty paths); the delta lives only in unpushed commits.
        return _patch_git(status="", committed=committed)

    def test_given_clean_tree_with_one_unpushed_plain_commit_when_preparing_publish_then_committed_plain_paths_are_reported(self):
        git = self._git()
        with patch("nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr._run_git", git):
            split = _prepare_publish("origin/main", "feature/issue-1180", "origin/main")
        self.assertEqual(
            split,
            PublishSplit(
                workflow_paths=(),
                plain_paths=(),
                republished=False,
                committed_plain_paths=(self.COMMITTED,),
            ),
        )
        # The tree is left untouched: no reset to merge base for plain work.
        self.assertFalse(any(c and c[0] == "reset" for c in git.calls))

    def test_given_committed_only_split_when_checking_needs_push_then_true_and_workflow_only_false(self):
        self.assertTrue(
            _needs_push(
                PublishSplit(
                    workflow_paths=(),
                    plain_paths=(),
                    republished=False,
                    committed_plain_paths=(self.COMMITTED,),
                )
            )
        )
        self.assertFalse(
            _needs_push(
                PublishSplit(
                    workflow_paths=(".github/workflows/ci.yml",),
                    plain_paths=(),
                    republished=False,
                )
            )
        )

    def test_given_one_unpushed_plain_commit_and_no_pr_when_running_ensure_pr_then_branch_is_pushed_and_pr_opened(self):
        git = self._git()
        gh = _GhRecorder(pr_lookup="")
        with _patch_ensure_pr(git, gh, env={"TARGET_NUMBER": "1180"}):
            result = ensure_pr()

        self.assertFalse(result.error)
        self.assertTrue(result.pushed)
        self.assertTrue(result.pr_url, "a PR must be opened for committed-only work")
        self.assertTrue(result.message.startswith("PR opened: "))
        self.assertTrue(any(c and c[0] == "push" for c in git.calls))
        create_calls = [
            args for args, _mutative in gh.recorded if args[:2] == ["pr", "create"]
        ]
        self.assertEqual(len(create_calls), 1)
        body = create_calls[0][create_calls[0].index("--body") + 1]
        self.assertIn("Closes #1180", body)

    def test_given_no_dirty_paths_no_unpushed_work_and_no_pr_when_running_ensure_pr_then_message_is_nothing_to_publish(self):
        git = self._git(committed="")
        gh = _GhRecorder(pr_lookup="")
        with _patch_ensure_pr(git, gh, env={"TARGET_NUMBER": "1180"}):
            result = ensure_pr()

        self.assertFalse(result.error)
        self.assertFalse(result.pushed)
        self.assertEqual(result.pr_url, "")
        self.assertEqual(
            result.message,
            "nothing to publish: no plain delta and no PR opened",
        )


class TestEpicDocsOnlyChanges(unittest.TestCase):
    """A run whose only changes are epic docs commits nothing and opens no PR (issue #1650)."""

    def test_given_only_epic_docs_changed_when_running_ensure_pr_then_no_commit_and_no_pr(self):
        status = "?? .nebuko/epics/7/architecture.md\n M .nebuko/epics/7/plan.json\n"
        git = _patch_git(status=status, committed="")
        gh = _GhRecorder(pr_lookup="")
        with _patch_ensure_pr(git, gh, env={"TARGET_NUMBER": "7"}):
            result = ensure_pr()

        self.assertFalse(result.error)
        self.assertEqual(result.pr_url, "")
        self.assertFalse(any(c and c[0] == "commit" for c in git.calls))
        self.assertFalse(any(args[:2] == ["pr", "create"] for args, _ in gh.recorded))


class TestPatchAnchor(unittest.TestCase):
    """The diff anchor: session base, then merge-base, then unverified base."""

    def _resolve(self, session_base, *, fail=()):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        def run_git(args, **kwargs):
            if args[0] in fail:
                raise RuntimeError(f"git {args[0]} failed (128): fatal")
            if args[0] == "rev-parse":
                return "" if "deadbeef" in args[-1] else "sess0000"
            if args[0] == "merge-base":
                return "mb000000"
            raise AssertionError(f"unexpected git call: {args}")

        with patch.object(mod, "_run_git", run_git):
            return mod._resolve_patch_anchor(session_base, "origin/main")

    def test_resolved_session_base_is_the_anchor(self):
        anchor = self._resolve("sess0000")
        self.assertEqual((anchor.ref, anchor.kind), ("sess0000", "session"))
        self.assertTrue(anchor.verified)

    def test_unresolvable_session_base_falls_back_to_the_merge_base(self):
        anchor = self._resolve("deadbeef")
        self.assertEqual((anchor.ref, anchor.kind), ("mb000000", "merge-base"))

    def test_empty_session_base_falls_back_to_the_merge_base(self):
        self.assertEqual(self._resolve("").kind, "merge-base")

    def test_unresolvable_session_and_failed_merge_base_is_unverified(self):
        anchor = self._resolve("deadbeef", fail=("merge-base",))
        self.assertEqual((anchor.ref, anchor.kind), ("origin/main", "origin"))
        self.assertFalse(anchor.verified)

    def test_unverified_anchor_banner_reaches_the_rendered_comment(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        git = _patch_git(applies="clean")

        def run_git(args, **kwargs):
            if args[0] == "merge-base":
                raise RuntimeError("git merge-base failed (1): no merge base")
            return git(args, **kwargs)

        with patch.object(mod, "_run_git", run_git):
            rendered = mod._render_patch([_WORKFLOW], "origin/main", "main", "deadbeef")
        self.assertEqual(rendered.anchor.kind, "origin")
        self.assertTrue(rendered.comment.body.startswith("Diff anchor NOT determined"))
        self.assertIn("may contain hunks that reverse upstream changes", rendered.comment.body)
        self.assertNotIn("Applies cleanly", rendered.comment.body)
        self.assertNotIn("```bash", rendered.comment.body)
        self.assertIn("NOT determined", rendered.status)

    def test_failed_base_tree_read_still_delivers_the_patch_with_a_notice(self):
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        git = _patch_git(applies="clean", read_tree_error=True)
        with patch.object(mod, "_run_git", git):
            rendered = mod._render_patch([_WORKFLOW], "origin/main", "main", "sha1")
        self.assertIsNotNone(rendered)
        self.assertTrue(rendered.diff.startswith("diff --git"))
        self.assertIn("was NOT checked", rendered.comment.body)
        self.assertNotIn("does **not** apply", rendered.comment.body)
        self.assertNotIn("```bash", rendered.comment.body)


class TestRealGitStaleBaseWorkflowPatch(unittest.TestCase):
    """A stale session base plus later upstream changes to the workflow file.

    The workflow patch must hold only the agent's own hunks, and the status
    must say whether it still applies to ``main``.
    """

    workflow = ".github/workflows/ci.yaml"

    def _git(self, *args, cwd):
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout

    def _lines(self, edits=()):
        lines = [f"line {i}" for i in range(1, 13)]
        for number, tag in edits:
            lines[number - 1] = f"{tag} {number}"
        return "\n".join(lines) + "\n"

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _setup(self, root):
        """Base on main with the workflow file; work clone on the feature branch."""
        remote = os.path.join(root, "origin.git")
        work = os.path.join(root, "work")
        self._git("init", "-q", "--bare", "-b", "main", remote, cwd=root)
        self._git("init", "-q", "-b", "main", work, cwd=root)
        for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
            self._git("config", key, value, cwd=work)
        self._git("remote", "add", "origin", remote, cwd=work)
        self._write(os.path.join(work, self.workflow), self._lines())
        self._write(os.path.join(work, "src", "a.py"), "a = 1\n")
        self._git("add", "-A", cwd=work)
        self._git("commit", "-qm", "base", cwd=work)
        self._git("push", "-q", "-u", "origin", "main", cwd=work)
        self._git("checkout", "-q", "-b", "feature/issue-1-x", cwd=work)
        return work, remote

    def _upstream(self, root, remote, edits):
        """Push a commit to main from a second clone, then fetch it into the work clone."""
        clone = os.path.join(root, "upstream")
        self._git("clone", "-q", remote, clone, cwd=root)
        for key, value in (("user.name", "u"), ("user.email", "u@e.com")):
            self._git("config", key, value, cwd=clone)
        self._write(os.path.join(clone, self.workflow), self._lines(edits))
        self._git("commit", "-qam", "upstream workflow change", cwd=clone)
        self._git("push", "-q", "origin", "main", cwd=clone)

    def _publish(self, root, work, remote, session_base):
        """One ensure_pr round; returns (result, comment bodies, pushed files).

        The patch is posted on the issue first and re-targeted at the PR, so
        the last body is the PR's copy.
        """
        from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr as mod

        bodies: list[str] = []

        class _Transport:
            def call(self, args, *, mutative=False, input_data=None, cwd=None, timeout=None):
                joined = " ".join(args)
                if "/comments" in joined:
                    # Bodies go as JSON on stdin since #1526; argv kept for older paths.
                    bodies.extend(a[len("body="):] for a in args if a.startswith("body="))
                    if input_data:
                        body = json.loads(input_data).get("body")
                        if body is not None:
                            bodies.append(body)

                class _R:
                    ok = True
                    status = 200
                    detail = ""
                    payload = ""

                if "default_branch" in joined:
                    _R.payload = "main"
                elif args[:2] == ["pr", "create"]:
                    _R.payload = "https://github.com/acme/repo/pull/1"
                elif "/comments" in joined:
                    _R.payload = "https://github.com/acme/repo/issues/1#c1"
                return _R()

        real_git = mod._run_git
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(mod, "_run_git", lambda args, **kw: real_git(args, **{"cwd": work, **kw}))
            )
            stack.enter_context(
                patch.object(mod, "GitHubTransport", lambda *a, **k: _Transport())
            )
            stack.enter_context(
                patch.dict(
                    os.environ,
                    {
                        "TARGET_NUMBER": "1",
                        "GITHUB_REPOSITORY": "acme/repo",
                        "RUNNER_TEMP": root,
                    },
                    clear=False,
                )
            )
            result = mod.ensure_pr(session_base=session_base)
        pushed = self._git("ls-tree", "-r", "--name-only", "feature/issue-1-x", cwd=remote).split()
        return result, bodies, pushed

    def test_stale_base_patch_contains_only_agent_hunks(self):
        with tempfile.TemporaryDirectory() as root:
            work, remote = self._setup(root)
            session = self._git("rev-parse", "HEAD", cwd=work).strip()
            self._write(os.path.join(work, self.workflow), self._lines([(10, "agent")]))
            self._write(os.path.join(work, "src", "b.py"), "b = 2\n")
            self._upstream(root, remote, [(1, "upstream")])
            self._git("fetch", "-q", "origin", cwd=work)

            result, bodies, pushed = self._publish(root, work, remote, session)

            self.assertFalse(result.error, result.message)
            self.assertIn("src/b.py", pushed)
            # The branch keeps main's copy of the workflow file, never the edit.
            branch_copy = self._git("show", f"feature/issue-1-x:{self.workflow}", cwd=remote)
            self.assertNotIn("agent 10", branch_copy)
            body = bodies[-1]
            self.assertIn("+agent 10", body)
            self.assertNotIn("upstream 1", body)
            self.assertNotIn("line 1\n", body)
            self.assertIn("Applies cleanly to `main`", body)
            self.assertIn("Applies cleanly to `main`", result.message)

    def test_conflicting_upstream_change_emits_notice(self):
        with tempfile.TemporaryDirectory() as root:
            work, remote = self._setup(root)
            session = self._git("rev-parse", "HEAD", cwd=work).strip()
            self._write(os.path.join(work, self.workflow), self._lines([(10, "agent")]))
            self._write(os.path.join(work, "src", "b.py"), "b = 2\n")
            self._upstream(root, remote, [(10, "upstream")])
            self._git("fetch", "-q", "origin", cwd=work)

            result, bodies, _ = self._publish(root, work, remote, session)

            self.assertFalse(result.error, result.message)
            self.assertIn("Does NOT apply to `main`", result.message)
            body = bodies[-1]
            self.assertIn("does **not** apply to `main`", body)
            self.assertNotIn("```bash", body)

    def test_two_rounds_on_one_branch_patch_holds_only_own_hunks(self):
        with tempfile.TemporaryDirectory() as root:
            work, remote = self._setup(root)
            round_one = self._git("rev-parse", "HEAD", cwd=work).strip()
            self._write(os.path.join(work, self.workflow), self._lines([(10, "agent")]))
            self._write(os.path.join(work, "src", "b.py"), "b = 2\n")
            _, first_bodies, _ = self._publish(root, work, remote, round_one)
            self.assertIn("+agent 10", first_bodies[-1])

            # The finalizer reverted the workflow edit; round two starts from the
            # branch head it found and makes its own edit.
            round_two = self._git("rev-parse", "HEAD", cwd=work).strip()
            self.assertNotEqual(round_one, round_two)
            self._write(os.path.join(work, self.workflow), self._lines([(2, "second")]))
            result, second_bodies, _ = self._publish(root, work, remote, round_two)

            self.assertFalse(result.error, result.message)
            body = second_bodies[-1]
            self.assertIn("+second 2", body)
            self.assertNotIn("agent 10", body)
            # Skip the transport's bot marker line: the anchor line comes first after it.
            status = next(line for line in body.splitlines() if line.startswith("Diff anchor"))
            self.assertIn(round_two[:12], status)
            self.assertNotIn(round_one[:12], body)

