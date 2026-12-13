"""``{{ epic_context }}``: the epic facts a dispatched child prompt carries (#1583)."""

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
