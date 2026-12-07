import json

import pytest

from nebuko.engine.lib.epic.ops import OpApplier, OpRejected, parse_ops
from nebuko.engine.lib.epic.state import EpicState, EpicTask


def _base() -> EpicState:
    return EpicState(
        tasks=[
            EpicTask(id="T3", ref="o/r#123", title="A", state="in_progress"),
            EpicTask(id="T5", ref="o/r#5", title="B", state="todo"),
        ],
        dropped=["T2"],
    )


def _apply(ops_json: str, state: EpicState | None = None) -> EpicState:
    return OpApplier().apply(state or _base(), parse_ops(ops_json))


def _rejected(ops_json: str) -> list[str]:
    with pytest.raises(OpRejected) as excinfo:
        _apply(ops_json)
    return excinfo.value.errors


def test_add_creates_task_with_stable_id():
    result = _apply('[{"op":"add","id":"T7","ref":"o/r#1502","title":"New"}]')
    assert [t.id for t in result.tasks] == ["T3", "T5", "T7"]
    assert result.tasks[-1].state == "todo"


def test_add_rejects_an_id_in_use():
    assert "already used" in _rejected('[{"op":"add","id":"T3","ref":"o/r#1","title":"x"}]')[0]


def test_dropped_id_is_never_reused():
    assert "never reused" in _rejected('[{"op":"add","id":"T2","ref":"o/r#1","title":"x"}]')[0]


def test_done_requires_evidence_on_add_and_set():
    assert "requires evidence" in _rejected('[{"op":"add","id":"T9","ref":"o/r#9","title":"x","state":"done"}]')[0]
    assert "requires evidence" in _rejected('[{"op":"set","id":"T3","state":"done"}]')[0]


def test_set_done_with_evidence_is_applied():
    result = _apply('[{"op":"set","id":"T3","state":"done","evidence":"o/r#1491"}]')
    assert result.tasks[0].state == "done"
    assert result.tasks[0].evidence == "o/r#1491"


def test_state_outside_the_allowed_set_is_rejected_at_parse():
    with pytest.raises(OpRejected):
        parse_ops('[{"op":"set","id":"T3","state":"merged"}]')


def test_drop_requires_a_reason_and_removes_the_task():
    with pytest.raises(OpRejected):
        parse_ops('[{"op":"drop","id":"T5"}]')
    result = _apply('[{"op":"drop","id":"T5","reason":"superseded by T7"}]')
    assert [t.id for t in result.tasks] == ["T3"]
    assert result.dropped == ["T2", "T5"]


def test_note_appends_text_without_changing_state():
    result = _apply('[{"op":"note","id":"T5","text":"diverged: scope moved"}]')
    assert result.tasks[1].notes == ["diverged: scope moved"]
    assert result.tasks[1].state == "todo"


def test_unknown_id_is_rejected():
    assert "unknown id T99" in _rejected('[{"op":"note","id":"T99","text":"x"}]')[0]


def test_set_without_change_is_rejected():
    assert "needs state, evidence or next" in _rejected('[{"op":"set","id":"T3"}]')[0]


def test_unknown_fields_are_rejected():
    with pytest.raises(OpRejected):
        parse_ops('[{"op":"note","id":"T3","text":"x","state":"done"}]')


def test_batch_is_all_or_nothing_and_reports_every_failure():
    ops = json.dumps(
        [
            {"op": "set", "id": "T3", "state": "blocked"},
            {"op": "set", "id": "T5", "state": "done"},
            {"op": "drop", "id": "T404", "reason": "x"},
        ]
    )
    state = _base()
    with pytest.raises(OpRejected) as excinfo:
        OpApplier().apply(state, parse_ops(ops))
    assert len(excinfo.value.errors) == 2
    assert state == _base()


def test_parse_accepts_one_code_fence_and_rejects_non_lists():
    fenced = '```json\n[{"op":"note","id":"T3","text":"hi"}]\n```'
    assert len(parse_ops(fenced)) == 1
    with pytest.raises(OpRejected):
        parse_ops('{"op":"note"}')
    with pytest.raises(OpRejected):
        parse_ops("not json")


def _add_with_deps(task_id: str, deps: list[str]) -> str:
    return json.dumps([{"op": "add", "id": task_id, "ref": "o/r#1", "title": "x", "depends_on": deps}])


def test_add_with_valid_depends_on_is_stored():
    result = _apply(_add_with_deps("T7", ["T3", "T5"]))
    assert result.tasks[-1].depends_on == ["T3", "T5"]


def test_depends_on_unknown_id_is_rejected():
    assert "depends_on unknown id T9" in _rejected(_add_with_deps("T7", ["T9"]))[0]


def test_depends_on_dropped_id_is_rejected():
    assert "depends_on unknown id T2" in _rejected(_add_with_deps("T7", ["T2"]))[0]


def test_self_dependency_is_a_cycle():
    assert "dependency cycle: T7 -> T7" in _rejected(_add_with_deps("T7", ["T7"]))[0]


def test_three_node_cycle_is_rejected_and_nothing_applied():
    ops = json.dumps(
        [
            {"op": "add", "id": "T7", "ref": "o/r#7", "title": "a", "depends_on": ["T8"]},
            {"op": "add", "id": "T8", "ref": "o/r#8", "title": "b", "depends_on": ["T9"]},
            {"op": "add", "id": "T9", "ref": "o/r#9", "title": "c", "depends_on": ["T7"]},
        ]
    )
    errors = _rejected(ops)
    assert len(errors) == 1
    assert "dependency cycle" in errors[0]
    assert "T7" in errors[0] and "T8" in errors[0] and "T9" in errors[0]


def test_add_depending_on_existing_chain_is_not_a_cycle():
    base = EpicState(
        tasks=[
            EpicTask(id="T1", ref="o/r#1", title="a", depends_on=["T2"]),
            EpicTask(id="T2", ref="o/r#2", title="b"),
        ]
    )
    ops = parse_ops(
        json.dumps([{"op": "add", "id": "T3", "ref": "o/r#3", "title": "c", "depends_on": ["T1"]}])
    )
    result = OpApplier().apply(base, ops)
    assert [t.id for t in result.tasks] == ["T1", "T2", "T3"]


def test_state_json_without_depends_on_loads_with_empty_list():
    raw = '{"v":1,"tasks":[{"id":"T1","ref":"o/r#1","title":"a"}],"dropped":[]}'
    state = EpicState.from_json(raw)
    assert state.tasks[0].depends_on == []
