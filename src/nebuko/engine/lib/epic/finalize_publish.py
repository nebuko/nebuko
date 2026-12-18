"""Publish the epic docs in the ``epic-plan`` run's PR finalize, before the human gate (#1616).

The approval starts a fresh run whose checkout has no ``.nebuko/epics/``, so the docs are
published, and their links recorded on the epic, in the run that wrote them. A failure is
recorded on the epic as ``docs_error``: ``create_issues`` then refuses, so an approval never
creates child issues without their docs.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

from nebuko.engine.lib.epic import publish_docs
from nebuko.engine.lib.epic.artifacts import EpicArtifacts, PublishedDocs
from nebuko.engine.lib.epic.record import PUBLISH_RETRY_HINT, record_docs, record_docs_error

logger = logging.getLogger(__name__)

EPIC_WORKFLOW = "epic-plan"


class PublishFailed(RuntimeError):
    """The epic docs could not be published or recorded. The run fails closed."""


def publish_for_gate(
    workflow_name: str,
    repo: str,
    number: Optional[int],
    root: Path,
    *,
    transport: Any = None,
) -> Optional[PublishedDocs]:
    """Publish the epic folder and record its links before the gate. ``None`` is a no-op.

    The no-op covers any workflow but ``epic-plan``, a run with no target epic, and an epic
    whose ``plan`` step wrote no documents. Otherwise it publishes, records the links and
    clears any earlier ``docs_error``.

    Raises:
        PublishFailed: The publish or the record failed. The reason is stored as ``docs_error``.
    """
    if workflow_name != EPIC_WORKFLOW or number is None:
        return None
    if not EpicArtifacts(root, number).scope.is_dir():
        return None
    try:
        published = publish_docs.run(repo, number, root=root, transport=transport)
        record_docs(repo, number, published.links, published.pr, transport=transport)
    except Exception as exc:  # noqa: BLE001 - every failure must fail the run closed
        reason = f"epic docs were not published: {exc}. {PUBLISH_RETRY_HINT}"
        try:
            record_docs_error(repo, number, reason, transport=transport)
        except Exception as record_exc:  # noqa: BLE001 - the run still fails below
            logger.error("could not record the docs publish failure: %s", record_exc)
        raise PublishFailed(reason) from exc
    return published
