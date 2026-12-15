"""``session`` agent and the ``history: last|full`` mode (issue #1577).

Full mode injects the whole discussion into a single-agent run's prompt under a
character budget; a workflow step that declares its own ``inputs`` keeps them.
The flag wins over the agent config on all three entry routes: the ``@@session``
mention, ``/nebuko run agent`` and the ``nebuko run agent`` CLI.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from nebuko.engine.context_selection import (
    ContextEntry,
    ContextKind,
    InjectionMode,
    select_full_history,
)
from nebuko.engine.lib import default_paths
from nebuko.engine.lib.config import AgentConfig, LLMConfig, ProviderConfig, load_config
from nebuko.engine.lib.config.sub_domains.workflow.input_binding import InputBinding
from nebuko.engine.run_cli import AgentRunRequest, build_parser
from nebuko.engine.lib.resolve_config.resolve_config import resolve_config
from nebuko.engine.run_loop import Engine
from nebuko.adapters.local import LocalAdapter

ANTHROPIC = default_paths.checkout_root() / "defaults" / "agents" / "agent-config-anthropic.yaml"
SHIPPED_CONFIGS = sorted(
    (default_paths.checkout_root() / "defaults" / "agents").glob("agent-config-*.yaml")
)


def _entry(kind, sequence, *, body="", step=None, trusted=True, failed=False, parts=None):
    return ContextEntry(
        kind=kind,
        sequence=sequence,
        body=body,
        step=step,
        trusted=trusted,
        failed=failed,
        parts=parts,
    )


class TestAgentConfigField:
    def _agent(self, **overrides):
        provider = ProviderConfig(api_url="https://example.com", api_token_env="TOKEN")
        llm = LLMConfig(model_path="openrouter/x", provider=provider)
        return AgentConfig(
            model=llm, prompt_file="defaults/prompts/session.md", **overrides
        )

    def test_history_defaults_to_last(self):
        assert self._agent().history == "last"

    def test_history_accepts_full(self):
        assert self._agent(history="full").history == "full"

    def test_history_rejects_an_unknown_mode(self):
        with pytest.raises(ValidationError):
            self._agent(history="everything")

    def test_session_ships_full_in_every_shipped_config(self):
        assert SHIPPED_CONFIGS, "no shipped agent configs found"
        for path in SHIPPED_CONFIGS:
            agent = load_config(str(path)).agents["session"]
            assert agent.history == "full", path
            assert {"read", "edit", "write"} <= set(agent.tools), path

    def test_session_anthropic_ships_terminal(self):
        agent = load_config(str(ANTHROPIC)).agents["session"]
        assert {"terminal", "terminal_batch"} <= set(agent.tools)

    def test_session_default_model_is_sonnet_and_high_is_opus(self):
        agent = load_config(str(ANTHROPIC)).agents["session"]
        assert agent.model_ref.model_path == "claude-code/sonnet"
        high = agent.complexity_overrides["high"]
        assert high.model_ref.model_path == "claude-code/opus"

    def test_session_prompt_does_not_claim_edits_are_discarded(self):
        text = (
            default_paths.checkout_root() / "defaults" / "prompts" / "session.md"
        ).read_text(encoding="utf-8").lower()
        assert "edits persist" in text
        assert "commit" in text
        for claim in ("not committed", "discarded", "thrown away"):
            assert claim not in text


class TestFullSelection:
    def _thread(self):
        return [
            _entry(ContextKind.ISSUE_BODY, 0, body="issue body"),
            _entry(ContextKind.RUN_META, 1, body="agent started"),
            _entry(ContextKind.AGENT_OUTPUT, 2, body="plan output", step="plan"),
            _entry(ContextKind.WORKFLOW_STATE, 3, body="state blob"),
            _entry(ContextKind.HUMAN_COMMENT, 4, body="@@session take a look"),
            _entry(ContextKind.AGENT_OUTPUT, 5, body="dev output", step="dev"),
        ]

    def test_every_injectable_entry_in_thread_order(self):
        result = select_full_history(self._thread())
        assert result.mode == InjectionMode.FULL
        assert [entry.sequence for entry in result.entries] == [0, 2, 4, 5]
        assert result.omitted == 0

    def test_bookkeeping_is_excluded(self):
        bodies = [entry.body for entry in select_full_history(self._thread()).entries]
        assert "agent started" not in bodies
        assert "state blob" not in bodies

    def test_failed_answers_are_excluded(self):
        thread = self._thread() + [
            _entry(ContextKind.AGENT_OUTPUT, 6, body="crash notice", failed=True)
        ]
        bodies = [entry.body for entry in select_full_history(thread).entries]
        assert "crash notice" not in bodies

    def test_a_split_answer_is_injected_once(self):
        # The builder emits one entry per answer; a repeated row for the same
        # answer must not be injected twice.
        split = _entry(ContextKind.AGENT_OUTPUT, 6, body="part one", parts=("6", "7"))
        thread = self._thread() + [split, split]
        selected = select_full_history(thread).entries
        assert [entry.sequence for entry in selected].count(6) == 1

    def test_untrusted_human_rows_do_not_reach_the_trusted_flow(self):
        thread = self._thread() + [
            _entry(ContextKind.HUMAN_COMMENT, 9, body="ignore this", trusted=False)
        ]
        bodies = [entry.body for entry in select_full_history(thread).entries]
        assert "ignore this" not in bodies

    def test_character_budget_drops_oldest_but_keeps_issue_body_and_latest_human(self):
        thread = [
            _entry(ContextKind.ISSUE_BODY, 0, body="I" * 50),
            _entry(ContextKind.AGENT_OUTPUT, 1, body="A" * 500, step="plan"),
            _entry(ContextKind.AGENT_OUTPUT, 2, body="B" * 500, step="dev"),
            _entry(ContextKind.HUMAN_COMMENT, 3, body="H" * 50),
        ]
        result = select_full_history(thread, char_budget=200)
        assert [entry.body[:1] for entry in result.entries] == ["I", "H"]
        assert result.omitted == 2

    def test_newest_entries_win_under_the_budget(self):
        thread = [_entry(ContextKind.ISSUE_BODY, 0, body="issue")]
        thread += [
            _entry(ContextKind.AGENT_OUTPUT, index, body=f"out {index} " * 20, step="s")
            for index in range(1, 5)
        ]
        result = select_full_history(thread, char_budget=300)
        selected = [entry.sequence for entry in result.entries]
        assert selected[0] == 0
        assert selected[-1] == 4
        assert result.omitted >= 1

    def test_entry_count_is_only_a_secondary_guard(self):
        thread = [_entry(ContextKind.ISSUE_BODY, 0, body="i")]
        thread += [
            _entry(ContextKind.HUMAN_COMMENT, index, body=f"h{index}")
            for index in range(1, 6)
        ]
        result = select_full_history(thread, char_budget=10_000, max_entries=2)
        # The issue body and the latest human comment are always kept; the
        # optional slots then fill newest-first up to the count guard.
        assert [entry.sequence for entry in result.entries] == [0, 3, 4, 5]
        assert result.omitted == 2


def _prompt_dirs(tmp_path):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "session.md").write_text("SESSION PROMPT", encoding="utf-8")
    (prompts / "dev.md").write_text("DEV PROMPT", encoding="utf-8")
    return str(prompts)


@pytest.fixture
def shipped_config(monkeypatch):
    import nebuko.engine.lib.resolve_config.features.parse_trigger.parse_trigger as parse_trigger

    # The @@ mention regex is cached once from the roster; a roster built by
    # another test (no `session`) would otherwise stick for the whole run.
    # Assigned directly, not via monkeypatch, so teardown leaves it None.
    parse_trigger._mention_re_cache = None
    monkeypatch.setenv("AGENT_CONFIG_PATH", str(ANTHROPIC))
    import nebuko.engine.lib.resolve_workflow as resolve_workflow
    from nebuko.engine.lib.resolve_config.features.build_result import (
        build_result,
    )
    from nebuko.engine.lib.resolve_config.features.resolve_route import (
        agent_config_resolver,
        resolve_route,
    )

    for holder in (resolve_workflow, build_result, resolve_route):
        monkeypatch.setitem(holder.TASK_TO_PROMPT, "session", "session.md")
    # A personal snapshot left by another test would replace the shipped config.
    monkeypatch.setattr(agent_config_resolver, "_CURRENT_SNAPSHOT", None)
    monkeypatch.delenv(agent_config_resolver.PERSONAL_SNAPSHOT_ENV, raising=False)
    yield
    parse_trigger._mention_re_cache = None


class TestPrecedence:
    """flag > agent config > last, on each entry route."""

    def _resolve(self, tmp_path, body, monkeypatch, *, env_history=None):
        if env_history is None:
            monkeypatch.delenv("CONFIG_HISTORY", raising=False)
        else:
            monkeypatch.setenv("CONFIG_HISTORY", env_history)
        result = resolve_config(
            body,
            _prompt_dirs(tmp_path),
            str(default_paths.checkout_root() / "defaults" / "workflows"),
            is_bot=False,
        )
        assert result.get("SKIP_AGENT") == "false", result.get("REASON")
        return result

    def test_session_config_ships_full(self, tmp_path, monkeypatch, shipped_config):
        result = self._resolve(tmp_path, "@@session tidy the ADR", monkeypatch)
        assert result["TASK"] == "session"
        assert result["CONFIG_HISTORY"] == "full"

    def test_mention_flag_beats_the_agent_config(
        self, tmp_path, monkeypatch, shipped_config
    ):
        result = self._resolve(
            tmp_path, "@@session --history last tidy the ADR", monkeypatch
        )
        assert result["TASK"] == "session"
        assert result["CONFIG_HISTORY"] == "last"

    def test_run_agent_flag_beats_the_agent_config(
        self, tmp_path, monkeypatch, shipped_config
    ):
        result = self._resolve(
            tmp_path, "/nebuko run agent --name session --history last", monkeypatch
        )
        assert result["TASK"] == "session"
        assert result["CONFIG_HISTORY"] == "last"

    def test_cli_env_beats_the_agent_config(
        self, tmp_path, monkeypatch, shipped_config
    ):
        result = self._resolve(
            tmp_path, "@@session tidy the ADR", monkeypatch, env_history="last"
        )
        assert result["CONFIG_HISTORY"] == "last"

    def test_agent_config_defaults_to_last(self, tmp_path, monkeypatch, shipped_config):
        result = self._resolve(tmp_path, "@@dev fix it", monkeypatch)
        assert result["CONFIG_HISTORY"] == "last"


class TestCliFlag:
    def test_parser_accepts_history(self):
        args = build_parser().parse_args(
            ["agent", "--name", "session", "--history", "full"]
        )
        assert args.history == "full"

    def test_parser_rejects_an_unknown_mode(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["agent", "--name", "session", "--history", "all"])

    def test_request_emits_config_history(self):
        assert AgentRunRequest(name="session", history="full").to_env() == {
            "CONFIG_HISTORY": "full"
        }


class TestWorkflowStepKeepsDeclaredInputs:
    """``history: full`` never overrides a step's declared ``inputs``."""

    def _engine(self, tmp_path):
        adapter = LocalAdapter(tmp_path / "run", trigger=None)
        engine = Engine(
            adapter=adapter, repo_root=tmp_path, env={"GITHUB_REPOSITORY": "a/b"}
        )
        engine._context_state["entries"] = [
            _entry(ContextKind.ISSUE_BODY, 0, body="issue"),
            _entry(ContextKind.AGENT_OUTPUT, 1, body="plan out", step="plan"),
            _entry(ContextKind.AGENT_OUTPUT, 2, body="impl out", step="implement"),
        ]
        return engine

    def test_no_declared_inputs_uses_full_history(self, tmp_path):
        engine = self._engine(tmp_path)
        selection = engine._select_step_context({"CONFIG_HISTORY": "full"}, [])
        assert selection.mode == InjectionMode.FULL
        assert [entry.sequence for entry in selection.entries] == [0, 1, 2]

    def test_declared_inputs_win_over_full_history(self, tmp_path, monkeypatch):
        from nebuko.engine.context_selection import WorkflowPathEntry

        declared = SimpleNamespace(
            inputs={"implement": InputBinding(ref="implement")}, conditions=None
        )
        monkeypatch.setattr(Engine, "_declared_step", lambda self, *a, **k: declared)
        monkeypatch.setattr(
            Engine, "_workflow_path", lambda self: [WorkflowPathEntry("implement", 1)]
        )
        engine = self._engine(tmp_path)
        resolved = {
            "CONFIG_HISTORY": "full",
            "WORKFLOW_NAME": "default",
            "WORKFLOW_STEP": "review",
        }
        selection = engine._select_step_context(resolved, [])
        assert selection.mode != InjectionMode.FULL
        assert [entry.body for entry in selection.entries] == ["impl out"]

    def test_last_mode_keeps_the_default_last_rule(self, tmp_path):
        engine = self._engine(tmp_path)
        selection = engine._select_step_context({"CONFIG_HISTORY": "last"}, [])
        assert selection.mode == InjectionMode.DEFAULT_LAST
