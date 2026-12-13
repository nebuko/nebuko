"""Claude Code structured closing output (opt-in ``structured_output``).

The closing turn may fill the step's output contract through the SDK's
``output_format``. These tests run the channel against a fake session; the
resume path is checked against a ``ClaudeCodeSession`` with a fake client.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from claude_agent_sdk import ClaudeAgentOptions

from nebuko.engine.finalize import NOT_APPLICABLE, OutputContract
from nebuko.engine.harness.claude_code import (
    FINALIZE_TOOL,
    STRUCTURED_OUTPUT_TOOL,
    ClaudeCodeClosingChannel,
    ClaudeCodeHarness,
    ClaudeCodeSession,
    _structured_failure,
    _ToolPolicy,
)
from nebuko.engine.harness.engine_tools import FinalizeSink
from nebuko.engine.ledger import LEDGER_FIELD, LEDGER_MISSING_NOTICE, LEDGER_RETRY_PROMPT
from nebuko.engine.lib.config import OutputField
from nebuko.engine.lib.config.sub_domains.agent_config.agent_config import AgentConfig

#: The shipped ``requirements`` field is a text field holding a markdown ledger.
LEDGER_TABLE = (
    "| ID | Kind | Statement | Source | Origin |\n|---|---|---|---|---|\n"
    "| R1 | R | The plan covers the schema | issue | body |"
)
LEDGER_HEADER_ONLY = "| ID | Kind | Statement | Source | Origin |\n|---|---|---|---|---|"
PROSE = (
    "<!-- nebuko:section headline -->\nProse\n<!-- /nebuko:section -->\n"
    f"<!-- nebuko:section {LEDGER_FIELD} -->\n{LEDGER_TABLE}\n<!-- /nebuko:section -->"
)
PROSE_WITHOUT_LEDGER = "<!-- nebuko:section headline -->\nProse\n<!-- /nebuko:section -->"


def _contract() -> OutputContract:
    return OutputContract(
        fields=[
            OutputField(name="headline"),
            OutputField(name=LEDGER_FIELD),
            OutputField(name="notes", type="table", columns=["item", "detail"], required=False),
            OutputField(name="questions", required=False),
        ]
    )


class _ClosingSession:
    """Stands in for ``ClaudeCodeSession``: records policies, prompts and output formats."""

    def __init__(
        self,
        *,
        structured_output: Any = None,
        structured_failure: str | None = None,
        on_turn: Callable[["_ClosingSession"], None] | None = None,
    ) -> None:
        self.sink = FinalizeSink()
        self.structured_output = structured_output
        self.structured_failure = structured_failure
        self.session_id = "session-1"
        self.policies: list[frozenset[str] | None] = []
        self.prompts: list[str] = []
        self.opened: list[dict[str, Any]] = []
        self._on_turn = on_turn

    def set_tool_policy(self, allow: frozenset[str] | None) -> None:
        self.policies.append(allow)

    def open_structured_closing(self, output_format: dict[str, Any]) -> None:
        self.opened.append(output_format)

    def send_message(self, text: str) -> None:
        self.prompts.append(text)

    def run(self, timeout_s: float | None = None) -> None:
        if self._on_turn is not None:
            self._on_turn(self)

    def close(self) -> None:
        pass


class _NoResumeSession(_ClosingSession):
    def open_structured_closing(self, output_format: dict[str, Any]) -> None:
        raise RuntimeError("no Claude Code session id to resume")


def _records(report: str) -> Callable[[_ClosingSession], None]:
    def _record(session: _ClosingSession) -> None:
        session.sink.record({"report": report, "turn_outcome": {"appreciation": "approved"}})

    return _record


class TestOutputSchema:
    def test_schema_is_built_from_the_contract(self) -> None:
        schema = _contract().json_schema()

        assert schema["$schema"] == "http://json-schema.org/draft-07/schema#"
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert schema["required"] == ["headline", LEDGER_FIELD]
        assert schema["properties"]["headline"]["type"] == "string"

    def test_text_ledger_requires_a_ledger_row(self) -> None:
        ledger = _contract().json_schema()["properties"][LEDGER_FIELD]

        assert ledger["type"] == "string"
        assert re.search(ledger["pattern"], LEDGER_TABLE)
        assert not re.search(ledger["pattern"], LEDGER_HEADER_ONLY)

    def test_table_ledger_requires_at_least_one_row(self) -> None:
        contract = OutputContract(
            fields=[
                OutputField(
                    name=LEDGER_FIELD,
                    type="table",
                    columns=["id", "kind", "statement", "source", "origin"],
                )
            ]
        )
        ledger = contract.json_schema()["properties"][LEDGER_FIELD]

        assert ledger["type"] == "array"
        assert ledger["minItems"] == 1
        assert ledger["items"]["required"] == ["id", "kind", "statement", "source", "origin"]
        assert ledger["items"]["additionalProperties"] is False

    def test_optional_table_allows_not_applicable(self) -> None:
        schema = _contract().json_schema()
        notes = schema["properties"]["notes"]

        assert {"type": "string", "enum": [NOT_APPLICABLE]} in notes["anyOf"]
        assert "questions" not in schema["required"]

    def test_schema_omits_required_when_no_field_is_required(self) -> None:
        contract = OutputContract(fields=[OutputField(name="questions", required=False)])

        assert "required" not in contract.json_schema()

    def test_structured_sections_pass_validation_and_render_markers(self) -> None:
        contract = _contract()
        sections = contract.sections_from_structured(
            {"headline": "Done", LEDGER_FIELD: LEDGER_TABLE, "notes": NOT_APPLICABLE}
        )
        contract.validate_sections(sections)
        report = contract.report_from_sections(sections)

        assert "<!-- nebuko:section headline -->\nDone\n<!-- /nebuko:section -->" in report
        assert LEDGER_TABLE in report
        assert contract.ledger_gap(report) is False

    def test_table_rows_render_as_markdown_with_escaped_cells(self) -> None:
        contract = _contract()
        sections = contract.sections_from_structured(
            {"notes": [{"item": "a|b", "detail": "line one"}]}
        )

        assert sections["notes"] == "| item | detail |\n|---|---|\n| a\\|b | line one |"

    def test_structured_ledger_without_rows_is_rejected(self) -> None:
        contract = _contract()
        sections = contract.sections_from_structured(
            {"headline": "Done", LEDGER_FIELD: LEDGER_HEADER_ONLY}
        )

        with pytest.raises(ValueError):
            contract.validate_sections(sections)


class TestToolPolicyGate:
    def test_structured_output_is_denied_on_work_turns(self) -> None:
        policy = _ToolPolicy(structured_ready=lambda: True)

        assert not policy.permits(STRUCTURED_OUTPUT_TOOL)
        assert policy.permits("terminal")

    def test_structured_output_needs_the_closing_allow_list_and_a_finalize_result(self) -> None:
        ready = {"value": False}
        policy = _ToolPolicy(structured_ready=lambda: ready["value"])

        policy.set(frozenset({FINALIZE_TOOL}))
        assert not policy.permits(STRUCTURED_OUTPUT_TOOL)

        policy.set(frozenset({FINALIZE_TOOL, STRUCTURED_OUTPUT_TOOL}))
        assert not policy.permits(STRUCTURED_OUTPUT_TOOL)  # finalize has not run yet
        ready["value"] = True
        assert policy.permits(STRUCTURED_OUTPUT_TOOL)
        assert not policy.permits("terminal")

    def test_default_policy_never_permits_structured_output(self) -> None:
        policy = _ToolPolicy()
        policy.set(frozenset({FINALIZE_TOOL, STRUCTURED_OUTPUT_TOOL}))

        assert not policy.permits(STRUCTURED_OUTPUT_TOOL)


@pytest.mark.parametrize(
    "message, reason",
    [
        (SimpleNamespace(is_error=True, subtype="success", structured_output={}), "is_error"),
        (
            SimpleNamespace(
                is_error=False,
                subtype="error_max_structured_output_retries",
                structured_output=None,
            ),
            "error_max_structured_output_retries",
        ),
        (
            SimpleNamespace(is_error=False, subtype="success", structured_output=None),
            "missing structured_output",
        ),
        (
            SimpleNamespace(is_error=False, subtype="success", structured_output={"headline": "x"}),
            None,
        ),
    ],
)
def test_structured_failure_kinds(message: Any, reason: str | None) -> None:
    assert _structured_failure(message) == reason


class TestClosingChannel:
    def test_structured_output_is_off_by_default(self) -> None:
        session = _ClosingSession(
            structured_output={"headline": "Done", LEDGER_FIELD: LEDGER_TABLE},
            on_turn=_records(PROSE),
        )

        result = ClaudeCodeClosingChannel().elicit(session, _contract())

        assert session.opened == []
        assert session.policies[0] == frozenset({FINALIZE_TOOL})
        assert result.report == PROSE
        assert AgentConfig.model_fields["structured_output"].default is False
        assert ClaudeCodeHarness().make_closing_channel().structured_output is False
        assert ClaudeCodeHarness().capabilities().structured_output is True

    def test_structured_closing_renders_the_report_and_keeps_finalize_routing(self) -> None:
        session = _ClosingSession(
            structured_output={"headline": "Done", LEDGER_FIELD: LEDGER_TABLE},
            on_turn=_records("prose the finalize tool carries"),
        )

        result = ClaudeCodeClosingChannel(structured_output=True).elicit(session, _contract())

        assert "<!-- nebuko:section headline -->\nDone" in result.report
        assert result.outcome is not None
        assert result.outcome.appreciation == "approved"
        assert session.opened[0]["type"] == "json_schema"
        assert session.opened[0]["schema"]["required"] == ["headline", LEDGER_FIELD]
        assert session.policies[0] == frozenset({FINALIZE_TOOL, STRUCTURED_OUTPUT_TOOL})
        assert "StructuredOutput" in session.prompts[0]
        assert session.policies[-1] is None

    @pytest.mark.parametrize(
        "reason", ["is_error", "error_max_structured_output_retries", "missing structured_output"]
    )
    def test_each_structured_failure_falls_back_to_the_prose_markers(self, reason: str) -> None:
        session = _ClosingSession(structured_failure=reason, on_turn=_records(PROSE))

        result = ClaudeCodeClosingChannel(structured_output=True).elicit(session, _contract())

        assert session.opened, "the structured closing turn was attempted"
        assert result.report == PROSE
        assert result.outcome is not None

    def test_structured_closing_that_cannot_resume_falls_back_to_prose(self) -> None:
        session = _NoResumeSession(on_turn=_records(PROSE))

        result = ClaudeCodeClosingChannel(structured_output=True).elicit(session, _contract())

        assert session.policies[0] == frozenset({FINALIZE_TOOL})
        assert result.report == PROSE

    def test_ledger_less_structured_report_takes_the_single_retry(self) -> None:
        session = _ClosingSession(
            structured_output={"headline": "Done", LEDGER_FIELD: LEDGER_HEADER_ONLY},
            on_turn=_records(PROSE_WITHOUT_LEDGER),
        )

        result = ClaudeCodeClosingChannel(structured_output=True).elicit(session, _contract())

        assert len(session.prompts) == 2
        assert session.prompts[1].endswith(LEDGER_RETRY_PROMPT)
        assert LEDGER_MISSING_NOTICE in result.report

    def test_ledger_retry_recovers_when_the_second_turn_has_rows(self) -> None:
        def _second_turn_has_rows(session: _ClosingSession) -> None:
            _records(PROSE_WITHOUT_LEDGER if len(session.prompts) == 1 else PROSE)(session)

        session = _ClosingSession(
            structured_output={"headline": "Done", LEDGER_FIELD: LEDGER_HEADER_ONLY},
            on_turn=_second_turn_has_rows,
        )

        result = ClaudeCodeClosingChannel(structured_output=True).elicit(session, _contract())

        assert len(session.prompts) == 2
        assert LEDGER_MISSING_NOTICE not in result.report
        assert result.report == PROSE


class _DisconnectingClient:
    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None


def test_structured_closing_resumes_the_session_with_output_format() -> None:
    options = ClaudeAgentOptions(permission_mode="acceptEdits")
    session = ClaudeCodeSession(options, FinalizeSink())
    session._client = _DisconnectingClient()
    session._ensure_client()
    session.session_id = "session-1"

    session.open_structured_closing({"type": "json_schema", "schema": {"type": "object"}})

    try:
        assert session.options.resume == "session-1"
        assert session.options.output_format == {
            "type": "json_schema",
            "schema": {"type": "object"},
        }
        assert session._client is None
        assert options.output_format is None
    finally:
        session._loop.call_soon_threadsafe(session._loop.stop)


def test_structured_closing_needs_a_session_id_to_resume() -> None:
    session = ClaudeCodeSession(ClaudeAgentOptions(), FinalizeSink())

    with pytest.raises(RuntimeError):
        session.open_structured_closing({"type": "json_schema", "schema": {}})
