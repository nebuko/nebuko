import pytest

from nebuko.engine.lib.epic import dispatch as dispatch_mod
from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.dispatch import DispatchPlan, claim_and_send, plan_dispatch
from nebuko.engine.lib.epic.lane import LaneError
from nebuko.engine.lib.epic.limits import EpicLimits, Totals, reached
from nebuko.engine.lib.epic.state import EpicState, EpicTask
from nebuko.engine.lib.epic.target import EpicRef

EPIC = EpicRef("owner/repo", 7)


def _task(task_id, state="todo", depends_on=()):
    return EpicTask(
        id=task_id,
        ref=f"owner/repo#{ord(task_id)}",
        title=f"task {task_id}",
        state=state,
        depends_on=list(depends_on),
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
        monkeypatch.setattr(dispatch_mod, "get_issue", fake.get_issue)
        monkeypatch.setattr(dispatch_mod, "update_issue_body", fake.update_issue_body)
        return fake

    return install


def test_plan_starts_ready_tasks_within_the_cap():
    state = EpicState(tasks=[
        _task("a"),
        _task("b"),
        _task("c"),
        _task("d", depends_on=["a"]),
    ])
    plan = plan_dispatch(state, merged=set(), limits=EpicLimits(), totals=Totals())
    assert plan.start == ["a", "b"]
    assert plan.stop_reason is None


def test_dependent_waits_until_its_dependency_is_merged():
    state = EpicState(tasks=[_task("a"), _task("d", depends_on=["a"])])
    before = plan_dispatch(state, merged=set(), limits=EpicLimits(max_concurrent=5), totals=Totals())
    after = plan_dispatch(state, merged={"a"}, limits=EpicLimits(max_concurrent=5), totals=Totals())
    assert before.start == ["a"]
    assert after.start == ["a", "d"]


def test_running_tasks_count_against_the_cap():
    state = EpicState(tasks=[_task("a", state="in_progress"), _task("b")])
    plan = plan_dispatch(state, merged=set(), limits=EpicLimits(max_concurrent=2), totals=Totals())
    assert plan.start == ["b"]


def test_halted_epic_dispatches_nothing():
    state = EpicState(tasks=[_task("a")], halted=True)
    plan = plan_dispatch(state, merged=set(), limits=EpicLimits(), totals=Totals())
    assert plan.start == []
    assert plan.stop_reason


def test_reached_limit_stops_dispatch_with_a_reason():
    limits = EpicLimits(max_child_runs=2)
    assert reached(limits, Totals(child_runs=1)) is None
    assert "child run limit" in reached(limits, Totals(child_runs=2))
    plan = plan_dispatch(EpicState(tasks=[_task("a")]), set(), limits, Totals(child_runs=2))
    assert plan.start == [] and plan.stop_reason


def test_cost_limit_only_applies_when_set():
    assert reached(EpicLimits(), Totals(cost_usd=1e9)) is None
    assert reached(EpicLimits(max_cost_usd=5), Totals(cost_usd=5)) is not None


def test_claim_and_send_starts_each_task_once_with_a_note(fake_epic):
    store = fake_epic(EpicState(tasks=[_task("a"), _task("b")]))
    lane = FakeLane()
    started = claim_and_send(EPIC, DispatchPlan(start=["a"]), lane, "wake-1")
    assert started == ["a"]
    assert lane.sent == [("nebuko-run", {
        "workflow": "epic-task",
        "epic": "owner/repo#7",
        "task": "a",
        "org_repo": "owner/repo",
        "issue_number": ord("a"),
    })]
    state = store.state()
    task = next(t for t in state.tasks if t.id == "a")
    assert task.state == "in_progress"
    assert task.claim == "wake-1"
    assert task.attempts == 1
    assert task.notes == ["dispatched child run https://example.test/run/1"]
    assert state.counters.child_runs == 1


def test_second_claim_on_a_claimed_task_is_refused_when_sequential(fake_epic):
    # Sequential only: the claim is a write plus read-back, not atomic. Concurrent wakes
    # are not serialised yet (see the claim docstring).
    fake_epic(EpicState(tasks=[_task("a")]))
    first, second = FakeLane(), FakeLane()
    plan = DispatchPlan(start=["a"])
    assert claim_and_send(EPIC, plan, first, "wake-1") == ["a"]
    assert claim_and_send(EPIC, plan, second, "wake-2") == []
    assert len(first.sent) == 1
    assert second.sent == []


def test_dispatch_main_is_a_no_op_unless_autonomous(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("dispatch must not read or write the epic while autonomy is off")

    monkeypatch.setattr(dispatch_mod, "_load_limits", lambda *_a, **_k: EpicLimits())
    monkeypatch.setattr(dispatch_mod, "_read", fail)
    assert dispatch_mod.main(["--epic", "1", "--repo", "owner/repo"]) == 0


def test_failed_send_releases_the_claim(fake_epic):
    store = fake_epic(EpicState(tasks=[_task("a")]))
    assert claim_and_send(EPIC, DispatchPlan(start=["a"]), FakeLane(fail=True), "wake-1") == []
    task = store.state().tasks[0]
    assert task.state == "todo"
    assert task.claim is None
    assert task.attempts == 0
    assert store.state().counters.child_runs == 0


def test_task_outside_the_epic_repo_is_not_claimed(fake_epic):
    task = _task("a")
    task.ref = "other/repo#3"
    store = fake_epic(EpicState(tasks=[task]))
    lane = FakeLane()
    assert claim_and_send(EPIC, DispatchPlan(start=["a"]), lane, "wake-1") == []
    assert lane.sent == []
    assert store.state().tasks[0].state == "todo"


def test_repeated_wake_is_skipped_before_any_read_of_the_tasks(monkeypatch):
    state = EpicState(tasks=[_task("a")], wakes=["wake-1"])
    monkeypatch.setattr(dispatch_mod, "_load_limits", lambda *_a, **_k: EpicLimits(autonomous=True))
    monkeypatch.setattr(dispatch_mod, "_read", lambda _epic: ("", state))

    def fail(*_args, **_kwargs):
        raise AssertionError("a handled wake must not collect status or dispatch")

    monkeypatch.setattr(dispatch_mod, "collect_status", fail)
    assert dispatch_mod.main(["--epic", "7", "--repo", "owner/repo", "--wake-id", "wake-1"]) == 0
