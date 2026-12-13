"""``epic-wake``: a finished ``epic-task`` run wakes its epic (#1568 §3)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic import wake as wake_mod
from nebuko.engine.lib.epic.issues import marker
from nebuko.engine.lib.epic.lane import LaneError
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.epic.target import EpicRef
from nebuko.engine.lib.workflow_state import (
    Appreciation,
    HoldKind,
    IncompleteReason,
    TurnOutcome,
    TurnStatus,
)
from nebuko.engine.models import ExitCode, RunOutcome, SkipKind

EPIC = EpicRef("owner/project", 7)


def _approved() -> TurnOutcome:
    return TurnOutcome(status=TurnStatus.COMPLETED, appreciation=Appreciation.APPROVED)


def _held() -> TurnOutcome:
    return TurnOutcome(
        status=TurnStatus.COMPLETED,
        appreciation=Appreciation.HOLD,
        hold_kind=HoldKind.AWAITING_INPUT,
    )


def _failed() -> TurnOutcome:
    return TurnOutcome.for_incomplete(IncompleteReason.FAILURE, note="retry budget exhausted")


def _outcome(exit_code: ExitCode, turn_outcome=None, skip_kind=None) -> RunOutcome:
    return RunOutcome(
        exit_code=exit_code,
        turn_outcome=turn_outcome,
        prompt=None,
        posted_body=None,
        state=None,
        phases=(),
        skip_kind=skip_kind,
    )


class FakeEpic:
    """An in-memory epic body behind ``get_issue`` / ``update_issue_body``."""

    def __init__(self, state):
        self.body = region.replace("Epic body\n", state)

    def get_issue(self, repo, number, transport=None):
        return {"body": self.body}

    def update_issue_body(self, repo, number, body, transport=None):
        self.body = body
        return True

    def state(self):
        return region.extract(self.body)


class FakeLane:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    def send(self, event_type, payload):
        if self.fail:
            raise LaneError("refused")
        self.sent.append((event_type, payload))
        return "https://example.test/run/1"


@pytest.fixture
def fake_epic(monkeypatch):
    def install(state):
        fake = FakeEpic(state)
        monkeypatch.setattr(wake_mod, "get_issue", fake.get_issue)
        monkeypatch.setattr(wake_mod, "update_issue_body", fake.update_issue_body)
        return fake

    return install


def _child_body() -> str:
    return f"Task text\n\nPart of owner/project#7\n\n{marker('owner/project', 7, 't1')}\n"


def test_find_epic_reads_the_marker_from_the_child_body():
    assert wake_mod.find_epic(_child_body()) == EPIC


def test_a_body_without_a_marker_names_no_epic():
    assert wake_mod.find_epic("just an issue") is None


def test_wake_payload_asks_for_the_epic_workflow_and_names_the_child():
    payload = wake_mod.payload(EPIC, "held", "run-9")
    assert payload["prompt_body"] == "/nebuko run workflow --name epic"
    assert payload["org_repo"] == "owner/project"
    assert payload["issue_number"] == 7
    assert payload["actor"] == "owner"
    assert (payload["wake"], payload["wake_reason"], payload["child_run"]) == (
        "epic",
        "held",
        "run-9",
    )


def test_wake_key_names_epic_reason_and_child():
    assert wake_mod.wake_key(EPIC, "approved", "run-9") == "owner/project#7:approved:run-9"


@pytest.mark.parametrize(
    "outcome, reason",
    [
        (_outcome(ExitCode.ADVANCE, _approved()), None),
        (_outcome(ExitCode.ADVANCE, _approved(), skip_kind=SkipKind.NO_NEXT_AGENT), "approved"),
        (_outcome(ExitCode.ERROR, _failed()), None),
        (_outcome(ExitCode.HOLD, _held()), "held"),
        (_outcome(ExitCode.ADVANCE, _held()), "held"),
        (_outcome(ExitCode.ADVANCE, skip_kind=SkipKind.HUMAN_GATE_HOLD), "held"),
        (_outcome(ExitCode.ADVANCE, _approved(), skip_kind=SkipKind.TERMINAL), "approved"),
        (_outcome(ExitCode.TERMINAL, _failed(), skip_kind=SkipKind.CONFIG_ERROR), "failed"),
        (_outcome(ExitCode.ADVANCE, skip_kind=SkipKind.NO_NEXT_AGENT), "failed"),
    ],
    ids=[
        "advancing-step",
        "engine-error",
        "hold-exit",
        "hold-skip",
        "gate-hold",
        "approved-terminal",
        "retry-exhausted",
        "no-next-agent",
        "no-next-agent-approved",
    ],
)
def test_wake_reason_follows_the_terminal_state(outcome, reason):
    assert wake_mod.wake_reason(outcome) == reason


def test_a_declared_finish_wakes_without_a_skip_kind():
    # epic-task's review declares `next: null`: ADVANCE with no skip kind, and the
    # engine's own terminal verdict is the only fact that makes it a wake.
    assert wake_mod.wake_reason(_outcome(ExitCode.ADVANCE, _approved()), terminal=True) == (
        "approved"
    )


def test_send_wake_records_the_key_and_dispatches_once(fake_epic):
    store = fake_epic(EpicState())
    lane = FakeLane()
    assert wake_mod.send_wake(EPIC, "approved", "run-9", lane) is True
    assert wake_mod.send_wake(EPIC, "approved", "run-9", lane) is False
    assert lane.sent == [("nebuko-run", wake_mod.payload(EPIC, "approved", "run-9"))]
    assert store.state().wakes == ["owner/project#7:approved:run-9"]


def test_a_refused_wake_releases_its_key_so_it_can_be_retried(fake_epic):
    store = fake_epic(EpicState())
    with pytest.raises(LaneError):
        wake_mod.send_wake(EPIC, "failed", "run-9", FakeLane(fail=True))
    assert store.state().wakes == []
    lane = FakeLane()
    assert wake_mod.send_wake(EPIC, "failed", "run-9", lane) is True
    assert len(lane.sent) == 1


def test_the_wake_list_keeps_the_newest_keys(fake_epic):
    fake = fake_epic(EpicState(wakes=[f"old-{i}" for i in range(wake_mod.WAKE_WINDOW)]))

    def add(current: EpicState) -> EpicState:
        return current.model_copy(
            update={"wakes": [*current.wakes, "new"][-wake_mod.WAKE_WINDOW:]}
        )

    wake_mod._write(EPIC, add)
    wakes = fake.state().wakes
    assert wakes[-1] == "new"
    assert len(wakes) == wake_mod.WAKE_WINDOW
    assert "old-0" not in wakes


@pytest.mark.parametrize(
    "overrides",
    [
        {"workflow": "epic"},
        {"workflow": ""},
        {"issue_number": None},
        {"issue_body": "no marker here"},
    ],
    ids=["not-a-child", "no-workflow", "no-issue", "no-marker"],
)
def test_maybe_send_wake_sends_nothing_without_a_child_and_its_epic(fake_epic, overrides):
    fake_epic(EpicState())
    lane = FakeLane()
    params = {
        "workflow": "epic-task",
        "repo": "owner/project",
        "issue_number": 42,
        "issue_body": _child_body(),
        **overrides,
    }
    sent = wake_mod.maybe_send_wake(
        _outcome(ExitCode.TERMINAL, _approved()),
        lane=lane,
        reads=lambda *_args: None,
        **params,
    )
    assert sent is False
    assert lane.sent == []


def test_maybe_send_wake_wakes_the_epic_of_a_terminal_child(fake_epic):
    store = fake_epic(EpicState())
    lane = FakeLane()
    sent = wake_mod.maybe_send_wake(
        _outcome(ExitCode.HOLD, _held()),
        workflow="epic-task",
        repo="owner/project",
        issue_number=42,
        issue_body=_child_body(),
        env={"GITHUB_RUN_ID": "run-77"},
        lane=lane,
    )
    assert sent is True
    assert lane.sent[0][1]["wake_reason"] == "held"
    assert lane.sent[0][1]["child_run"] == "run-77"
    assert store.state().wakes == ["owner/project#7:held:run-77"]


def test_maybe_send_wake_reads_the_body_when_the_trigger_carried_none(fake_epic):
    fake_epic(EpicState())
    lane = FakeLane()
    sent = wake_mod.maybe_send_wake(
        _outcome(ExitCode.TERMINAL, _approved()),
        workflow="epic-task",
        repo="owner/project",
        issue_number=42,
        env={"GITHUB_RUN_ID": "run-77"},
        reads=lambda *_args: {"body": _child_body()},
        lane=lane,
    )
    assert sent is True
    assert lane.sent[0][1]["issue_number"] == 7


def test_maybe_send_wake_resolves_the_lane_when_none_is_given(fake_epic, monkeypatch):
    store = fake_epic(EpicState())
    lane = FakeLane()
    seen = []

    def fake_resolve(env):
        seen.append(env)
        return lane

    monkeypatch.setattr(wake_mod, "resolve_lane", fake_resolve)
    sent = wake_mod.maybe_send_wake(
        _outcome(ExitCode.TERMINAL, _approved()),
        workflow="epic-task",
        repo="owner/project",
        issue_number=42,
        issue_body=_child_body(),
        env={"GITHUB_RUN_ID": "run-77"},
    )
    assert sent is True
    assert seen == [{"GITHUB_RUN_ID": "run-77"}]
    assert lane.sent[0][1]["wake_reason"] == "approved"
    assert store.state().wakes == ["owner/project#7:approved:run-77"]


def test_a_lane_that_cannot_be_resolved_never_raises_out_of_the_choke_point(
    fake_epic, monkeypatch
):
    store = fake_epic(EpicState())

    def refusing_resolve(_env):
        raise LaneError("no token")

    monkeypatch.setattr(wake_mod, "resolve_lane", refusing_resolve)
    assert wake_mod.maybe_send_wake(
        _outcome(ExitCode.TERMINAL, _approved()),
        workflow="epic-task",
        repo="owner/project",
        issue_number=42,
        issue_body=_child_body(),
        env={"GITHUB_RUN_ID": "run-77"},
    ) is False
    assert store.state().wakes == []


def test_a_refused_wake_never_raises_out_of_the_choke_point(fake_epic):
    fake_epic(EpicState())

    class Refusing:
        def send(self, *_args, **_kwargs):
            raise LaneError("refused")

    assert wake_mod.maybe_send_wake(
        _outcome(ExitCode.TERMINAL, _approved()),
        workflow="epic-task",
        repo="owner/project",
        issue_number=42,
        issue_body=_child_body(),
        env={"GITHUB_RUN_ID": "run-77"},
        lane=Refusing(),
    ) is False


def test_the_wake_carries_the_child_issue_note_and_review_rounds(fake_epic):
    fake_epic(EpicState())
    lane = FakeLane()
    outcome = replace(
        _outcome(ExitCode.HOLD, _held()),
        state=SimpleNamespace(
            turn_outcome=_held(),
            history=[SimpleNamespace(step="review") for _ in range(4)],
        ),
    )
    assert wake_mod.maybe_send_wake(
        outcome,
        workflow="epic-task",
        repo="owner/project",
        issue_number=42,
        issue_body=_child_body(),
        env={"GITHUB_RUN_ID": "run-77"},
        lane=lane,
    ) is True
    payload = lane.sent[0][1]
    assert (payload["child_issue"], payload["review_rounds"]) == (42, 4)
    assert payload["wake_note"] == ""
