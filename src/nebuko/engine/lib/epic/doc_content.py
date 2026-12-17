"""The epic document text a child prompt carries (#1616, R8).

Agents cannot fetch URLs, and the epic repo may be private to them, so the child gets the
text itself. It is read through the GitHub contents API at the commit the links pin, not
through a branch name, and it never needs a local clone of the docs branch.
"""

from __future__ import annotations

import logging
from typing import Any, Optional
from urllib.parse import quote

from nebuko.engine.lib.epic.artifacts import EpicDocLinks, extract_child_sections

logger = logging.getLogger(__name__)

#: Cap on the injected epic text; the URLs in the context stay as the full-document reference.
MAX_EPIC_CONTEXT_CHARS = 30_000

ARCHITECTURE = "architecture.md"
CONTRACT = "contract.md"
UNAVAILABLE = "epic docs unavailable"
_TRUNCATED = "*(epic docs truncated at the size limit)*"


class DocUnavailable(RuntimeError):
    """An epic document could not be read at its pinned commit."""


def fetch(docs: EpicDocLinks, rel_path: str, *, transport: Any = None) -> str:
    """The text of one epic document at ``docs.ref`` (the raw contents API).

    Raises:
        DocUnavailable: The contents API did not return the file.
    """
    # Imported here: ensure_pr pulls in the agent SDK, which run_loop must not load on import.
    from nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr import _run_gh

    path = quote(docs.repo_path(rel_path), safe="/")
    ref = quote(docs.ref, safe="")
    try:
        return _run_gh(
            [
                "api",
                f"repos/{docs.repo}/contents/{path}?ref={ref}",
                "-H",
                "Accept: application/vnd.github.raw",
            ],
            transport=transport,
        )
    except RuntimeError as exc:
        raise DocUnavailable(f"{rel_path}: {exc}") from exc


def _cap(text: str, limit: int) -> str:
    """``text`` cut at a paragraph boundary to at most ``limit`` characters, with a visible note."""
    if len(text) <= limit:
        return text
    head = text[: limit - len(_TRUNCATED) - 2]
    cut = head.rfind("\n\n")
    if cut > 0:
        head = head[:cut]
    return f"{head}\n\n{_TRUNCATED}"


def _section(docs: EpicDocLinks, rel_path: str, heading: str, *, transport: Any) -> str:
    try:
        return f"{heading}\n\n{extract_child_sections(fetch(docs, rel_path, transport=transport))}"
    except DocUnavailable as exc:
        logger.warning("%s: %s", UNAVAILABLE, exc)
        return f"{heading}\n\n{UNAVAILABLE}: {exc}"


def child_context(
    docs: EpicDocLinks, task_file: Optional[str] = None, *, transport: Any = None
) -> str:
    """The sections a child receives, then its task file, capped at ``MAX_EPIC_CONTEXT_CHARS``.

    Each document that cannot be read is replaced by a visible ``epic docs unavailable`` line,
    so the child never sees an empty block by mistake.
    """
    parts = [
        _section(docs, ARCHITECTURE, "### Epic architecture (sections 0-3)", transport=transport),
        _section(docs, CONTRACT, "### Interface contract (section 5a)", transport=transport),
    ]
    if task_file:
        parts.append(
            _section(docs, f"tasks/{task_file}", f"### Task file: tasks/{task_file}", transport=transport)
        )
    return _cap("\n\n".join(parts), MAX_EPIC_CONTEXT_CHARS)
