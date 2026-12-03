"""A required ``requirements`` ledger with no ledger row is retried once, then noted (ADR-0016)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from nebuko.engine.finalize import (
    SECTION_CLOSE,
    SECTION_OPEN,
    OutputContract,
    RunTerminator,
    SectionExtractionError,
)
from nebuko.engine.harness import claude_code
from nebuko.engine.harness.engine_tools import FinalizeSink
from nebuko.engine.ledger import LEDGER_MISSING_NOTICE, ledger_rows_missing
from nebuko.engine.lib.config import OutputField

FIXTURE = Path(__file__).parent / "ledger_fixtures" / "issue_1322_requirements.md"
PROSE = "The analysis found several requirements, described in prose only."


def _contract(required: bool = True) -> OutputContract:
    return OutputContract(
        fields=[
            OutputField(name="headline", title=True, required=False),
            OutputField(name="requirements", collapsed=True, required=required),
            OutputField(name="assumptions", required=False),
        ]
    )


def _wire(**bodies: str) -> str:
    return "\n".join(
        f"{SECTION_OPEN.format(name=name)}\n{body}\n{SECTION_CLOSE}"
        for name, body in bodies.items()
    )


def test_real_four_column_ledger_has_rows():
    assert not ledger_rows_missing(FIXTURE.read_text(encoding="utf-8"))


def test_prose_and_absent_sections_are_missing():
    assert ledger_rows_missing(PROSE)
    assert ledger_rows_missing(None)


def test_validate_sections_refuses_ledgerless_required_field():
    with pytest.raises(SectionExtractionError, match="no ledger rows"):
        _contract().validate_sections({"requirements": PROSE})


def test_validate_sections_accepts_real_ledger():
    _contract().validate_sections({"requirements": FIXTURE.read_text(encoding="utf-8")})


def test_optional_ledger_field_is_not_enforced():
    _contract(required=False).validate_sections({"requirements": PROSE})


def test_salvage_names_the_missing_ledger():
    turn_text = _wire(assumptions="We assume the default.", requirements=PROSE)
    report = RunTerminator(_contract()).salvage(turn_text)
    assert LEDGER_MISSING_NOTICE in report.sections["requirements"]
    assert PROSE in report.sections["requirements"]


def test_raw_report_notice_lands_inside_ledger_section():
    raw = _wire(requirements=PROSE)
    noted = _contract().with_ledger_notice(raw)
    assert noted.index(LEDGER_MISSING_NOTICE) < noted.index(SECTION_CLOSE)


def test_raw_report_without_ledger_section_gets_one():
    noted = _contract().with_ledger_notice(_wire(assumptions="x"))
    assert f"{SECTION_OPEN.format(name='requirements')}\n{LEDGER_MISSING_NOTICE}" in noted


class _Session(SimpleNamespace):
    def set_tool_policy(self, policy):
        return None


def _closing_session(reports: list[str]):
    sink = FinalizeSink()
    session = _Session(sink=sink, calls=[])

    def fake_drive(_session, _prompt):
        session.calls.append(_prompt)
        sink.record({"report": reports[len(session.calls) - 1], "turn_outcome": {"appreciation": "approved"}})

    return session, fake_drive


def test_claude_code_retries_once_then_accepts_ledger(mocker):
    session, drive = _closing_session([_wire(requirements=PROSE), _wire(requirements=FIXTURE.read_text(encoding="utf-8"))])
    mocker.patch.object(claude_code, "drive_turn", side_effect=drive)
    result = claude_code.ClaudeCodeClosingChannel().elicit(session, _contract())
    assert len(session.calls) == 2
    assert not _contract().ledger_gap(result.report)


def test_claude_code_notes_missing_ledger_after_retry(mocker):
    session, drive = _closing_session([_wire(requirements=PROSE), _wire(requirements=PROSE)])
    mocker.patch.object(claude_code, "drive_turn", side_effect=drive)
    result = claude_code.ClaudeCodeClosingChannel().elicit(session, _contract())
    assert len(session.calls) == 2
    assert LEDGER_MISSING_NOTICE in result.report


def test_claude_code_without_finalize_returns_empty(mocker):
    session = _Session(sink=FinalizeSink(), calls=[])
    mocker.patch.object(claude_code, "drive_turn", side_effect=lambda s, p: s.calls.append(p))
    result = claude_code.ClaudeCodeClosingChannel().elicit(session, _contract())
    assert len(session.calls) == 1
    assert result.report == ""
