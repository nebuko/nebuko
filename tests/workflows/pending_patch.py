"""Read workflow files with their pending ``workflow-patch.diff`` applied in memory.

Agent-made changes under ``.github/workflows/`` cannot be pushed (AGENTS.md: the
checkout token has no ``workflow`` scope), so the engine ships them as
``nebuko-task-logs/workflow-patch.diff`` for a human to apply. Contract tests have
to see both sides: red if the change is lost from the file *and* the patch, green
on either side of the apply.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PATCH_PATH = REPO_ROOT / "nebuko-task-logs" / "workflow-patch.diff"


def patch_section(diff: str, path: Path) -> str:
    """The ``diff --git`` section of *diff* that targets *path*, if any."""
    resolved = (REPO_ROOT / path).resolve()
    target = f"b/{resolved.relative_to(REPO_ROOT).as_posix()}"
    sections: list[list[str]] = []
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            sections.append([raw])
        elif sections:
            sections[-1].append(raw)
    for section in sections:
        if section[0].split()[-1] == target:
            return "\n".join(section) + "\n"
    return ""


def apply_unified_diff(text: str, diff: str) -> str:
    """Apply a small unified diff to *text* in memory (context must match)."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    pos = 0
    in_hunk = False
    for raw in diff.splitlines():
        match = re.match(r"@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", raw)
        if match:
            in_hunk = True
            start = int(match.group(1)) - 1
            out.extend(lines[pos:start])
            pos = start
            continue
        if not in_hunk or raw.startswith("diff ") or raw.startswith("index "):
            continue
        if raw.startswith("+"):
            out.append(raw[1:] + "\n")
        elif raw.startswith("-"):
            pos += 1
        elif not raw.startswith("\\"):
            out.append(lines[pos])
            pos += 1
    out.extend(lines[pos:])
    return "".join(out)


def effective_text(path: Path) -> str:
    """The file, with its pending patch section applied unless already present."""
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    if not PATCH_PATH.exists():
        return text
    section = patch_section(PATCH_PATH.read_text(encoding="utf-8"), path)
    if not section:
        return text
    additions = [
        raw[1:] for raw in section.splitlines() if raw.startswith("+") and not raw.startswith("+++")
    ]
    if additions and all(line in text for line in additions):
        return text
    return apply_unified_diff(text, section)
