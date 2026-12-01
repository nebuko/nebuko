"""The engine-owned dashboard region inside the epic issue body.

Only the text between the start and end markers is ever replaced; everything
outside them is left byte-identical so humans keep their epic goal.
"""

from __future__ import annotations

import re

from nebuko.engine.lib.epic.state import EpicState

START_MARKER = "<!-- nebuko:dashboard:start -->"
END_MARKER = "<!-- nebuko:dashboard:end -->"

_REGION_RE = re.compile(re.escape(START_MARKER) + r"(.*?)" + re.escape(END_MARKER), re.S)
_STATE_RE = re.compile(r"<!-- EPIC_STATE (\{.*?\}) -->", re.S)


class EpicStateError(ValueError):
    """The dashboard region exists but its EPIC_STATE block is missing or invalid."""


def extract(body: str) -> EpicState | None:
    """Return the stored state, or None when the body has no dashboard region yet.

    A region without a readable EPIC_STATE block raises instead of returning an
    empty state: writing over it would silently drop every tracked task.
    """
    region = _REGION_RE.search(body or "")
    if region is None:
        return None
    match = _STATE_RE.search(region.group(1))
    if match is None:
        raise EpicStateError("dashboard region has no EPIC_STATE block")
    try:
        return EpicState.from_json(match.group(1))
    except ValueError as exc:
        raise EpicStateError(f"EPIC_STATE block is invalid: {exc}") from exc


def _cell(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(text.split()).replace("|", "\\|")


def render_table(state: EpicState) -> str:
    lines = [
        "| ID | Issue | State | Evidence | Next |",
        "|---|---|---|---|---|",
    ]
    for task in state.tasks:
        issue = f"{task.ref} {task.title}"
        next_cell = task.next or ""
        if task.notes:
            next_cell = f"{next_cell} _notes: {'; '.join(task.notes)}_".strip()
        lines.append(
            "| "
            + " | ".join(
                [
                    _cell(task.id),
                    _cell(issue),
                    task.state,
                    _cell(task.evidence),
                    _cell(next_cell),
                ]
            )
            + " |"
        )
    return "\n".join(lines)


def _region_text(state: EpicState) -> str:
    return "\n".join(
        [
            START_MARKER,
            f"<!-- EPIC_STATE {state.to_json()} -->",
            render_table(state),
            END_MARKER,
        ]
    )


def replace(body: str, state: EpicState) -> str:
    """Return ``body`` with its dashboard region rewritten, or appended when absent."""
    body = body or ""
    region = _region_text(state)
    match = _REGION_RE.search(body)
    if match is not None:
        return body[: match.start()] + region + body[match.end() :]
    if not body:
        return region + "\n"
    if body.endswith("\n\n"):
        separator = ""
    elif body.endswith("\n"):
        separator = "\n"
    else:
        separator = "\n\n"
    return body + separator + region + "\n"
