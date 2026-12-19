import json

import pytest

from nebuko.engine.lib.epic import apply as apply_mod
from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.collect import collect_status
from nebuko.engine.lib.epic.ops import OpRejected
from nebuko.engine.lib.epic.state import EpicState, EpicTask
from nebuko.engine.lib.github_client import ApiCallResult, update_issue_body

REPO = "owner/repo"


class FakeTransport:
    """Serves ``/repos/...`` GETs from ``routes`` and records every mutative call."""

    def __init__(self, routes: dict[str, dict | None]):
        self.routes = routes
        self.writes: list[tuple[list[str], str | None]] = []

    def call(self, args, *, mutative, env=None, input_data=None, cwd=None, timeout=None):
        path = next(a for a in args if a.startswith("/repos/"))
        if mutative:
            self.writes.append((list(args), input_data))
            return _result({})
        payload = self.routes.get(path)
        if payload is None:
            return ApiCallResult(ok=False, status=404, payload="", error_kind=None, detail="not found")
        return _result(payload)


def _result(payload) -> ApiCallResult:
    return ApiCallResult(
        ok=True, status=200, payload=json.dumps(payload), error_kind=None, detail=""
    )


def _epic_body(tasks: list[EpicTask], goal: str = "Epic goal\n") -> str:
    return region.replace(goal, EpicState(tasks=tasks))


def test_collect_reports_status_of_each_ref():
    tasks = [
        EpicTask(id="T1", ref=f"{REPO}#1", title="open issue", state="in_progress"),
        EpicTask(id="T2", ref=f"{REPO}#2", title="merged pr", state="done", evidence=f"{REPO}#2"),
        EpicTask(id="T3", ref=f"{REPO}#3", title="closed pr", state="todo"),
        EpicTask(id="T4", ref=f"{REPO}#4", title="gone", state="todo"),
    ]
    transport = FakeTransport(
        {
            f"/repos/{REPO}/issues/10": {"body": _epic_body(tasks)},
            f"/repos/{REPO}/issues/1": {"state": "open"},
            f"/repos/{REPO}/issues/2": {"state": "closed", "pull_request": {"merged_at": "2026-11-01T00:00:00Z"}},
            f"/repos/{REPO}/issues/3": {"state": "closed", "pull_request": {"merged_at": None}},
        }
    )
    result = collect_status(REPO, 10, transport=transport)
    by_id = {row["id"]: row for row in result["refs"]}
    assert result["epic"] == f"{REPO}#10"
    assert (by_id["T1"]["kind"], by_id["T1"]["status"]) == ("issue", "open")
    assert (by_id["T2"]["kind"], by_id["T2"]["status"]) == ("pr", "merged")
    assert (by_id["T3"]["kind"], by_id["T3"]["status"]) == ("pr", "closed")
    assert by_id["T4"]["status"] == "unavailable"
    assert by_id["T2"]["tracked"] == "done"


def test_apply_writes_only_the_region_and_keeps_outside_text():
    tasks = [EpicTask(id="T1", ref=f"{REPO}#1", title="one")]
    transport = FakeTransport({f"/repos/{REPO}/issues/10": {"body": _epic_body(tasks, goal="Human goal.\n")}})
    ops = '[{"op":"set","id":"T1","state":"done","evidence":"o/r#1"}]'

    applied = apply_mod.apply_to_epic(REPO, 10, ops, transport=transport)

    assert [op.op for op in applied] == ["set"]
    (args, payload), = transport.writes
    assert args[:4] == ["api", "--method", "PATCH", f"/repos/{REPO}/issues/10"]
    body = json.loads(payload)["body"]
    assert body.startswith("Human goal.\n\n" + region.START_MARKER)
    state = region.extract(body)
    assert state.tasks[0].state == "done"
    assert state.tasks[0].evidence == "o/r#1"


def test_rejected_ops_write_nothing():
    tasks = [EpicTask(id="T1", ref=f"{REPO}#1", title="one")]
    transport = FakeTransport({f"/repos/{REPO}/issues/10": {"body": _epic_body(tasks)}})
    with pytest.raises(OpRejected):
        apply_mod.apply_to_epic(REPO, 10, '[{"op":"set","id":"T1","state":"done"}]', transport=transport)
    assert transport.writes == []


def test_main_exits_nonzero_on_rejected_ops(monkeypatch):
    monkeypatch.setattr(apply_mod, "read_sync_ops", lambda repo, number: '[{"op":"drop","id":"T1"}]')
    assert apply_mod.main(["--epic", "10", "--repo", REPO]) == 1


def test_main_exits_nonzero_without_a_target(monkeypatch):
    monkeypatch.delenv("TARGET_NUMBER", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert apply_mod.main([]) == 1


def test_extract_section_reads_the_named_block_only():
    body = (
        "<!-- nebuko:section decision -->\nno\n<!-- /nebuko:section -->\n"
        "<!-- nebuko:section dashboard_ops -->\n[]\n<!-- /nebuko:section -->"
    )
    assert apply_mod.extract_section(body, "dashboard_ops") == "[]"
    assert apply_mod.extract_section(body, "missing") is None


def test_update_issue_body_sends_json_body_on_stdin():
    transport = FakeTransport({})
    assert update_issue_body(REPO, 10, "new body", transport=transport) is True
    (args, payload), = transport.writes
    assert args == ["api", "--method", "PATCH", f"/repos/{REPO}/issues/10", "--input", "-"]
    assert json.loads(payload) == {"body": "new body"}


def test_read_sync_ops_joins_split_answer(monkeypatch):
    """A sync answer split into parts keeps its dashboard_ops in part 2 (issue #1627)."""
    from types import SimpleNamespace

    from nebuko.engine.lib.github_client import CommentsFetchResult

    bot = "nebuko-bot"
    marker = "<!-- bot-workflow-terminal -->"
    continuation = "<!-- bot-answer-continuation -->"
    state = "<details><summary>🤖 Workflow State</summary>\n" + "s" * 5000 + "\n</details>"
    ops = '<!-- nebuko:section dashboard_ops -->\n[{"op":"drop","id":"T1"}]\n<!-- /nebuko:section -->'
    comments = [
        {"id": 10, "body": f"{marker}\n{state}\n*(Part 1/2)*\n\nSync summary.\n", "user": {"login": bot}},
        {"id": 11, "body": f"{marker}\n{continuation}\n*(Part 2/2)*\n\n{ops}", "user": {"login": bot}},
    ]
    monkeypatch.setattr(
        apply_mod,
        "load_state_from_issue",
        lambda *a, **k: SimpleNamespace(
            current_context={"step_outputs": [{"step": "sync", "comment_id": "10"}]}
        ),
    )
    monkeypatch.setattr(
        apply_mod,
        "fetch_issue_comments",
        lambda *a, **k: CommentsFetchResult(ok=True, comments=tuple(comments)),
    )

    assert apply_mod.read_sync_ops(REPO, 1) == '[{"op":"drop","id":"T1"}]'
