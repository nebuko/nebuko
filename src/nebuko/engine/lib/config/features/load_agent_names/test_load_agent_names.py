"""Tests for load_agent_names feature."""

import logging
import os
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from nebuko.engine.lib.config import DEFAULT_AGENT_NAMES, load_agent_names, load_agent_roster
from nebuko.engine.lib.config.features.load_agent_names.load_agent_names import (
    load_agent_names as load_agent_names_direct,
)


def _write_config(agents: dict) -> str:
    raw = {
        "providers": {
            "openrouter": {
                "api_url": "https://openrouter.ai/api/v1/chat/completions",
                "api_token_env": "OPENROUTER_API_KEY",
            }
        },
        "llms": {
            "test-llm": {
                "model_path": "openrouter/test/model",
                "provider": "${providers.openrouter}",
            }
        },
        "agents": {
            name: {
                "model": "${llms.test-llm}",
                "prompt_file": f".agents/prompts/{name}.md",
                "skills": [],
            }
            for name in agents
        },
    }
    f = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False)
    yaml.dump(raw, f)
    f.flush()
    f.close()
    return f.name


class TestLoadAgentNames:
    def test_config_derived_roster(self):
        path = _write_config({"po": {}, "debug": {}, "auditor": {}})
        try:
            names = load_agent_names(path)
        finally:
            os.unlink(path)
        assert names == frozenset({"po", "debug", "auditor"})

    def test_empty_agents_map_falls_back(self):
        path = _write_config({})
        try:
            assert load_agent_names(path) == DEFAULT_AGENT_NAMES
        finally:
            os.unlink(path)

    def test_missing_config_falls_back(self):
        assert load_agent_names("/nonexistent/agents.yaml") == DEFAULT_AGENT_NAMES

    def test_broken_config_falls_back(self):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False)
        f.write("agents: [not, a, map")
        f.flush()
        f.close()
        try:
            assert load_agent_names(f.name) == DEFAULT_AGENT_NAMES
        finally:
            os.unlink(f.name)

    def test_direct_module_matches_facade(self):
        path = _write_config({"architect": {}, "po": {}})
        try:
            assert load_agent_names_direct(path) == load_agent_names(path)
        finally:
            os.unlink(path)

    def test_env_path_used_for_default(self, monkeypatch):
        path = _write_config({"po": {}})
        monkeypatch.setenv("AGENT_CONFIG_PATH", path)
        try:
            assert load_agent_names() == frozenset({"po"})
        finally:
            os.unlink(path)

    def test_default_roster_contains_po(self):
        assert "po" in DEFAULT_AGENT_NAMES


class TestLaneAwareRoster:
    """The bare config name goes through the run's lane resolver (ADR 0017)."""

    @staticmethod
    def _write_roster(path: Path, names) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(
            {
                "providers": {"p": {"api_url": "https://x", "api_token_env": "TOKEN"}},
                "llms": {"m": {"model_path": "p/m", "provider": "${providers.p}"}},
                "agents": {
                    name: {"model": "${llms.m}", "prompt_file": f"prompts/{name}.md"}
                    for name in names
                },
            }
        ))

    def test_personal_lane_roster_from_personal_layer(self, tmp_path, monkeypatch):
        from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
            personal_snapshot_scope,
        )

        workspace = tmp_path / "ws"
        personal = workspace / ".nebuko-personal"
        self._write_roster(personal / ".nebuko" / "agents" / "agent-config-lane.yaml", ["po", "session"])
        self._write_roster(workspace / ".nebuko" / "agents" / "agent-config-lane.yaml", ["po"])
        monkeypatch.setenv("GITHUB_WORKSPACE", str(workspace))
        monkeypatch.setenv("GITHUB_REPOSITORY", "alice/nebuko-personal")
        monkeypatch.setenv("AGENT_CONFIG_PATH", "agent-config-lane.yaml")

        with personal_snapshot_scope(workspace):
            roster = load_agent_roster()

        assert roster.names == frozenset({"po", "session"})
        assert roster.layer == "personal"
        assert roster.config_file.endswith("agent-config-lane.yaml")
        assert "agent-config-lane.yaml" in roster.describe()

    def test_personal_lane_does_not_read_the_project_agents_dir(self, tmp_path, monkeypatch):
        from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
            personal_snapshot_scope,
        )

        workspace = tmp_path / "ws"
        personal = workspace / ".nebuko-personal"
        self._write_roster(personal / ".nebuko" / "agents" / "agent-config-lane.yaml", ["po"])
        self._write_roster(workspace / ".nebuko" / "agents" / "agent-config-lane.yaml", ["review"])
        monkeypatch.setenv("GITHUB_WORKSPACE", str(workspace))
        monkeypatch.setenv("GITHUB_REPOSITORY", "alice/nebuko-personal")
        monkeypatch.setenv("AGENT_CONFIG_PATH", "agent-config-lane.yaml")

        with personal_snapshot_scope(workspace):
            roster = load_agent_roster()

        assert "review" not in roster.names
        assert roster.layer == "personal"

    def test_project_lane_roster_order(self, tmp_path, monkeypatch):
        from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
            personal_snapshot_scope,
        )

        workspace = tmp_path / "ws"
        self._write_roster(workspace / ".nebuko" / "agents" / "agent-config-anthropic.yaml", ["po"])
        monkeypatch.setenv("GITHUB_WORKSPACE", str(workspace))
        monkeypatch.setenv("GITHUB_REPOSITORY", "acme/app")
        monkeypatch.setenv("AGENT_CONFIG_PATH", "agent-config-anthropic.yaml")

        with personal_snapshot_scope(workspace):
            override = load_agent_roster()

        assert override.layer == "project"
        assert override.names == frozenset({"po"})

        # Without a project override the shipped default supplies the roster.
        (workspace / ".nebuko" / "agents" / "agent-config-anthropic.yaml").unlink()
        shipped = load_agent_roster()
        assert shipped.layer == "shipped"
        assert "session" in shipped.names

    def test_fallback_warning_logs_exception(self, caplog, tmp_path):
        missing = str(tmp_path / "missing.yaml")
        with caplog.at_level(logging.WARNING, logger="nebuko.engine.lib.config.features.load_agent_names.load_agent_names"):
            roster = load_agent_roster(missing)

        assert roster.names == DEFAULT_AGENT_NAMES
        assert any("falling back to DEFAULT_AGENT_NAMES" in r.getMessage() for r in caplog.records)
        assert any(missing in r.getMessage() for r in caplog.records)

    def test_roster_names_the_file_and_layer(self, tmp_path, monkeypatch):
        workspace = tmp_path / "ws"
        self._write_roster(workspace / ".nebuko" / "agents" / "agent-config-lane.yaml", ["po"])
        monkeypatch.setenv("GITHUB_WORKSPACE", str(workspace))
        monkeypatch.setenv("GITHUB_REPOSITORY", "acme/app")
        monkeypatch.setenv("AGENT_CONFIG_PATH", "agent-config-lane.yaml")

        roster = load_agent_roster()

        assert roster.describe() == f"roster from {roster.config_file}, layer project"
        assert roster.config_file.endswith("agent-config-lane.yaml")
