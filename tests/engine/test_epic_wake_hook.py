"""The engine's wake choke point: ``epic-task`` runs wake their epic (#1568 §3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from nebuko.engine.lib.epic import wake as wake_mod
from nebuko.engine.lib.epic.issues import marker
from nebuko.engine.models import ExitCode, RunOutcome, SkipKind, Trigger
from nebuko.engine.run_loop import Engine
from nebuko.adapters.local import LocalAdapter
from nebuko.engine.paths import repo_root

CHILD_BODY = f"Task\n\nPart of owner/project#7\n\n{marker('owner/project', 7, 't1')}\n"


def _outcome(exit_code: ExitCode = ExitCode.TERMINAL) -> RunOutcome:
    return RunOutcome(
        exit_code=exit_code,
        turn_outcome=None,
        prompt=None,
        posted_body=None,
        state=None,
        phases=(),
    )


def _engine(tmp_path, *, body: str = CHILD_BODY, number: int = 42) -> Engine:
    trigger = Trigger(
        author="owner",
        body="/nebuko run workflow --name epic-task",
        type="repository_dispatch",
        number=number,
        issue_body=body,
    )
    adapter = LocalAdapter(tmp_path / "run", trigger=trigger)
    return Engine(
        adapter=adapter,
        repo_root=repo_root(),
        env={"GITHUB_REPOSITORY": "owner/project", "REPO_NAME": "owner/project", "GITHUB_RUN_ID": "77"},
    )


@pytest.fixture
def captured(monkeypatch):
    calls: list[dict] = []

    def fake(outcome, **kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(wake_mod, "maybe_send_wake", fake)
    return calls


def test_an_epic_task_run_passes_its_epic_marker_to_the_wake(
    tmp_path, captured, monkeypatch
):
    engine = _engine(tmp_path)
    monkeypatch.setattr(Engine, "_resolved_config", lambda self: {"WORKFLOW_NAME": "epic-task"})
    monkeypatch.setattr(Engine, "_step_is_terminal", lambda *_args, **_kwargs: True)

    engine._maybe_wake_epic(_outcome())

    assert len(captured) == 1
    call = captured[0]
    assert call["workflow"] == "epic-task"
    assert call["repo"] == "owner/project"
    assert call["issue_number"] == 42
    assert call["issue_body"] == CHILD_BODY
    assert call["terminal"] is True
    assert call["env"]["GITHUB_RUN_ID"] == "77"


def test_a_non_epic_task_workflow_is_passed_through_unchanged(tmp_path, captured, monkeypatch):
    engine = _engine(tmp_path)
    monkeypatch.setattr(Engine, "_resolved_config", lambda self: {"WORKFLOW_NAME": "default"})
    monkeypatch.setattr(Engine, "_step_is_terminal", lambda *_args, **_kwargs: True)

    engine._maybe_wake_epic(_outcome())
    # The engine passes the run's facts; the wake module decides whether to send.
    assert captured[0]["workflow"] == "default"


def test_an_advancing_step_is_reported_as_not_terminal(tmp_path, captured, monkeypatch):
    engine = _engine(tmp_path)
    monkeypatch.setattr(Engine, "_resolved_config", lambda self: {"WORKFLOW_NAME": "epic-task"})
    monkeypatch.setattr(Engine, "_step_is_terminal", lambda *_args, **_kwargs: False)

    engine._maybe_wake_epic(_outcome(ExitCode.ADVANCE))
    assert captured[0]["terminal"] is False


def test_a_workflow_end_skip_counts_as_terminal(tmp_path, captured, monkeypatch):
    engine = _engine(tmp_path)
    monkeypatch.setattr(Engine, "_resolved_config", lambda self: {"WORKFLOW_NAME": "epic-task"})
    monkeypatch.setattr(Engine, "_step_is_terminal", lambda *_args, **_kwargs: False)
    outcome = RunOutcome(
        exit_code=ExitCode.ADVANCE,
        turn_outcome=None,
        prompt=None,
        posted_body=None,
        state=None,
        phases=(),
        skip_kind=SkipKind.NO_NEXT_AGENT,
    )

    engine._maybe_wake_epic(outcome)
    assert captured[0]["terminal"] is True


def test_the_wake_hook_never_breaks_the_run(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    monkeypatch.setattr(Engine, "_resolved_config", lambda self: {"WORKFLOW_NAME": "epic-task"})

    def boom(*_args, **_kwargs):
        raise RuntimeError("lane exploded")

    monkeypatch.setattr(wake_mod, "maybe_send_wake", boom)
    monkeypatch.setattr(Engine, "_step_is_terminal", lambda *_args, **_kwargs: True)

    # `run` calls this after the outcome exists; a wake failure must not surface.
    engine._maybe_wake_epic(_outcome())
