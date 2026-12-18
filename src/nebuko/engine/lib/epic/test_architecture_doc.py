"""``architecture_doc``: the epic document's section markers, section helpers and read-only validator."""

from types import SimpleNamespace

import pytest

from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr
from nebuko.engine.lib.epic import architecture_doc
from nebuko.engine.lib.epic.architecture_doc import (
    REQUIRED_SECTIONS,
    missing_sections,
    replace_section_body,
    section_body,
    section_ids,
    validate_architecture_doc,
)
from nebuko.engine.lib.epic.plan import parse_plan


def _document(omit: str = "") -> str:
    """A complete document with all 13 markers; ``omit`` drops one opening marker."""
    parts = []
    for section in REQUIRED_SECTIONS:
        if section == omit:
            continue
        body = "fn parse() -> Doc" if section == "5a" else f"text {section}"
        parts.append(f"<!-- nebuko:section {section} -->\n{body}\n<!-- /nebuko:section -->\n")
    return "\n".join(parts)


@pytest.fixture
def epic_root(tmp_path, monkeypatch):
    monkeypatch.setattr(ensure_pr, "_repo_root", lambda: str(tmp_path))
    folder = tmp_path / ".nebuko" / "epics" / "7"
    folder.mkdir(parents=True)
    return folder


CTX = SimpleNamespace(target_number=7)


class TestSectionHelpers:
    def test_section_ids_follow_the_document_order(self):
        assert section_ids(_document()) == list(REQUIRED_SECTIONS)

    def test_missing_sections_names_each_absent_id(self):
        assert missing_sections(_document(omit="4")) == ["4"]
        assert missing_sections("no markers") == list(REQUIRED_SECTIONS)

    def test_section_body_is_stripped_and_empty_when_absent(self):
        assert section_body(_document(), "5a") == "fn parse() -> Doc"
        assert section_body(_document(omit="5a"), "5a") == ""

    def test_replace_section_body_keeps_the_markers_and_the_other_sections(self):
        text = replace_section_body(_document(), "6", "| T1 | Parse |")

        assert section_body(text, "6") == "| T1 | Parse |"
        assert section_body(text, "5a") == "fn parse() -> Doc"
        assert missing_sections(text) == []

    def test_replace_section_body_refuses_an_absent_section(self):
        with pytest.raises(ValueError, match="no section 6"):
            replace_section_body("no markers", "6", "x")

    def test_render_section_six_lists_each_task(self):
        plan = parse_plan(
            '<epicPlan>{"epic": 7, "tasks": [{"id": "T1", "repo": "owner/repo", "title": "Parse",'
            ' "body": "b", "depends_on": [], "complexity": "low"}]}</epicPlan>',
            epic=7,
        )
        assert "| T1 | [Parse](tasks/T1-parse.md)" in architecture_doc.render_section_six(plan)


class TestValidateArchitectureDoc:
    def test_a_complete_document_passes(self, epic_root):
        (epic_root / "architecture.md").write_text(_document())

        validate_architecture_doc("short summary", CTX)

    @pytest.mark.parametrize("section", REQUIRED_SECTIONS)
    def test_each_missing_section_is_refused_by_name(self, epic_root, section):
        (epic_root / "architecture.md").write_text(_document(omit=section))

        with pytest.raises(ValueError, match=f"missing section markers: {section}$"):
            validate_architecture_doc("summary", CTX)

    def test_a_missing_file_is_refused(self, epic_root):
        with pytest.raises(ValueError, match="architecture.md is missing"):
            validate_architecture_doc("summary", CTX)

    def test_no_target_epic_is_refused(self, epic_root):
        (epic_root / "architecture.md").write_text(_document())

        with pytest.raises(ValueError, match="no target epic"):
            validate_architecture_doc("summary", None)

    def test_the_validator_writes_nothing(self, epic_root):
        path = epic_root / "architecture.md"
        path.write_text(_document(omit="9"))
        before = path.read_text()

        with pytest.raises(ValueError):
            validate_architecture_doc("summary", CTX)

        assert path.read_text() == before
        assert sorted(p.name for p in epic_root.iterdir()) == ["architecture.md"]
