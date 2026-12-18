"""Record the epic docs links, or a docs publish failure, on the epic dashboard (#1616).

The publish runs before the human gate, in the ``plan`` run. Its links are written to the
epic issue there, because the approval starts a fresh run whose checkout has no docs.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.apply import EpicWriteError
from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.issues import ScanError
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.github_client import get_issue, update_issue_body

#: Appended to a publish failure: the human retries by rejecting the gate (the architect re-runs
#: and its PR finalize publishes again).
PUBLISH_RETRY_HINT = 'Retry by rejecting the gate with feedback: `/nebuko reject gate --feedback "republish"`.'


def _update(
    repo: str,
    number: int,
    change: Callable[[EpicState], EpicState],
    *,
    transport: Any = None,
) -> None:
    """Apply ``change`` to the dashboard state in the epic body, writing only a real change."""
    epic = get_issue(repo, number, transport=transport)
    if epic is None:
        raise ScanError(f"could not read epic {repo}#{number}")
    body = epic.get("body") or ""
    state = region.extract(body) or EpicState()
    updated = change(state)
    if updated == state:
        return
    if not update_issue_body(repo, number, region.replace(body, updated), transport=transport):
        raise EpicWriteError(f"could not write the docs state to epic {repo}#{number}")


def record_docs(
    repo: str,
    number: int,
    docs: EpicDocLinks,
    docs_pr: Optional[int],
    *,
    transport: Any = None,
) -> None:
    """Store the epic docs links and PR, and clear any earlier publish error.

    Rows and other dashboard fields are kept as they are.
    """
    _update(
        repo,
        number,
        lambda state: state.model_copy(
            update={"docs": docs, "docs_pr": docs_pr, "docs_error": None}
        ),
        transport=transport,
    )


def record_docs_error(repo: str, number: int, reason: str, *, transport: Any = None) -> None:
    """Store why the docs publish failed; ``create_issues`` refuses to run while it is set."""
    _update(
        repo,
        number,
        lambda state: state.model_copy(update={"docs_error": reason}),
        transport=transport,
    )
