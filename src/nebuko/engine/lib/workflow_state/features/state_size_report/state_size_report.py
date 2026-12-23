"""Serialized size of a workflow state, per top-level field and per history sub-field."""

import json

from ...workflow_state import WorkflowState


def _chars(value) -> int:
    return len(json.dumps(value, separators=(",", ":")))


def state_size_report(state: WorkflowState) -> dict[str, int]:
    """Compact-JSON chars per top-level field, plus ``history.<field>`` totals.

    ``history`` itself is counted once as a whole; the ``history.<field>``
    keys break that total down across entries.
    """
    dump = state.model_dump(mode="json", exclude_defaults=True)
    report = {key: _chars(value) for key, value in dump.items()}
    for entry in dump.get("history", []):
        for key, value in entry.items():
            name = f"history.{key}"
            report[name] = report.get(name, 0) + _chars(value)
    return report
