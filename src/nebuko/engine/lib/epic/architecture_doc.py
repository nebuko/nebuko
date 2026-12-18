"""The epic's ``architecture.md``: the 0-10 document the architect writes, and its section helpers.

The architect writes the document once, through ``write_epic_doc``. The engine derives section 6
from the ``<epicPlan>`` block and ``contract.md`` from section 5a, just before publishing
(:mod:`nebuko.engine.lib.epic.finalize_publish`). :func:`validate_architecture_doc` only checks
the file: it never writes.
"""

from __future__ import annotations

import os
from pathlib import Path

from nebuko.engine.lib.epic.artifacts import (
    ArtifactPathError,
    EpicArtifacts,
    _SECTION_CLOSE,
    _SECTION_OPEN,
)
from nebuko.engine.lib.epic.plan import EpicPlan
from nebuko.engine.lib.epic.render_plan import render_summary
from nebuko.engine.lib.run_context import RunContext

ARCHITECTURE_FILE = "architecture.md"
CONTRACT_FILE = "contract.md"
#: Section 6 is generated from ``plan.json``; its marker stays and its body may be empty.
GENERATED_SECTION = "6"
REQUIRED_SECTIONS: tuple[str, ...] = (
    "0", "1", "2", "3", "3.1", "4", "5a", "5b", "6", "7", "8", "9", "10",
)


def _spans(text: str) -> list[tuple[str, int, int, int]]:
    """``(id, body_start, body_end, close_start)`` per section, in document order.

    A body runs to its closing marker, else to the next opening marker, else to the end of the
    text. ``close_start`` is where the closing marker starts, or ``body_end`` without one.
    """
    opens = list(_SECTION_OPEN.finditer(text))
    spans: list[tuple[str, int, int, int]] = []
    for index, opened in enumerate(opens):
        ids = opened.group(1).split()
        if not ids:
            continue
        body_end = opens[index + 1].start() if index + 1 < len(opens) else len(text)
        closed = _SECTION_CLOSE.search(text, opened.end(), body_end)
        close_start = closed.start() if closed is not None else body_end
        spans.append((ids[0], opened.end(), body_end, close_start))
    return spans


def section_ids(text: str) -> list[str]:
    """The ids of the opening markers of ``text``, in order."""
    return [section_id for section_id, *_ in _spans(text)]


def missing_sections(text: str) -> list[str]:
    """The required section ids with no opening marker in ``text``."""
    present = set(section_ids(text))
    return [section_id for section_id in REQUIRED_SECTIONS if section_id not in present]


def section_body(text: str, section_id: str) -> str:
    """The stripped body of the first section ``section_id``; empty when it is absent."""
    for found, body_start, body_end, close_start in _spans(text):
        if found == section_id:
            return text[body_start:close_start].strip()
    return ""


def replace_section_body(text: str, section_id: str, body: str) -> str:
    """``text`` with the body of section ``section_id`` replaced by ``body``; markers are kept.

    Raises:
        ValueError: The document has no section ``section_id``.
    """
    for found, body_start, body_end, close_start in _spans(text):
        if found != section_id:
            continue
        return text[:body_start] + f"\n{body.strip()}\n" + text[close_start:]
    raise ValueError(f"architecture.md has no section {section_id}")


def render_section_six(plan: EpicPlan) -> str:
    """Section 6 of the document: the task table and every task, from the validated plan."""
    return render_summary(plan)


def validate_architecture_doc(body: str, ctx: RunContext | None = None) -> None:
    """Field validator: refuse the ``plan`` step until the epic's ``architecture.md`` is complete.

    ``body`` (the short plan summary) is not checked; the file is the source. The document is
    read from the epic folder of the target epic, and nothing is written.

    Raises:
        ValueError: No target epic, no file, or section markers missing (named in the message).
    """
    from nebuko.engine.lib.agent_script.features.ensure_pr.ensure_pr import _repo_root

    if ctx is None or ctx.target_number is None:
        raise ValueError("no target epic: cannot locate architecture.md")
    root = Path(_repo_root() or os.getcwd())
    try:
        path = EpicArtifacts(root, ctx.target_number).resolve(ARCHITECTURE_FILE)
    except ArtifactPathError as exc:
        raise ValueError(str(exc)) from exc
    if not path.is_file():
        raise ValueError(
            f"{ARCHITECTURE_FILE} is missing: write the epic document with write_epic_doc first"
        )
    missing = missing_sections(path.read_text(encoding="utf-8"))
    if missing:
        raise ValueError(
            f"{ARCHITECTURE_FILE} is missing section markers: " + ", ".join(missing)
        )
