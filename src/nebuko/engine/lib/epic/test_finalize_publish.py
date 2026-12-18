"""``finalize_publish.publish_for_gate``: the epic docs are published before the gate (#1616)."""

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

