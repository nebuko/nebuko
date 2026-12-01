from pathlib import Path

import yaml

from nebuko.engine.lib.default_paths import checkout_root


def _steps() -> dict:
    path = Path(checkout_root()) / "defaults" / "workflows" / "epic.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {step["name"]: step for step in data["steps"]}


def _edge(step: dict, verdict: str):
    for condition in step.get("conditions", []):
        if condition.get("on_result") == verdict:
            return condition.get("next")
    raise AssertionError(f"no on_result: {verdict} edge")


def test_rejected_apply_routes_back_to_sync():
    steps = _steps()
    assert _edge(steps["apply"], "rejected") == "sync"
    assert _edge(steps["apply"], "approved") is None


def test_collect_feeds_sync_and_failure_stops_the_run():
    steps = _steps()
    assert steps["collect"]["next"] == "sync"
    assert "collect" in steps["sync"]["inputs"]
    assert _edge(steps["collect"], "rejected") is None


def test_sync_is_not_a_human_gate_in_v1():
    assert "human_gate" not in _steps()["sync"]
