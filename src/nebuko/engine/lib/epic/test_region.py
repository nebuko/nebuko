import pytest

from nebuko.engine.lib.epic import region
from nebuko.engine.lib.epic.state import EpicState, EpicTask


def _state() -> EpicState:
    return EpicState(
        tasks=[
            EpicTask(id="T3", ref="owner/repo#123", title="Ship | it", state="done", evidence="owner/repo#456"),
            EpicTask(id="T5", ref="owner/repo#9", title="Broker", state="diverged", notes=["scope moved"]),
        ],
        dropped=["T2"],
    )


def test_state_round_trip_through_region():
    state = _state()
    body = region.replace("Goal text.\n", state)
    assert region.extract(body) == state


def test_state_json_cannot_close_the_html_comment():
    state = EpicState(tasks=[EpicTask(id="T1", ref="o/r#1", title="a --> <b>", notes=["x > y & z"])])
    text = state.to_json()
    assert "-->" not in text and "<" not in text and ">" not in text
    assert EpicState.from_json(text) == state


def test_text_outside_markers_is_left_untouched():
    outside_before = "# Epic goal\n\nKeep  this   spacing.\n\n"
    outside_after = "\n\nHuman notes below.\n"
    old = outside_before + region.START_MARKER + "\nstale\n" + region.END_MARKER + outside_after
    new = region.replace(old, _state())
    assert new.startswith(outside_before)
    assert new.endswith(outside_after)
    assert region.extract(new) == _state()


def test_region_is_appended_when_markers_are_absent():
    body = "Epic goal"
    new = region.replace(body, EpicState())
    assert new.startswith("Epic goal\n\n" + region.START_MARKER)
    assert new.count(region.START_MARKER) == 1
    assert region.extract(new) == EpicState()


def test_extract_returns_none_without_region():
    assert region.extract("plain body") is None


def test_missing_state_block_raises_instead_of_emptying():
    body = region.START_MARKER + "\n| table |\n" + region.END_MARKER
    with pytest.raises(region.EpicStateError):
        region.extract(body)


def test_render_escapes_pipes_and_shows_notes():
    table = region.render_table(_state())
    assert "Ship \\| it" in table
    assert "| T5 |" in table
    assert "_notes: scope moved_" in table
    assert table.splitlines()[0] == "| ID | Issue | State | Evidence | Next |"
