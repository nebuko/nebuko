"""Publish the epic docs from the run that wrote them (#1616, #1650).

``publish_for_gate`` runs in the ``epic-plan`` ``plan`` step's own run, before the human gate:
the approval starts a fresh run whose checkout has no ``.nebuko/epics/``, so the docs are
published, and their links recorded on the epic, in the run that wrote them. A failure is
recorded on the epic as ``docs_error``: ``create_issues`` then refuses, so an approval never
creates child issues without their docs.

``publish_session_docs`` runs in every other agent run on an epic with a docs PR. Its checkout
is seeded from the docs branch, so the only document the agent may change is ``architecture.md``.
The other files are restored from the branch, and section 6 and the task files are regenerated
from the branch's ``plan.json``.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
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
from nebuko.engine.lib.epic.artifacts import EPICS_DIR, EpicArtifacts, PublishedDocs
from nebuko.engine.lib.epic.plan import EpicPlan, parse_plan
from nebuko.engine.lib.epic.record import PUBLISH_RETRY_HINT, record_docs, record_docs_error
from nebuko.engine.lib.epic.render_plan import PLAN_FILE, TASKS_DIR, render_all

logger = logging.getLogger(__name__)

EPIC_WORKFLOW = "epic-plan"
REPLAN_NOTE = (
    "Task changes need a re-plan: edits to `plan.json` or `tasks/*.md` were not published. "
    "Re-run the epic plan to change the tasks."
)


class PublishFailed(RuntimeError):
    """The epic docs could not be published or recorded. The run fails closed."""


@dataclass(frozen=True)
class SeededDocs:
    """The ``architecture.md`` a session run was seeded with: the baseline its edit is judged against.

    ``architecture`` is ``None`` when the docs branch had no such file at seeding.
    """

    architecture: Optional[bytes]


@dataclass(frozen=True)
class SessionDocs:
    """What a session publish did.

    ``published`` is ``None`` when nothing was published. ``plan_edits_dropped`` is set when the
    session edited ``plan.json`` or a task file, which the publish restores from the branch even
    when nothing else changed.
    """

    published: Optional[PublishedDocs]
    plan_edits_dropped: bool = False


def regenerate_docs(root: Path, epic: int) -> None:
    """Rebuild section 6, ``tasks/*.md`` and ``contract.md`` from the folder's ``plan.json`` and section 5a.

    Raises:
        OSError: A file could not be read or written.
        ValueError: ``plan.json`` is missing or not a valid plan.
    """
    artifacts = EpicArtifacts(root, epic)
    plan = EpicPlan.model_validate_json(artifacts.resolve(PLAN_FILE).read_text(encoding="utf-8"))
    render_all(plan, artifacts.scope)
    _derive_architecture(artifacts, plan)


def _derive_architecture(artifacts: EpicArtifacts, plan: EpicPlan) -> None:
    """Write section 6 of ``architecture.md`` and ``contract.md`` (from section 5a) for ``plan``."""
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
    _derive_architecture(artifacts, plan)


def docs_link_line(published: PublishedDocs) -> str:
    """The line the engine appends to the plan comment: the docs PR and ``architecture.md`` at its commit."""
    url = published.links.blob_url(ARCHITECTURE_FILE)
    return f"Epic docs: PR #{published.pr}, [`{ARCHITECTURE_FILE}`]({url}) at `{published.links.ref}`"


def _fail_closed(repo: str, number: int, exc: Exception, transport: Any) -> PublishFailed:
    """Record the publish failure on the epic (``docs_error``) and return the error to raise."""
    reason = f"epic docs were not published: {exc}. {PUBLISH_RETRY_HINT}"
    try:
        record_docs_error(repo, number, reason, transport=transport)
    except Exception as record_exc:  # noqa: BLE001 - the run still fails below
        logger.error("could not record the docs publish failure: %s", record_exc)
    return PublishFailed(reason)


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
        raise _fail_closed(repo, number, exc, transport) from exc
    return published


def _files(folder: Path) -> set[str]:
    """Relative POSIX paths of every file under ``folder``."""
    if not folder.is_dir():
        return set()
    return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()}


def _read(path: Path) -> Optional[bytes]:
    return path.read_bytes() if path.is_file() else None


def _architecture_edited(scope: Path, branch_arch: Optional[bytes], baseline: Optional[SeededDocs]) -> bool:
    """Whether the session edited ``architecture.md``, judged against what the run was seeded with.

    The docs branch head is not the reference: a human may move it while the run is in progress.
    A run that did not edit publishes nothing, whatever the head is. A run that edited fails
    closed when the head moved since seeding, so the human's commit is never overwritten.
    """
    local = _read(scope / ARCHITECTURE_FILE)
    if baseline is None:
        if local is not None and local != branch_arch:
            raise PublishFailed("the epic docs were not seeded before the run, re-run")
        return False
    if local is None or local == baseline.architecture:
        return False
    if branch_arch != baseline.architecture:
        raise PublishFailed("the docs branch moved during the run, re-run; the branch was not overwritten")
    return True


def _sync_from_branch(scope: Path, source: Path) -> bool:
    """Restore every epic file except ``architecture.md`` from the branch copy in ``source``.

    Returns whether ``plan.json`` or a task file was edited and so dropped. A deleted
    ``architecture.md`` is restored from the branch. Files the branch lacks are removed.
    """
    local_arch, branch_arch = _read(scope / ARCHITECTURE_FILE), _read(source / ARCHITECTURE_FILE)
    if local_arch is None and branch_arch is not None:
        (scope / ARCHITECTURE_FILE).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / ARCHITECTURE_FILE, scope / ARCHITECTURE_FILE)

    names = (_files(scope) | _files(source)) - {ARCHITECTURE_FILE}
    dropped = []
    for rel in sorted(names):
        local, branch = scope / rel, source / rel
        if _read(local) == _read(branch):
            continue
        dropped.append(rel)
        if branch.is_file():
            local.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(branch, local)
        else:
            local.unlink()
    return any(rel == PLAN_FILE or rel.startswith(f"{TASKS_DIR}/") for rel in dropped)


def publish_session_docs(
    repo: str,
    number: Optional[int],
    root: Path,
    *,
    baseline: Optional[SeededDocs] = None,
    transport: Any = None,
) -> SessionDocs:
    """Publish a session's edit of ``architecture.md`` to the docs branch. Every other edit is dropped.

    ``baseline`` is what the engine recorded when it seeded the run; ``None`` means the run was
    not seeded. A no-op (nothing published) when there is no target epic, no epic folder in the
    checkout, no docs PR, or ``architecture.md`` is unchanged since seeding. The check runs
    before the documents are regenerated, so a run that does not edit the doc adds no commit.
    Otherwise the other files are restored from the branch, section 6 and the tasks are
    regenerated from ``plan.json``, and the docs are published and their links recorded on the epic.

    Raises:
        PublishFailed: The publish or the record failed, or the docs branch moved during an
            edited run. The reason is stored as ``docs_error``.
    """
    if number is None or not EpicArtifacts(root, number).scope.is_dir():
        return SessionDocs(published=None)
    state = publish_docs.recorded_state(repo, number, transport=transport)
    if state is None or state.docs_pr is None:
        return SessionDocs(published=None)
    artifacts = EpicArtifacts(root, number)
    try:
        with publish_docs.docs_branch_tree(Path(root), number) as tree:
            if tree is None:
                raise LookupError(f"the docs branch of epic #{number} is missing on the remote")
            source = tree.joinpath(*EPICS_DIR, str(number))
            edited = _architecture_edited(artifacts.scope, _read(source / ARCHITECTURE_FILE), baseline)
            plan_edits = _sync_from_branch(artifacts.scope, source)
        if not edited:
            return SessionDocs(published=None, plan_edits_dropped=plan_edits)
        regenerate_docs(root, number)
        published = publish_docs.run(repo, number, root=root, transport=transport)
        record_docs(repo, number, published.links, published.pr, transport=transport)
    except Exception as exc:  # noqa: BLE001 - every failure must fail the run closed
        raise _fail_closed(repo, number, exc, transport) from exc
    return SessionDocs(published=published, plan_edits_dropped=plan_edits)
