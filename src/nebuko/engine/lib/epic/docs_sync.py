"""Keep the epic docs in step with their docs PR after a human applies a review suggestion.

An applied suggestion is a commit on the docs branch. ``EPIC_STATE.docs.ref`` keeps the SHA
the links were pinned to, so the loop re-pins it to the PR head before each child task.
A failed lookup keeps the old ref: a task is never blocked by the docs bookkeeping.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Optional

from nebuko.engine.lib.epic.architecture_doc import ARCHITECTURE_FILE
from nebuko.engine.lib.epic.artifacts import EPICS_DIR
from nebuko.engine.lib.epic.state import EpicState

Runner = Callable[[list[str]], str]


def _gh(argv: list[str]) -> str:
    completed = subprocess.run(["gh", *argv], capture_output=True, text=True, check=True)
    return completed.stdout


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


def seeded_epic_doc(root: Path, epic: int) -> str:
    """The epic document a re-plan starts from: the copy seeded into ``root``, or ``""`` when absent.

    Reads only. ``publish_docs.seed_docs_folder`` is the one reader of the docs branch; it runs
    before the agent and resolves the branch as ``epic_branch_name(epic, "docs")``, so a re-plan
    fetches it once.
    """
    path = root.joinpath(*EPICS_DIR, str(epic), ARCHITECTURE_FILE)
    return path.read_text(encoding="utf-8") if path.is_file() else ""
