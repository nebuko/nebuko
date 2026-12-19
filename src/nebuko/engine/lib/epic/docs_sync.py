"""Keep the epic docs in step with their docs PR after a human applies a review suggestion.

An applied suggestion is a commit on the docs branch. ``EPIC_STATE.docs.ref`` keeps the SHA
the links were pinned to, so the loop re-pins it to the PR head before each child task.
A failed lookup keeps the old ref: a task is never blocked by the docs bookkeeping.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Optional

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.architecture_doc import ARCHITECTURE_FILE
from nebuko.engine.lib.epic.artifacts import EPICS_DIR
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.github_client import get_issue

Runner = Callable[[list[str]], str]


def _gh(argv: list[str]) -> str:
    completed = subprocess.run(["gh", *argv], capture_output=True, text=True, check=True)
    return completed.stdout


def _epic_path(epic: int) -> str:
    return PurePosixPath(*EPICS_DIR, str(epic), ARCHITECTURE_FILE).as_posix()


def current_docs_pr_head(repo: str, docs_pr: int, *, runner: Optional[Runner] = None) -> Optional[str]:
    """The docs PR's head commit SHA, or ``None`` when the lookup fails."""
    run = runner or _gh
    try:
        sha = run(["api", f"/repos/{repo}/pulls/{docs_pr}", "--jq", ".head.sha"]).strip()
    except (subprocess.CalledProcessError, OSError):
        return None
    return sha or None


def repin_docs_ref(state: EpicState, head_sha: Optional[str]) -> EpicState:
    """``state`` with ``docs.ref`` set to ``head_sha``; unchanged when there is nothing to pin."""
    if state.docs is None or not head_sha or state.docs.ref == head_sha:
        return state
    return state.model_copy(update={"docs": state.docs.model_copy(update={"ref": head_sha})})


def seed_architecture_from_docs_branch(
    root: Path,
    epic: int,
    *,
    repo: str,
    docs_pr: Optional[int],
    runner: Optional[Runner] = None,
) -> bool:
    """Copy ``architecture.md`` from the docs PR head into the checkout. ``False`` when there is none.

    The re-plan starts from the human-applied text, so a plan publish does not drop it.
    """
    if docs_pr is None:
        return False
    run = runner or _gh
    try:
        head = json.loads(run(["api", f"/repos/{repo}/pulls/{docs_pr}"])).get("head", {}).get("sha") or ""
        content = run(
            [
                "api",
                "-H",
                "Accept: application/vnd.github.raw",
                f"/repos/{repo}/contents/{_epic_path(epic)}?ref={head}",
            ]
        )
    except (subprocess.CalledProcessError, OSError, ValueError, AttributeError):
        return False
    target = root.joinpath(*EPICS_DIR, str(epic), ARCHITECTURE_FILE)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return True


def epic_docs_pr(repo: str, epic: int) -> Optional[int]:
    """``EPIC_STATE.docs_pr`` recorded on the epic issue, or ``None`` when there is none."""
    state = region.extract((get_issue(repo, epic) or {}).get("body") or "")
    return state.docs_pr if state is not None else None


def seeded_epic_doc(root: Path, repo: str, epic: int, *, runner: Optional[Runner] = None) -> str:
    """The epic document a re-plan starts from: the docs PR head's copy, or ``""`` when not seeded."""
    docs_pr = epic_docs_pr(repo, epic)
    if not seed_architecture_from_docs_branch(root, epic, repo=repo, docs_pr=docs_pr, runner=runner):
        return ""
    return root.joinpath(*EPICS_DIR, str(epic), ARCHITECTURE_FILE).read_text(encoding="utf-8")
