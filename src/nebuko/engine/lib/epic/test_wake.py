"""The merge-wake router: a merged PR wakes the epic that tracks it (#1585, R3)."""

from __future__ import annotations

import json

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic import wake as wake_mod
from nebuko.engine.lib.epic.state import EpicState, EpicTask
from nebuko.engine.lib.epic.target import EpicRef
from nebuko.engine.lib.github_client import ApiCallResult

REPO = "owner/repo"


class FakeTransport:
    """Serves ``/repos/...`` GETs from ``routes`` and records every mutative call."""

    def __init__(self, routes: dict[str, dict | None]):
        self.routes = routes
        self.writes: list[tuple[list[str], str | None]] = []

    def call(self, args, *, mutative, env=None, input_data=None, cwd=None, timeout=None):
        if mutative:
            self.writes.append((list(args), input_data))
            return ApiCallResult(ok=True, status=204, payload="", error_kind=None, detail="")
        path = next(a for a in args if a.startswith("/repos/")).split("?")[0]
        payload = self.routes.get(path)
        if payload is None:
            return ApiCallResult(ok=False, status=404, payload="", error_kind=None, detail="not found")
        return ApiCallResult(
            ok=True, status=200, payload=json.dumps(payload), error_kind=None, detail=""
        )


def _epic(number: int, refs: list[str]) -> dict:
    tasks = [EpicTask(id=f"T{i}", ref=ref, title=f"task {i}") for i, ref in enumerate(refs)]
    return {"number": number, "body": region.replace("Epic goal\n", EpicState(tasks=tasks))}


def _pr(number: int, body: str = "") -> dict:
    return {"number": number, "body": body, "pull_request": {"merged_at": "2026-12-15T00:00:00Z"}}


def _transport(epics: list[dict], pr: dict | None = None) -> FakeTransport:
    routes: dict[str, dict | None] = {f"/repos/{REPO}/issues": epics}
    if pr is not None:
        routes[f"/repos/{REPO}/issues/{pr['number']}"] = pr
    return FakeTransport(routes)


def _get_issue(transport: FakeTransport):
    return lambda repo, number, **_kwargs: transport.routes.get(f"/repos/{repo}/issues/{number}")


def _list_issues(transport: FakeTransport):
    def call(repo, *, state="open", page=1, **_kwargs):
        return transport.routes[f"/repos/{repo}/issues"] if page == 1 else []

    return call


def test_a_merged_pr_wakes_the_epic_that_tracks_it():
    transport = _transport([_epic(7, [f"{REPO}#31"]), _epic(8, [f"{REPO}#41"])])

    epic = wake_mod.find_epic_for_ref(REPO, f"{REPO}#41", transport=transport)

    assert epic == EpicRef(REPO, 8)


def test_a_pr_no_epic_tracks_wakes_nothing():
    transport = _transport([_epic(7, [f"{REPO}#31"])])

    assert wake_mod.find_epic_for_ref(REPO, f"{REPO}#41", transport=transport) is None


def test_the_row_ref_is_matched_through_the_issue_the_pr_closes():
    # Rows keep the task issue's ref; the child PR links back with ``Closes #31``.
    transport = _transport([_epic(7, [f"{REPO}#31"])], _pr(41, "Closes #31"))

    assert wake_mod.closed_refs(REPO, 41, transport=transport) == [f"{REPO}#41", f"{REPO}#31"]


def test_main_dispatches_the_wake_and_posts_no_comment(monkeypatch):
    transport = _transport([_epic(7, [f"{REPO}#31"])], _pr(41, "Closes #31"))
    monkeypatch.setattr(wake_mod, "get_issue", _get_issue(transport))
    monkeypatch.setattr(wake_mod, "list_issues", _list_issues(transport))
    posts: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        wake_mod, "post_dispatch", lambda repo, event_type, payload: posts.append(
            (repo, event_type, payload)
        )
    )

    assert wake_mod.main(["--repo", REPO, "--pr", "41"]) == 0

    assert posts == [(REPO, "nebuko-run", wake_mod.wake_payload(EpicRef(REPO, 7), "merged"))]
    assert transport.writes == []  # a dispatch only: the wake never posts a comment


def test_an_untracked_pr_posts_nothing(monkeypatch):
    transport = _transport([_epic(7, [f"{REPO}#31"])], _pr(41))
    monkeypatch.setattr(wake_mod, "get_issue", _get_issue(transport))
    monkeypatch.setattr(wake_mod, "list_issues", _list_issues(transport))
    posts: list[tuple] = []
    monkeypatch.setattr(wake_mod, "post_dispatch", lambda *args: posts.append(args))

    assert wake_mod.main(["--repo", REPO, "--pr", "41"]) == 0
    assert posts == []


def test_main_fails_when_the_dispatch_cannot_be_posted(monkeypatch):
    transport = _transport([_epic(7, [f"{REPO}#41"])], _pr(41))
    monkeypatch.setattr(wake_mod, "get_issue", _get_issue(transport))
    monkeypatch.setattr(wake_mod, "list_issues", _list_issues(transport))

    def fail(*_args):
        raise wake_mod.WakeError("boom")

    monkeypatch.setattr(wake_mod, "post_dispatch", fail)

    assert wake_mod.main(["--repo", REPO, "--pr", "41"]) == 1


def test_post_dispatch_posts_one_repository_dispatch():
    transport = FakeTransport({})
    payload = wake_mod.wake_payload(EpicRef(REPO, 7))

    wake_mod.post_dispatch(REPO, wake_mod.EVENT_TYPE, payload, transport=transport)

    (args, body), = transport.writes
    assert args == ["api", "--method", "POST", f"/repos/{REPO}/dispatches", "--input", "-"]
    assert json.loads(body) == {"event_type": "nebuko-run", "client_payload": payload}


def test_the_payload_is_the_epic_wake_shape():
    payload = wake_mod.wake_payload(EpicRef(REPO, 7), "merged")

    assert payload["wake"] == "epic"
    assert payload["wake_reason"] == "merged"
    assert payload["org_repo"] == REPO
    assert payload["issue_number"] == 7
    assert payload["prompt_body"] == wake_mod.WAKE_PROMPT


def test_the_wake_payload_is_stable():
    epic = EpicRef(REPO, 7)

    assert wake_mod.wake_payload(epic, "merged") == wake_mod.wake_payload(epic, "merged")
