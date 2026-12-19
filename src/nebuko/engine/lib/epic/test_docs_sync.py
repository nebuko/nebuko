from __future__ import annotations

import json
import subprocess

from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic import docs_sync
from nebuko.engine.lib.epic.docs_sync import (
    current_docs_pr_head,
    repin_docs_ref,
    seeded_epic_doc,
    seed_architecture_from_docs_branch,
)
from nebuko.engine.lib.epic.state import EpicState


def _state(ref: str = "old-sha") -> EpicState:
    return EpicState(docs=EpicDocLinks(repo="o/r", epic=7, ref=ref), docs_pr=12)


def _failing(argv: list[str]) -> str:
    raise subprocess.CalledProcessError(1, ["gh", *argv])


def test_repin_sets_the_docs_ref_to_the_pr_head() -> None:
    assert repin_docs_ref(_state(), "new-sha").docs.ref == "new-sha"


def test_repin_keeps_state_when_nothing_to_pin() -> None:
    state = _state()
    assert repin_docs_ref(state, None) is state
    assert repin_docs_ref(state, "old-sha") is state
    assert repin_docs_ref(EpicState(), "new-sha").docs is None


def test_head_sha_is_read_from_the_docs_pr() -> None:
    seen: list[list[str]] = []

    def runner(argv: list[str]) -> str:
        seen.append(argv)
        return "abc123\n"

    assert current_docs_pr_head("o/r", 12, runner=runner) == "abc123"
    assert "/repos/o/r/pulls/12" in seen[0][1]


def test_head_lookup_failure_returns_none() -> None:
    assert current_docs_pr_head("o/r", 12, runner=_failing) is None


def test_seed_writes_architecture_from_the_docs_head(tmp_path) -> None:
    def runner(argv: list[str]) -> str:
        if any("contents" in arg for arg in argv):
            assert argv[-1].endswith("?ref=head-sha")
            return "# Architecture\n"
        return json.dumps({"head": {"sha": "head-sha"}})

    assert seed_architecture_from_docs_branch(tmp_path, 7, repo="o/r", docs_pr=12, runner=runner)
    assert (tmp_path / ".nebuko/epics/7/architecture.md").read_text() == "# Architecture\n"


def test_seed_is_a_noop_without_the_file_or_a_docs_pr(tmp_path) -> None:
    assert not seed_architecture_from_docs_branch(tmp_path, 7, repo="o/r", docs_pr=None, runner=_failing)
    assert not seed_architecture_from_docs_branch(tmp_path, 7, repo="o/r", docs_pr=12, runner=_failing)
    assert not (tmp_path / ".nebuko").exists()


def test_seeded_epic_doc_returns_the_docs_head_copy_with_applied_suggestions(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(docs_sync, "epic_docs_pr", lambda repo, epic: 12)

    def runner(argv: list[str]) -> str:
        if any("contents" in arg for arg in argv):
            return "# Architecture\n\nAPPLIED-SUGGESTION\n"
        return json.dumps({"head": {"sha": "head-sha"}})

    text = seeded_epic_doc(tmp_path, "o/r", 7, runner=runner)

    assert "APPLIED-SUGGESTION" in text
    assert (tmp_path / ".nebuko/epics/7/architecture.md").read_text() == text


def test_seeded_epic_doc_is_empty_without_a_docs_pr(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(docs_sync, "get_issue", lambda repo, epic: {"body": ""})

    assert seeded_epic_doc(tmp_path, "o/r", 7, runner=_failing) == ""
    assert not (tmp_path / ".nebuko").exists()
