"""The epic context a dispatched child prompt carries (#1583, follow-up from #1568).

The dispatch payload already names the epic and the task; this module turns that
payload into the four facts the child needs: a link to the epic, the task ID,
the approved architecture (the recorded ``plan`` comment) and the dependency
refs. ``run_loop`` renders ``{{ epic_context }}`` from the trigger payload, the
same way it renders ``{{ target_facts }}``; a non-epic run renders nothing.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Mapping, Optional, Sequence

from nebuko.engine.lib.epic.artifacts import EpicDocLinks

logger = logging.getLogger(__name__)

#: Prompt token the epic child workflow writes where its epic context belongs.
EPIC_CONTEXT_TOKEN = "{{ epic_context }}"

#: Prompt token the epic ``plan`` step writes where the current epic document belongs.
EPIC_DOC_TOKEN = "{{ epic_doc }}"

#: Label the seeded document carries, so the architect keeps the applied suggestions (#1640).
EPIC_DOC_LABEL = (
    "The current epic document, including suggestions humans applied: start from it and keep them."
)

#: The payload's ``plan_link`` when no ``plan`` output was recorded on the epic (K2).
PLAN_NOT_RECORDED = "not recorded on the epic"


def _epic_url(epic: str) -> str | None:
    """``https://github.com/owner/repo/issues/N`` for ``owner/repo#N``, else None."""
    repo, separator, number = epic.partition("#")
    if not separator or not repo or not number:
        return None
    return f"https://github.com/{repo}/issues/{number}"


def _dep_line(dep_refs: Sequence[str]) -> str:
    if not dep_refs:
        return "none"
    return ", ".join(f"`{ref}`" for ref in dep_refs)


def block(
    epic: str,
    task: str,
    plan_link: str | None,
    dep_refs: Sequence[str],
    docs: Optional[EpicDocLinks] = None,
) -> str:
    """The epic-context bullet list: epic link, task ID, plan link, deps and epic docs.

    ``docs`` adds the architecture document and the folder of task files; ``None`` keeps
    the list unchanged.
    """
    url = _epic_url(epic)
    epic_line = f"- Epic: `{epic}`" + (f" ({url})" if url else "")
    plan = plan_link or PLAN_NOT_RECORDED
    lines = [
        "Epic context:",
        epic_line,
        f"- Task: `{task}`",
        f"- Approved architecture (plan): {plan}",
        f"- Depends on: {_dep_line(dep_refs)}",
    ]
    if docs is not None:
        lines.append(f"- Epic architecture document: {docs.blob_url('architecture.md')}")
        lines.append(f"- Epic task files: {docs.tree_url('tasks')}")
    return "\n".join(lines)


def _docs_from_payload(docs_raw: Any) -> Optional[EpicDocLinks]:
    """The payload's ``docs`` links, or ``None`` when absent or malformed.

    A malformed ``docs`` value must not break the child prompt: the epic context
    still renders, just without the document links.
    """
    if not docs_raw:
        return None
    try:
        return EpicDocLinks.model_validate(docs_raw)
    except ValueError as exc:
        logger.warning("ignoring malformed epic docs payload; rendering without doc links: %s", exc)
        return None


def from_payload(
    payload: Mapping[str, Any],
    *,
    reader: Optional[Callable[[EpicDocLinks, Optional[str]], str]] = None,
) -> str:
    """Render the epic context of a ``repository_dispatch`` payload, or ``""``.

    Reads the dispatch fields from ``client_payload``; a payload without both an
    ``epic`` and a ``task`` is not an epic child dispatch and renders to empty,
    so the token stays safe in any workflow. When the payload carries epic ``docs``
    and a ``reader`` is given, the reader's text (the document sections a child
    receives) follows the link lines.
    """
    client = payload.get("client_payload")
    if not isinstance(client, Mapping):
        client = payload
    epic = str(client.get("epic") or "").strip()
    task = str(client.get("task") or "").strip()
    if not epic or not task:
        return ""
    raw_deps = client.get("dep_refs") or ()
    dep_refs = (
        [str(dep) for dep in raw_deps]
        if isinstance(raw_deps, Sequence) and not isinstance(raw_deps, str)
        else []
    )
    plan_link = client.get("plan_link")
    docs_raw = client.get("docs")
    docs = _docs_from_payload(docs_raw)
    text = block(epic, task, str(plan_link) if plan_link else None, dep_refs, docs)
    if docs is None or reader is None:
        return text
    task_file = str(client.get("task_file") or "") or None
    content = reader(docs, task_file)
    return f"{text}\n\n{content}" if content else text


def render_epic_doc(text: str) -> str:
    """The labelled epic document for ``{{ epic_doc }}``, or ``""`` when nothing was seeded."""
    return f"{EPIC_DOC_LABEL}\n\n{text}" if text else ""
