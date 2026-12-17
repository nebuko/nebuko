"""Deterministic plan renderer: plan.json, one tasks/<id>-<slug>.md per task (epic artifacts)."""

import json

import pytest

from nebuko.engine.lib.epic.plan import EpicPlan, PlanTask
from nebuko.engine.lib.epic.render_plan import main, render_all, render_summary, render_task


def _plan():
    return EpicPlan(
        tasks=[
            PlanTask(
                id="T1",
                repo="owner/repo",
                title="Set up storage",
                body="Create the store.\n\nAcceptance: tests pass.",
                complexity="low",
            ),
            PlanTask(
                id="T2",
                repo="owner/repo",
                title="Wire the | pipeline",
                body="Connect it.",
                depends_on=["T1"],
            ),
        ]
    )


def _tree(folder):
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def test_render_all_is_byte_identical_across_runs(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    render_all(_plan(), first)
    render_all(_plan(), second)
    assert _tree(first) == _tree(second)


def test_render_all_writes_plan_json_and_one_file_per_task(tmp_path):
    written = render_all(_plan(), tmp_path)
    assert [p.relative_to(tmp_path).as_posix() for p in written] == [
        "plan.json",
        "tasks/T1-set-up-storage.md",
        "tasks/T2-wire-the-pipeline.md",
    ]
    assert sorted(_tree(tmp_path)) == [
        "plan.json",
        "tasks/T1-set-up-storage.md",
        "tasks/T2-wire-the-pipeline.md",
    ]
    assert json.loads((tmp_path / "plan.json").read_text())["tasks"][1]["depends_on"] == ["T1"]


def test_render_all_removes_stale_task_files(tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "T9-gone.md").write_text("stale")
    render_all(_plan(), tmp_path)
    assert not (tasks / "T9-gone.md").exists()
    assert len(list(tasks.glob("*.md"))) == 2


def test_render_all_refuses_colliding_task_files(tmp_path):
    plan = EpicPlan(
        tasks=[
            PlanTask(id="T1", repo="o/r", title="a-b", body="x"),
            PlanTask(id="T1-a", repo="o/r", title="b", body="y"),
        ]
    )
    with pytest.raises(ValueError, match="collide"):
        render_all(plan, tmp_path)


def test_render_task_names_the_task_and_its_dependencies():
    text = render_task(_plan().tasks[1])
    assert text.startswith("# T2 — Wire the | pipeline\n")
    assert "**Depends on:** T1" in text
    assert text.endswith("Connect it.\n")


def test_render_summary_lists_every_task_with_escaped_cells():
    text = render_summary(_plan())
    assert "| T2 | [Wire the \\| pipeline](tasks/T2-wire-the-pipeline.md) |" in text
    assert "## T1 — Set up storage" in text
    assert "## T2 — Wire the | pipeline" in text


def test_cli_renders_a_plan_file(tmp_path):
    source = tmp_path / "plan.json"
    source.write_text(json.dumps(_plan().model_dump(mode="json", exclude_none=True)))
    out = tmp_path / "out"
    assert main([str(source), "--out", str(out), "--summary", str(tmp_path / "s.md")]) == 0
    assert (out / "tasks/T1-set-up-storage.md").exists()
    assert (tmp_path / "s.md").read_text().startswith("# Epic plan")


def test_cli_rejects_an_invalid_plan(tmp_path, capsys):
    source = tmp_path / "plan.json"
    source.write_text('{"tasks": [{"id": "T1", "title": "t", "body": "b", "depends_on": ["T9"]}]}')
    assert main([str(source), "--out", str(tmp_path / "out")]) == 1
    assert "depends_on unknown id T9" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
