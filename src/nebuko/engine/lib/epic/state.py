"""Versioned epic dashboard state, stored in the epic issue body (see ``region``)."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.limits import Totals

EPIC_STATE_VERSION = 1

TaskState = Literal["todo", "in_progress", "gated", "blocked", "done", "diverged"]


class EpicTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    ref: str = Field(min_length=1)
    title: str = Field(min_length=1)
    state: TaskState = "todo"
    evidence: str | None = None
    next: str | None = None
    notes: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    # Child runs started for this task (continuations included); engine-owned.
    attempts: int = 0
    # Stamp of the loop run that claimed the task; engine-owned.
    claim: str | None = None
    # When the claim was written (UTC ISO 8601); a missing or old value marks the claim stale.
    claimed_at: str | None = None


class EpicState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: Literal[1] = EPIC_STATE_VERSION
    tasks: list[EpicTask] = Field(default_factory=list)
    # IDs removed by ``drop``; never reused, so an ``add`` cannot recycle them.
    dropped: list[str] = Field(default_factory=list)
    # Optional fields with defaults: older state parses unchanged.
    halted: bool = False
    counters: Totals = Field(default_factory=Totals)
    # Per-child canonical totals, so a resumed child that reports its cumulative
    # history again adds only the increase to ``counters``.
    child_totals: dict[str, Totals] = Field(default_factory=dict)
    # Task IDs already pinged as blocked, so a later wake does not ping again.
    pinged: list[str] = Field(default_factory=list)
    limit_notified: bool = False
    # Legacy wake keys (#1568); the in-process loop no longer writes them.
    wakes: list[str] = Field(default_factory=list)
    # The epic docs branch (#1616): links pinned to its commit, and its draft PR.
    docs: EpicDocLinks | None = None
    docs_pr: int | None = None
    # Why the last docs publish failed; set, create_issues refuses to run (fail closed).
    docs_error: str | None = None
    # The "all tasks done" decision notice was posted once (#1616, R4).
    completion_notified: bool = False

    def to_json(self) -> str:
        payload = self.model_dump(mode="json")
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        # Keep the JSON inside an HTML comment: no "-->" or tag can end it early.
        return (
            text.replace("&", "\\u0026")
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
        )

    @classmethod
    def from_json(cls, text: str) -> "EpicState":
        return cls.model_validate_json(text)
