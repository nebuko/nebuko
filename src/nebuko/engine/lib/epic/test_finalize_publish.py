"""``finalize_publish``: the epic docs are published by the run that wrote them (#1616, #1650)."""

from contextlib import contextmanager

import pytest

from nebuko.engine.lib.epic import finalize_publish, publish_docs, record, region
from nebuko.engine.lib.epic.artifacts import EpicDocLinks, PublishedDocs
from nebuko.engine.lib.epic.state import EpicState

REPO = "owner/repo"
SHA = "c" * 40
PLAN = (
    '<epicPlan>{"epic": 7, "tasks": [{"id": "T1", "title": "Parse", "body": "Parse the input.",'
    ' "depends_on": [], "complexity": "low"}]}</epicPlan>'
)


def _document(five_a: str = "fn parse() -> Doc") -> str:
    """A complete architecture.md: all 13 section markers, section 6 empty."""
    parts = []
    for section in ("0", "1", "2", "3", "3.1", "4", "5a", "5b", "6", "7", "8", "9", "10"):
        body = five_a if section == "5a" else ("" if section == "6" else f"text {section}")
        parts.append(f"<!-- nebuko:section {section} -->\n{body}\n<!-- /nebuko:section -->\n")
    return "\n".join(parts)


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / ".nebuko" / "epics" / "7"
    folder.mkdir(parents=True)
    (folder / "architecture.md").write_text(_document())
    return tmp_path


@pytest.fixture
def calls(monkeypatch):
    log = {"publish": [], "record": [], "error": []}

    def fake_run(repo, number, *, root, transport=None, **kwargs):
        log["publish"].append((repo, number, root))
        links = EpicDocLinks(repo=repo, epic=number, ref=SHA)
        return PublishedDocs(branch="epic/7-docs", pr=12, links=links)

    monkeypatch.setattr(publish_docs, "run", fake_run)
    monkeypatch.setattr(
        finalize_publish,
        "record_docs",
        lambda repo, number, docs, pr, **kwargs: log["record"].append((number, docs, pr)),
    )
    monkeypatch.setattr(
        finalize_publish,
        "record_docs_error",
        lambda repo, number, reason, **kwargs: log["error"].append(reason),
    )
    return log


class TestPublishForGate:
    def test_publishes_and_records_the_links_in_epic_plan(self, root, calls):
        published = finalize_publish.publish_for_gate("epic-plan", REPO, 7, root, epic_plan_body=PLAN)

        assert published.pr == 12
        assert calls["publish"] == [(REPO, 7, root)]
        assert calls["record"] == [(7, EpicDocLinks(repo=REPO, epic=7, ref=SHA), 12)]
        assert calls["error"] == []

    @pytest.mark.parametrize("workflow", ["default", "epic", ""])
    def test_nothing_is_published_outside_epic_plan(self, root, calls, workflow):
        assert finalize_publish.publish_for_gate(workflow, REPO, 7, root, epic_plan_body=PLAN) is None
        assert calls["publish"] == []

    def test_nothing_is_published_without_a_target_epic(self, root, calls):
        assert finalize_publish.publish_for_gate("epic-plan", REPO, None, root, epic_plan_body=PLAN) is None
        assert calls["publish"] == []

    def test_nothing_is_published_without_the_epic_folder(self, tmp_path, calls):
        assert finalize_publish.publish_for_gate("epic-plan", REPO, 7, tmp_path, epic_plan_body=PLAN) is None
        assert calls == {"publish": [], "record": [], "error": []}

    def test_a_failed_publish_is_recorded_and_fails_closed(self, root, calls, monkeypatch):
        def failing_run(*args, **kwargs):
            raise RuntimeError("push rejected")

        monkeypatch.setattr(publish_docs, "run", failing_run)

        with pytest.raises(finalize_publish.PublishFailed, match="push rejected") as exc:
            finalize_publish.publish_for_gate("epic-plan", REPO, 7, root, epic_plan_body=PLAN)

        assert "republish" in str(exc.value)
        assert calls["error"] == [str(exc.value)]
        assert calls["record"] == []

    def test_a_failed_record_fails_closed_too(self, root, calls, monkeypatch):
        def failing_record(*args, **kwargs):
            raise RuntimeError("no write access")

        monkeypatch.setattr(finalize_publish, "record_docs", failing_record)

        with pytest.raises(finalize_publish.PublishFailed, match="no write access"):
            finalize_publish.publish_for_gate("epic-plan", REPO, 7, root, epic_plan_body=PLAN)
        assert len(calls["error"]) == 1

    def test_a_rejected_plan_republishes_on_the_next_run(self, root, calls):
        finalize_publish.publish_for_gate("epic-plan", REPO, 7, root, epic_plan_body=PLAN)
        finalize_publish.publish_for_gate("epic-plan", REPO, 7, root, epic_plan_body=PLAN)

        assert calls["publish"] == [(REPO, 7, root), (REPO, 7, root)]
        assert len(calls["record"]) == 2


class TestPrepareDocs:
    def test_derives_plan_json_tasks_section_six_and_contract(self, root):
        finalize_publish.prepare_docs(root, 7, PLAN, default_repo=REPO)

        scope = root / ".nebuko" / "epics" / "7"
        assert (scope / "plan.json").is_file()
        assert [path.name for path in (scope / "tasks").glob("*.md")] == ["T1-parse.md"]
        text = (scope / "architecture.md").read_text()
        section_six = text.split("<!-- nebuko:section 6 -->")[1].split("<!-- /nebuko:section -->")[0]
        assert "| T1 | [Parse]" in section_six
        assert (scope / "contract.md").read_text() == "fn parse() -> Doc\n"

    def test_a_missing_five_a_body_removes_a_stale_contract(self, root):
        scope = root / ".nebuko" / "epics" / "7"
        (scope / "architecture.md").write_text(_document(five_a=""))
        (scope / "contract.md").write_text("old\n")

        finalize_publish.prepare_docs(root, 7, PLAN, default_repo=REPO)

        assert not (scope / "contract.md").exists()

    def test_an_invalid_plan_publishes_nothing_and_fails_closed(self, root, calls):
        with pytest.raises(finalize_publish.PublishFailed):
            finalize_publish.publish_for_gate(
                "epic-plan", REPO, 7, root, epic_plan_body="<epicPlan>{}</epicPlan>"
            )
        assert calls["publish"] == []
        assert len(calls["error"]) == 1

    def test_a_missing_epic_plan_fails_closed(self, root, calls):
        with pytest.raises(finalize_publish.PublishFailed, match="epic_plan section is missing"):
            finalize_publish.publish_for_gate("epic-plan", REPO, 7, root)
        assert calls["publish"] == []


class TestDocsLinkLine:
    def test_docs_link_line_names_pr_and_sha(self):
        links = EpicDocLinks(repo=REPO, epic=7, ref=SHA)
        line = finalize_publish.docs_link_line(PublishedDocs(branch="epic/7-docs", pr=12, links=links))

        assert line == (
            f"Epic docs: PR #12, [`architecture.md`](https://github.com/{REPO}/blob/{SHA}"
            f"/.nebuko/epics/7/architecture.md) at `{SHA}`"
        )


class TestRecordDocsClearsTheError:
    def test_a_successful_record_clears_an_earlier_publish_error(self, monkeypatch):
        body = region.replace("Epic body\n", EpicState(docs_error="epic docs were not published: x"))
        store = {"body": body}
        monkeypatch.setattr(
            record, "get_issue", lambda *a, **k: {"number": 7, "body": store["body"]}
        )
        monkeypatch.setattr(
            record,
            "update_issue_body",
            lambda repo, number, body, **k: store.update(body=body) or True,
        )
        docs = EpicDocLinks(repo=REPO, epic=7, ref=SHA)

        record.record_docs(REPO, 7, docs, 12)

        state = region.extract(store["body"])
        assert state.docs == docs
        assert state.docs_pr == 12
        assert state.docs_error is None


def _scope(root):
    return root / ".nebuko" / "epics" / "7"


def _edit(root, rel, old, new):
    path = _scope(root) / rel
    path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")


def _snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def branch(tmp_path, monkeypatch):
    """The docs branch's copy of epic 7, served through ``docs_branch_tree``."""
    tree = tmp_path / "branch"
    (tree / ".nebuko" / "epics" / "7").mkdir(parents=True)
    (tree / ".nebuko" / "epics" / "7" / "architecture.md").write_text(_document())
    finalize_publish.prepare_docs(tree, 7, PLAN, default_repo=REPO)

    @contextmanager
    def docs_tree(checkout, number, **kwargs):
        yield tree

    monkeypatch.setattr(publish_docs, "docs_branch_tree", docs_tree)
    monkeypatch.setattr(publish_docs, "recorded_state", lambda *a, **k: EpicState(docs_pr=12))
    return tree


@pytest.fixture
def seeded(root, branch):
    """The checkout after the engine seeded the epic folder from the docs branch."""
    assert publish_docs.seed_docs_folder(REPO, 7, root) is True
    return root


@pytest.fixture
def baseline(branch):
    """What the engine recorded at seeding: the docs branch's ``architecture.md``."""
    return finalize_publish.SeededDocs(
        architecture=(branch / ".nebuko" / "epics" / "7" / "architecture.md").read_bytes()
    )


class TestPublishSessionDocs:
    def test_an_architecture_edit_publishes_and_repins_the_docs_ref(self, seeded, baseline, calls):
        _edit(seeded, "architecture.md", "text 1", "text 1 edited")

        result = finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)

        assert result.published is not None and result.plan_edits_dropped is False
        assert calls["publish"] == [(REPO, 7, seeded)]
        assert calls["record"] == [(7, EpicDocLinks(repo=REPO, epic=7, ref=SHA), 12)]
        assert calls["error"] == []

    def test_only_architecture_is_taken_and_the_other_documents_stay_as_on_the_branch(
        self, seeded, baseline, branch, monkeypatch
    ):
        _edit(seeded, "architecture.md", "text 1", "text 1 edited")
        published = {}

        def fake_run(repo, number, *, root, transport=None, **kwargs):
            published.update(_snapshot(_scope(root)))
            return PublishedDocs(branch="epic/7-docs", pr=12, links=EpicDocLinks(repo=repo, epic=number, ref=SHA))

        monkeypatch.setattr(publish_docs, "run", fake_run)
        monkeypatch.setattr(finalize_publish, "record_docs", lambda *a, **k: None)

        finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)

        branch_copy = _snapshot(branch / ".nebuko" / "epics" / "7")
        assert published["plan.json"] == branch_copy["plan.json"]
        assert published["contract.md"] == branch_copy["contract.md"]
        assert {k: v for k, v in published.items() if k.startswith("tasks/")} == {
            k: v for k, v in branch_copy.items() if k.startswith("tasks/")
        }
        assert published["architecture.md"] != branch_copy["architecture.md"]

    def test_a_plan_edit_is_dropped_and_flagged_for_a_replan(self, seeded, baseline, branch, calls):
        _edit(seeded, "architecture.md", "text 1", "text 1 edited")
        _edit(seeded, "plan.json", '"Parse"', '"Parse more"')

        result = finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)

        assert result.plan_edits_dropped is True
        assert result.published is not None
        branch_copy = (branch / ".nebuko" / "epics" / "7" / "plan.json").read_bytes()
        assert (_scope(seeded) / "plan.json").read_bytes() == branch_copy

    def test_a_plan_edit_alone_publishes_nothing_but_is_flagged(self, seeded, baseline, branch, calls):
        _edit(seeded, "plan.json", '"Parse"', '"Parse more"')

        result = finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)

        assert result == finalize_publish.SessionDocs(published=None, plan_edits_dropped=True)
        assert calls["publish"] == [] and calls["record"] == []
        branch_copy = (branch / ".nebuko" / "epics" / "7" / "plan.json").read_bytes()
        assert (_scope(seeded) / "plan.json").read_bytes() == branch_copy

    def test_an_unchanged_architecture_adds_no_docs_commit(self, seeded, baseline, calls):
        result = finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)

        assert result == finalize_publish.SessionDocs(published=None)
        assert calls["publish"] == [] and calls["record"] == []

    def test_no_docs_pr_is_a_no_op(self, root, calls, monkeypatch):
        monkeypatch.setattr(publish_docs, "recorded_state", lambda *a, **k: EpicState())
        _edit(root, "architecture.md", "text 1", "text 1 edited")

        result = finalize_publish.publish_session_docs(REPO, 7, root)

        assert result.published is None and calls["publish"] == []

    def test_no_epic_folder_is_a_no_op(self, tmp_path, calls):
        assert finalize_publish.publish_session_docs(REPO, 7, tmp_path).published is None
        assert calls["publish"] == []

    def test_a_missing_docs_branch_fails_closed(self, seeded, baseline, calls, monkeypatch):
        @contextmanager
        def no_branch(checkout, number, **kwargs):
            yield None

        monkeypatch.setattr(publish_docs, "docs_branch_tree", no_branch)
        _edit(seeded, "architecture.md", "text 1", "text 1 edited")

        with pytest.raises(finalize_publish.PublishFailed):
            finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)
        assert calls["error"] and "missing on the remote" in calls["error"][0]
        assert calls["publish"] == []

    def test_a_failed_publish_is_recorded_and_fails_closed(self, seeded, baseline, calls, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(publish_docs, "run", boom)
        _edit(seeded, "architecture.md", "text 1", "text 1 edited")

        with pytest.raises(finalize_publish.PublishFailed, match="boom"):
            finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)
        assert len(calls["error"]) == 1 and "boom" in calls["error"][0]

    def test_a_branch_move_during_an_unedited_run_publishes_nothing_and_keeps_the_human_commit(
        self, seeded, branch, baseline, calls
    ):
        human = _document().replace("text 1", "text 1 human")
        (branch / ".nebuko" / "epics" / "7" / "architecture.md").write_text(human)

        result = finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)

        assert result == finalize_publish.SessionDocs(published=None)
        assert calls["publish"] == [] and calls["record"] == [] and calls["error"] == []
        assert (branch / ".nebuko" / "epics" / "7" / "architecture.md").read_text() == human

    def test_a_branch_move_during_an_edited_run_fails_closed_and_overwrites_nothing(
        self, seeded, branch, baseline, calls
    ):
        _edit(seeded, "architecture.md", "text 1", "text 1 edited")
        human = _document().replace("text 2", "text 2 human")
        (branch / ".nebuko" / "epics" / "7" / "architecture.md").write_text(human)

        with pytest.raises(finalize_publish.PublishFailed, match="docs branch moved during the run, re-run"):
            finalize_publish.publish_session_docs(REPO, 7, seeded, baseline=baseline)
        assert calls["publish"] == []
        assert len(calls["error"]) == 1 and "moved during the run" in calls["error"][0]
        assert (branch / ".nebuko" / "epics" / "7" / "architecture.md").read_text() == human

    def test_an_unseeded_run_with_a_local_edit_fails_closed(self, seeded, calls):
        _edit(seeded, "architecture.md", "text 1", "text 1 edited")

        with pytest.raises(finalize_publish.PublishFailed, match="not seeded before the run"):
            finalize_publish.publish_session_docs(REPO, 7, seeded)
        assert calls["publish"] == []



class TestRegenerateDocs:
    def test_rebuilds_exactly_what_prepare_docs_derived(self, root):
        finalize_publish.prepare_docs(root, 7, PLAN, default_repo=REPO)
        derived = _snapshot(_scope(root))
        (_scope(root) / "contract.md").unlink()
        for task in (_scope(root) / "tasks").glob("*.md"):
            task.write_text("stale\n", encoding="utf-8")

        finalize_publish.regenerate_docs(root, 7)

        assert _snapshot(_scope(root)) == derived

