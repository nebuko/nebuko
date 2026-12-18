import json
import re
from types import SimpleNamespace

import pytest

from nebuko.engine.lib.epic import create_issues as ci
from nebuko.engine.lib.epic import record, region
from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.state import EpicState
from nebuko.engine.lib.epic.issues import ScanError, find_existing, marker
from nebuko.engine.lib.github_client import ApiCallResult, CommentsFetchResult

_real_recorded_state = ci.recorded_state
REPO = "owner/repo"
EPIC = 7
BOT = "nebuko-bot"
BOT_MARKER = "<!-- bot-workflow-terminal -->"
CONTINUATION = "<!-- bot-answer-continuation -->"


def _task(task_id, repo=REPO, depends_on=(), title=None):
    return {
        "id": task_id,
        "repo": repo,
        "title": title or f"Title {task_id}",
        "body": f"Problem for {task_id}\n\nAcceptance criteria.",
        "depends_on": list(depends_on),
        "complexity": "medium",
    }


def _plan_text(tasks, epic=EPIC):
    return "Plan prose.\n<epicPlan>\n" + json.dumps({"epic": epic, "tasks": tasks}) + "\n</epicPlan>"


def _result(payload, *, ok=True) -> ApiCallResult:
    return ApiCallResult(
        ok=ok, status=200 if ok else 500, payload=json.dumps(payload), error_kind=None, detail=""
    )


class FakeTransport:
    """Serves the epic, the paged issue listing and ``/user``; records every POST."""

    def __init__(self, pages=None, *, epic=None):
        self.pages = pages or [[]]
        self.epic = epic or {"number": EPIC, "created_at": "2026-01-01T00:00:00Z"}
        self.writes: list[dict] = []
        self.list_calls = 0

    def call(self, args, *, mutative, env=None, input_data=None, cwd=None, timeout=None):
        if "/user" in args:
            # GitHub refuses GET /user for installation tokens.
            return ApiCallResult(ok=False, status=403, payload="", error_kind="http", detail="")
        path = next(a for a in args if a.startswith("/repos/"))
        if mutative:
            body = json.loads(input_data)
            self.writes.append(body)
            return _result({"number": 100 + len(self.writes)})
        if path.startswith(f"/repos/{REPO}/issues?"):
            self.list_calls += 1
            page = int(re.search(r"[?&]page=(\d+)", path).group(1))
            index = min(page, len(self.pages)) - 1
            return _result(self.pages[index])
        if path == f"/repos/{REPO}/issues/{EPIC}":
            return _result(self.epic)
        raise AssertionError(f"unexpected call {args}")


def _bot_issue(number, task_id, *, epic=EPIC, author=BOT, pull=False):
    issue = {
        "number": number,
        "body": f"text\n{marker(REPO, epic, task_id)}",
        "user": {"login": author},
    }
    if pull:
        issue["pull_request"] = {"url": "x"}
    return issue


@pytest.fixture(autouse=True)
def _no_bot_login_override(monkeypatch):
    monkeypatch.delenv("GH_BOT_LOGIN", raising=False)
    monkeypatch.setattr(ci, "recorded_state", lambda *a, **k: None)


def _run_with(monkeypatch, transport, plan_text):
    monkeypatch.setattr(ci, "read_plan", lambda *a, **k: ci.RecordedPlan(plan_text, BOT))
    return ci.run(REPO, EPIC, transport=transport)


def _thread_comment(comment_id, body, login=BOT):
    return {"id": comment_id, "body": body, "user": {"login": login}}


def _patch_thread(monkeypatch, comments, record_id="10"):
    monkeypatch.setattr(
        ci,
        "load_state_from_issue",
        lambda *a, **k: SimpleNamespace(
            current_context={"step_outputs": [{"step": "plan", "comment_id": record_id}]}
        ),
    )
    monkeypatch.setattr(
        ci, "fetch_issue_comments", lambda *a, **k: CommentsFetchResult(ok=True, comments=tuple(comments))
    )


class TestReadPlan:
    def test_block_split_across_parts_is_joined(self, monkeypatch):
        plan = _plan_text([_task("T1"), _task("T2", depends_on=["T1"])])
        half = len(plan) // 2
        comments = [
            _thread_comment(10, f"{BOT_MARKER}\nstate\n*(Part 1/2)*\n\n{plan[:half]}"),
            _thread_comment(11, f"{BOT_MARKER}\n{CONTINUATION}\n*(Part 2/2)*\n\n{plan[half:]}"),
        ]
        _patch_thread(monkeypatch, comments)

        assert ci.read_plan(REPO, EPIC).text == plan

    def test_single_part_comment_is_read_whole(self, monkeypatch):
        plan = _plan_text([_task("T1")])
        _patch_thread(monkeypatch, [_thread_comment(10, f"{BOT_MARKER}\nstate\n{plan}")])

        assert ci.read_plan(REPO, EPIC).text == f"{BOT_MARKER}\nstate\n{plan}"

    def test_returns_the_recorded_plan_author(self, monkeypatch):
        _patch_thread(monkeypatch, [_thread_comment(10, f"state\n{_plan_text([_task('T1')])}", login="app[bot]")])

        assert ci.read_plan(REPO, EPIC).author == "app[bot]"

    def test_later_human_and_third_party_plans_are_ignored(self, monkeypatch):
        plan = _plan_text([_task("T1")])
        other = _plan_text([_task("EVIL")])
        comments = [
            _thread_comment(10, f"{BOT_MARKER}\nstate\n*(Part 1/2)*\n\n{plan[:10]}"),
            _thread_comment(11, f"{CONTINUATION}\n*(Part 2/2)*\n\n{other}", login="human"),
            _thread_comment(12, f"{CONTINUATION}\n*(Part 2/2)*\n\n{other}", login="third"),
            _thread_comment(13, f"{BOT_MARKER}\n{CONTINUATION}\n*(Part 2/2)*\n\n{plan[10:]}"),
        ]
        _patch_thread(monkeypatch, comments)

        assert ci.read_plan(REPO, EPIC).text == plan

    def test_missing_part_fails(self, monkeypatch):
        comments = [_thread_comment(10, f"state\n*(Part 1/2)*\n\n<epicPlan>")]
        _patch_thread(monkeypatch, comments)

        with pytest.raises(LookupError, match="missing part 2/2"):
            ci.read_plan(REPO, EPIC)


class TestRun:
    def test_creates_one_issue_per_project_task_with_marker_backlink_and_deps(self, monkeypatch):
        transport = FakeTransport()
        tasks = [_task("T1"), _task("T2", depends_on=["T1"]), _task("T3", repo="other/repo")]

        refs, proposals = _run_with(monkeypatch, transport, _plan_text(tasks))

        assert refs == {"T1": f"{REPO}#101", "T2": f"{REPO}#102", "T3": None}
        assert [p.id for p in proposals] == ["T3"]
        assert len(transport.writes) == 2
        first, second = transport.writes
        assert first["title"] == "Title T1"
        assert f"Part of {REPO}#{EPIC}" in first["body"]
        assert marker(REPO, EPIC, "T1") in first["body"]
        assert "Depends on:" not in first["body"]
        assert f"Depends on: {REPO}#101" in second["body"]
        assert second["body"].rstrip().endswith(marker(REPO, EPIC, "T2"))

    def test_agent_text_is_neutralised_in_created_issues(self, monkeypatch):
        transport = FakeTransport()
        task = _task("T1", title="Fix @user /nebuko run")
        task["body"] = "Ping @user and run /nebuko run now."

        _run_with(monkeypatch, transport, _plan_text([task]))

        (write,) = transport.writes
        assert "@user" not in write["title"] and "/nebuko" not in write["title"]
        assert "@user" not in write["body"] and "/nebuko run" not in write["body"]
        assert "@​user" in write["body"]
        assert "/​nebuko run" in write["body"]

    def test_project_task_depending_on_proposal_names_it_not_a_bare_id(self, monkeypatch):
        transport = FakeTransport()
        tasks = [_task("T1", repo="other/repo"), _task("T2", depends_on=["T1"])]

        _run_with(monkeypatch, transport, _plan_text(tasks))

        (write,) = transport.writes
        assert "Depends on: T1 (other/repo, proposal, not created)" in write["body"]

    def test_second_run_creates_nothing(self, monkeypatch):
        transport = FakeTransport(pages=[[_bot_issue(101, "T1"), _bot_issue(102, "T2")]])
        tasks = [_task("T1"), _task("T2", depends_on=["T1"])]

        refs, _ = _run_with(monkeypatch, transport, _plan_text(tasks))

        assert transport.writes == []
        assert refs == {"T1": f"{REPO}#101", "T2": f"{REPO}#102"}

    def test_create_then_rerun_resolves_bot_login_from_plan_author(self, monkeypatch):
        tasks = [_task("T1"), _task("T2", depends_on=["T1"])]
        first = FakeTransport()
        _run_with(monkeypatch, first, _plan_text(tasks))
        assert len(first.writes) == 2

        rerun = FakeTransport(pages=[[_bot_issue(101, "T1"), _bot_issue(102, "T2")]])
        refs, _ = _run_with(monkeypatch, rerun, _plan_text(tasks))

        assert rerun.writes == []
        assert refs == {"T1": f"{REPO}#101", "T2": f"{REPO}#102"}

    def test_issues_by_other_authors_and_prs_do_not_count(self, monkeypatch):
        transport = FakeTransport(
            pages=[[_bot_issue(50, "T1", author="someone"), _bot_issue(51, "T1", pull=True)]]
        )

        refs, _ = _run_with(monkeypatch, transport, _plan_text([_task("T1")]))

        assert refs == {"T1": f"{REPO}#101"}
        assert len(transport.writes) == 1

    def test_repo_name_case_does_not_make_a_proposal(self, monkeypatch):
        transport = FakeTransport()

        refs, proposals = _run_with(monkeypatch, transport, _plan_text([_task("T1", repo="Owner/Repo")]))

        assert proposals == []
        assert refs == {"T1": f"{REPO}#101"}

    def test_invalid_plan_creates_nothing(self, monkeypatch, capsys):
        transport = FakeTransport()
        monkeypatch.setattr(
            ci, "read_plan", lambda *a, **k: ci.RecordedPlan(_plan_text([_task("T1"), _task("T1")]), BOT)
        )

        code = ci.main(["--repo", REPO, "--epic", str(EPIC)])

        assert code == 1
        assert transport.writes == []
        assert "duplicate task id T1" in capsys.readouterr().err

    def test_truncated_scan_fails_closed(self, monkeypatch):
        full_page = [_bot_issue(1000 + i, "XX", author="someone") for i in range(100)]
        transport = FakeTransport(pages=[full_page])

        with pytest.raises(ScanError, match="reached 20 pages"):
            find_existing(REPO, EPIC, author=BOT, transport=transport)
        with pytest.raises(ScanError):
            _run_with(monkeypatch, transport, _plan_text([_task("T1")]))
        assert transport.writes == []

    def test_main_prints_proposals_and_json_map(self, monkeypatch, capsys):
        created = []
        plan = _plan_text([_task("T1"), _task("T2", repo="other/repo", title="@@x /nebuko")])
        monkeypatch.setattr(ci, "read_plan", lambda *a, **k: ci.RecordedPlan(plan, BOT))
        monkeypatch.setattr(ci, "find_existing", lambda *a, **k: {})

        def fake_create(repo, title, body, **kwargs):
            created.append(title)
            return {"number": 101}

        monkeypatch.setattr(ci, "create_issue", fake_create)

        code = ci.main(["--repo", REPO, "--epic", str(EPIC)])

        out_lines = capsys.readouterr().out.strip().splitlines()
        assert code == 0
        assert created == ["Title T1"]
        assert out_lines[0].startswith("Proposal, not created")
        assert "@@" not in out_lines[0] and "/nebuko" not in out_lines[0]
        assert json.loads(out_lines[-1]) == {"T1": f"{REPO}#101", "T2": None}


class TestEngineOwnedFacts:
    def test_task_without_repo_and_plan_without_epic_create_in_the_project_repo(self, monkeypatch):
        transport = FakeTransport()
        task = {"id": "T1", "title": "Title T1", "body": "Body", "depends_on": []}
        plan_text = "Prose.\n<epicPlan>\n" + json.dumps({"tasks": [task]}) + "\n</epicPlan>"

        refs, proposals = _run_with(monkeypatch, transport, plan_text)

        assert refs == {"T1": f"{REPO}#101"}
        assert proposals == []
        assert f"Part of {REPO}#{EPIC}" in transport.writes[0]["body"]

    def test_plan_digest_is_printed_to_stderr(self, monkeypatch, capsys):
        transport = FakeTransport()
        _run_with(monkeypatch, transport, _plan_text([_task("T1")]))

        err = capsys.readouterr().err
        assert re.search(r"^plan digest: [0-9a-f]{64}$", err, re.M)

    def test_refused_plan_still_prints_its_digest(self, monkeypatch, capsys):
        transport = FakeTransport()
        with pytest.raises(ci.PlanInvalid):
            _run_with(monkeypatch, transport, _plan_text([_task("T1")], epic=EPIC + 1))

        err = capsys.readouterr().err
        assert re.search(r"^plan digest: [0-9a-f]{64}$", err, re.M)


class TestEpicDocs:
    SHA = "a" * 40

    def test_new_issue_bodies_link_the_docs_at_the_recorded_commit(self, monkeypatch):
        bodies = []
        plan = _plan_text([_task("T1")])
        monkeypatch.setattr(ci, "read_plan", lambda *a, **k: ci.RecordedPlan(plan, BOT))
        monkeypatch.setattr(ci, "find_existing", lambda *a, **k: {})
        monkeypatch.setattr(
            ci, "create_issue", lambda repo, title, body, **k: bodies.append(body) or {"number": 101}
        )
        docs = EpicDocLinks(repo=REPO, epic=EPIC, ref=self.SHA)

        ci.run(REPO, EPIC, docs=docs)

        assert f"blob/{self.SHA}/.nebuko/epics/{EPIC}/architecture.md" in bodies[0]
        assert f"blob/{self.SHA}/.nebuko/epics/{EPIC}/tasks/T1-" in bodies[0]

    def test_recorded_state_reads_the_dashboard_and_is_none_without_docs(self, monkeypatch):
        docs = EpicDocLinks(repo=REPO, epic=EPIC, ref=self.SHA)
        state = EpicState(docs=docs)
        monkeypatch.setattr(ci, "recorded_state", _real_recorded_state)
        monkeypatch.setattr(
            ci, "get_issue", lambda *a, **k: {"body": region.replace("", state)}
        )
        assert ci.recorded_state(REPO, EPIC).docs == docs

        monkeypatch.setattr(ci, "get_issue", lambda *a, **k: {"body": region.replace("", EpicState())})
        assert ci.recorded_state(REPO, EPIC).docs is None

    def test_links_recorded_before_the_gate_reach_the_first_issue_bodies(self, monkeypatch):
        # The publish records the links on the epic in the plan run; the approval run reads them.
        store = {"body": "Epic description.\n"}
        monkeypatch.setattr(
            record, "get_issue", lambda *a, **k: {"number": EPIC, "body": store["body"]}
        )
        monkeypatch.setattr(
            record, "update_issue_body", lambda repo, n, body, **k: store.update(body=body) or True
        )
        monkeypatch.setattr(ci, "get_issue", lambda *a, **k: {"body": store["body"]})
        monkeypatch.setattr(ci, "recorded_state", _real_recorded_state)
        bodies = []
        monkeypatch.setattr(ci, "read_plan", lambda *a, **k: ci.RecordedPlan(_plan_text([_task("T1")]), BOT))
        monkeypatch.setattr(ci, "find_existing", lambda *a, **k: {})
        monkeypatch.setattr(
            ci, "create_issue", lambda repo, title, body, **k: bodies.append(body) or {"number": 101}
        )
        docs = EpicDocLinks(repo=REPO, epic=EPIC, ref=self.SHA)
        record.record_docs(REPO, EPIC, docs, 12)

        assert ci.main(["--repo", REPO, "--epic", str(EPIC)]) == 0

        assert f"blob/{self.SHA}/.nebuko/epics/{EPIC}/architecture.md" in bodies[0]

    def test_a_failed_docs_publish_creates_no_issue(self, monkeypatch, capsys):
        reason = "epic docs were not published: boom. Retry by rejecting the gate"
        created = []
        monkeypatch.setattr(
            ci, "recorded_state", lambda *a, **k: EpicState(docs_error=reason)
        )
        monkeypatch.setattr(ci, "read_plan", lambda *a, **k: ci.RecordedPlan(_plan_text([_task("T1")]), BOT))
        monkeypatch.setattr(ci, "find_existing", lambda *a, **k: {})
        monkeypatch.setattr(ci, "create_issue", lambda *a, **k: created.append(a) or {"number": 101})

        code = ci.main(["--repo", REPO, "--epic", str(EPIC)])

        assert code == 1
        assert created == []
        assert reason in capsys.readouterr().err
