"""Publish an epic's documents to its never-merged docs branch, and close its draft PR (#1616).

``run`` commits ``.nebuko/epics/<n>/`` to ``epic/<n>-<slug>`` through a temporary worktree,
so the run's own checkout keeps its HEAD. It opens one draft PR into the default branch and
prints the branch, the PR number and the commit the links pin. ``close`` closes that PR and
never merges it: the engine never merges the docs PR or deletes its branch.

Usage: ``python -m nebuko.engine.lib.epic.publish_docs run|close [--epic N] [--repo owner/repo]``.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Optional

from nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr import (
    _commit_pending_changes,
    _default_base,
    _find_pr_for_branch,
    _pr_number_from_url,
    _push_branch,
    _repo_root,
    _run_gh,
    _run_git,
)
from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.architecture_doc import ARCHITECTURE_FILE
from nebuko.engine.lib.epic.artifacts import (
    EPICS_DIR,
    EpicArtifacts,
    EpicDocLinks,
    PublishedDocs,
    epic_branch_name,
)
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.epic.target import add_target_args, resolve_target
from nebuko.engine.lib.github_client import get_issue


@contextmanager
def _pinned_root(path: Path) -> Iterator[None]:
    """Point git and gh at ``path`` (``GFA_REPO_ROOT``) for the block, then restore the old value."""
    previous = os.environ.get("GFA_REPO_ROOT")
    os.environ["GFA_REPO_ROOT"] = str(path)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("GFA_REPO_ROOT", None)
        else:
            os.environ["GFA_REPO_ROOT"] = previous


def _remote_has_branch(remote: str, branch: str) -> bool:
    return bool(_run_git(["ls-remote", "--heads", remote, branch]))


def _pr_text(number: int) -> tuple[str, str]:
    title = f"Epic docs for #{number}, do not merge until the epic is complete"
    body = (
        f"Epic documents for #{number}: the architecture, the interface contract and the task files.\n\n"
        "Do not merge until the epic is complete. Then either merge it after refactoring the docs "
        "into project documentation, or close it. The branch keeps the epic's documents on its own, "
        "so the links in the epic issue keep working."
    )
    return title, body


def _docs_pr(repo: str, branch: str, base: str, number: int, *, transport: Any = None) -> int:
    """The open PR of the docs branch, or a new draft PR into ``base`` when there is none."""
    url = _find_pr_for_branch(branch, transport=transport)
    if url is None:
        title, body = _pr_text(number)
        out = _run_gh(
            [
                "pr", "create", "--draft", "--repo", repo, "--base", base, "--head", branch,
                "--title", title, "--body", body,
            ],
            mutative=True,
            transport=transport,
        )
        lines = out.splitlines()
        url = lines[-1] if lines else ""
    pr = _pr_number_from_url(url)
    if pr is None:
        raise RuntimeError(f"could not read the docs PR number from {url!r}")
    return int(pr)


def _mirror(source: Path, target: Path) -> None:
    """Make ``target`` an exact copy of ``source``, so files deleted locally are deleted too."""
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)


def run(
    repo: str,
    number: int,
    *,
    slug: str = "docs",
    root: Optional[Path] = None,
    remote: str = "origin",
    transport: Any = None,
) -> PublishedDocs:
    """Publish ``<root>/.nebuko/epics/<number>/`` to the docs branch. Safe to re-run.

    A re-run adds a commit on the existing branch only when the documents changed, and reuses
    the open PR. Raises :class:`LookupError` when the epic folder does not exist.
    """
    checkout = Path(root) if root is not None else Path(_repo_root() or os.getcwd())
    scope = EpicArtifacts(checkout, number).scope
    if not scope.is_dir():
        raise LookupError(f"no epic folder at {scope}; write the epic documents first")
    branch = epic_branch_name(number, slug)
    folder = PurePosixPath(*EPICS_DIR, str(number)).as_posix()

    with _pinned_root(checkout):
        base = _default_base(transport=transport)
        _run_git(["fetch", "--quiet", remote, f"+refs/heads/{base}:refs/remotes/{remote}/{base}"])
        start = f"refs/remotes/{remote}/{base}"
        if _remote_has_branch(remote, branch):
            _run_git(["fetch", "--quiet", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"])
            start = f"refs/remotes/{remote}/{branch}"

        workdir = Path(tempfile.mkdtemp(prefix="nebuko-epic-docs-"))
        worktree = workdir / "docs"
        try:
            _run_git(["worktree", "add", "--quiet", "-B", branch, str(worktree), start])
            with _pinned_root(worktree):
                _mirror(scope, worktree / folder)
                if _run_git(["status", "--porcelain", "--", folder]):
                    _commit_pending_changes([folder], f"Epic docs for #{number}")
                sha = _run_git(["rev-parse", "HEAD"])
                _push_branch(branch, remote)
                pr = _docs_pr(repo, branch, base, number, transport=transport)
        finally:
            if worktree.exists():
                _run_git(["worktree", "remove", "--force", str(worktree)])
            shutil.rmtree(workdir, ignore_errors=True)

    return PublishedDocs(branch=branch, pr=pr, links=EpicDocLinks(repo=repo, epic=number, ref=sha))


def close(repo: str, pr: int, *, transport: Any = None) -> None:
    """Close the docs PR. Never merges it and never deletes its branch (K1)."""
    _run_gh(["pr", "close", str(pr), "--repo", repo], mutative=True, transport=transport)


def recorded_state(repo: str, number: int, *, transport: Any = None) -> Optional[EpicState]:
    """The epic's stored EPIC_STATE, or ``None`` when its issue has no dashboard region yet."""
    issue = get_issue(repo, number, transport=transport)
    if issue is None:
        raise LookupError(f"could not read epic {repo}#{number}")
    return region.extract(issue.get("body") or "")


def _recorded_docs_pr(repo: str, number: int) -> Optional[int]:
    state = recorded_state(repo, number)
    return state.docs_pr if state is not None else None


@contextmanager
def docs_branch_tree(checkout: Path, number: int, *, remote: str = "origin") -> Iterator[Optional[Path]]:
    """A detached worktree of the epic's docs branch on ``remote``; ``None`` when the branch is absent.

    The branch is always ``epic_branch_name(number, "docs")``, the name ``run`` publishes to.
    Readers never take it from the docs PR head, so every reader of the docs resolves it the same way.
    The worktree is removed on exit. The checkout's own HEAD is never moved.
    """
    branch = epic_branch_name(number, "docs")
    with _pinned_root(checkout):
        if not _remote_has_branch(remote, branch):
            yield None
            return
        _run_git(["fetch", "--quiet", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"])
        workdir = Path(tempfile.mkdtemp(prefix="nebuko-epic-docs-"))
        worktree = workdir / "docs"
        try:
            _run_git(
                ["worktree", "add", "--quiet", "--detach", str(worktree), f"refs/remotes/{remote}/{branch}"]
            )
            yield worktree
        finally:
            if worktree.exists():
                _run_git(["worktree", "remove", "--force", str(worktree)])
            shutil.rmtree(workdir, ignore_errors=True)


def seed_docs_folder(repo: str, number: int, root: Path, *, transport: Any = None) -> bool:
    """Copy the docs branch's ``.nebuko/epics/<n>/`` into the checkout, replacing the local folder.

    Runs before an agent edits the epic, so the later publish mirrors the agent's edits onto the
    current documents and deletes nothing. ``False`` when the epic has no docs PR (a no-op).

    Raises:
        LookupError: The docs PR is recorded but its branch is missing on the remote.
    """
    state = recorded_state(repo, number, transport=transport)
    if state is None or state.docs_pr is None:
        return False
    with docs_branch_tree(Path(root), number) as tree:
        if tree is None:
            raise LookupError(f"the docs branch of epic #{number} is missing on the remote")
        source = tree.joinpath(*EPICS_DIR, str(number))
        if not source.is_dir():
            return False
        _mirror(source, EpicArtifacts(Path(root), number).scope)
    return True


def seeded_architecture(root: Path, number: int) -> Optional[bytes]:
    """The ``architecture.md`` bytes in the checkout's epic folder, read right after seeding.

    This is the baseline a session edit is judged against, so a later branch move is not mistaken for an edit.
    """
    path = EpicArtifacts(Path(root), number).scope / ARCHITECTURE_FILE
    return path.read_bytes() if path.is_file() else None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="publish the epic folder to its docs branch")
    add_target_args(run_parser)
    run_parser.add_argument("--slug", default="docs", help="branch suffix: epic/<n>-<slug>")
    close_parser = commands.add_parser("close", help="close the docs PR recorded on the epic")
    add_target_args(close_parser)
    args = parser.parse_args(argv)
    try:
        repo, number = resolve_target(args)
        if args.command == "run":
            print(run(repo, number, slug=args.slug).model_dump_json())
            return 0
        pr = _recorded_docs_pr(repo, number)
        if pr is None:
            print("no docs PR is recorded on the epic; nothing to close")
            return 0
        close(repo, pr)
        print(f"closed docs PR #{pr} (not merged)")
    except (ValueError, LookupError, RuntimeError) as exc:
        print(f"epic publish_docs: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
