"""The finalize gate runs the plan validators on both harnesses, with the run's target (issue #1559)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from nebuko.engine.finalize import (
    SECTION_CLOSE,
    SECTION_OPEN,
    OutputContract,
    RouteDecision,
    RunTerminator,
    SectionExtractionError,
)
from nebuko.engine.harness import claude_code, openhands
from nebuko.engine.harness.engine_tools import EngineToolServer, FinalizeSink
from nebuko.engine.lib.config import OutputField
from nebuko.engine.lib.run_context import RunContext

PERSONAL_ENV = {
    "GITHUB_REPOSITORY": "olivier-norture/nebuko-personal",
    "REPO_NAME": "nebuko/nebuko",
    "TARGET_NUMBER": "1558",
}
TASK = {"id": "T1", "title": "Title", "body": "Body", "depends_on": []}
GOOD = "<epicPlan>\n" + json.dumps({"tasks": [TASK]}) + "\n</epicPlan>"
WRONG_EPIC = (
    "<epicPlan>\n"
    + json.dumps({"epic": 1550, "tasks": [{**TASK, "repo": "nebuko/nebuko"}]})
    + "\n</epicPlan>"
)
RUNNER_TASK = (
    "<epicPlan>\n"
    + json.dumps({"tasks": [{**TASK, "repo": "olivier-norture/nebuko-personal"}]})
    + "\n</epicPlan>"
)


def _contract(validator: str = "epic_plan") -> OutputContract:
    return OutputContract(fields=[OutputField(name="epic_plan", validator=validator)])


def _section(body: str) -> str:
    return f"{SECTION_OPEN.format(name='epic_plan')}\n{body}\n{SECTION_CLOSE}"


@pytest.fixture
def personal_lane(monkeypatch):
    for key, value in PERSONAL_ENV.items():
        monkeypatch.setenv(key, value)
    return RunContext.from_env(PERSONAL_ENV)


def _server() -> EngineToolServer:
    sink = FinalizeSink()
    return EngineToolServer(role_name="architect", agent_cfg=None, agent_context=None, sink=sink)


def _finalize(server: EngineToolServer, report: str) -> dict:
    args = {"report": report, "turn_outcome": {"appreciation": "approved"}}
    return asyncio.run(server._finalize(args))


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _closing_claude_code(monkeypatch, contract, reports):
    """Run the Claude Code closing channel; each report is one ``finalize`` tool call in the turn."""
    server = _server()
    session = SimpleNamespace(sink=server.sink, set_tool_policy=lambda policy: None)
    results: list[dict] = []

    def fake_drive(_session, _prompt):
        for report in reports:
            results.append(_finalize(server, report))

    monkeypatch.setattr(claude_code, "drive_turn", fake_drive)
    closing = claude_code.ClaudeCodeClosingChannel().elicit(session, contract)
    return closing, results


def test_claude_code_refuses_a_wrong_epic_with_a_retryable_error_then_takes_the_fix(monkeypatch, personal_lane):
    closing, results = _closing_claude_code(
        monkeypatch, _contract(), [_section(WRONG_EPIC), _section(GOOD)]
    )

    assert results[0].get("is_error") is True
    assert "1550" in _text(results[0]) and "1558" in _text(results[0])
    assert "is_error" not in results[1]
    assert closing.report == _section(GOOD)


def test_claude_code_refuses_a_task_on_the_runner_repo(monkeypatch, personal_lane):
    _, results = _closing_claude_code(monkeypatch, _contract(), [_section(RUNNER_TASK), _section(GOOD)])

    assert results[0].get("is_error") is True
    assert "personal runner repo" in _text(results[0])


def test_claude_code_accepts_the_second_invalid_attempt_as_the_openhands_path_does(monkeypatch, personal_lane):
    closing, results = _closing_claude_code(
        monkeypatch, _contract(), [_section(WRONG_EPIC), _section(WRONG_EPIC)]
    )

    assert results[0].get("is_error") is True
    assert "is_error" not in results[1]
    assert closing.report.endswith(_section(WRONG_EPIC))


def test_claude_code_marks_a_report_recorded_after_a_second_failure(monkeypatch, personal_lane):
    closing, results = _closing_claude_code(
        monkeypatch, _contract(), [_section(WRONG_EPIC), _section(WRONG_EPIC)]
    )

    assert closing.report.startswith(
        "⚠️ Section 'epic_plan' failed validation after one retry: "
    )
    assert "Do not approve this plan as is." in closing.report.splitlines()[0]
    assert "1550" in closing.report.splitlines()[0]


def test_both_backends_refuse_the_same_bad_section(monkeypatch, personal_lane):
    with pytest.raises(SectionExtractionError) as openhands_refusal:
        RunTerminator(_contract(), ctx=personal_lane).finalize(
            RouteDecision(appreciation="approved"), _section(WRONG_EPIC)
        )
    _, results = _closing_claude_code(monkeypatch, _contract(), [_section(WRONG_EPIC)])

    assert str(openhands_refusal.value) in _text(results[0])


def test_claude_code_sink_carries_the_run_context(monkeypatch, personal_lane):
    seen: list = []
    server = _server()
    session = SimpleNamespace(sink=server.sink, set_tool_policy=lambda policy: None)
    monkeypatch.setattr(claude_code, "drive_turn", lambda _s, _p: seen.append(server.sink.ctx))

    claude_code.ClaudeCodeClosingChannel().elicit(session, _contract())

    assert seen == [personal_lane]
    assert seen[0].runner_repo == "olivier-norture/nebuko-personal"


def test_openhands_terminator_gets_the_run_context(monkeypatch, personal_lane):
    captured: list = []
    real = openhands.RunTerminator

    class SpyTerminator(real):
        def __init__(self, *args, **kwargs):
            captured.append(kwargs.get("ctx"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(openhands, "RunTerminator", SpyTerminator)
    monkeypatch.setattr(openhands, "run_closing_turn", lambda conversation, prompt: None)
    monkeypatch.setattr(openhands, "_finalize_turn_text", lambda conversation: _section(GOOD))
    monkeypatch.setattr(openhands, "finalize_route", lambda conversation: RouteDecision(appreciation="approved"))

    openhands.OpenHandsClosingChannel()._elicit_sections(SimpleNamespace(), _contract(), "prompt")

    assert captured == [personal_lane]
