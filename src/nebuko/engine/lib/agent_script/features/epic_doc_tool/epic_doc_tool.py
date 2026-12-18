"""write_epic_doc tool: the architect's path-scoped write into the epic folder (epic artifacts).

Only the ``epic-plan`` workflow may write, and only into the epic the run is for
(``TARGET_NUMBER``, the issue the workflow runs against). A normal run that wrote ``.nebuko/epics/<n>/`` would ship those docs
on a feature branch that gets merged, so the refusal is enforced here, for every transport.
"""

import os
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Optional, Self

from openhands.sdk.tool.tool import (
    Action,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    ToolExecutor,
)
from pydantic import Field
from rich.text import Text

from nebuko.engine.lib.epic.architecture_doc import (
    ARCHITECTURE_FILE,
    EPIC_PLAN_WORKFLOW,
    architecture_feedback,
)
from nebuko.engine.lib.epic.artifacts import EpicArtifacts
from nebuko.engine.lib.run_context import target_number_from_env


class EpicDocRefused(ValueError):
    """The run may not write epic docs: wrong workflow, or no epic number."""


def write_epic_doc(
    path: str,
    content: str,
    *,
    root: Optional[Path] = None,
    environ: Optional[dict[str, str]] = None,
) -> str:
    """Write one epic doc for this run and return the confirmation text.

    ``root`` is the run's checkout and must be known; ``environ`` defaults to
    ``os.environ``. Raises :class:`EpicDocRefused` or :class:`ArtifactPathError` (both
    ``ValueError``) when the write is not allowed.
    """
    env = os.environ if environ is None else environ
    workflow = env.get("WORKFLOW_NAME", "").strip()
    if workflow != EPIC_PLAN_WORKFLOW:
        raise EpicDocRefused(
            f"write_epic_doc is only available in the '{EPIC_PLAN_WORKFLOW}' workflow "
            f"(this run is '{workflow or 'unset'}')"
        )
    raw = (env.get("TARGET_NUMBER") or "").strip()
    epic = target_number_from_env(env) if raw.isascii() else None
    if not epic:
        raise EpicDocRefused("the epic number is unknown: TARGET_NUMBER is missing or not a number")
    if root is None:
        raise EpicDocRefused("the run's workspace is unknown, so the epic doc cannot be placed")
    EpicArtifacts(root, epic).write(path, content)
    text = f"Epic doc written: .nebuko/epics/{epic}/{PurePosixPath(path).as_posix()}"
    if PurePosixPath(path).as_posix() == ARCHITECTURE_FILE:
        text += "\n" + architecture_feedback(content)
    return text


class WriteEpicDocAction(Action):
    """Action for writing one epic document."""

    path: str = Field(
        description=(
            "Path relative to the epic folder, e.g. `architecture.md` or "
            "`tasks/T1-setup.md`. Only `.md` and `.json` files; no `..`, no absolute paths."
        ),
    )
    content: str = Field(description="The full file content, UTF-8.")


class WriteEpicDocObservation(Observation):
    """Confirmation of the written document, or the refusal the architect can correct."""

    @property
    def visualize(self) -> Text:
        return Text("Epic doc written.", style="bold green")


WRITE_EPIC_DOC_DESCRIPTION = """Write one document of the epic (architecture, plan files) to the epic branch. Only in the epic-plan workflow.

Parameters:
- path: relative to the epic folder, e.g. `architecture.md`, `plan.json` or `tasks/T1-setup.md`. Only `.md` and `.json`.
- content: the full file content.

Writes are limited to the epic folder. Paths with `..`, absolute paths or other suffixes are rejected."""  # noqa: E501


def _workspace_of(conversation: Any) -> Optional[Path]:
    working_dir = getattr(getattr(getattr(conversation, "state", None), "workspace", None), "working_dir", None)
    return Path(str(working_dir)) if working_dir else None


class WriteEpicDocExecutor(ToolExecutor):
    def __init__(self, root: Optional[Path] = None) -> None:
        self._root = root

    def __call__(
        self,
        action: WriteEpicDocAction,
        conversation: "object | None" = None,
    ) -> WriteEpicDocObservation:
        root = self._root or _workspace_of(conversation)
        try:
            text = write_epic_doc(action.path, action.content, root=root)
        except (ValueError, OSError) as exc:
            return WriteEpicDocObservation.from_text(
                text=f"write_epic_doc rejected: {exc}. Correct the path or the workflow and call it again.",
                is_error=True,
            )
        return WriteEpicDocObservation.from_text(text=text)


class WriteEpicDocTool(ToolDefinition[WriteEpicDocAction, WriteEpicDocObservation]):
    """Path-scoped epic-doc writer for the architect (epic artifacts, issue #1615)."""

    @classmethod
    def create(
        cls,
        conv_state: "object | None" = None,
        **params: Any,
    ) -> Sequence[Self]:
        if params:
            raise ValueError("WriteEpicDocTool doesn't accept parameters")
        return [
            cls(
                description=WRITE_EPIC_DOC_DESCRIPTION,
                action_type=WriteEpicDocAction,
                observation_type=WriteEpicDocObservation,
                executor=WriteEpicDocExecutor(root=_workspace_of(conv_state)),
                annotations=ToolAnnotations(
                    readOnlyHint=False,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
            )
        ]
