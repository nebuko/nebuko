"""Path-scoped epic-doc writer, its links and the branch name (epic artifacts)."""

import os

import pytest

from nebuko.engine.lib.epic.artifacts import (
    ArtifactPathError,
    EpicArtifacts,
    EpicDocLinks,
    epic_branch_name,
    slugify,
)


@pytest.fixture
def root(tmp_path):
    return tmp_path / "checkout"


def test_writes_inside_the_epic_scope(root):
    written = EpicArtifacts(root, 7).write("architecture.md", "# Arch\n")
    assert written == root / ".nebuko" / "epics" / "7" / "architecture.md"
    assert written.read_text(encoding="utf-8") == "# Arch\n"


def test_accepts_nested_md_and_json_files(root):
    artifacts = EpicArtifacts(root, 7)
    artifacts.write("tasks/T1-setup.md", "task")
    artifacts.write("plan.json", "{}")
    assert (root / ".nebuko/epics/7/tasks/T1-setup.md").read_text() == "task"
    assert (root / ".nebuko/epics/7/plan.json").exists()


@pytest.mark.parametrize(
    "path",
    [
        "../escape.md",
        "tasks/../../escape.md",
        "..",
        "/etc/passwd.md",
        "/abs/path.md",
        "back\\slash.md",
        "",
        "   ",
    ],
)
def test_rejects_traversal_and_absolute_paths(root, path):
    with pytest.raises(ArtifactPathError):
        EpicArtifacts(root, 7).resolve(path)


@pytest.mark.parametrize("path", ["notes.txt", "script.py", "README", "doc.md.exe", "dir/"])
def test_rejects_suffixes_other_than_md_and_json(root, path):
    with pytest.raises(ArtifactPathError):
        EpicArtifacts(root, 7).resolve(path)


def test_rejects_a_symlinked_file_that_points_outside_the_scope(root, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("secret")
    scope = root / ".nebuko/epics/7"
    scope.mkdir(parents=True)
    os.symlink(outside, scope / "link.md")
    with pytest.raises(ArtifactPathError):
        EpicArtifacts(root, 7).write("link.md", "overwrite")
    assert outside.read_text() == "secret"


def test_rejects_a_scope_directory_symlinked_outside_the_root(root, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (root / ".nebuko").mkdir(parents=True)
    os.symlink(elsewhere, root / ".nebuko/epics")
    with pytest.raises(ArtifactPathError):
        EpicArtifacts(root, 7).write("architecture.md", "x")
    assert not (elsewhere / "7").exists()


def test_rejects_a_dot_nebuko_symlink_that_escapes_the_root(root, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    root.mkdir()
    os.symlink(elsewhere, root / ".nebuko")
    with pytest.raises(ArtifactPathError):
        EpicArtifacts(root, 7).write("plan.json", "{}")
    assert not any(elsewhere.iterdir())


def test_branch_name_uses_the_epic_number_and_an_ascii_slug():
    assert epic_branch_name(7, "Epic Artifacts: Scoped Docs!") == "epic/7-epic-artifacts-scoped-docs"
    assert epic_branch_name(7, "!!!") == "epic/7"


def test_slugify_is_ascii_and_length_capped():
    assert slugify("Café déjà vu") == "cafe-deja-vu"
    assert len(slugify("word " * 50)) <= 40
    assert not slugify("word " * 50).endswith("-")


def test_links_point_at_the_pinned_ref():
    links = EpicDocLinks(repo="owner/repo", epic=7, ref="abc123")
    assert links.repo_path("architecture.md") == ".nebuko/epics/7/architecture.md"
    assert (
        links.blob_url("tasks/T1-setup.md")
        == "https://github.com/owner/repo/blob/abc123/.nebuko/epics/7/tasks/T1-setup.md"
    )
    assert links.tree_url("tasks") == "https://github.com/owner/repo/tree/abc123/.nebuko/epics/7/tasks"


@pytest.mark.parametrize("bad", ["../x.md", "/x.md", "x.txt"])
def test_links_reject_the_same_bad_paths(bad):
    links = EpicDocLinks(repo="owner/repo", epic=7, ref="abc123")
    with pytest.raises(ArtifactPathError):
        links.blob_url(bad)
