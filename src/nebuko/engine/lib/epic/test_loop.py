"""The epic loop: tasks run one after the other, in this process (#1607)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nebuko.engine.lib.epic import loop as loop_mod
from nebuko.engine.lib.epic import publish_docs
from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.limits import EpicLimits, Totals
from nebuko.engine.lib.epic.loop import LoopPlan, TaskResult, classify, plan_next, runnable
from nebuko.engine.lib.epic.state import EpicState, EpicTask
from nebuko.engine.lib.epic.target import EpicRef
from nebuko.engine.models import ExitCode, RunOutcome, SkipKind

EPIC = EpicRef("owner/repo", 7)


def _task(task_id, state="todo", depends_on=(), attempts=0):
    return EpicTask(
        id=task_id,
        ref=f"owner/repo#{10 + ord(task_id[-1])}",
        title=f"task {task_id}",
        state=state,
        depends_on=list(depends_on),
        attempts=attempts,
    )


def _outcome(code=ExitCode.ADVANCE, appreciation="approved", skip_kind=None, history=()):
    turn = SimpleNamespace(appreciation=appreciation, note="")
    state = SimpleNamespace(history=list(history), pull_request=None)
    return RunOutcome(
        exit_code=code,
        turn_outcome=turn,
        prompt=None,
        posted_body=None,
        state=state,
        phases=(),
        skip_kind=skip_kind,
    )


def _review(appreciation):
    return SimpleNamespace(
        step="review", turn_outcome=SimpleNamespace(appreciation=appreciation)
    )


class TestPlan:
    def test_tasks_run_in_list_order(self):
        state = EpicState(tasks=[_task("t1"), _task("t2")])
        plan = plan_next(state, set(), EpicLimits(), Totals())
        assert plan == LoopPlan(task_id="t1", resume=False)

    def test_the_next_task_is_picked_after_the_first_is_done(self):
        state = EpicState(tasks=[_task("t1", state="done"), _task("t2")])
        assert plan_next(state, set(), EpicLimits(), Totals()).task_id == "t2"

    def test_a_dependent_waits_for_a_merged_dependency(self):
        # A diverged dependency holds no merged PR, so its dependent never runs.
        state = EpicState(tasks=[_task("t1", state="diverged"), _task("t2", depends_on=["t1"])])
        waiting = plan_next(state, set(), EpicLimits(), Totals())
        assert waiting.task_id is None and "depends on" in waiting.stop_reason
        merged = plan_next(state, {"t1"}, EpicLimits(), Totals())
        assert merged.task_id == "t2"

    def test_a_dashboard_done_without_merge_does_not_release_a_dependent(self):
        # The row turns ``done`` when the child is approved; only the merge releases.
        state = EpicState(
            tasks=[_task("t1", state="done"), _task("t2", depends_on=["t1"])]
        )
        waiting = plan_next(state, set(), EpicLimits(), Totals())
        assert waiting.task_id is None and "t2 depends on t1" in waiting.stop_reason
        assert plan_next(state, {"t1"}, EpicLimits(), Totals()).task_id == "t2"

    def test_an_independent_listed_after_a_waiting_dependent_still_runs(self):
        state = EpicState(
            tasks=[
                _task("t1", state="diverged"),
                _task("t2", depends_on=["t1"]),
                _task("t3"),
            ]
        )
        assert plan_next(state, set(), EpicLimits(), Totals()).task_id == "t3"
        assert runnable(state, set()) == ["t3"]

    def test_a_blocked_task_still_stops_the_loop_before_a_later_independent(self):
        state = EpicState(tasks=[_task("t1", state="blocked"), _task("t2")])
        plan = plan_next(state, set(), EpicLimits(), Totals())
        assert plan.task_id is None and "t1 is blocked" in plan.stop_reason

    def test_a_gated_or_interrupted_task_resumes(self):
        state = EpicState(tasks=[_task("t1", state="gated"), _task("t2", state="in_progress")])
        assert plan_next(state, set(), EpicLimits(), Totals()).resume is True

    def test_a_task_not_in_the_list_is_never_picked(self):
        state = EpicState(tasks=[_task("t1", state="done")])
        plan = plan_next(state, {"t9"}, EpicLimits(), Totals())
        assert plan.task_id is None and plan.stop_reason is None

    @pytest.mark.parametrize(
        "state,limits,totals",
        [
            (EpicState(tasks=[_task("t1")], halted=True), EpicLimits(), Totals()),
            (EpicState(tasks=[_task("t1")]), EpicLimits(max_child_runs=1), Totals(child_runs=1)),
            (EpicState(tasks=[_task("t1", state="blocked")]), EpicLimits(), Totals()),
        ],
    )
    def test_a_stop_condition_ends_the_loop(self, state, limits, totals):
        plan = plan_next(state, set(), limits, totals)
        assert plan.task_id is None and plan.stop_reason


class TestClassify:
    def test_an_approved_terminal_run_is_done(self):
        assert classify(_outcome(appreciation="approved"), EpicLimits()).kind == "done"

    def test_a_declared_finish_skip_is_done(self):
        outcome = _outcome(appreciation="", skip_kind=SkipKind.TERMINAL)
        assert classify(outcome, EpicLimits()).kind == "done"

    def test_a_hold_is_gated(self):
        outcome = _outcome(code=ExitCode.HOLD, appreciation="hold")
        assert classify(outcome, EpicLimits()).kind == "gated"

    def test_a_broken_run_is_mechanical(self):
        assert classify(_outcome(code=ExitCode.ERROR), EpicLimits()).kind == "mechanical"

    def test_review_rounds_at_the_cap_fail_the_task(self):
        outcome = _outcome(history=[_review("rejected")] * 4)
        result = classify(outcome, EpicLimits(max_review_rounds=4))
        assert (result.kind, result.review_rounds) == ("failed", 4)


class FakeEpic:
    """An in-memory epic body behind ``get_issue`` / ``update_issue_body``."""

    def __init__(self, state):
        self.body = region.replace("Epic body\n", state)
        self.posted: list[str] = []

    def get_issue(self, repo, number, transport=None):
        return {"body": self.body}

    def update_issue_body(self, repo, number, body, transport=None):
        self.body = body
        return True

    def post_comment(self, repo, number, body, transport=None):
        self.posted.append(body)
        return {"id": 1}

    def state(self):
        return region.extract(self.body)


@pytest.fixture
def epic(monkeypatch):
    def install(state, merged=()):
        fake = FakeEpic(state)
        monkeypatch.setattr(loop_mod, "get_issue", fake.get_issue)
        monkeypatch.setattr(loop_mod, "update_issue_body", fake.update_issue_body)
        monkeypatch.setattr(loop_mod, "post_comment", fake.post_comment)
        monkeypatch.setattr(
            loop_mod, "collect_status", lambda *_a, **_k: {"refs": list(merged)}
        )
        monkeypatch.setattr(loop_mod, "_load_limits", lambda *_a, **_k: EpicLimits(autonomous=True))
        monkeypatch.setattr(loop_mod, "resolve_target", lambda _args: ("owner/repo", 7))
        return fake

    return install


def _run_loop(monkeypatch, outcomes):
    """Stub ``run_child``; record the tasks it was asked to run, in order."""
    calls: list[str] = []

    def fake(epic_ref, task, env_snapshot):
        calls.append(task.id)
        return outcomes.pop(0)

    monkeypatch.setattr(loop_mod, "run_child", fake)
    return calls


def test_the_loop_runs_tasks_sequentially_in_order(epic, monkeypatch):
    merged = [{"id": "t1", "ref": "owner/repo#11", "status": "merged"}]
    epic(EpicState(tasks=[_task("t1"), _task("t2", depends_on=["t1"])]), merged=merged)
    calls = _run_loop(monkeypatch, [_outcome(), _outcome()])

    assert loop_mod.main([]) == 0
    assert calls == ["t1", "t2"]


def test_an_unmerged_dependency_stops_the_loop(epic, monkeypatch):
    fake = epic(
        EpicState(tasks=[_task("t1", state="diverged"), _task("t2", depends_on=["t1"])])
    )
    calls = _run_loop(monkeypatch, [])

    assert loop_mod.main([]) == 0
    assert calls == []
    assert fake.state().tasks[1].state == "todo"
    assert "depends on" in fake.posted[0]
    # No human command: the merge-wake re-runs the epic when the PR merges.
    assert "/\u200bnebuko" not in fake.posted[0]
    assert "automatically" in fake.posted[0]


def test_the_loop_starts_all_independent_tasks_then_stops(epic, monkeypatch):
    epic(
        EpicState(
            tasks=[
                _task("t1", state="diverged"),
                _task("t2", depends_on=["t1"]),
                _task("t3"),
                _task("t4"),
            ]
        )
    )
    calls = _run_loop(monkeypatch, [_outcome(), _outcome()])

    # The waiting dependent is scanned past: both independents run in one engine run.
    assert loop_mod.main([]) == 0
    assert calls == ["t3", "t4"]


def test_a_merged_dependency_releases_the_dependent(epic, monkeypatch):
    merged = [{"id": "t1", "ref": "owner/repo#11", "status": "merged"}]
    fake = epic(
        EpicState(tasks=[_task("t1", state="done"), _task("t2", depends_on=["t1"])]),
        merged=merged,
    )
    calls = _run_loop(monkeypatch, [_outcome()])

    assert loop_mod.main([]) == 0
    assert calls == ["t2"]
    assert fake.state().tasks[1].state == "done"


def test_a_gated_task_stops_and_pings_once(epic, monkeypatch):
    fake = epic(EpicState(tasks=[_task("t1"), _task("t2")]))
    calls = _run_loop(monkeypatch, [_outcome(code=ExitCode.HOLD, appreciation="hold")])

    assert loop_mod.main([]) == 0
    assert calls == ["t1"]
    assert fake.state().tasks[0].state == "gated"
    assert len(fake.posted) == 1 and "gated" in fake.posted[0]

    # A second epic run resumes the gated task instead of restarting the list.
    _run_loop(monkeypatch, [_outcome()])
    loop_mod.main([])
    assert fake.state().tasks[0].state == "done"


def test_a_gated_task_is_pinged_only_once(epic, monkeypatch):
    fake = epic(EpicState(tasks=[_task("t1")]))
    for _ in range(2):
        _run_loop(monkeypatch, [_outcome(code=ExitCode.HOLD, appreciation="hold")])
        loop_mod.main([])
    assert len(fake.posted) == 1


def test_a_child_that_cannot_fit_in_the_job_run_time_is_not_started(epic, monkeypatch):
    # The epic run is one step: the loop itself must stop before a child outlives the job.
    from types import SimpleNamespace

    import nebuko.engine.run_limits as run_limits

    fake = epic(EpicState(tasks=[_task("t1")]))
    calls = _run_loop(monkeypatch, [_outcome()])
    monkeypatch.setattr(
        run_limits, "_job", run_limits.JobClock(started=0.0, limit_s=3000.0, step_budget_s=1200.0)
    )
    monkeypatch.setattr(run_limits, "time", SimpleNamespace(monotonic=lambda: 1801.0))

    assert loop_mod.main([]) == 0
    assert calls == []
    assert "remaining run time" in fake.posted[-1]


def test_mechanical_failures_retry_up_to_the_cap(epic, monkeypatch):
    fake = epic(EpicState(tasks=[_task("t1")]))
    calls = _run_loop(monkeypatch, [_outcome(code=ExitCode.ERROR)] * 5)

    assert loop_mod.main([]) == 0
    assert len(calls) == 5
    task = fake.state().tasks[0]
    assert task.attempts == 5 and task.state == "blocked"
    assert len(fake.posted) == 1 and "attempts" in fake.posted[0]


def test_a_failed_task_is_retried_in_the_loop(epic, monkeypatch):
    fake = epic(EpicState(tasks=[_task("t1")]))
    calls = _run_loop(monkeypatch, [_outcome(appreciation="rejected")] * 5)

    loop_mod.main([])
    # The loop retries in place until the per-task cap, then blocks and pings once.
    assert calls == ["t1"] * 5
    assert fake.state().tasks[0].state == "blocked"
    assert len(fake.posted) == 1


def test_the_epic_path_makes_no_dispatch_calls(epic, monkeypatch):
    epic(EpicState(tasks=[_task("t1")]))
    _run_loop(monkeypatch, [_outcome()])
    monkeypatch.setattr(
        loop_mod,
        "run_child",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no dispatcher on the epic path")),
    )
    # ``run_child`` is the only seam to the child; there is no lane or dispatch module left.
    import importlib.util

    assert importlib.util.find_spec("nebuko.engine.lib.epic.lane") is None
    assert importlib.util.find_spec("nebuko.engine.lib.epic.dispatch") is None


def test_the_child_payload_carries_the_epic_context(epic):
    fake = epic(EpicState(tasks=[_task("t1")]))
    monkeypatch_state = fake.state()
    task = monkeypatch_state.tasks[0]
    payload = loop_mod._payload(EPIC, monkeypatch_state, task, 11)

    assert payload["epic"] == str(EPIC)
    assert payload["task"] == "t1"
    assert payload["issue_number"] == 11
    assert payload["prompt_body"] == loop_mod.CHILD_START
    assert "dep_refs" in payload and "plan_link" in payload


def test_a_resumed_child_reenters_its_recorded_step():
    held = SimpleNamespace(
        step="plan", turn_outcome=SimpleNamespace(incomplete_reason=None, appreciation="hold")
    )

    assert loop_mod._child_command(held) == loop_mod.CHILD_RESUME
    assert loop_mod._child_command(SimpleNamespace(step="implement", turn_outcome=None)) == (
        f"{loop_mod.CHILD_START} --step implement"
    )
    assert loop_mod._child_command(None) == loop_mod.CHILD_START



def test_a_finished_child_folds_its_turns_and_cost_into_the_counters(epic, monkeypatch):
    fake = epic(EpicState(tasks=[_task("t1")]))
    history = [SimpleNamespace(metrics=SimpleNamespace(cost=0.25))]
    _run_loop(monkeypatch, [_outcome(history=history)])
    monkeypatch.setattr(
        loop_mod, "_last_state", lambda *_a, **_k: SimpleNamespace(history=history)
    )
    monkeypatch.setattr(
        loop_mod,
        "get_issue_comments",
        lambda *_a, **_k: [{"body": "<!-- bot-agent-step -->"}] * 4,
    )

    assert loop_mod.main([]) == 0
    counters = fake.state().counters
    assert (counters.child_runs, counters.agent_turns, counters.cost_usd) == (1, 2, 0.25)


def test_a_budget_stop_posts_one_notice_with_the_totals(epic, monkeypatch):
    fake = epic(
        EpicState(
            tasks=[_task("t1")],
            counters=Totals(child_runs=1, agent_turns=5, cost_usd=0.5),
        )
    )
    monkeypatch.setattr(
        loop_mod,
        "_load_limits",
        lambda *_a, **_k: EpicLimits(autonomous=True, max_child_runs=1),
    )
    calls = _run_loop(monkeypatch, [])

    # The limit is still reached on the second run: the notice is not re-posted.
    for _ in range(2):
        assert loop_mod.main([]) == 0

    assert calls == []
    assert len(fake.posted) == 1
    assert "Totals: 1 child runs, 5 agent turns, $0.50" in fake.posted[0]
    assert fake.state().limit_notified is True


def test_a_halted_epic_dispatches_nothing(epic, monkeypatch):
    fake = epic(EpicState(tasks=[_task("t1")]))
    calls = _run_loop(monkeypatch, [_outcome()])

    assert loop_mod._halt(EPIC) is True
    assert loop_mod._halt(EPIC) is False
    assert fake.state().halted is True

    assert loop_mod.main([]) == 0
    assert calls == []


def test_halt_refuses_an_issue_without_a_dashboard(monkeypatch):
    monkeypatch.setattr(
        loop_mod, "get_issue", lambda *_a, **_k: {"body": "a plain issue"}
    )
    with pytest.raises(LookupError):
        loop_mod._halt(EPIC)


def test_resume_reset_lifts_the_stop_and_the_budget_notice(epic):
    fake = epic(EpicState(tasks=[_task("t1")], halted=True, limit_notified=True))

    assert loop_mod._reset_halt(EPIC) is True
    state = fake.state()
    assert (state.halted, state.limit_notified) == (False, False)
    assert loop_mod._reset_halt(EPIC) is False
    assert state.counters == Totals()  # counters are kept: raising a cap is a manifest edit


def test_a_resumed_child_adds_only_its_increase(epic, monkeypatch):
    fake = epic(
        EpicState(
            tasks=[_task("t1", state="in_progress")],
            counters=Totals(child_runs=1, agent_turns=2, cost_usd=0.25),
            child_totals={"59": Totals(agent_turns=2, cost_usd=0.25)},
        )
    )
    history = [SimpleNamespace(metrics=SimpleNamespace(cost=0.5))]
    _run_loop(monkeypatch, [_outcome(history=history)])
    monkeypatch.setattr(
        loop_mod, "_last_state", lambda *_a, **_k: SimpleNamespace(history=history)
    )
    monkeypatch.setattr(
        loop_mod,
        "get_issue_comments",
        lambda *_a, **_k: [{"body": "<!-- bot-agent-step -->"}] * 6,
    )

    assert loop_mod.main([]) == 0
    counters = fake.state().counters
    assert (counters.agent_turns, counters.cost_usd) == (3, 0.5)


def test_a_halted_epic_posts_no_notice(epic, monkeypatch):
    fake = epic(EpicState(tasks=[_task("t1")], halted=True))
    _run_loop(monkeypatch, [])

    assert loop_mod.main([]) == 0
    assert fake.posted == []


class TestEpicDocsPayload:
    @staticmethod
    def _state(docs=None):
        task = EpicTask(id="T1", ref="owner/repo#12", title="Add the parser")
        return EpicState(tasks=[task], docs=docs), task

    def test_doc_links_are_none_without_recorded_docs(self):
        state, _ = self._state()

        assert loop_mod._doc_links(state) is None

    def test_payload_carries_the_docs_and_the_task_file_when_recorded(self, monkeypatch):
        monkeypatch.setattr(loop_mod, "_plan_link", lambda epic: "plan-link")
        docs = EpicDocLinks(repo="owner/repo", epic=7, ref="c" * 40)
        state, task = self._state(docs)

        payload = loop_mod._payload(EpicRef("owner/repo", 7), state, task, 12)

        assert payload["docs"] == {"repo": "owner/repo", "epic": 7, "ref": "c" * 40}
        assert payload["task_file"] == "T1-add-the-parser.md"

    def test_payload_without_docs_is_unchanged(self, monkeypatch):
        monkeypatch.setattr(loop_mod, "_plan_link", lambda epic: "plan-link")
        state, task = self._state()

        payload = loop_mod._payload(EpicRef("owner/repo", 7), state, task, 12)

        assert "docs" not in payload
        assert "task_file" not in payload


class TestCompletion:
    DOCS = EpicDocLinks(repo="owner/repo", epic=7, ref="e" * 40)

    def test_all_tasks_done_is_the_completion_plan(self):
        done = EpicState(tasks=[_task("t1", state="done")])

        assert plan_next(done, set(), EpicLimits(), Totals()).all_done is True
        assert plan_next(EpicState(), set(), EpicLimits(), Totals()).all_done is False
        diverged = EpicState(tasks=[_task("t1", state="done"), _task("t2", state="diverged")])
        assert plan_next(diverged, set(), EpicLimits(), Totals()).all_done is False

    def test_completion_posts_the_decision_notice_once_and_closes_nothing(self, epic, monkeypatch):
        fake = epic(EpicState(tasks=[_task("t1", state="done")], docs=self.DOCS, docs_pr=12))
        calls = _run_loop(monkeypatch, [])

        def forbidden(*_a, **_k):
            raise AssertionError("the engine must not close, merge or delete the docs PR")

        monkeypatch.setattr(publish_docs, "close", forbidden)

        assert loop_mod.main([]) == 0
        assert loop_mod.main([]) == 0

        assert calls == []
        assert len(fake.posted) == 1
        assert "Merge" in fake.posted[0] and "Delete" in fake.posted[0]
        assert "#12" in fake.posted[0]
        assert fake.state().completion_notified is True

    def test_dropped_tasks_count_as_finished(self, epic):
        fake = epic(EpicState(tasks=[_task("t1", state="done")], dropped=["t3"], docs=self.DOCS))

        assert loop_mod.main([]) == 0

        assert len(fake.posted) == 1

    def test_no_docs_means_no_completion_notice(self, epic):
        fake = epic(EpicState(tasks=[_task("t1", state="done")]))

        assert loop_mod.main([]) == 0

        assert fake.posted == []
        assert fake.state().completion_notified is False

    def test_a_diverged_task_keeps_the_epic_open(self, epic):
        fake = epic(
            EpicState(
                tasks=[_task("t1", state="done"), _task("t2", state="diverged")], docs=self.DOCS
            )
        )

        assert loop_mod.main([]) == 0

        assert fake.posted == []

