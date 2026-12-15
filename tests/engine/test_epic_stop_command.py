"""`/nebuko stop` and `resume --personal` on an epic (issue #1581)."""

from __future__ import annotations

import pytest

from nebuko.engine.lib.epic import loop as loop_mod
from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.state import EpicState, EpicTask
from nebuko.engine.lib.resolve_config import resolve_config

EPIC_STATE = EpicState(
    tasks=[EpicTask(id="t1", ref="owner/repo#11", title="task", state="todo")]
)


class _FakeIssue:
    def __init__(self, body):
        self.body = body

    def get_issue(self, repo, number, transport=None):
        return {"body": self.body}

    def update_issue_body(self, repo, number, body, transport=None):
        self.body = body
        return True

    def state(self):
        return region.extract(self.body)


@pytest.fixture
def fake(monkeypatch):
    issue = _FakeIssue(region.replace("Epic body\n", EPIC_STATE))
    monkeypatch.setattr(loop_mod, "get_issue", issue.get_issue)
    monkeypatch.setattr(loop_mod, "update_issue_body", issue.update_issue_body)
    return issue


def _resolve(body, **kwargs):
    return resolve_config(
        trigger_body=body, prompt_base="", workflows_dir="", is_bot=False, **kwargs
    )


def test_stop_halts_the_epic_and_refuses_to_dispatch(fake):
    result = _resolve("/nebuko stop", repo="owner/repo", issue_number=7)

    assert result["SKIP_AGENT"] == "true"
    assert "halted" in result["REASON"]
    assert fake.state().halted is True


def test_stop_twice_says_it_was_already_halted(fake):
    _resolve("/nebuko stop", repo="owner/repo", issue_number=7)
    result = _resolve("/nebuko stop", repo="owner/repo", issue_number=7)

    assert "already halted" in result["REASON"]


def test_stop_refuses_an_issue_that_is_not_an_epic(monkeypatch):
    monkeypatch.setattr(
        loop_mod, "get_issue", lambda *_a, **_k: {"body": "a plain issue"}
    )
    result = _resolve("/nebuko stop", repo="owner/repo", issue_number=7)

    assert result["COMMAND_ERROR"] == "true"
    assert "stop refused" in result["REASON"]


def test_a_bot_cannot_stop_an_epic(fake):
    result = resolve_config(
        trigger_body="<!-- bot-workflow-terminal -->\n/nebuko stop",
        prompt_base="",
        workflows_dir="",
        is_bot=True,
        repo="owner/repo",
        issue_number=7,
    )

    assert fake.state().halted is False
    assert result.get("SKIP_KIND") != "terminal"


def test_resume_personal_lifts_the_stop(fake):
    fake.body = region.replace(
        "Epic body\n", EPIC_STATE.model_copy(update={"halted": True})
    )

    result = _resolve("/nebuko resume --personal", repo="owner/repo", issue_number=7)

    assert result["SKIP_AGENT"] == "true"
    assert "resumed" in result["REASON"]
    assert fake.state().halted is False


def test_resume_personal_without_a_stop_falls_through(fake):
    result = _resolve("/nebuko resume --personal", repo="owner/repo", issue_number=7)

    assert "resumed" not in str(result.get("REASON") or "")
