"""The engine's publisher — commit, push, and open/update a PR.

``PrFinalizer`` runs it once after every agent phase, gracefully
timed-out runs included (issue #489): it is the only engine component that
commits, pushes and opens PRs, so the agent never has to (and cannot push).

  1. Refuse to publish while merge conflicts remain unresolved.
  2. Split the delta by path — ``.github/workflows/*`` is patch-only.
  3. Commit everything else the agent left (if any), named after the issue.
  4. Push the current branch to origin. The base is never merged here: the
     scaffold owns the conflict merge (issue #1242).
  5. Open a PR if none exists for the branch (idempotent).
  6. Comment when the base has moved into a conflict with the pushed branch.
  7. Deliver the workflow delta as a patch: committed on the branch and
     commented on the PR (issue #1080).

The split (steps 2/6) exists because the agent's token has no ``workflow``
scope: any push carrying ``.github/workflows/*`` is rejected by GitHub, which
used to fail the whole fallback and lose the work with the runner. A human
applies the patch instead — see ``workflow_patch.py``.

Built on the same ``subprocess`` git pattern as ``remote_workflow._run_git``
and the ``gh`` CLI helpers in ``github_client.py``. Every ``gh`` call rides
:class:`github_client.GitHubTransport` so PR creation shares the same write
pacing, failure classification and bounded retries as comment publishing — a
content-creation secondary limit can no longer silently drop the PR (issue #805).
"""

import json
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, replace
from subprocess import TimeoutExpired
from typing import Optional

from nebuko.engine.lib.agent_script.features.ensure_pr.workflow_patch import (
    APPLY_COMMAND,
    PATCH_ARTIFACT_DIR,
    PATCH_FILENAME,
    PatchAnchor,
    PatchApplicability,
    PatchComment,
    build_patch,
    check_applies,
    is_workflow_path,
    patch_instruction,
    patch_status_line,
    render_patch_comment,
    render_unlanded_patch_comment,
    revert_workflow_changes,
    split_paths,
    stage_patch_artifact,
)
from nebuko.engine.lib.github_client import GitHubTransport, ensure_bot_marker
from openhands.sdk import get_logger

from nebuko.engine.lib.git.git_session import git_identity_args
from nebuko.engine.lib.repo_resolution import resolve_repo

logger = get_logger(__name__)

DEFAULT_TIMEOUT = 120

#: Working-tree paths the engine itself writes into the checkout. They are not
#: agent output, so they never make the tree "dirty" for publication purposes.
#: Kept as a literal (not imported) because ``handoff_store`` imports this
#: module — it mirrors ``handoff_store.HANDOFF_RELATIVE_PATH``.
ENGINE_OWNED_PATHS = frozenset({".nebuko/handoff.md"})

#: Directories whose files never join the run's branch. Epic documents are published
#: to their own never-merged epic branch by ``epic.publish_docs`` (#1616).
ENGINE_EXCLUDED_PREFIXES = (".nebuko/epics/",)


def _repo_root() -> Optional[str]:
    """Checkout the git/gh commands must run in, or ``None`` for the process cwd.

    The in-process engine host runs the whole assembly under a temporary cwd
    (issue #740), so a bare ``git remote`` fails with "not a git repository".
    ``GFA_REPO_ROOT`` — exported by the engine's agent seam — pins git/gh to the
    real checkout so the wind-down can still commit, push and open the PR
    (issue #766).
    """
    root = os.environ.get("GFA_REPO_ROOT", "").strip()
    return root or None


def _run_git(
    args: list[str],
    timeout: int = DEFAULT_TIMEOUT,
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
) -> str:
    """Run a git command via subprocess with a timeout. Returns stdout.

    ``env`` entries are added to the inherited environment (``PATH`` included).
    """
    result = subprocess.run(
        ["git"] + args,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=cwd if cwd is not None else _repo_root(),
        env={**os.environ, **env} if env else None,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout.strip()


def _run_gh(
    args: list[str],
    timeout: int = DEFAULT_TIMEOUT,
    cwd: Optional[str] = None,
    *,
    mutative: bool = False,
    transport: Optional[GitHubTransport] = None,
    input_data: Optional[str] = None,
) -> str:
    """Run a gh CLI command through the rate-limit-aware transport.

    Routing every ``gh`` call through :class:`GitHubTransport` gives PR
    creation the same write pacing, failure classification and bounded retries
    as comment publishing, so a content-creation secondary limit can no longer
    silently drop the PR (issue #805). Raises ``RuntimeError`` when the call
    cannot be delivered after the transport's retries.
    """
    transport = transport or GitHubTransport()
    result = transport.call(
        args,
        mutative=mutative,
        input_data=input_data,
        cwd=cwd if cwd is not None else _repo_root(),
        timeout=timeout,
    )
    if not result.ok:
        raise RuntimeError(
            f"gh {' '.join(args)} failed ({result.status}): {result.detail}"
        )
    return result.payload.strip()


@dataclass(frozen=True)
class EnsurePrResult:
    """Immutable outcome of the deterministic PR fallback."""

    skipped: bool = False
    error: bool = False
    commit_hash: str = ""
    pushed: bool = False
    pr_url: str = ""
    message: str = ""
    # @stub-protected: signature defined by architect — do not modify
    patch_comment_url: str = ""
    patch_paths: tuple[str, ...] = ()
    patch_artifact: str = ""


@dataclass(frozen=True)
class PublishSplit:
    """How the delta splits between the push and the delivered patch.

    Fields:
        workflow_paths: ``.github/workflows/*`` paths — patch-only, never
            staged, committed or pushed.
        plain_paths: Everything else — staged/committed/pushed as today.
        republished: True when unpushed commits already carried workflow
            files and the publish commit had to be rebuilt.
        committed_plain_paths: plain paths found only in already-committed,
            unpushed commits (clean tree); publishable by pushing the branch
            as-is. Empty when the unpushed commits touched workflow files
            (those force the merge-base rebuild) or there is nothing unpushed.
        base_workflow_paths: workflow paths whose content equals the base's —
            the base's own change arriving through a merge, not agent work.
            They are committed and pushed with the merge (never patched or
            reverted): dropping them turned the PR diff into a silent revert
            of the base's workflow change (PRs #1256, #1277).
    """

    # @stub-protected: signature defined by architect — do not modify
    workflow_paths: tuple[str, ...]
    plain_paths: tuple[str, ...]
    republished: bool
    # @stub-protected: signature defined by architect — do not modify
    committed_plain_paths: tuple[str, ...] = ()
    base_workflow_paths: tuple[str, ...] = ()


def _current_branch() -> str:
    return _run_git(["rev-parse", "--abbrev-ref", "HEAD"])


def _default_remote() -> Optional[str]:
    """Return the default push remote name, or None if remotes are missing."""
    out = _run_git(["remote"]).strip()
    return out.splitlines()[0].strip() if out else None


def _has_uncommitted_changes() -> bool:
    return bool(_run_git(["status", "--porcelain"]).strip())


def _unstage_workflow_paths(paths: Sequence[str]) -> None:
    """Drop ``.github/workflows/*`` paths from the index, keeping the worktree.

    ``git reset --mixed`` preserves the *index* as it was, so a workflow file
    the agent had already staged would still be carried into the next commit
    even though ``_commit_pending_changes`` stages nothing for it. A partial
    ``git restore --staged`` (no ``--worktree``) clears that landmine and
    leaves the change in the working tree, where the patch flow delivers it
    (issue #1080).
    """
    if not paths:
        return
    try:
        _run_git(["restore", "--staged", "--", *paths])
    except RuntimeError as exc:
        # An unstaged/untracked path is not in the index at all — nothing to
        # scrub. Anything else is logged; the push is still workflow-free
        # because no commit command names a workflow path.
        logger.warning(f"ensure_pr: could not scrub the index: {exc}")


def _status_entries() -> tuple[tuple[str, str], ...]:
    """Parse ``git status --porcelain -z`` into ``(path, code)`` pairs."""
    entries: list[tuple[str, str]] = []
    # ``-z`` is the raw format: ``XY<path>`` with *no* separator between the
    # two status columns and the path, and NUL (not newline) terminators. The
    # separator-less layout matters: the historic ``line[3:]`` slice on the
    # newline form silently ate the leading character of a path that begins
    # with ``.`` — i.e. ``.github/workflows/*``, the very paths this flow
    # must classify (issue #1080).
    # ``-uall``: plain ``-z`` collapses every untracked file inside a new
    # directory into the directory itself (``?? .github/``), which hid brand-new
    # workflow files from the patch flow and let them ride into a plain commit.
    raw = _run_git(["status", "--porcelain", "-z", "-uall"])
    fields = raw.split("\0")
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 3:
            continue
        code, path = entry[:2], entry[2:]
        # Some git versions keep the historic space after the code in the
        # ``-z`` form; trim it so the path can be handed straight back to git.
        path = path.lstrip(" ") if path.startswith(" ") else path
        entries.append((path, code))
        if code[0] in ("R", "C"):
            # A rename/copy is two NUL-separated fields — ``R  new\0old\0`` —
            # with no `` -> `` in the raw form. The origin is its own field and
            # carries **no** status prefix, so it is taken whole; reading it as
            # a status entry would eat its first character and classify the
            # workflow the rename came *from* as plain work (issue #1080).
            if index >= len(fields):
                continue
            origin_path = fields[index]
            index += 1
            if not origin_path:
                continue
            entries.append((origin_path, code))
    return tuple(entries)


def _commit_pending_changes(
    paths: Sequence[str] | None = None,
    message: str = "",
    force_paths: Sequence[str] = (),
) -> str:
    """Stage and commit the agent's leftovers. Returns the hash, or ``""``.

    ``paths`` restricts the commit to exactly those paths; it must never
    contain an agent-edited ``.github/workflows/*`` path, because committing
    one would only make the next ``git push`` fail (issue #1080). The one
    exception is a workflow path carried in by a base merge
    (``PublishSplit.base_workflow_paths``). ``None`` stages everything
    git reports except workflow and engine-owned paths. Every change kind is
    staged (deletions and renames included), so no second engine commit is
    needed for what this one skipped. A merge left in progress by the scaffold
    is concluded by this commit.

    ``force_paths`` are added with ``-f`` and nothing else is: git refuses an
    ignored path on a plain ``add`` even when it is already tracked, so the
    workflow patch under the (possibly gitignored) logs directory needs the
    flag, while agent files never get it.
    """
    if paths is None:
        _, paths = split_paths(_dirty_paths())
    forced = list(dict.fromkeys(force_paths))
    staged = [path for path in dict.fromkeys(paths) if path not in forced]
    if staged:
        _run_git(["add", "--"] + staged)
    if forced:
        _run_git(["add", "-f", "--"] + forced)
    if not staged and not forced and not _merge_in_progress():
        return ""
    _run_git(
        [
            *git_identity_args(),
            "commit",
            "-m",
            message or _commit_message(),
        ]
    )
    return _run_git(["rev-parse", "HEAD"])


def _merge_in_progress() -> bool:
    """Whether a merge (left by the branch scaffold) awaits its commit."""
    git_path = _run_git(["rev-parse", "--git-path", "MERGE_HEAD"])
    if not os.path.isabs(git_path):
        git_path = os.path.join(_repo_root() or os.getcwd(), git_path)
    return os.path.isfile(git_path)


def _unmerged_paths() -> tuple[str, ...]:
    """Paths still carrying merge conflicts (unmerged index entries)."""
    out = _run_git(["ls-files", "--unmerged"])
    paths = (line.split("\t", 1)[-1] for line in out.splitlines() if "\t" in line)
    return tuple(dict.fromkeys(paths))


def _blob_at(spec: str) -> str:
    """Object id of ``<rev>:<path>``, or ``""`` when the path is absent there."""
    try:
        return _run_git(["rev-parse", "-q", "--verify", spec])
    except RuntimeError:
        return ""


def _worktree_blob(path: str) -> str:
    """Object id the working-tree file would hash to, ``""`` when deleted."""
    full = os.path.join(_repo_root() or os.getcwd(), path)
    if not os.path.lexists(full):
        return ""
    try:
        return _run_git(["hash-object", "--", path])
    except RuntimeError:
        return ""


def _paths_matching_base(
    paths: Sequence[str], base_ref: str, *, rev: str = ""
) -> tuple[str, ...]:
    """The ``paths`` whose content equals ``base_ref``'s.

    ``rev`` names the side compared (``"HEAD"`` for committed content); empty
    compares the working tree. A path absent on both sides counts as equal,
    so a deletion the base made matches as well.
    """
    matching = []
    for path in paths:
        ours = _blob_at(f"{rev}:{path}") if rev else _worktree_blob(path)
        if ours == _blob_at(f"{base_ref}:{path}"):
            matching.append(path)
    return tuple(matching)


def _is_workflow_push_refusal(exc: Exception) -> bool:
    """Whether a push failed only because the token lacks the workflow scope."""
    text = str(exc).lower()
    return "workflow" in text and ("refusing to allow" in text or "permission" in text)


def _hold_back_base_workflows(
    branch: str, base_ref: str, paths: Sequence[str]
) -> None:
    """Rebuild the unpushed range so ``paths`` keep the remote branch's copy.

    Fallback for a token GitHub refuses to let push a merge that carries the
    base's workflow change. The unpushed commits are folded into one commit on
    top of the upstream; it stays a merge of ``base_ref`` when the branch had
    merged it, so the base is still recorded as integrated. The workflow files
    keep the upstream's copy in the commit and the base's copy in the working
    tree; the caller must then tell a human, because the PR diff now shows
    those paths reverted.
    """
    upstream = _run_git(["rev-parse", "--verify", f"{branch}@{{upstream}}"])
    head = _run_git(["rev-parse", "HEAD"])
    _run_git(["read-tree", head])
    for path in paths:
        listing = _run_git(["ls-tree", upstream, "--", path])
        if listing:
            meta, _, _name = listing.partition("\t")
            mode, _type, blob = meta.split()
            _run_git(["update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}"])
        else:
            _run_git(["update-index", "--force-remove", "--", path])
    tree = _run_git(["write-tree"])
    parents = ["-p", upstream]
    base_commit = _run_git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"])
    try:
        _run_git(["merge-base", "--is-ancestor", base_commit, head])
        merged = True
    except RuntimeError:
        merged = False
    if merged:
        try:
            _run_git(["merge-base", "--is-ancestor", base_commit, upstream])
        except RuntimeError:
            parents += ["-p", base_commit]
    message = (
        f"Merge {base_ref} into {branch}\n\n"
        "The push token cannot update workflow files, so these paths keep the "
        "branch's copy and need a human to bring them in line with the base:\n"
        + "".join(f"- {path}\n" for path in paths)
    )
    commit = _run_git(
        [*git_identity_args(), "commit-tree", tree, *parents, "-m", message]
    )
    _run_git(["reset", "--soft", commit])


def _held_back_note(branch: str, base: str, paths: Sequence[str]) -> str:
    """Comment body telling a human how to finish a held-back base merge."""
    listed = "\n".join(f"- `{path}`" for path in paths)
    joined = " ".join(paths)
    return (
        "**Workflow files from the base need a human.** Merging "
        f"`{base}` into this branch brought in workflow changes the agent "
        "token cannot push, so the branch kept its old copy and this PR's diff "
        f"shows them **reverted**:\n\n{listed}\n\n"
        "Restore them from the base with a workflow-scoped token before merging:\n\n"
        "```bash\n"
        f"git fetch origin && git checkout {branch}\n"
        f"git checkout origin/{base} -- {joined}\n"
        f'git commit -m "restore workflow files from {base}" && git push\n'
        "```"
    )


def _issue_title(*, transport: Optional[GitHubTransport] = None) -> str:
    """The triggering issue's title: ``ISSUE_TITLE``, else asked of GitHub."""
    title = os.environ.get("ISSUE_TITLE", "").strip()
    if title:
        return title
    number = _issue_number_from_env()
    if number is None:
        return ""
    try:
        out = _run_gh(
            ["issue", "view", str(number), "--json", "title", "--jq", ".title"],
            transport=transport,
        )
    except (RuntimeError, TimeoutExpired) as exc:
        logger.warning(f"ensure_pr: could not read the issue title: {exc}")
        return ""
    return out.strip().strip('"')


def _commit_message(issue_title: str = "", *, interrupted: bool = False) -> str:
    """The engine commit message: the issue it works on, not a WIP stamp."""
    number = _issue_number_from_env()
    ref = f"#{number}" if number else ""
    subject = issue_title or "commit remaining agent changes"
    head = f"{subject} ({ref})" if ref else subject
    if interrupted:
        return (
            f"{head}\n\nCheckpoint of an interrupted agent run: the agent hit its "
            "time budget, the next run resumes from this commit."
        )
    return (
        f"{head}\n\nChanges the agent left uncommitted, committed by the engine "
        "before it pushed the branch."
    )


def _resolve_base_ref(base: str, remote: str, *, timeout: int = DEFAULT_TIMEOUT) -> str:
    """Pick the ref ``base`` names in *this* checkout.

    The name returned by :func:`_default_base` (``"main"``) is not guaranteed
    to exist locally: a checkout may only carry the remote-tracking ref. A
    diff against an unknown ref fails, so resolve once and share the answer.
    The remote HEAD ref is the last resort, which makes the comparison
    independent of the base *name*.
    """
    for candidate in (f"{remote}/{base}", base, f"{remote}/HEAD"):
        try:
            _run_git(["rev-parse", "--verify", f"{candidate}^{{commit}}"], timeout=timeout)
        except RuntimeError:
            continue
        return candidate
    raise RuntimeError(f"cannot resolve base {base!r} to a git ref (tried "
                       f"{remote}/{base}, {base}, {remote}/HEAD)")


def _unpushed_commit_paths(compare_ref: str, branch: str) -> tuple[str, ...]:
    """Paths touched by commits the remote does not have yet.

    ``compare_ref`` must already be a resolvable ref (see
    :func:`_resolve_base_ref`). Raises when neither comparison can run — an
    uninspectable delta is not "nothing unpushed" (issue #1084), and reading
    it as such let a workflow path slip into the push that GitHub rejects.
    """
    try:
        out = _run_git(["diff", "--name-only", f"{branch}@{{u}}..HEAD"])
    except RuntimeError:
        out = _run_git([
            "diff", "--name-only", "--relative", "--no-renames", compare_ref, "HEAD"
        ])
    return tuple(line.strip() for line in out.splitlines() if line.strip())


def _reset_to_merge_base(publish_base: str) -> str:
    """Move HEAD back to the merge base of ``publish_base`` (soft).

    ``--mixed`` keeps the work in the working tree, so the subsequent
    ``_commit_pending_changes`` re-commits it without the workflow files.
    """
    base = _run_git(["merge-base", "HEAD", publish_base])
    _run_git(["reset", "--mixed", base])
    return base


def _prepare_publish(
    compare_ref: str, branch: str, publish_base: str, *, base_ref: str = ""
) -> PublishSplit:
    """Partition the delta so no agent-edited workflow path can reach the push.

    Dirty paths split directly. When the branch already has *committed*,
    unpushed workflow changes (the agent committed them before its own push
    was rejected) the publish commit is rebuilt from the merge base so those
    files stay out of the pushed history too.

    ``base_ref`` (the resolved ``origin/<base>``) exempts workflow paths whose
    content equals the base's — a base merge carrying the base's own workflow
    change. They are returned as ``base_workflow_paths``: committed with the
    merge, never patched, and they must not trigger the rebuild, which would
    discard the merge itself.
    """
    dirty = _dirty_paths()
    workflow_dirty, plain_dirty = split_paths(dirty)
    carried_dirty: tuple[str, ...] = ()
    if base_ref and workflow_dirty and _merge_in_progress():
        carried_dirty = _paths_matching_base(workflow_dirty, base_ref)
        workflow_dirty = tuple(p for p in workflow_dirty if p not in carried_dirty)

    republished = False
    committed = _unpushed_commit_paths(compare_ref, branch)
    # Unpushed commits may include workflow files staged *before* this call
    # (they are no longer in ``git status``). Rebuilding the publish commit
    # picks them up as dirty paths, so the delivery below still sees them.
    committed_workflow = [p for p in committed if is_workflow_path(p)]
    carried_committed: tuple[str, ...] = ()
    if base_ref and committed_workflow:
        carried_committed = _paths_matching_base(committed_workflow, base_ref, rev="HEAD")
        committed_workflow = [p for p in committed_workflow if p not in carried_committed]
    if committed_workflow:
        try:
            _reset_to_merge_base(publish_base)
            _unstage_workflow_paths(committed_workflow)
            republished = True
        except RuntimeError as exc:
            # Keep the workflow files out of the push regardless; the old
            # history is force-replaced by the push below.
            logger.warning(f"ensure_pr: could not rebuild the publish commit: {exc}")
            workflow_dirty = tuple(
                dict.fromkeys((*workflow_dirty, *committed_workflow))
            )
            return PublishSplit(
                workflow_paths=workflow_dirty,
                plain_paths=plain_dirty,
                republished=False,
            )
        workflow_dirty, plain_dirty = split_paths(_dirty_paths())

        # The rebuild reset past any merge: nothing is "carried" any more.
        carried_dirty = carried_committed = ()

    return PublishSplit(
        workflow_paths=workflow_dirty,
        plain_paths=plain_dirty,
        republished=republished,
        committed_plain_paths=tuple(
            p for p in committed if not is_workflow_path(p)
        ),
        base_workflow_paths=tuple(dict.fromkeys((*carried_dirty, *carried_committed))),
    )


# @stub-protected: signature defined by architect — do not modify
def _needs_push(split: PublishSplit) -> bool:
    """Whether the publish flow has anything to push to the remote.

    Committed-but-unpushed plain work (a clean tree with unpushed commits)
    counts: the publish flow must push the branch as-is and open the PR for
    it, not report "workflow patch delivered" for nothing (issue #1180).
    """
    return bool(
        split.plain_paths or split.committed_plain_paths or split.republished
    )


# @stub-protected: signature defined by architect — do not modify
def _base_already_in_branch(branch: str, base: str) -> bool:
    """True when ``origin/<base>`` is already an ancestor of ``branch``
    (``git merge-base --is-ancestor``): the publish-time merge is a no-op
    and must be skipped (the #1194 ancestry guard). An "is not an ancestor"
    answer (git exits 1) returns False so the sync is attempted; any other
    git failure (broken repo, unknown ref) is an infrastructure error and
    propagates — the caller refuses the publish instead of attempting a
    doomed fetch+merge.
    """
    try:
        _run_git(["merge-base", "--is-ancestor", f"origin/{base}", branch])
    except RuntimeError as exc:
        if " failed (1)" in str(exc):
            # Exit code 1 is git's "no, not an ancestor" answer.
            return False
        raise
    return True


# @stub-protected: signature defined by architect — do not modify
def _base_conflict_paths(branch: str, base: str) -> list[str]:
    """Read-only merge-tree check (issue #1242): return the conflicted paths
    a base merge would produce (empty list = clean). Kept local because a
    cross-boundary import of ``engine.lib.git`` from the agent-script runtime
    is unconfirmed. Never mutates the worktree.
    """
    # --write-tree performs the merge in memory (no index/worktree touch).
    # Exit code 1 means "conflicts found" — that answer carries the conflicted
    # entries on stdout, so capture it instead of letting _run_git raise.
    result = subprocess.run(
        ["git", "merge-tree", "--write-tree", f"origin/{base}", branch],
        capture_output=True,
        text=True,
        timeout=DEFAULT_TIMEOUT,
        cwd=_repo_root(),
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(
            f"git merge-tree --write-tree origin/{base} {branch} failed"
            f" ({result.returncode}): {result.stderr.strip()}"
        )
    return _parse_conflict_paths(result.stdout)


def _parse_conflict_paths(merge_tree_output: str) -> list[str]:
    """Extract conflicted paths from ``git merge-tree --write-tree`` output.

    Output format: first line is the merged OID; conflicted sections follow,
    each as ``<mode> <oid> <stage>\t<path>`` (stage 1/2/3) plus informational
    lines like ``Auto-merging <path>``. We keep only the tab-separated
    conflicted-entry paths, deduplicated, in first-seen order.
    """
    paths: list[str] = []
    for line in merge_tree_output.splitlines():
        if "\t" not in line:
            continue
        meta, path = line.split("\t", 1)
        parts = meta.split(" ")
        if len(parts) == 3 and parts[2] in {"1", "2", "3"}:
            if path not in paths:
                paths.append(path)
    return paths


def _report_base_conflict(
    branch: str,
    base: str,
    remote: str,
    *,
    pr_url: str,
    transport: Optional[GitHubTransport] = None,
) -> None:
    """Comment when the base has moved into a conflict (issue #1242).

    The work is already pushed, so this only informs: the next agent run's
    scaffold merges the base and hands over the conflicts. A failed check or
    comment is logged and never fails the publish. The base is fetched first,
    because the probe reads ``origin/<base>`` and the base may have moved since
    the scaffold ran.
    """
    try:
        _run_git(
            ["fetch", "--no-tags", remote, f"+refs/heads/{base}:refs/remotes/{remote}/{base}"]
        )
        conflicts = _base_conflict_paths(branch, base)
        if not conflicts:
            return
        listed = "\n".join(f"- `{path}`" for path in conflicts)
        _post_patch_comment(
            f"**Base conflict.** `{base}` has moved, and merging it into `{branch}` "
            f"would conflict in:\n\n{listed}\n\n"
            f"The branch was pushed as it is, without merging `{base}`. "
            "Run the agent again on this issue to resolve the conflict.",
            pr_url=pr_url,
            transport=transport,
        )
    except (RuntimeError, TimeoutExpired) as exc:
        logger.warning(f"ensure_pr: base-conflict check failed: {exc}")


def _push_branch(branch: str, remote: str, *, force: bool = False) -> None:
    args = ["push", remote, branch]
    try:
        upstream = _run_git(["rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}"])
    except RuntimeError:
        upstream = ""
    if not upstream:
        args += ["--set-upstream"]
    if force and upstream:
        # Only used after the publish commit was rebuilt from the merge base:
        # the commits that carried the workflow files must not survive on the
        # remote, or the next fetch would put them back in the way (issue #1080).
        args.append("--force-with-lease")
    _run_git(args)


def _find_pr_for_branch(
    branch: str,
    *,
    transport: Optional[GitHubTransport] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Optional[str]:
    """Return the URL of an open PR for the branch, or None."""
    out = _run_gh(
        ["pr", "list", "--head", branch, "--json", "url", "--jq", ".[0].url"],
        transport=transport,
        timeout=timeout,
    )
    url = out.strip().strip('"')
    return url or None


def _is_ancestor(ancestor: str, descendant: str, *, timeout: int = DEFAULT_TIMEOUT) -> bool:
    """``git merge-base --is-ancestor``; works on the grafted tips of a shallow CI clone."""
    try:
        _run_git(["merge-base", "--is-ancestor", ancestor, descendant], timeout=timeout)
    except RuntimeError as exc:
        if " failed (1)" in str(exc):
            return False
        raise
    return True


_NOT_AHEAD = "no commits ahead of base"


def _publish_gap(
    branch: str,
    patch_base: str,
    remote: str,
    *,
    pushed: bool,
    transport: Optional[GitHubTransport] = None,
    head: str = "HEAD",
    timeout: int = DEFAULT_TIMEOUT,
) -> Optional[str]:
    """Decide whether ``branch`` needs a PR: None when it does, else the reason it does not.

    Judged from the commits and the tree, not from whether anything is left to
    push: an agent may have pushed the branch itself. ``head`` is the ref whose
    commits are judged. Raises ``RuntimeError`` when a check cannot run; that is
    never read as "nothing to publish".
    """
    if _is_ancestor(head, patch_base, timeout=timeout):
        return _NOT_AHEAD
    # A squash-merged branch keeps its commits "ahead" by count, but its tree
    # is then the base's tree: the content is already in the base.
    if not _run_git(["diff", "--name-only", patch_base, head], timeout=timeout):
        return f"its content is already in {patch_base}"
    if not pushed and not _run_git(
        ["ls-remote", "--heads", remote, branch], timeout=timeout
    ):
        return f"branch {branch!r} is not on {remote}"
    return None


def unpublished_branch_note(
    branch: str,
    *,
    remote: str = "origin",
    base: str = "",
    head: str = "HEAD",
    timeout: int = DEFAULT_TIMEOUT,
) -> str:
    """A notice line when ``branch`` is on ``remote`` with commits ahead of base and no open PR.

    ``base`` is the caller's resolved base branch; empty asks the process env.
    Returns ``""`` when there is nothing to say. Best-effort: a failed or slow
    check (one attempt, bounded by ``timeout``) is logged and reads as nothing
    to say, since it must not mask the run's notice.
    """
    try:
        base = base or _default_base()
        patch_base = _resolve_base_ref(base, remote, timeout=timeout)
        if _find_pr_for_branch(
            branch, transport=GitHubTransport(max_attempts=1), timeout=timeout
        ) or _publish_gap(
            branch, patch_base, remote, pushed=False, head=head, timeout=timeout
        ):
            return ""
    except Exception as exc:  # noqa: BLE001 - the notice is best-effort
        logger.warning(f"ensure_pr: could not check the PR for '{branch}': {exc}")
        return ""
    return (
        f"Branch `{branch}` has commits not in `{base}` and no open PR. "
        f"Open it with `gh pr create --head {branch} --base {base}`."
    )


def _dirty_paths() -> tuple[str, ...]:
    """Working-tree paths git reports, minus the engine-owned ones."""
    paths = []
    for path, _code in _status_entries():
        if not path or path in ENGINE_OWNED_PATHS or path.startswith(ENGINE_EXCLUDED_PREFIXES):
            continue
        paths.append(path)
    return tuple(paths)


# Closing keywords GitHub honours for auto-linking (Closes/Fixes/Resolves,
# optionally colon-separated), case-insensitive.
_CLOSING_RE = re.compile(r"\b(?:Closes|Fixes|Resolves):?\s+#\d+\b", re.IGNORECASE)


def _pr_number_from_url(pr_url: str) -> Optional[str]:
    """Parse the trailing ``/pull/<digits>`` from a gh PR URL.

    Returns the number as a string, or ``None`` when unparseable.
    """
    match = re.search(r"/pull/(\d+)\s*$", pr_url)
    return match.group(1) if match else None


def _fetch_pr_body(
    repo: str, pr_number: str, *, transport: Optional[GitHubTransport] = None
) -> str:
    """Return the PR body via ``gh pr view``; ``""`` on failure."""
    try:
        return _run_gh(
            ["pr", "view", pr_number, "--repo", repo, "--json", "body",
             "--jq", ".body"],
            transport=transport,
        )
    except (RuntimeError, TimeoutExpired) as exc:
        logger.warning(f"ensure_pr: could not fetch body of PR #{pr_number}: {exc}")
        return ""


def _closing_ref(issue_number: int, pr_repo: str, issue_repo: str) -> str:
    """``Closes #N`` for an issue in the PR's repo, ``Closes owner/repo#N``
    when the issue lives elsewhere."""
    if issue_repo and issue_repo != pr_repo:
        return f"Closes {issue_repo}#{issue_number}"
    return f"Closes #{issue_number}"


def _append_closes_line(
    body: str, issue_number: int, *, pr_repo: str = "", issue_repo: str = ""
) -> str:
    """Append ``Closes #<issue_number>`` unless a closing reference already
    exists; never removes existing content."""
    if _CLOSING_RE.search(body):
        return body
    link = _closing_ref(issue_number, pr_repo, issue_repo)
    if body and not body.endswith("\n"):
        body += "\n"
    return f"{body}\n{link}" if body else link


def ensure_issue_link(
    pr_url: str,
    issue_number: Optional[int],
    *,
    repo: str = "",
    issue_repo: str = "",
    transport: Optional[GitHubTransport] = None,
) -> bool:
    """Idempotently ensure the PR body carries a closing reference to the issue.

    No-op (returns False) without an issue number or a parseable PR URL;
    patches the body via ``gh pr edit`` when the link is missing and never
    raises — linking must not fail the PR step. Returns True iff the closing
    reference is present afterwards.
    """
    if not issue_number or not pr_url:
        return False
    pr_number = _pr_number_from_url(pr_url)
    if not pr_number:
        return False
    try:
        body = _fetch_pr_body(repo, pr_number, transport=transport)
        if not body:
            return False
        if _CLOSING_RE.search(body):
            return True
        new_body = _append_closes_line(
            body, issue_number, pr_repo=repo, issue_repo=issue_repo
        )
        _run_gh(
            ["pr", "edit", pr_number, "--repo", repo, "--body", new_body],
            transport=transport,
            mutative=True,
        )
        return True
    except (RuntimeError, TimeoutExpired) as exc:
        # Linking must never fail the PR step.
        logger.warning(f"ensure_pr: could not link PR #{pr_number} to issue: {exc}")
        return False


def _open_pr(
    repo: str,
    head: str,
    base: str,
    title: str,
    issue_number: Optional[int],
    *,
    interrupted: bool = False,
    patch_path: str = "",
    unlanded_note: str = "",
    patch_note: str = "",
    issue_repo: str = "",
    transport: Optional[GitHubTransport] = None,
) -> str:
    if interrupted:
        body_lines = [
            "_Opened by the nebuko engine after an interrupted agent run: the "
            "agent hit its time budget, so this branch holds checkpointed work "
            "and a follow-up run picks up from here._",
        ]
    else:
        body_lines = ["_Opened by the nebuko engine for the agent's work._"]
    if patch_path:
        body_lines += [
            "",
            "**Workflow change needs a human.** The agent token cannot push "
            "`.github/workflows/*`, so that change is committed here as "
            f"`{patch_path}`. Fetch this branch and run `git apply {patch_path}`, "
            "then commit the result with a token that has the `workflow` scope.",
        ]
    if unlanded_note:
        body_lines += ["", unlanded_note]
    if patch_note:
        body_lines += ["", patch_note]
    if issue_number:
        body_lines.append("")
        body_lines.append(_closing_ref(issue_number, repo, issue_repo))
    args = [
        "pr",
        "create",
        "--repo",
        repo,
        "--head",
        head,
        "--base",
        base,
        "--title",
        title,
        "--body",
        "\n".join(body_lines),
    ]
    # The issue is linked via the "Closes #N" reference in the body above
    # (gh pr create has no dedicated --issue flag).
    url = _run_gh(args, mutative=True, transport=transport).strip()
    if not url:
        # A dropped content-creation write can exit 0 with an empty body; treat
        # it as a failure so the PR is never silently lost (issue #805).
        raise RuntimeError("gh pr create returned no PR URL (write may have been dropped)")
    return url


def _issue_number_from_env() -> Optional[int]:
    """TARGET_NUMBER is the triggering issue number, or 0 when absent."""
    raw = os.environ.get("TARGET_NUMBER", "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        return None
    return value if value > 0 else None


def _default_base(*, transport: Optional[GitHubTransport] = None) -> str:
    """Resolve the PR base branch for the current repository.

    GITHUB_BASE_REF is only set on pull_request triggers; on the
    issues/issue_comment/workflow_call triggers this repo uses it is empty,
    so the repository's default branch must be queried explicitly. ``gh``
    resolves the target repo from the ambient git context (remote origin /
    GITHUB_REPOSITORY), so no URL parsing is needed.
    """
    base = (
        os.environ.get("NEBUKO_BASE_BRANCH", "").strip()
        or os.environ.get("GITHUB_BASE_REF", "").strip()
    )
    if base:
        return base
    try:
        out = _run_gh(
            ["api", "repos/{owner}/{repo}", "--jq", ".default_branch"],
            transport=transport,
        ).strip().strip('"')
        if out:
            return out
    except (RuntimeError, TimeoutExpired):
        # A failing/timing-out network query must degrade to a logged
        # fallback ("main"), never escalate into the whole ensure_pr result.
        logger.warning("_default_base: gh api failed, using 'main'")
    return "main"


@dataclass(frozen=True)
class _PatchDelivery:
    """Where the workflow patch ended up (``comment_url``/``artifact`` empty
    when undelivered; ``diff`` is the patch text itself)."""

    comment_url: str = ""
    artifact: str = ""
    diff: str = ""
    # ``True`` when the comment carries the diff text itself (not just a link
    # to the run artifact, which does not outlive the runner).
    inline: bool = False
    # One line naming the anchor and applicability, and the apply instruction.
    status: str = ""
    instruction: str = ""
    anchor: Optional[PatchAnchor] = None
    applicability: Optional[PatchApplicability] = None


@dataclass(frozen=True)
class _RenderedPatch:
    diff: str
    comment: PatchComment
    status: str
    instruction: str
    anchor: PatchAnchor
    applicability: PatchApplicability


def _resolve_patch_anchor(session_base: str, patch_base: str) -> PatchAnchor:
    """The commit the workflow patch diffs from, most faithful first.

    The session base (``head_before``) is the file as the agent found it. When
    it is empty or does not resolve, the merge-base of the branch and the base
    is used. ``patch_base`` is the last resort: it is unverified, because
    upstream changes made since the branch point then show up reversed.
    """
    if session_base.strip():
        try:
            sha = _run_git(
                ["rev-parse", "--verify", "--quiet", f"{session_base.strip()}^{{commit}}"]
            ).strip()
        except RuntimeError:
            sha = ""
        if sha:
            return PatchAnchor(ref=sha, kind="session")
    try:
        sha = _run_git(["merge-base", "HEAD", patch_base]).strip()
    except RuntimeError:
        sha = ""
    if sha:
        return PatchAnchor(ref=sha, kind="merge-base")
    return PatchAnchor(ref=patch_base, kind="origin")


def _post_patch_comment(
    body: str,
    *,
    pr_url: str,
    transport: Optional[GitHubTransport] = None,
) -> str:
    """Post the patch comment on the PR, else on the originating issue.

    Returns the comment URL, or ``""`` when there is no target (a
    workflow-only change with no PR and no ``TARGET_NUMBER``) or GitHub
    refuses the write. The caller must then keep the tree dirty rather than
    discard the only copy of the work.
    """
    repo = resolve_repo(os.environ, None).strip()
    if not repo:
        logger.warning("ensure_pr: REPO_NAME/GITHUB_REPOSITORY unset — cannot post the patch")
        return ""
    target: Optional[int] = None
    if pr_url:
        tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
        if tail.isdigit():
            target = int(tail)
    if target is None:
        target = _issue_number_from_env()
    if target is None:
        logger.warning(
            "ensure_pr: no PR and no TARGET_NUMBER — patch left as an artifact only"
        )
        return ""
    out = _run_gh(
        [
            "api",
            f"/repos/{repo}/issues/{target}/comments",
            "--input",
            "-",
            "--jq",
            ".html_url",
        ],
        mutative=True,
        transport=transport,
        input_data=json.dumps({"body": ensure_bot_marker(body)}),
    )
    return out.strip().strip('"')


def _render_patch(
    workflow_paths: Sequence[str],
    patch_base: str,
    base_name: str,
    session_base: str = "",
) -> Optional[_RenderedPatch]:
    """Build the diff against the anchor, check it against the base, render it."""
    anchor = _resolve_patch_anchor(session_base, patch_base)
    diff = build_patch(
        base_ref=anchor.ref, workflow_paths=workflow_paths, run_git=_run_git
    )
    if not diff.strip():
        # Delivery alias: identical content on both sides, nothing to apply.
        return None
    # A non-empty diff against the anchor means the anchor does not carry the
    # change yet. (Probing the working tree instead would always answer
    # "already applied": the change is still there until it is reverted.)
    applicability = check_applies(base_ref=patch_base, diff=diff, run_git=_run_git)
    comment = render_patch_comment(
        diff=diff,
        workflow_paths=workflow_paths,
        base_name=base_name,
        anchor=anchor,
        applicability=applicability,
    )
    status = patch_status_line(
        base_name=base_name, anchor=anchor, applicability=applicability
    )
    instruction, _ = patch_instruction(
        base_name=base_name, anchor=anchor, applicability=applicability
    )
    return _RenderedPatch(
        diff=diff,
        comment=comment,
        status=status,
        instruction=instruction,
        anchor=anchor,
        applicability=applicability,
    )


def _deliver_workflow_patch(
    *,
    patch_base: str,
    base_name: str,
    workflow_paths: Sequence[str],
    transport: Optional[GitHubTransport] = None,
    session_base: str = "",
) -> _PatchDelivery:
    """Build, comment and stage the workflow patch.

    Raises on any failure: an undelivered patch must abort the flow before the
    workflow files are discarded (issue #1080 — silent loss is the one outcome
    that is not allowed).
    """
    rendered = _render_patch(workflow_paths, patch_base, base_name, session_base)
    if rendered is None:
        return _PatchDelivery()
    comment_url = _post_patch_comment(
        rendered.comment.body, pr_url="", transport=transport
    )
    artifact = stage_patch_artifact(rendered.diff)
    return _PatchDelivery(
        comment_url=comment_url,
        artifact=artifact,
        diff=rendered.diff,
        inline=bool(comment_url) and not rendered.comment.oversized,
        status=rendered.status,
        instruction=rendered.instruction,
        anchor=rendered.anchor,
        applicability=rendered.applicability,
    )


def _stage_patch_commit_file(diff: str) -> str:
    """Write the patch into the checkout for the push commit.

    The patch is delivered as a comment/artifact for a human to apply, but the
    work must also survive in the repository itself (the runner is ephemeral):
    the diff file is committed under ``nebuko-task-logs/`` and pushed with the
    branch. The file is only written here; ``_commit_pending_changes`` adds it
    with ``-f`` because the repository may gitignore the logs directory.
    Returns the repo-relative path, or ``""`` when writing failed — the caller
    then delivers the diff in a comment (see ``_post_unlanded_patch``).
    """
    relative = os.path.join(PATCH_ARTIFACT_DIR, PATCH_FILENAME)
    try:
        root = _run_git(["rev-parse", "--show-toplevel"])
        if not os.path.isdir(root):
            # Mocked git seam (tests): there is no real checkout to stage into.
            return ""
        os.makedirs(os.path.join(root, PATCH_ARTIFACT_DIR), exist_ok=True)
        with open(
            os.path.join(root, relative), "w", encoding="utf-8"
        ) as handle:
            handle.write(diff if diff.endswith("\n") else diff + "\n")
        return relative
    except (OSError, RuntimeError) as exc:
        logger.warning(f"ensure_pr: could not stage the patch file: {exc}")
        return ""


def _post_unlanded_patch(
    diff: str,
    workflow_paths: Sequence[str],
    base_name: str,
    *,
    anchor: Optional[PatchAnchor] = None,
    applicability: Optional[PatchApplicability] = None,
    transport: Optional[GitHubTransport] = None,
) -> str:
    """Post the patch text on the issue when it could not be committed.

    Raises when GitHub refuses the comment: a workflow change that survives
    nowhere must fail the run, not report ok.
    """
    body = render_unlanded_patch_comment(
        diff=diff,
        workflow_paths=workflow_paths,
        base_name=base_name,
        anchor=anchor,
        applicability=applicability,
    )
    url = _post_patch_comment(body, pr_url="", transport=transport)
    if not url:
        raise RuntimeError(
            "workflow patch could not be committed or posted for "
            f"{list(workflow_paths)} — refusing to discard the change"
        )
    return url


def _unlanded_note(
    workflow_paths: Sequence[str], comment_url: str, instruction: str
) -> str:
    """PR-body note for a workflow change that is only in ``comment_url``."""
    listed = ", ".join(f"`{path}`" for path in workflow_paths)
    return (
        "**Workflow change NOT committed — a human must apply it.** The patch "
        "could not be committed to this branch, so "
        f"{listed} is missing here. The patch text is in {comment_url}: save it "
        f"as `{PATCH_FILENAME}`. {instruction} Then commit with a token that has "
        "the `workflow` scope."
    )


def _patch_note(delivery: "_PatchDelivery") -> str:
    """PR-body note stating the anchor, applicability and apply instruction.

    Its first line is the status line, so a reader sees the anchor first.
    """
    if not delivery.status:
        return ""
    return f"{delivery.status}\n\n{delivery.instruction}"


def _ensure_pr_impl(
    dry_run: bool,
    issue_title: str = "",
    interrupted: bool = False,
    issue_number: Optional[int] = None,
    repo: str = "",
    issue_repo: str = "",
    session_base: str = "",
) -> EnsurePrResult:
    """The real ``ensure_pr`` body (wrapped by the public entry point)."""
    # One transport for the whole flow so the PR lookup, the PR creation and
    # the patch comment share a single pacing/budget state (issue #805).
    transport = GitHubTransport()
    remote = _default_remote()
    if remote is None:
        logger.info("ensure_pr: no git remote configured — skipping")
        return EnsurePrResult(skipped=True, message="no git remote")

    branch = _current_branch()
    if branch in ("HEAD", ""):
        logger.info("ensure_pr: detached HEAD — skipping")
        return EnsurePrResult(skipped=True, message="detached HEAD")

    # The scaffold leaves a conflicted merge for the agent to resolve; markers
    # it did not resolve must never be committed and pushed.
    unmerged = _unmerged_paths()
    if unmerged:
        raise RuntimeError(
            "unresolved merge conflicts, refusing to publish: " + ", ".join(unmerged)
        )

    # ``patch_base`` is the diff anchor (must be a resolvable ref: a checkout
    # may only carry ``origin/main``); ``compare_ref`` is the
    # branch-comparison anchor.
    base = _default_base(transport=transport)
    if branch == base:
        # Publishing the base would push the session's work straight to it
        # (or fail on branch protection with an opaque error): the session
        # must be on its scaffolded branch (issue #1268).
        return EnsurePrResult(
            error=True,
            message=(
                f"error: refusing to publish from the base branch {base!r}: "
                "the session is not on its feature branch"
            ),
        )
    patch_base = _resolve_base_ref(base, remote)
    try:
        compare_ref = _run_git(["rev-parse", "--abbrev-ref", "@{u}"]).strip() or patch_base
    except RuntimeError:
        compare_ref = patch_base
    # A rebuild only rewrites what the remote does not have yet: pushed
    # commits can never carry a workflow file (GitHub rejected those pushes),
    # so resetting past the upstream would only discard published history.
    publish_base = compare_ref

    split = _prepare_publish(compare_ref, branch, publish_base, base_ref=patch_base)

    if dry_run:
        logger.info(
            f"[DRY RUN] ensure_pr: would commit {list(split.plain_paths)} and push "
            f"'{branch}' to {remote}"
        )
        if split.workflow_paths:
            logger.info(
                "[DRY RUN] ensure_pr: would deliver a patch for "
                f"{list(split.workflow_paths)}"
            )
        return EnsurePrResult(
            commit_hash=_run_git(["rev-parse", "HEAD"]),
            message="[dry run] would open PR",
            patch_paths=split.workflow_paths,
        )

    delivery = _PatchDelivery()
    if split.workflow_paths:
        delivery = _deliver_workflow_patch(
            patch_base=patch_base,
            base_name=base,
            workflow_paths=split.workflow_paths,
            transport=transport,
            session_base=session_base,
        )
        if not delivery.comment_url and not delivery.artifact:
            raise RuntimeError(
                "workflow patch could not be delivered (no comment target?) — "
                "refusing to discard .github/workflows changes"
            )
        # Degraded delivery: the patch is committed on the branch so a human
        # fetches it and applies it with a workflow-scoped token (never the
        # workflow files themselves — those are reverted below).
        patch_commit_path = _stage_patch_commit_file(delivery.diff)
        # A workflow file the agent staged (or ``build_patch``'s
        # intent-to-add) would otherwise ride along in the commit below.
        _unstage_workflow_paths(split.workflow_paths)
    else:
        patch_commit_path = ""

    if not issue_title:
        issue_title = _issue_title(transport=transport)
    commit_paths = list(split.plain_paths)
    # The base's own workflow changes conclude the merge with everything else.
    commit_paths.extend(split.base_workflow_paths)
    commit_hash = ""
    # An ignored patch file is not in ``git status``, so it asks for a commit too.
    unlanded_url = ""
    if patch_commit_path or _has_uncommitted_changes() or _merge_in_progress():
        commit_message = _commit_message(issue_title, interrupted=interrupted)
        try:
            commit_hash = _commit_pending_changes(
                commit_paths,
                commit_message,
                force_paths=(patch_commit_path,) if patch_commit_path else (),
            )
        except RuntimeError as exc:
            if not patch_commit_path:
                raise
            # The dev's work must survive a refused patch: commit the rest now
            # and carry the patch text in a comment instead (see below).
            logger.warning(f"ensure_pr: could not commit the workflow patch: {exc}")
            _unstage_workflow_paths([patch_commit_path])
            patch_commit_path = ""
            commit_hash = _commit_pending_changes(commit_paths, commit_message)
        if commit_hash:
            logger.info(f"ensure_pr: committed pending changes at {commit_hash[:12]}")
    if split.workflow_paths and not patch_commit_path:
        # The patch is not on the branch, so a human needs its text. The delivery
        # comment already carries it when it fits; otherwise post it here. Raises
        # when the text cannot reach the issue either.
        unlanded_url = (
            delivery.comment_url
            if delivery.inline
            else _post_unlanded_patch(
                delivery.diff,
                split.workflow_paths,
                base,
                anchor=delivery.anchor,
                applicability=delivery.applicability,
                transport=transport,
            )
        )

    # Committed-only plain work is published by pushing the existing commit
    # and opening the PR (issue #1180); a committed workflow patch is
    # published the same way, so a human can fetch the branch and apply it.
    no_push = not (_needs_push(split) or patch_commit_path)
    # Initialised before the first fallible block so a no-push run never
    # reads it unbound below (issue: engine cannot create PR).
    pushed = False
    held_back: tuple[str, ...] = ()

    if not no_push:
        # Conflict-only flow (issue #1242): the publish pushes plainly and
        # never merges the base; the scaffold owns the conflict merge.
        try:
            _push_branch(branch, remote, force=split.republished)
        except RuntimeError as exc:
            if not (split.base_workflow_paths and _is_workflow_push_refusal(exc)):
                raise
            # The token may not push even the base's own workflow change:
            # keep the branch's copy, push, and say so loudly on the PR.
            logger.warning(
                "ensure_pr: push refused for the base's workflow files "
                f"{list(split.base_workflow_paths)}; holding them back: {exc}"
            )
            _hold_back_base_workflows(branch, patch_base, split.base_workflow_paths)
            held_back = split.base_workflow_paths
            _push_branch(branch, remote, force=split.republished)
        pushed = True
        logger.info(f"ensure_pr: pushed branch '{branch}' to {remote}")

    commit_hash = commit_hash or _run_git(["rev-parse", "HEAD"])

    existing = _find_pr_for_branch(branch, transport=transport)
    pr_url = existing or ""
    # Whether a PR is needed is decided apart from the push: a branch the agent
    # already pushed, with commits ahead of base, still gets its PR.
    gap: Optional[str] = None
    inspect_error = ""
    if not pr_url:
        try:
            gap = _publish_gap(
                branch, patch_base, remote, pushed=pushed, transport=transport
            )
        except RuntimeError as exc:
            inspect_error = str(exc)
            logger.warning(
                f"ensure_pr: could not check whether '{branch}' needs a PR: {exc}"
            )
    open_pr = not pr_url and not inspect_error and gap is None
    # The engine's own issue number and repo win; the env is the fallback.
    # Resolved lazily: paths that never link (no PR and nothing to open) must
    # not fail on a missing remote.
    issue_number = issue_number or _issue_number_from_env()
    if not repo and (pr_url or open_pr):
        repo = _run_git(["remote", "get-url", remote])
    if open_pr:
        title = pr_title(issue_number, issue_title) or branch
        # The PR goes to the target repo, not the checkout's remote (a dispatch
        # session's checkout may point at the per-user repo, issue #1432).
        pr_url = _open_pr(
            resolve_repo(os.environ, None).strip(),
            branch,
            base,
            title,
            issue_number,
            interrupted=interrupted,
            patch_path=patch_commit_path,
            unlanded_note=(
                _unlanded_note(split.workflow_paths, unlanded_url, delivery.instruction)
                if unlanded_url
                else ""
            ),
            patch_note=_patch_note(delivery) if not unlanded_url else "",
            issue_repo=issue_repo,
            transport=transport,
        )
        logger.info(f"ensure_pr: opened PR {pr_url}")
        if issue_number:
            logger.info(f"ensure_pr: PR links the target issue via 'Closes #{issue_number}'")
    elif existing:
        logger.info(f"ensure_pr: PR already exists for '{branch}': {existing}")

    if pr_url:
        ensure_issue_link(
            pr_url, issue_number, repo=repo, issue_repo=issue_repo, transport=transport
        )

    if pushed:
        _report_base_conflict(
            branch, base, remote, pr_url=pr_url, transport=transport
        )

    if held_back:
        try:
            _post_patch_comment(
                _held_back_note(branch, base, held_back),
                pr_url=pr_url,
                transport=transport,
            )
        except (RuntimeError, TimeoutExpired) as exc:
            logger.warning(f"ensure_pr: held-back workflow note not posted: {exc}")

    if split.workflow_paths:
        # Posted before the PR existed, so re-target the patch comment at the
        # PR when one was opened; the issue comment already carries it, so a
        # failed re-post is logged and otherwise ignored.
        if delivery.comment_url and pr_url and not delivery.comment_url.startswith(
            pr_url
        ):
            try:
                rendered = _render_patch(
                    split.workflow_paths, patch_base, base, session_base
                )
                comment_url = _post_patch_comment(
                    rendered.comment.body if rendered else "",
                    pr_url=pr_url,
                    transport=transport,
                )
                if comment_url:
                    delivery = replace(delivery, comment_url=comment_url)
            except (RuntimeError, TimeoutExpired) as exc:
                logger.warning(f"ensure_pr: PR patch re-post failed: {exc}")
        revert_workflow_changes(
            base_ref=patch_base, workflow_paths=split.workflow_paths, run_git=_run_git
        )
        logger.info(
            "ensure_pr: delivered the workflow patch for "
            f"{list(split.workflow_paths)} (comment={delivery.comment_url or 'none'}, "
            f"artifact={delivery.artifact or 'none'})"
        )


    if inspect_error:
        message = (
            f"error: could not check whether branch {branch!r} needs a PR, "
            f"so none was opened: {inspect_error}"
        )
    elif pr_url:
        message = "PR opened: " + pr_url
    elif delivery.comment_url or delivery.artifact:
        message = "workflow patch delivered"
    else:
        # Honest terminal state (issue #1180): "workflow patch delivered" here
        # masqueraded as a delivery when nothing was published at all.
        message = "nothing to publish: no plain delta and no PR opened"
        if gap and gap != _NOT_AHEAD:
            message += f" ({gap})"
    if split.workflow_paths and delivery.status:
        message += " — " + delivery.status
    if unlanded_url:
        message += (
            " — WARNING: the workflow change was NOT committed; a human must apply "
            f"the patch from {unlanded_url} for {list(split.workflow_paths)}"
        )
    return EnsurePrResult(
        commit_hash=commit_hash,
        pushed=pushed,
        pr_url=pr_url,
        error=bool(inspect_error),
        message=message,
        patch_comment_url=delivery.comment_url,
        patch_paths=split.workflow_paths,
        patch_artifact=delivery.artifact,
    )


def pr_title(issue_number: Optional[int], issue_title: str) -> str:
    """The PR title: ``<issue title> (#N)``; ``""`` without a title."""
    title = issue_title.strip()
    if not title:
        return ""
    return f"{title} (#{issue_number})" if issue_number else title


def ensure_pr(
    dry_run: bool = False,
    *,
    issue_title: str = "",
    interrupted: bool = False,
    issue_number: Optional[int] = None,
    repo: str = "",
    issue_repo: str = "",
    session_base: str = "",
) -> EnsurePrResult:
    """Commit/push/open a PR for the current branch — idempotent.

    Never raises: any failure is logged and reported in the returned
    :class:`EnsurePrResult` so the caller (``PrFinalizer``) degrades gracefully.

    ``.github/workflows/*`` paths are never staged, committed or pushed: the
    agent token has no ``workflow`` scope, so GitHub rejects such a push
    outright and the fallback used to fail with it (issue #1080). Those paths
    are delivered as a ``git apply``-able patch instead — as a comment on the
    PR, or on the originating issue when the change is workflow-only.
    ``GITHUB_REPOSITORY`` missing makes the patch undeliverable and is
    reported as an error rather than losing the work.

    Args:
        dry_run: If True, log intended actions without mutating git state.
        issue_title: Title of the issue the branch works on, used for the
            commit message and the PR title. Looked up on GitHub when empty.
        interrupted: True when the agent run was cut short (graceful
            timeout); only the commit message and PR body change.
        issue_number: The triggering issue number, from the engine's trigger.
            Falls back to ``TARGET_NUMBER`` when omitted.
        repo: ``owner/name`` the PR is opened in. Falls back to the git remote.
        issue_repo: ``owner/name`` the issue lives in; ``Closes owner/repo#N``
            is written when it differs from ``repo``.
        session_base: The commit the agent's step started from (``head_before``).
            The workflow patch is diffed from it, so upstream changes made since
            then are not reversed in the patch. Empty falls back to the merge-base.

    Returns:
        EnsurePrResult describing what happened.
    """
    try:
        return _ensure_pr_impl(
            dry_run,
            issue_title,
            interrupted,
            issue_number=issue_number,
            repo=repo,
            issue_repo=issue_repo,
            session_base=session_base,
        )
    except Exception as e:
        detail = format_failure_detail(e)
        logger.exception("ensure_pr failed: %s", detail)
        return EnsurePrResult(error=True, message=f"error: {detail}")


def format_failure_detail(exc: BaseException) -> str:
    """``<ExcType>: <message>``, never empty (issue #1268).

    A bare ``str(exc)`` is empty for an exception raised without a message,
    which left the run log with an undiagnosable ``ensure_pr failed: ``.
    """
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__

