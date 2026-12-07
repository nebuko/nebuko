"""Versioned epic dashboard state, stored in the epic issue body (see ``region``)."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

EPIC_STATE_VERSION = 1

TaskState = Literal["todo", "in_progress", "blocked", "done", "diverged"]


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


class EpicState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: Literal[1] = EPIC_STATE_VERSION
    tasks: list[EpicTask] = Field(default_factory=list)
    # IDs removed by ``drop``; never reused, so an ``add`` cannot recycle them.
    dropped: list[str] = Field(default_factory=list)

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
