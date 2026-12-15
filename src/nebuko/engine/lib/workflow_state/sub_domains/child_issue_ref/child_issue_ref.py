"""Child issues an epic runs itself, one after the other (issue #1592 / #1606).

The epic state lives on the epic issue; the child issues carry their own full
state in their own threads. This record is the epic's only knowledge of a child:
its URL (``.../issues/<n>``) and whether the epic has already run it, so a
resumed epic finds the first child that is not ``done``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

__all__ = ["ChildIssueRef", "ChildIssueState"]

ChildIssueState = Literal["todo", "running", "done"]


class ChildIssueRef(BaseModel):  # @stub-protected
    """One child issue of an epic, with the epic's progress on it.

    Fields:
        url: The child issue's HTML URL; ``.../issues/<n>`` names its number.
        state: ``todo`` (not started), ``running`` (a subcall is in flight) or
            ``done`` (the child's workflow finished).
    """

    model_config = ConfigDict(extra="forbid")

    url: str
    state: ChildIssueState = "todo"
