"""``{{ epic_context }}``: the epic facts a dispatched child prompt carries (#1583)."""

import logging

import pytest

from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.prompt_context import EPIC_CONTEXT_TOKEN, block, from_payload


def test_token_is_the_single_run_time_placeholder():
    assert EPIC_CONTEXT_TOKEN == "{{ epic_context }}"


def test_block_names_the_epic_task_plan_and_dependencies():
    text = block(
        "owner/repo#7",
        "T2",
        "https://github.com/owner/repo/issues/7#issuecomment-4242",
        ["owner/repo#12", "owner/repo#13"],
    )

    assert "`owner/repo#7`" in text
    assert "https://github.com/owner/repo/issues/7" in text
    assert "`T2`" in text
    assert "https://github.com/owner/repo/issues/7#issuecomment-4242" in text
    assert "`owner/repo#12`, `owner/repo#13`" in text


def test_block_states_a_missing_plan_explicitly():
    assert "not recorded on the epic" in block("owner/repo#7", "T2", None, [])


def test_block_says_none_without_dependencies():
    assert "Depends on: none" in block("owner/repo#7", "T2", None, [])


def test_from_payload_reads_the_client_payload():
    text = from_payload(
        {
            "client_payload": {
                "epic": "owner/repo#7",
                "task": "T2",
                "plan_link": "https://github.com/owner/repo/issues/7#issuecomment-4242",
                "dep_refs": ["owner/repo#12"],
            }
        }
    )

    assert "`owner/repo#7`" in text
    assert "`T2`" in text
    assert "`owner/repo#12`" in text


def test_from_payload_renders_empty_outside_an_epic_dispatch():
    assert from_payload({}) == ""
    assert from_payload({"client_payload": {"epic": "owner/repo#7"}}) == ""


def test_block_without_docs_has_no_document_links():
    text = block("owner/repo#7", "T2", None, [], docs=None)
    assert text == block("owner/repo#7", "T2", None, [])
    assert "architecture.md" not in text


def test_block_with_docs_links_the_architecture_and_the_task_folder():
    docs = EpicDocLinks(repo="owner/repo", epic=7, ref="abc123")
    text = block("owner/repo#7", "T2", None, [], docs=docs)
    assert (
        "https://github.com/owner/repo/blob/abc123/.nebuko/epics/7/architecture.md" in text
    )
    assert "https://github.com/owner/repo/tree/abc123/.nebuko/epics/7/tasks" in text


def test_from_payload_passes_the_docs_links_through():
    text = from_payload(
        {
            "client_payload": {
                "epic": "owner/repo#7",
                "task": "T2",
                "docs": {"repo": "owner/repo", "epic": 7, "ref": "abc123"},
            }
        }
    )
    assert "/blob/abc123/.nebuko/epics/7/architecture.md" in text


@pytest.mark.parametrize(
    "docs",
    [{"repo": "owner/repo", "epic": "seven", "ref": "abc123"}, "junk", ["owner/repo"]],
)
def test_from_payload_with_malformed_docs_renders_without_links_and_warns(docs, caplog):
    with caplog.at_level(logging.WARNING):
        text = from_payload(
            {"client_payload": {"epic": "owner/repo#7", "task": "T2", "docs": docs}}
        )
    assert text == from_payload(
        {"client_payload": {"epic": "owner/repo#7", "task": "T2"}}
    )
    assert "/blob/" not in text
    assert "malformed epic docs payload" in caplog.text


def test_reader_text_follows_the_links_when_docs_are_present():
    seen = []

    def reader(docs, task_file):
        seen.append((docs.ref, task_file))
        return "SECTIONS"

    payload = {
        "client_payload": {
            "epic": "owner/repo#7",
            "task": "T1",
            "docs": {"repo": "owner/repo", "epic": 7, "ref": "abc"},
            "task_file": "T1-parser.md",
        }
    }

    text = from_payload(payload, reader=reader)

    assert "blob/abc/.nebuko/epics/7/architecture.md" in text
    assert text.endswith("\n\nSECTIONS")
    assert seen == [("abc", "T1-parser.md")]


def test_without_docs_the_reader_is_never_called():
    payload = {"client_payload": {"epic": "owner/repo#7", "task": "T1"}}

    def reader(docs, task_file):
        raise AssertionError("no docs, so no reader")

    assert from_payload(payload, reader=reader) == from_payload(payload)
