"""Tests for the workflow-patch delivery module (issue #1080).

Pure unit tests: ``run_git`` is injected, nothing touches a real repository.
"""

import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from nebuko.engine.lib.agent_script.features.ensure_pr.workflow_patch import (
    APPLY_COMMAND,
    APPLY_THREE_WAY_COMMAND,
    PATCH_ARTIFACT_DIR,
    PATCH_FILENAME,
    WORKFLOW_DIR,
    PatchAnchor,
    PatchApplicability,
    build_patch,
    check_applies,
    is_workflow_path,
    patch_instruction,
    render_patch_comment,
    render_unlanded_patch_comment,
    revert_workflow_changes,
    split_paths,
    stage_patch_artifact,
)


class TestIsWorkflowPath(unittest.TestCase):
    def test_workflow_files_are_detected(self):
        self.assertTrue(is_workflow_path(".github/workflows/ci.yaml"))
        self.assertTrue(is_workflow_path(".github/workflows/nested/ci.yml"))
        self.assertTrue(is_workflow_path("./.github/workflows/ci.yaml"))

    def test_lookalikes_are_not(self):
        for path in (
            "docs/workflows.md",
            ".github/workflow-docs/x.yaml",
            "src/.github/workflows/ci.yaml",
            ".github/workflows",
            "github/workflows/ci.yaml",
        ):
            self.assertFalse(is_workflow_path(path), path)

    def test_workflow_dir_constant_is_the_github_prefix(self):
        self.assertEqual(WORKFLOW_DIR, ".github/workflows/")


class TestSplitPaths(unittest.TestCase):
    def test_mixed_diff_splits_and_preserves_order(self):
        workflow, plain = split_paths(
            [
                "src/nebuko/engine/lib/a.py",
                ".github/workflows/internal-tests.yaml",
                "docs/features.md",
                ".github/workflows/ci.yaml",
            ]
        )
        self.assertEqual(
            workflow,
            (
                ".github/workflows/internal-tests.yaml",
                ".github/workflows/ci.yaml",
            ),
        )
        self.assertEqual(plain, ("src/nebuko/engine/lib/a.py", "docs/features.md"))

    def test_workflow_only(self):
        workflow, plain = split_paths([".github/workflows/ci.yaml"])
        self.assertEqual(workflow, (".github/workflows/ci.yaml",))
        self.assertEqual(plain, ())

    def test_plain_only(self):
        workflow, plain = split_paths(["README.md"])
        self.assertEqual(workflow, ())
        self.assertEqual(plain, ("README.md",))

    def test_empty(self):
        self.assertEqual(split_paths([]), ((), ()))


class TestBuildPatch(unittest.TestCase):
    def test_registers_untracked_paths_then_diffs_against_the_base(self):
        calls = []

        def run_git(args, **kwargs):
            calls.append(list(args))
            if args[:2] == ["diff", "--binary"]:
                return "diff --git a/.github/workflows/ci.yaml ..."
            return ""

        diff = build_patch(
            base_ref="origin/main",
            workflow_paths=[".github/workflows/ci.yaml"],
            run_git=run_git,
        )
        self.assertEqual(calls[0], [
            "add",
            "--intent-to-add",
            "--",
            ".github/workflows/ci.yaml",
        ])
        self.assertEqual(calls[1], [
            "diff",
            "--binary",
            "origin/main",
            "--",
            ".github/workflows/ci.yaml",
        ])
        self.assertIn("diff --git", diff)

    def test_intent_to_add_failure_still_diffs(self):
        def run_git(args, **kwargs):
            if args[0] == "add":
                raise RuntimeError("already tracked")
            return "diff"

        self.assertEqual(
            build_patch(
                base_ref="main",
                workflow_paths=[".github/workflows/ci.yaml"],
                run_git=run_git,
            ),
            "diff",
        )

    def test_no_paths_makes_no_git_call(self):
        def run_git(args, **kwargs):
            raise AssertionError("must not call git without paths")

        self.assertEqual(
            build_patch(base_ref="main", workflow_paths=[], run_git=run_git), ""
        )


class TestRenderPatchComment(unittest.TestCase):
    def _render(self, diff="--- a/x\n+++ b/x\n", max_chars=60_000, paths=None,
                **kwargs):
        return render_patch_comment(
            diff=diff,
            workflow_paths=paths or [".github/workflows/ci.yaml"],
            base_name="main",
            max_chars=max_chars,
            **kwargs,
        )

    def test_small_patch_is_inlined_with_the_apply_command(self):
        comment = self._render()
        self.assertFalse(comment.oversized)
        self.assertEqual(comment.artifact_name, "")
        self.assertIn("```diff", comment.body)
        self.assertIn("+++ b/x", comment.body)
        self.assertIn(APPLY_COMMAND, comment.body)
        self.assertIn(".github/workflows/ci.yaml", comment.body)
        self.assertEqual(comment.workflow_paths, (".github/workflows/ci.yaml",))

    def test_oversized_patch_links_the_artifact_instead(self):
        comment = self._render(diff="+" + "x" * 500, max_chars=200)
        self.assertTrue(comment.oversized)
        self.assertEqual(comment.artifact_name, PATCH_FILENAME)
        self.assertIn(PATCH_FILENAME, comment.body)
        self.assertIn(APPLY_COMMAND, comment.body)
        # The diff itself must not be inlined when it is over the limit.
        self.assertNotIn("xxxx", comment.body)

    def test_default_limit_is_the_repo_comment_policy(self):
        from nebuko.engine.lib.config.sub_domains.comment_size.comment_size import (
            DEFAULT_MAX_COMMENT_CHARS,
        )

        # Shrinking the diff by 400 chars flips the inline/oversized decision,
        # so the boundary really is the repo's per-comment budget.
        marker = DEFAULT_MAX_COMMENT_CHARS - 1
        oversized = self._render(diff="+" + "x" * marker)
        fits = self._render(diff="+" + "x" * (marker - 800))
        self.assertTrue(oversized.oversized)
        self.assertFalse(fits.oversized)


class TestStagePatchArtifact(unittest.TestCase):
    def test_writes_under_runner_temp(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"RUNNER_TEMP": tmp}
        ):
            name = stage_patch_artifact("diff --git a/x b/x\n")
            self.assertEqual(name, PATCH_FILENAME)
            path = os.path.join(tmp, PATCH_ARTIFACT_DIR, PATCH_FILENAME)
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "diff --git a/x b/x\n")

    def test_existing_directory_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"RUNNER_TEMP": tmp}
        ):
            os.makedirs(os.path.join(tmp, PATCH_ARTIFACT_DIR))
            self.assertEqual(stage_patch_artifact("x"), PATCH_FILENAME)

    def test_io_failure_raises(self):
        # A path *under a regular file* can never be created, even as root
        # (a missing top-level dir is creatable when the suite runs as root).
        with tempfile.NamedTemporaryFile() as blocker:
            with patch.dict(os.environ, {"RUNNER_TEMP": f"{blocker.name}/x"}):
                with self.assertRaises(OSError):
                    stage_patch_artifact("x")


class TestRevertWorkflowChanges(unittest.TestCase):
    def test_tracked_workflow_files_are_restored_from_the_base(self):
        calls = []

        def run_git(args, **kwargs):
            calls.append(list(args))
            return ""

        revert_workflow_changes(
            base_ref="origin/main",
            workflow_paths=[".github/workflows/ci.yaml"],
            run_git=run_git,
        )
        self.assertIn(
            [
                "restore",
                "--source",
                "origin/main",
                "--staged",
                "--worktree",
                "--",
                ".github/workflows/ci.yaml",
            ],
            calls,
        )
        self.assertIn(
            ["clean", "-f", "--", ".github/workflows/ci.yaml"], calls
        )

    def test_restore_failure_still_cleans(self):
        calls = []

        def run_git(args, **kwargs):
            calls.append(list(args))
            if args[0] == "restore":
                raise RuntimeError("not tracked")
            return ""

        revert_workflow_changes(
            base_ref="main",
            workflow_paths=[".github/workflows/new.yaml"],
            run_git=run_git,
        )
        self.assertIn(["clean", "-f", "--", ".github/workflows/new.yaml"], calls)

    def test_no_paths_makes_no_git_call(self):
        def run_git(args, **kwargs):
            raise AssertionError("must not call git without paths")

        revert_workflow_changes(base_ref="main", workflow_paths=[], run_git=run_git)


class TestApplyCommandOnACleanCheckout(unittest.TestCase):
    """Acceptance criterion: the comment's command works as written."""

    def test_patch_applies_and_restores_the_workflow_file(self):
        def git(*args, cwd):
            return subprocess.run(
                ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
            ).stdout

        with tempfile.TemporaryDirectory() as tmp:
            git("init", "-q", "-b", "main", cwd=tmp)
            git("config", "user.name", "t", cwd=tmp)
            git("config", "user.email", "t@example.com", cwd=tmp)
            os.makedirs(os.path.join(tmp, ".github", "workflows"))
            path = os.path.join(tmp, ".github", "workflows", "ci.yaml")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("on: [push]\n")
            git("add", "-A", cwd=tmp)
            git("commit", "-qm", "base", cwd=tmp)
            base = git("rev-parse", "HEAD", cwd=tmp).strip()

            with open(path, "w", encoding="utf-8") as handle:
                handle.write("on: [push, pull_request]\n")
            os.chmod(path, 0o755)

            def run_git(args, **kwargs):
                return subprocess.run(
                    ["git", *args],
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout

            diff = build_patch(
                base_ref=base,
                workflow_paths=[".github/workflows/ci.yaml"],
                run_git=run_git,
            )
            comment = render_patch_comment(
                diff=diff,
                workflow_paths=[".github/workflows/ci.yaml"],
                base_name="main",
            )
            self.assertIn(f"```bash\n# save the block above as {PATCH_FILENAME}",
                          comment.body)

            # Clean checkout of the base, patch saved as the comment says.
            git("checkout", "-q", "--", ".", cwd=tmp)
            git("clean", "-qfd", cwd=tmp)
            patch_file = os.path.join(tmp, PATCH_FILENAME)
            with open(patch_file, "w", encoding="utf-8") as handle:
                handle.write(diff)
            subprocess.run(
                ["git", "apply", patch_file], cwd=tmp, check=True, capture_output=True
            )
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "on: [push, pull_request]\n")
            # The file mode survives the round trip too.
            self.assertTrue(os.stat(path).st_mode & 0o100)


if __name__ == "__main__":
    unittest.main()


def _git_in(cwd):
    """A real ``run_git`` rooted at ``cwd``, honouring an ``env`` overlay."""

    def run(args, env=None, **_):
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env={**os.environ, **(env or {})},
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
        return result.stdout

    return run


class TestCheckApplies(unittest.TestCase):
    """Real git: the check runs on a throwaway index and never touches the tree."""

    workflow = ".github/workflows/ci.yaml"
    lines = [f"line {i}" for i in range(1, 13)]

    def _scenario(self, root, upstream_line):
        """Agent edits line 10 from the session base; main then edits ``upstream_line``."""
        work = os.path.join(root, "work")
        os.makedirs(os.path.join(work, ".github", "workflows"))
        git = _git_in(work)
        git(["init", "-q", "-b", "main"])
        for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
            git(["config", key, value])
        self._write(work, self.lines)
        git(["add", "-A"])
        git(["commit", "-qm", "base"])
        session = git(["rev-parse", "HEAD"]).strip()
        self._write(work, self._edited(10, "agent"))
        diff = build_patch(base_ref=session, workflow_paths=[self.workflow], run_git=git)
        git(["checkout", "--", self.workflow])
        self._write(work, self._edited(upstream_line, "upstream"))
        git(["commit", "-qam", "upstream"])
        return work, git, diff

    def _edited(self, number, tag):
        lines = list(self.lines)
        lines[number - 1] = f"{tag} {number}"
        return lines

    def _write(self, work, lines):
        with open(os.path.join(work, self.workflow), "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

    def _check(self, upstream_line):
        with tempfile.TemporaryDirectory() as root:
            work, git, diff = self._scenario(root, upstream_line)
            status_before = git(["status", "--porcelain"])
            index_before = git(["ls-files", "-s"])
            result = check_applies(base_ref="main", diff=diff, run_git=git)
            self.assertEqual(git(["status", "--porcelain"]), status_before)
            self.assertEqual(git(["ls-files", "-s"]), index_before)
            return result

    def test_upstream_change_outside_the_hunk_applies_cleanly(self):
        self.assertEqual(self._check(upstream_line=1).status, "clean")

    def test_upstream_change_in_the_context_applies_only_with_three_way(self):
        result = self._check(upstream_line=8)
        self.assertEqual(result.status, "three_way")
        self.assertTrue(result.ok)

    def test_upstream_change_to_the_same_line_does_not_apply(self):
        result = self._check(upstream_line=10)
        self.assertEqual(result.status, "conflict")
        self.assertFalse(result.ok)

    def test_failed_read_tree_reports_a_conflict_instead_of_raising(self):
        def run_git(args, **kwargs):
            if args[0] == "read-tree":
                raise RuntimeError("git read-tree failed (128): bad object main")
            raise AssertionError(f"apply must not run after read-tree fails: {args}")

        result = check_applies(base_ref="main", diff="diff --git a/x b/x\n", run_git=run_git)
        self.assertEqual(result.status, "conflict")
        self.assertFalse(result.ok)
        self.assertIn("could not read the base tree", result.detail)


class TestPatchGuidance(unittest.TestCase):
    """Each outcome names its own instruction; the three must stay distinct."""

    session = PatchAnchor(ref="a" * 40, kind="session")
    unverified = PatchAnchor(ref="origin/main", kind="origin")

    def _body(self, status, anchor=None):
        return render_patch_comment(
            diff="-old\n+new",
            workflow_paths=[".github/workflows/ci.yaml"],
            base_name="main",
            anchor=anchor or self.session,
            applicability=PatchApplicability(status),
        ).body

    def test_first_line_names_the_session_anchor(self):
        body = self._body("clean")
        self.assertEqual(
            body.splitlines()[0],
            "Diff anchor: session base `aaaaaaaaaaaa`. Applies cleanly to `main`.",
        )

    def test_clean_outcome_gives_the_plain_apply_command(self):
        body = self._body("clean")
        self.assertIn(f"```bash\n# save the block above as {PATCH_FILENAME}, then\n{APPLY_COMMAND}\n```", body)
        self.assertNotIn(APPLY_THREE_WAY_COMMAND, body)

    def test_three_way_outcome_says_plain_apply_fails_and_gives_the_option(self):
        body = self._body("three_way")
        self.assertIn("Applies to `main` only with `git apply --3way`", body)
        self.assertIn("A plain `git apply` fails on `main`", body)
        self.assertIn(APPLY_THREE_WAY_COMMAND, body)
        self.assertNotIn(f"\n{APPLY_COMMAND}\n", body)

    def test_conflict_outcome_gives_no_command_and_says_rebase_by_hand(self):
        body = self._body("conflict")
        self.assertIn("Does NOT apply to `main`: it has to be rebased or merged by hand first.", body)
        self.assertIn("does **not** apply to `main`", body)
        self.assertNotIn("```bash", body)
        self.assertNotIn(APPLY_COMMAND, body)
        self.assertNotIn("git apply --3way", body)

    def test_the_three_instructions_differ(self):
        instructions = {
            patch_instruction(
                base_name="main",
                anchor=self.session,
                applicability=PatchApplicability(status),
            )[0]
            for status in ("clean", "three_way", "conflict")
        }
        self.assertEqual(len(instructions), 3)

    def test_unverified_anchor_banner_says_it_may_reverse_upstream(self):
        body = self._body("clean", anchor=self.unverified)
        self.assertEqual(
            body.splitlines()[0],
            "Diff anchor NOT determined: the diff anchor could not be determined "
            "(the session base did not resolve and the merge-base failed), so the "
            "diff was taken against the base: the patch may contain hunks that "
            "reverse upstream changes. It is not safe to apply unchecked.",
        )
        self.assertNotIn("Applies cleanly", body)
        self.assertNotIn("```bash", body)

    def test_unlanded_comment_carries_the_same_anchor_first_line(self):
        body = render_unlanded_patch_comment(
            diff="-old\n+new",
            workflow_paths=[".github/workflows/ci.yaml"],
            base_name="main",
            anchor=self.unverified,
            applicability=PatchApplicability("clean"),
        )
        self.assertTrue(body.startswith("Diff anchor NOT determined"))
        self.assertIn("may contain hunks that reverse upstream changes", body)

