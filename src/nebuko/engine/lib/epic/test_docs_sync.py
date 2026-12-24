from __future__ import annotations

import subprocess

from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic import docs_sync
from nebuko.engine.lib.epic.docs_sync import (
    current_docs_pr_head,
    repin_docs_ref,
    seeded_epic_doc,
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


def test_seeded_epic_doc_reads_the_seeded_folder(tmp_path, monkeypatch) -> None:
    folder = tmp_path / ".nebuko/epics/7"
    folder.mkdir(parents=True)
    (folder / "architecture.md").write_text("# Architecture\n\nAPPLIED-SUGGESTION\n", encoding="utf-8")
    monkeypatch.setattr(docs_sync, "_gh", _failing)

    assert "APPLIED-SUGGESTION" in seeded_epic_doc(tmp_path, 7)


def test_seeded_epic_doc_is_empty_when_nothing_was_seeded(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(docs_sync, "_gh", _failing)

    assert seeded_epic_doc(tmp_path, 7) == ""
    assert not (tmp_path / ".nebuko").exists()
