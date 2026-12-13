"""Checked-in ``.nebuko/agents`` overrides must track the shipped agent roster.

This repo's override copies are deliberate (the anthropic ``review`` model
override from #1454, the mistral config the reusable workflow pins), so they are
kept rather than removed — but an override that silently misses a shipped agent
removes it from the lane's roster (issue #1590). This guard fails when a shipped
agent is missing from a checked-in override that is meant to track the defaults.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED_DIR = REPO_ROOT / "defaults" / "agents"
OVERRIDE_DIR = REPO_ROOT / ".nebuko" / "agents"


def _agent_names(path: Path) -> set[str]:
    return set((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("agents") or {})


def _shipped_configs() -> list[Path]:
    return sorted(SHIPPED_DIR.glob("agent-config-*.yaml"))


def test_shipped_agent_configs_exist():
    assert _shipped_configs(), f"no shipped agent configs under {SHIPPED_DIR}"


@pytest.mark.parametrize("shipped", _shipped_configs(), ids=lambda p: p.name)
def test_overrides_track_shipped_agents(shipped: Path):
    override = OVERRIDE_DIR / shipped.name
    if not override.is_file():
        pytest.skip(f"{override.name} has no checked-in override")

    missing = _agent_names(shipped) - _agent_names(override)
    assert not missing, (
        f"{override.relative_to(REPO_ROOT)} is missing shipped agent(s) {sorted(missing)}; "
        f"sync it with defaults/agents/{shipped.name}"
    )
