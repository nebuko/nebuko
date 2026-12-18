"""``doc_content``: the epic document text a child prompt carries, read at the pinned commit (#1616)."""

import logging

import pytest

from nebuko.engine.lib.agent_script.features.ensure_pr import ensure_pr
from nebuko.engine.lib.epic import doc_content
from nebuko.engine.lib.epic.artifacts import EpicDocLinks, extract_child_sections

SHA = "b" * 40
DOCS = EpicDocLinks(repo="owner/repo", epic=7, ref=SHA)

ARCHITECTURE = """Intro, not for children.
<!-- nebuko:section 0 -->
## 0. Header
status approved
<!-- /nebuko:section -->
<!-- nebuko:section 4 -->
## 4. Architecture details
infrastructure notes
<!-- /nebuko:section -->
<!-- nebuko:section 3 -->
## 3. Decision
we pick X
<!-- /nebuko:section -->
"""


class FakeGh:
    """Serves the epic folder's files from memory and records every contents-API call."""

    def __init__(self, files):
        self.files = files
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        rel = args[1].split("/contents/", 1)[1].split("?", 1)[0].split("/epics/7/", 1)[1]
        if rel not in self.files:
            raise RuntimeError("gh: Not Found (HTTP 404)")
        return self.files[rel]


@pytest.fixture
def gh(monkeypatch):
    def install(files):
        fake = FakeGh(files)
        monkeypatch.setattr(ensure_pr, "_run_gh", fake)
        return fake

    return install


class TestFetch:
    def test_reads_the_file_through_the_contents_api_at_the_pinned_sha(self, gh):
        fake = gh({"architecture.md": "# arch"})

        assert doc_content.fetch(DOCS, "architecture.md") == "# arch"
        assert fake.calls == [
            [
                "api",
                f"repos/owner/repo/contents/.nebuko/epics/7/architecture.md?ref={SHA}",
                "-H",
                "Accept: application/vnd.github.raw",
            ]
        ]

    def test_missing_file_raises_doc_unavailable(self, gh):
        gh({})

        with pytest.raises(doc_content.DocUnavailable, match="architecture.md"):
            doc_content.fetch(DOCS, "architecture.md")


class TestChildContext:
    def test_injects_sections_0_to_3_the_contract_and_the_task_file(self, gh):
        gh(
            {
                "architecture.md": ARCHITECTURE,
                "contract.md": "## 5a. Interface\nfn parse()",
                "tasks/T1-parser.md": "Implement the parser.",
            }
        )

        text = doc_content.child_context(DOCS, "T1-parser.md")

        assert "status approved" in text
        assert "we pick X" in text
        assert "infrastructure notes" not in text
        assert "fn parse()" in text
        assert "Implement the parser." in text
        assert text.index("status approved") < text.index("we pick X") < text.index("fn parse()")

    def test_a_document_without_section_markers_is_injected_whole(self, gh):
        gh({"architecture.md": "plain architecture", "contract.md": "plain contract"})

        text = doc_content.child_context(DOCS)

        assert "plain architecture" in text
        assert "plain contract" in text

    def test_text_is_capped_at_a_paragraph_boundary(self, gh, monkeypatch):
        monkeypatch.setattr(doc_content, "MAX_EPIC_CONTEXT_CHARS", 300)
        long_text = "\n\n".join(f"paragraph {i} " + "x" * 80 for i in range(10))
        gh({"architecture.md": long_text, "contract.md": "small"})

        text = doc_content.child_context(DOCS)

        assert len(text) <= 300
        assert text.endswith("*(epic docs truncated at the size limit)*")
        assert "paragraph 0" in text

    def test_unreadable_document_is_named_in_the_block_and_logged(self, gh, caplog):
        gh({"contract.md": "## 5a. Interface\nfn parse()"})

        with caplog.at_level(logging.WARNING, logger=doc_content.__name__):
            text = doc_content.child_context(DOCS)

        assert "epic docs unavailable: architecture.md" in text
        assert "fn parse()" in text
        assert any("architecture.md" in record.getMessage() for record in caplog.records)


class TestOptionalContract:
    def test_a_missing_contract_is_left_out_silently(self, gh, caplog):
        gh({"architecture.md": "plain architecture"})

        with caplog.at_level(logging.WARNING, logger=doc_content.__name__):
            text = doc_content.child_context(DOCS)

        assert "plain architecture" in text
        assert "Interface contract" not in text
        assert "unavailable" not in text
        assert caplog.records == []

    def test_a_contract_read_failure_keeps_the_line_and_the_warning(self, monkeypatch, caplog):
        def failing(args, **kwargs):
            if "contract.md" in args[1]:
                raise RuntimeError("gh: Bad credentials (HTTP 401)")
            return "plain architecture"

        monkeypatch.setattr(ensure_pr, "_run_gh", failing)

        with caplog.at_level(logging.WARNING, logger=doc_content.__name__):
            text = doc_content.child_context(DOCS)

        assert "epic docs unavailable: contract.md" in text
        assert any("contract.md" in record.getMessage() for record in caplog.records)

    def test_a_missing_architecture_is_still_visible(self, gh):
        gh({"contract.md": "## 5a. Interface\nfn parse()"})

        text = doc_content.child_context(DOCS)

        assert "epic docs unavailable: architecture.md" in text


def test_extract_child_sections_keeps_only_the_child_ids():
    text = extract_child_sections(ARCHITECTURE)

    assert text == "## 0. Header\nstatus approved\n\n## 3. Decision\nwe pick X"
