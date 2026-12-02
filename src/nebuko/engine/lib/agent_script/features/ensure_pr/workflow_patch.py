"""Deliver ``.github/workflows/*`` changes as a patch, never as a push.

The agent's token deliberately has no ``workflow`` scope (``AGENTS.md``), so
GitHub rejects any push that carries a workflow file:

    ! [remote rejected] ... (refusing to allow a Personal Access Token to
      create or update workflow `.github/workflows/internal-tests.yaml`
      without `workflow` scope)

Before this module the whole ``ensure_pr`` fallback failed on such a diff and
the work existed only on the runner (issue #1080). Here the delta is split by
path: workflow files become a ``git apply``-able patch a human applies, the
rest is published normally.

Nothing in this module pushes, commits or stages anything — it only *builds*
the patch, renders the comment and reverts the workflow side once delivery
succeeded. Splitting the diff is what guarantees the ``git push`` call can
never carry a workflow path, so no reject-text parsing is needed.
"""

import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Optional

from nebuko.engine.lib.config.sub_domains.comment_size.comment_size import DEFAULT_MAX_COMMENT_CHARS

#: Everything under this repo-relative prefix is patch-only, never pushed.
WORKFLOW_DIR = ".github/workflows/"

#: File name of the delivered patch, both for the apply command and artifact.
PATCH_FILENAME = "workflow-patch.diff"

#: Directory (under ``$RUNNER_TEMP``) the engine stages run artifacts in.
#: Mirrors ``adapters.github.ARTIFACT_DIR_NAME``.
PATCH_ARTIFACT_DIR = "nebuko-task-logs"

#: The one-line command a human runs after saving the patch.
APPLY_COMMAND = f"git apply {PATCH_FILENAME}"

#: The command for a patch whose context drifted but whose hunks still merge.
APPLY_THREE_WAY_COMMAND = f"git apply --3way {PATCH_FILENAME}"


@dataclass(frozen=True)
class PatchAnchor:
    """The commit the patch diff is taken from.

    ``kind``:
        ``session``: the session base (``head_before`` of the step). Verified.
        ``merge-base``: the merge-base of the branch and the base. Verified.
        ``origin``: the base ref itself, used only when neither of the above
            could be resolved. Unverified: upstream changes since the branch
            point then appear reversed in the patch.

    Assumption: ``head_before`` is captured per step. That is sound only while
    workflow edits never reach the branch, because the finalizer reverts them
    (``revert_workflow_changes``) and GitHub refuses to push them.
    """

    ref: str
    kind: Literal["session", "merge-base", "origin"]

    @property
    def verified(self) -> bool:
        return self.kind != "origin"


@dataclass(frozen=True)
class PatchApplicability:
    """Whether the patch applies to the base: ``clean``, only with ``--3way``
    (``three_way``), not at all (``conflict``), or not checked at all
    (``unchecked``, when the base tree could not be read)."""

    status: Literal["clean", "three_way", "conflict", "unchecked"]
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status != "conflict"


# @stub-protected
def check_applies(
    *,
    base_ref: str,
    diff: str,
    run_git: Callable[..., str],
) -> PatchApplicability:
    """Check the patch against ``base_ref`` without touching the worktree.

    Runs on a throwaway index (``GIT_INDEX_FILE``) filled from ``base_ref``, so
    the real index and the worktree are never written. A plain check comes
    first; a failed plain check is retried with ``--3way``, which may merge
    hunks whose context moved upstream. A plain ``--check`` with ``--3way``
    reports false success on conflicting hunks, so the retry applies for real
    on the throwaway index.
    """
    workdir = tempfile.mkdtemp(prefix="workflow-patch-check-")
    try:
        patch_file = os.path.join(workdir, PATCH_FILENAME)
        with open(patch_file, "w", encoding="utf-8") as handle:
            handle.write(diff if diff.endswith("\n") else diff + "\n")
        env = {"GIT_INDEX_FILE": os.path.join(workdir, "index")}
        try:
            run_git(["read-tree", base_ref], env=env)
        except RuntimeError as exc:
            # The check is advisory: a broken base must not withhold the patch.
            return PatchApplicability("unchecked", f"could not read the base tree: {exc}")
        try:
            run_git(["apply", "--cached", "--check", patch_file], env=env)
            return PatchApplicability("clean")
        except RuntimeError:
            pass
        try:
            run_git(["apply", "--cached", "--3way", patch_file], env=env)
            return PatchApplicability("three_way", "a plain git apply fails")
        except RuntimeError as exc:
            return PatchApplicability("conflict", str(exc))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


#: Shown in place of the apply command when the anchor could not be determined.
UNVERIFIED_ANCHOR_NOTE = (
    "the diff anchor could not be determined (the session base did not resolve "
    "and the merge-base failed), so the diff was taken against the base: the "
    "patch may contain hunks that reverse upstream changes. It is not safe to "
    "apply unchecked."
)


def patch_status_line(
    *,
    base_name: str,
    anchor: Optional[PatchAnchor] = None,
    applicability: Optional[PatchApplicability] = None,
) -> str:
    """One line naming the anchor and whether the patch applies.

    Used as the first line of every patch delivery (comment, PR-body note and
    returned message). Empty when no anchor is known.
    """
    if anchor is None:
        return ""
    if not anchor.verified:
        return f"Diff anchor NOT determined: {UNVERIFIED_ANCHOR_NOTE}"
    if anchor.kind == "session":
        head = f"Diff anchor: session base `{anchor.ref[:12]}`."
    else:
        head = f"Diff anchor: merge-base `{anchor.ref[:12]}` (session base unavailable)."
    status = applicability.status if applicability is not None else "clean"
    if status == "three_way":
        tail = (
            f"Applies to `{base_name}` only with `git apply --3way` "
            "(a plain `git apply` fails)."
        )
    elif status == "conflict":
        tail = (
            f"Does NOT apply to `{base_name}`: it has to be rebased or merged "
            "by hand first."
        )
    elif status == "unchecked":
        tail = (
            f"Applicability to `{base_name}` was NOT checked: the base tree could "
            "not be read."
        )
    else:
        tail = f"Applies cleanly to `{base_name}`."
    return f"{head} {tail}"


def patch_instruction(
    *,
    base_name: str,
    anchor: Optional[PatchAnchor] = None,
    applicability: Optional[PatchApplicability] = None,
) -> tuple[str, str]:
    """``(instruction, command)`` for a delivered patch.

    ``command`` is the exact shell line to run, or ``""`` when no command is
    safe to give (unverified anchor, or a conflict).
    """
    if anchor is not None and not anchor.verified:
        return (
            "Do not apply it unchecked: review every hunk against the base first, "
            "because the anchor is unverified.",
            "",
        )
    status = applicability.status if applicability is not None else "clean"
    if status == "three_way":
        return (
            f"A plain `git apply` fails on `{base_name}`. Apply with "
            f"`{APPLY_THREE_WAY_COMMAND}` on a clean checkout of `{base_name}`.",
            APPLY_THREE_WAY_COMMAND,
        )
    if status == "conflict":
        return (
            f"The patch does **not** apply to `{base_name}`. Rebase or merge the "
            "branch onto the base by hand first, then regenerate the patch. No "
            "apply command is given.",
            "",
        )
    if status == "unchecked":
        return (
            f"The patch could not be checked against `{base_name}`. Review every "
            "hunk against the base before applying it by hand. No apply command "
            "is given.",
            "",
        )
    return (
        f"Apply with `{APPLY_COMMAND}` on a clean checkout of `{base_name}`.",
        APPLY_COMMAND,
    )


# @stub-protected
def is_workflow_path(path: str) -> bool:
    """Whether a repo-relative path is a GitHub Actions workflow file.

    Prefix match, so ``.github/workflows/ci.yaml`` counts while lookalikes
    such as ``docs/workflows.md`` or ``.github/workflow-docs/x`` do not.
    """
    normalized = path.strip()
    if normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.startswith(WORKFLOW_DIR)


# @stub-protected
def split_paths(paths: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Partition paths into ``(workflow_paths, plain_paths)``, order-preserving."""
    workflow: list[str] = []
    plain: list[str] = []
    for path in paths:
        (workflow if is_workflow_path(path) else plain).append(path)
    return tuple(workflow), tuple(plain)


@dataclass(frozen=True)
class PatchComment:
    """A rendered patch delivery.

    Fields:
        body: The comment body (fenced diff, or a link when oversized).
        workflow_paths: The workflow paths the patch carries.
        oversized: True when the diff did not fit and only the artifact is
            linked.
        artifact_name: The staged artifact name when one is referenced.
    """

    # @stub-protected: signature defined by architect — do not modify
    body: str
    workflow_paths: tuple[str, ...]
    oversized: bool
    artifact_name: str = ""


# @stub-protected
def build_patch(
    *,
    base_ref: str,
    workflow_paths: Sequence[str],
    run_git: Callable[..., str],
) -> str:
    """The ``git diff`` that restores the workflow delta onto ``base_ref``.

    Binary and untracked workflow files are included (``--binary`` plus an
    intent-to-add registration first) so ``git apply`` on a clean checkout of
    ``base_ref`` reproduces the change exactly, paths and modes included.
    """
    paths = list(workflow_paths)
    if not paths:
        return ""
    try:
        run_git(["add", "--intent-to-add", "--"] + paths)
    except RuntimeError:
        # Already tracked (or git refuses the intent-to-add for another
        # reason): the diff below still covers modified and deleted files.
        pass
    return run_git(["diff", "--binary", base_ref, "--"] + paths)


def _patch_notice(workflow_paths: Sequence[str], apply_lines: str) -> list[str]:
    listed = "\n".join(f"- `{path}`" for path in workflow_paths)
    return [
        "### ⚠️ Workflow change delivered as a patch",
        "",
        "The agent token has no `workflow` scope, so GitHub refuses to push "
        "`.github/workflows/*`. These files were therefore **not** pushed — a "
        "human must apply them:",
        "",
        listed,
        "",
        apply_lines,
    ]


# @stub-protected
def render_patch_comment(
    *,
    diff: str,
    workflow_paths: Sequence[str],
    base_name: str,
    max_chars: int = DEFAULT_MAX_COMMENT_CHARS,
    anchor: Optional[PatchAnchor] = None,
    applicability: Optional[PatchApplicability] = None,
) -> PatchComment:
    """Render the patch comment body, or an artifact link when it is too big.

    Over ``max_chars`` an inline fence may be rejected by GitHub (its maximum
    is not confirmed; issue #1528), so the diff stays out of the comment and the staged artifact is
    linked instead. A change the base already carries never gets here: its
    diff against the base is empty and the delivery is skipped.

    The first line states the anchor and whether the patch applies; the apply
    command is only given when it is safe to run.
    """
    status = patch_status_line(
        base_name=base_name, anchor=anchor, applicability=applicability
    )
    instruction, command = patch_instruction(
        base_name=base_name, anchor=anchor, applicability=applicability
    )
    notice = _patch_notice(workflow_paths, instruction)
    command_lines = (
        [
            "",
            "```bash",
            f"# save the block above as {PATCH_FILENAME}, then",
            command,
            "```",
        ]
        if command
        else []
    )
    inline_lines = ["```diff", diff.strip("\n"), "```"] + command_lines
    body = "\n".join(
        ([status, ""] if status else []) + notice + [""] + inline_lines
    )
    if len(body) <= max_chars:
        return PatchComment(
            body=body, workflow_paths=tuple(workflow_paths), oversized=False
        )

    artifact_lines = [
        "The diff is too large to inline in a GitHub comment, so the engine "
        f"staged it as the run artifact **`{PATCH_FILENAME}`**.",
        "",
        f"1. Download `{PATCH_FILENAME}` from this run's artifacts.",
        "2. Save it next to your checkout and follow the instruction above.",
    ]
    body = "\n".join(
        ([status, ""] if status else []) + notice + [""] + artifact_lines
    )
    return PatchComment(
        body=body,
        workflow_paths=tuple(workflow_paths),
        oversized=True,
        artifact_name=PATCH_FILENAME,
    )


def render_unlanded_patch_comment(
    *,
    diff: str,
    workflow_paths: Sequence[str],
    base_name: str,
    max_chars: int = DEFAULT_MAX_COMMENT_CHARS,
    anchor: Optional[PatchAnchor] = None,
    applicability: Optional[PatchApplicability] = None,
) -> str:
    """Comment carrying a workflow patch the branch could not commit.

    Used when the committed copy failed: this comment is then the only place
    the change survives, so the diff text goes in it. A diff over the budget is
    cut at a line boundary and the cut is stated in the comment.
    """
    listed = "\n".join(f"- `{path}`" for path in workflow_paths)
    status = patch_status_line(
        base_name=base_name, anchor=anchor, applicability=applicability
    )
    instruction, command = patch_instruction(
        base_name=base_name, anchor=anchor, applicability=applicability
    )
    commit_note = " Then commit with a `workflow`-scoped token." if command else ""
    header = (
        ([status, ""] if status else [])
        + [
            "### ⚠️ Workflow change NOT committed — a human must apply it",
            "",
            "The branch does not carry these workflow files because the patch could "
            "not be committed. The patch text below is the only copy:",
            "",
            listed,
            "",
            f"Save the block as `{PATCH_FILENAME}`. {instruction}{commit_note}",
            "",
            "```diff",
        ]
    )
    footer = ["```"]
    note_template = (
        "> ⚠️ TRUNCATED: the patch is {total} characters and only {kept} fit in "
        "this comment. The rest is not recoverable from GitHub; ask for the change "
        "to be re-run."
    )
    diff_text = diff.strip("\n")
    frame = len("\n".join(header + footer)) + len(note_template) + 200
    budget = max_chars - frame
    if len(diff_text) > budget:
        kept = diff_text[:budget].rsplit("\n", 1)[0]
        note = note_template.format(total=len(diff_text), kept=len(kept))
        return "\n".join(header + [kept] + footer + ["", note])
    return "\n".join(header + [diff_text] + footer)


# @stub-protected
def stage_patch_artifact(diff: str) -> str:
    """Write the patch under ``$RUNNER_TEMP`` for the workflow's upload step.

    Returns the artifact name (also the file name, so the upload step and the
    comment agree). Raises ``OSError`` when the file cannot be written — the
    caller must not treat an undelivered patch as delivered.
    """
    base = os.environ.get("RUNNER_TEMP", "").strip() or "/tmp"
    directory = os.path.join(base, PATCH_ARTIFACT_DIR)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, PATCH_FILENAME)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(diff if diff.endswith("\n") else diff + "\n")
    return PATCH_FILENAME


# @stub-protected
def revert_workflow_changes(
    *,
    base_ref: str,
    workflow_paths: Sequence[str],
    workflow_matches_base: Sequence[str] = (),
    run_git: Callable[..., str],
) -> None:
    """Drop the workflow delta so the tree is clean for the guard.

    Tracked files are restored from ``base_ref`` (staging and worktree);
    untracked ones are removed. Call **only** after the patch is delivered —
    this discards the local copy.

    Issue #1242: paths listed in ``workflow_matches_base`` (content equal to
    ``origin/<base>``) are main's own state arriving via merge and are kept,
    never reverted.
    """
    paths = [
        path for path in workflow_paths if path not in set(workflow_matches_base)
    ]
    if not paths:  # pragma: no cover — dead until the stub body is implemented
        return
    try:
        run_git(["restore", "--source", base_ref, "--staged", "--worktree", "--"] + paths)
    except RuntimeError:
        try:
            run_git(["restore", "--staged", "--worktree", "--"] + paths)
        except RuntimeError:
            pass
    try:
        run_git(["clean", "-f", "--"] + paths)
    except RuntimeError:
        pass
