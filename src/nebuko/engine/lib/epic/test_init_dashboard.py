import json
import re

import pytest

from nebuko.engine.lib.epic import apply, collect, init_dashboard, record
from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.epic.create_issues import RecordedPlan
from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.plan import PlanInvalid

REPO = "owner/repo"
OTHER = "other/repo"
EPIC = 7


def _task(task_id, repo=REPO, depends_on=()):
    return {
        "id": task_id,
        "repo": repo,
        "title": f"Title {task_id}",
        "body": f"Problem for {task_id}.",
        "depends_on": list(depends_on),
        "complexity": "medium",
    }


def _plan_text(tasks):
    return "Plan prose.\n<epicPlan>\n" + json.dumps({"epic": EPIC, "tasks": tasks}) + "\n</epicPlan>"


@pytest.fixture
def store(monkeypatch):
    """In-memory epic body, the plan and the created refs; no GitHub access."""
    st = {
        "body": "Epic description.\n",
        "writes": 0,
        "plan": _plan_text([_task("T1"), _task("T2", depends_on=["T1"]), _task("T3", repo=OTHER)]),
        "created": {"T1": f"{REPO}#101", "T2": f"{REPO}#102"},
    }

    def fake_get_issue(repo, number, *args, **kwargs):
        if number == EPIC:
            return {"number": EPIC, "body": st["body"], "created_at": "2026-01-01T00:00:00Z"}
        return {"number": number, "state": "open"}

    def fake_update(repo, number, body, *args, **kwargs):
        st["writes"] += 1
        st["body"] = body
        return True

    monkeypatch.setattr(init_dashboard, "get_issue", fake_get_issue)
    monkeypatch.setattr(apply, "get_issue", fake_get_issue)
    monkeypatch.setattr(apply, "update_issue_body", fake_update)
    monkeypatch.setattr(collect, "get_issue", fake_get_issue)
    monkeypatch.setattr(record, "get_issue", fake_get_issue)
    monkeypatch.setattr(record, "update_issue_body", fake_update)
    monkeypatch.setattr(
        init_dashboard, "read_plan", lambda *a, **k: RecordedPlan(st["plan"], "nebuko-bot")
    )
    monkeypatch.setattr(init_dashboard, "find_existing", lambda *a, **k: dict(st["created"]))
    return st


def _rows(st):
    return {task.id: task for task in region.extract(st["body"]).tasks}


class TestInitDashboard:
    def test_one_row_per_task_with_refs_dependencies_and_proposal(self, store):
        ops = init_dashboard.run(REPO, EPIC)

        assert sorted(op.id for op in ops) == ["T1", "T2", "T3"]
        rows = _rows(store)
        assert rows["T1"].ref == f"{REPO}#101"
        assert rows["T1"].state == "todo"
        assert rows["T2"].ref == f"{REPO}#102"
        assert rows["T2"].depends_on == ["T1"]
        assert rows["T3"].ref == f"{OTHER} (proposal)"
        assert "Text proposal, not created" in rows["T3"].next
        assert store["writes"] == 1

    def test_title_is_neutralised_in_the_epic_body(self, store):
        store["plan"] = _plan_text([{**_task("T1"), "title": "Ping @user via /nebuko run"}])
        store["created"] = {"T1": f"{REPO}#101"}

        init_dashboard.run(REPO, EPIC)

        assert "@user" not in store["body"]
        assert "/nebuko run" not in store["body"]
        assert "Ping" in store["body"]

    def test_rerun_adds_nothing_and_leaves_the_body_unchanged(self, store):
        init_dashboard.run(REPO, EPIC)
        body = store["body"]

        assert init_dashboard.run(REPO, EPIC) == []
        assert store["body"] == body
        assert store["writes"] == 1

    def test_only_new_plan_tasks_are_added_on_rerun(self, store):
        init_dashboard.run(REPO, EPIC)
        store["plan"] = _plan_text([_task("T1"), _task("T2", depends_on=["T1"]), _task("T3", repo=OTHER), _task("T4", depends_on=["T2"])])
        store["created"]["T4"] = f"{REPO}#104"

        assert [op.id for op in init_dashboard.run(REPO, EPIC)] == ["T4"]
        assert _rows(store)["T4"].ref == f"{REPO}#104"

    def test_missing_created_issue_writes_nothing(self, store):
        store["created"].pop("T2")
        before = store["body"]

        with pytest.raises(LookupError, match="T2"):
            init_dashboard.run(REPO, EPIC)
        assert store["body"] == before
        assert store["writes"] == 0

    def test_invalid_plan_writes_nothing(self, store):
        store["plan"] = _plan_text([_task("T1"), _task("T1")])
        before = store["body"]

        with pytest.raises(PlanInvalid):
            init_dashboard.run(REPO, EPIC)
        assert store["body"] == before
        assert store["writes"] == 0

    def test_refused_plan_prints_its_digest(self, store, capsys):
        store["plan"] = "<epicPlan>\n" + json.dumps({"epic": EPIC + 1, "tasks": [_task("T1")]}) + "\n</epicPlan>"

        with pytest.raises(PlanInvalid):
            init_dashboard.run(REPO, EPIC)
        err = capsys.readouterr().err
        assert re.search(r"^plan digest: [0-9a-f]{64}$", err, re.M)

    def test_collect_reads_every_created_row_and_flags_the_proposal(self, store):
        init_dashboard.run(REPO, EPIC)

        status = collect.collect_status(REPO, EPIC, transport=None)
        by_id = {row["id"]: row for row in status["refs"]}
        assert by_id["T1"]["status"] == "open"
        assert by_id["T2"]["status"] == "open"
        assert by_id["T1"]["status"] != "invalid_ref"
        assert by_id["T3"]["kind"] == "proposal"
        assert by_id["T3"]["status"] == "not_tracked"
        assert all(row["status"] != "invalid_ref" for row in status["refs"])


class TestRecordsDocs:
    DOCS = EpicDocLinks(repo=REPO, epic=EPIC, ref="d" * 40)

    @staticmethod
    def _patch_dashboard_write(monkeypatch, st):
        def fake_update(repo, number, body, *args, **kwargs):
            st["writes"] += 1
            st["body"] = body
            return True

        monkeypatch.setattr(record, "update_issue_body", fake_update)

    def test_docs_and_their_pr_are_stored_on_the_dashboard(self, store, monkeypatch):
        self._patch_dashboard_write(monkeypatch, store)

        init_dashboard.run(REPO, EPIC, docs=self.DOCS, docs_pr=12)

        state = region.extract(store["body"])
        assert state.docs == self.DOCS
        assert state.docs_pr == 12

    def test_recording_is_idempotent_and_runs_when_no_row_is_missing(self, store, monkeypatch):
        self._patch_dashboard_write(monkeypatch, store)
        init_dashboard.run(REPO, EPIC, docs=self.DOCS, docs_pr=12)
        writes = store["writes"]

        ops = init_dashboard.run(REPO, EPIC, docs=self.DOCS, docs_pr=12)

        assert ops == []
        assert store["writes"] == writes

    def test_rows_are_added_and_recorded_docs_are_kept_when_docs_were_recorded_first(self, store):
        store["body"] = region.replace("", EpicState(docs=self.DOCS, docs_pr=12))

        ops = init_dashboard.run(REPO, EPIC)

        assert sorted(op.id for op in ops) == ["T1", "T2", "T3"]
        state = region.extract(store["body"])
        assert state.docs == self.DOCS
        assert state.docs_pr == 12
        assert sorted(task.id for task in state.tasks) == ["T1", "T2", "T3"]

    def test_state_written_before_docs_existed_still_parses(self):
        assert EpicState.from_json('{"v":1,"tasks":[]}').docs is None
