"""write_epic_doc: workflow and epic guards, path scope, SDK tool spec (epic artifacts)."""

import pytest

from nebuko.engine.agent_host import _applied_env
from nebuko.engine.lib.agent_script.features.epic_doc_tool import (
    EpicDocRefused,
    WriteEpicDocAction,
    WriteEpicDocExecutor,
    WriteEpicDocTool,
    write_epic_doc,
)
from nebuko.engine.lib.agent_script.sub_domains.tool_resolution.tool_resolution import (
    resolve_toolset,
)
from nebuko.engine.run_loop import _ensure_child_identity

GOOD_ENV = {"WORKFLOW_NAME": "epic-plan", "TARGET_NUMBER": "7"}


def test_writes_into_the_epic_folder_of_the_issue(tmp_path):
    text = write_epic_doc("architecture.md", "# A", root=tmp_path, environ=GOOD_ENV)
    assert text.startswith("Epic doc written: .nebuko/epics/7/architecture.md\n")
    assert (tmp_path / ".nebuko/epics/7/architecture.md").read_text() == "# A"


@pytest.mark.parametrize("workflow", ["default", "dev-review-loop", "", None])
def test_refuses_outside_the_epic_plan_workflow(tmp_path, workflow):
    env = {"TARGET_NUMBER": "7"}
    if workflow is not None:
        env["WORKFLOW_NAME"] = workflow
    with pytest.raises(EpicDocRefused, match="epic-plan"):
        write_epic_doc("architecture.md", "# A", root=tmp_path, environ=env)
    assert not (tmp_path / ".nebuko").exists()


@pytest.mark.parametrize("issue", [None, "", "abc", "0", "-3", "７"])
def test_refuses_without_a_known_epic_number(tmp_path, issue):
    env = {"WORKFLOW_NAME": "epic-plan"}
    if issue is not None:
        env["TARGET_NUMBER"] = issue
    with pytest.raises(EpicDocRefused, match="TARGET_NUMBER"):
        write_epic_doc("architecture.md", "# A", root=tmp_path, environ=env)
    assert not (tmp_path / ".nebuko").exists()


def test_refuses_when_the_workspace_is_unknown(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(EpicDocRefused, match="workspace"):
        write_epic_doc("architecture.md", "# A", root=None, environ=GOOD_ENV)
    observation = WriteEpicDocExecutor(root=None)(
        WriteEpicDocAction(path="architecture.md", content="x")
    )
    assert observation.is_error
    assert not (tmp_path / ".nebuko").exists()


def test_writes_through_the_applied_env_of_a_real_epic_plan_run(tmp_path, monkeypatch):
    monkeypatch.delenv("TARGET_NUMBER", raising=False)
    monkeypatch.delenv("WORKFLOW_NAME", raising=False)
    # The production env builder seeds TARGET_NUMBER from the run's target issue.
    run_env = _ensure_child_identity(
        {"WORKFLOW_NAME": "epic-plan", "REPO_NAME": "owner/repo"}, None, 7
    )
    with _applied_env(run_env):
        observation = WriteEpicDocExecutor(root=tmp_path)(
            WriteEpicDocAction(path="architecture.md", content="# A")
        )
    assert not observation.is_error
    assert (tmp_path / ".nebuko/epics/7/architecture.md").read_text() == "# A"


def test_rejects_paths_outside_the_scope(tmp_path):
    with pytest.raises(ValueError):
        write_epic_doc("../../escape.md", "x", root=tmp_path, environ=GOOD_ENV)
    assert not (tmp_path / "escape.md").exists()


def test_executor_returns_a_correctable_error_observation(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKFLOW_NAME", "default")
    monkeypatch.setenv("TARGET_NUMBER", "7")
    observation = WriteEpicDocExecutor(root=tmp_path)(
        WriteEpicDocAction(path="architecture.md", content="x")
    )
    assert observation.is_error
    assert "rejected" in observation.text


def test_executor_writes_under_the_run_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKFLOW_NAME", "epic-plan")
    monkeypatch.setenv("TARGET_NUMBER", "7")
    observation = WriteEpicDocExecutor(root=tmp_path)(
        WriteEpicDocAction(path="tasks/T1-a.md", content="task")
    )
    assert not observation.is_error
    assert (tmp_path / ".nebuko/epics/7/tasks/T1-a.md").read_text() == "task"


def test_tool_is_named_write_epic_doc_and_takes_no_parameters():
    assert WriteEpicDocTool.name == "write_epic_doc"
    (tool,) = WriteEpicDocTool.create()
    assert tool.name == "write_epic_doc"
    with pytest.raises(ValueError):
        WriteEpicDocTool.create(unexpected=True)


def test_resolve_toolset_serves_write_epic_doc():
    resolved = resolve_toolset(["write_epic_doc"], "architect")
    assert [tool.name for tool in resolved.sdk_tools] == ["write_epic_doc"]


def test_architecture_write_names_the_gaps_and_the_edge_reminder(tmp_path):
    from nebuko.engine.lib.epic.architecture_doc import CONCERN_HEADINGS

    content = "<!-- nebuko:section 0 -->\nheader\n<!-- /nebuko:section -->\n"
    text = write_epic_doc("architecture.md", content, root=tmp_path, environ=GOOD_ENV)

    assert text.startswith("Epic doc written: .nebuko/epics/7/architecture.md\n")
    assert "missing section markers: 1, 2, 3, 3.1" in text
    assert "section 8 is missing or has empty: " + ", ".join(CONCERN_HEADINGS) in text
    assert text.endswith("Reminder: each depends_on edge needs an `A→B:` line in section 5a.")


def test_architecture_write_reports_no_gaps_for_a_complete_document(tmp_path):
    from nebuko.engine.lib.epic.architecture_doc import CONCERN_HEADINGS, REQUIRED_SECTIONS

    concerns = "\n".join(f"{heading}\nNone, because local." for heading in CONCERN_HEADINGS)
    content = "\n".join(
        f"<!-- nebuko:section {sid} -->\n{concerns if sid == '8' else 'body'}\n<!-- /nebuko:section -->"
        for sid in REQUIRED_SECTIONS
    )
    text = write_epic_doc("architecture.md", content, root=tmp_path, environ=GOOD_ENV)

    assert "Gaps in architecture.md: none." in text


def test_other_writes_get_no_feedback(tmp_path):
    text = write_epic_doc("tasks/T1-setup.md", "# T1", root=tmp_path, environ=GOOD_ENV)
    assert text == "Epic doc written: .nebuko/epics/7/tasks/T1-setup.md"
