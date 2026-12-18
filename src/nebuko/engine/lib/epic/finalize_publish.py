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
from nebuko.engine.lib.epic.architecture_doc import (
    ARCHITECTURE_FILE,
    CONTRACT_FILE,
    GENERATED_SECTION,
    render_section_six,
    replace_section_body,
    section_body,
)
from nebuko.engine.lib.epic.artifacts import EpicArtifacts, PublishedDocs
from nebuko.engine.lib.epic.plan import parse_plan
from nebuko.engine.lib.epic.record import PUBLISH_RETRY_HINT, record_docs, record_docs_error
from nebuko.engine.lib.epic.render_plan import render_all

logger = logging.getLogger(__name__)

EPIC_WORKFLOW = "epic-plan"


class PublishFailed(RuntimeError):
    """The epic docs could not be published or recorded. The run fails closed."""


def prepare_docs(root: Path, epic: int, epic_plan_body: str, *, default_repo: Optional[str] = None) -> None:
    """Derive the files the architect did not write, from the one hand-written source.

    ``plan.json`` and ``tasks/*.md`` come from the validated ``<epicPlan>`` body, section 6 of
    ``architecture.md`` from the same plan, and ``contract.md`` from section 5a. Without a
    5a body a stale ``contract.md`` is removed. Writes only inside the epic folder.

    Raises:
        PlanInvalid: The plan body is not a valid ``<epicPlan>``.
        OSError: A file could not be read or written.
    """
    artifacts = EpicArtifacts(root, epic)
    plan = parse_plan(epic_plan_body, epic=epic, default_repo=default_repo)
    render_all(plan, artifacts.scope)
    architecture = artifacts.resolve(ARCHITECTURE_FILE)
    text = replace_section_body(
        architecture.read_text(encoding="utf-8"), GENERATED_SECTION, render_section_six(plan)
    )
    architecture.write_text(text, encoding="utf-8")
    contract = section_body(text, "5a")
    if contract:
        artifacts.write(CONTRACT_FILE, contract + "\n")
    elif artifacts.resolve(CONTRACT_FILE).exists():
        artifacts.resolve(CONTRACT_FILE).unlink()


def docs_link_line(published: PublishedDocs) -> str:
    """The line the engine appends to the plan comment: the docs PR and ``architecture.md`` at its commit."""
    url = published.links.blob_url(ARCHITECTURE_FILE)
    return f"Epic docs: PR #{published.pr}, [`{ARCHITECTURE_FILE}`]({url}) at `{published.links.ref}`"


def publish_for_gate(
    workflow_name: str,
    repo: str,
    number: Optional[int],
    root: Path,
    *,
    transport: Any = None,
    epic_plan_body: Optional[str] = None,
) -> Optional[PublishedDocs]:
    """Derive, publish the epic folder and record its links before the gate. ``None`` is a no-op.

    The no-op covers any workflow but ``epic-plan``, a run with no target epic, and an epic
    whose ``plan`` step wrote no documents. Otherwise it derives the generated files from
    ``epic_plan_body`` (the validated ``epic_plan`` section), publishes, records the links and
    clears any earlier ``docs_error``.

    Raises:
        PublishFailed: The derivation, the publish or the record failed. The reason is stored
            as ``docs_error``.
    """
    if workflow_name != EPIC_WORKFLOW or number is None:
        return None
    if not EpicArtifacts(root, number).scope.is_dir():
        return None
    try:
        if epic_plan_body is None:
            raise ValueError("the epic_plan section is missing")
        prepare_docs(root, number, epic_plan_body, default_repo=repo)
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
