"""Path-scoped writer for epic docs, and the links that point at them (epic artifacts).

An epic's documents live on a never-merged epic branch under ``.nebuko/epics/<n>/``.
The architect writes them through :class:`EpicArtifacts`, which accepts only
relative ``.md``/``.json`` paths inside that folder, after resolving symlinks.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

#: Repo-relative folder of an epic's documents (the same on the epic branch).
EPICS_DIR = (".nebuko", "epics")
ALLOWED_SUFFIXES = frozenset({".md", ".json"})
DEFAULT_SLUG_MAX = 40


class ArtifactPathError(ValueError):
    """A requested epic-doc path is outside the epic scope or not an allowed file."""


def slugify(text: str, max_len: int = DEFAULT_SLUG_MAX) -> str:
    """ASCII, lowercase, dash-separated slug of ``text``, at most ``max_len`` characters."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:max_len].rstrip("-")


def epic_branch_name(epic: int, slug: str) -> str:
    """The epic branch ``epic/<n>-<slug>``; the slug is normalised with :func:`slugify`."""
    tail = slugify(slug)
    return f"epic/{epic}-{tail}" if tail else f"epic/{epic}"


def _segments(rel_path: str) -> PurePosixPath:
    """Validate the syntax of a relative path: no absolute, no ``..``, no backslash."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ArtifactPathError("the path is empty")
    if "\\" in rel_path:
        raise ArtifactPathError(f"{rel_path!r}: backslashes are not allowed")
    rel = PurePosixPath(rel_path)
    if rel.is_absolute():
        raise ArtifactPathError(f"{rel_path!r}: absolute paths are not allowed")
    if ".." in rel.parts:
        raise ArtifactPathError(f"{rel_path!r}: '..' segments are not allowed")
    if not rel.parts:
        raise ArtifactPathError(f"{rel_path!r}: the path names no file")
    return rel


def _file(rel_path: str) -> PurePosixPath:
    """Validate a document path: :func:`_segments` plus an allowed suffix."""
    rel = _segments(rel_path)
    if rel.suffix not in ALLOWED_SUFFIXES:
        raise ArtifactPathError(
            f"{rel_path!r}: only {', '.join(sorted(ALLOWED_SUFFIXES))} files are allowed"
        )
    return rel


class EpicDocLinks(BaseModel):
    """Where an epic's documents live: the GitHub repo, the epic number and a git ref.

    ``ref`` is the epic branch or a commit SHA, so links can be pinned to a revision.
    """

    repo: str = Field(min_length=1)
    epic: int
    ref: str = Field(min_length=1)

    def repo_path(self, rel_path: str) -> str:
        """The repo-relative path of a document, e.g. ``.nebuko/epics/7/architecture.md``."""
        rel = _file(rel_path)
        return PurePosixPath(*EPICS_DIR, str(self.epic), *rel.parts).as_posix()

    def blob_url(self, rel_path: str) -> str:
        """The GitHub blob URL of a document at ``ref``."""
        return f"https://github.com/{self.repo}/blob/{self.ref}/{self.repo_path(rel_path)}"

    def tree_url(self, rel_dir: str) -> str:
        """The GitHub tree URL of an epic sub-folder (e.g. ``tasks``) at ``ref``."""
        rel = _segments(rel_dir)
        folder = PurePosixPath(*EPICS_DIR, str(self.epic), *rel.parts).as_posix()
        return f"https://github.com/{self.repo}/tree/{self.ref}/{folder}"


class PublishedDocs(BaseModel):
    """What a publish recorded: the docs branch, its draft PR and the links pinned to the commit."""

    branch: str
    pr: int
    links: EpicDocLinks


class EpicArtifacts:
    """Writes epic documents under ``<root>/.nebuko/epics/<epic>/`` and nowhere else."""

    def __init__(self, root: Path, epic: int) -> None:
        self.root = Path(root)
        self.epic = epic

    @property
    def scope(self) -> Path:
        return self.root.joinpath(*EPICS_DIR, str(self.epic))

    def resolve(self, rel_path: str) -> Path:
        """The absolute path of a document inside the scope.

        Raises:
            ArtifactPathError: The path is absolute, contains ``..``, has a suffix other
                than ``.md``/``.json``, or resolves (through symlinks) outside the scope.
        """
        rel = _file(rel_path)
        target = self.scope / rel
        allowed = self.root.resolve().joinpath(*EPICS_DIR, str(self.epic))
        if not target.resolve().is_relative_to(allowed):
            raise ArtifactPathError(f"{rel_path!r} resolves outside the epic scope")
        return target

    def write(self, rel_path: str, content: str) -> Path:
        """Write ``content`` (UTF-8) to a document inside the scope and return its path."""
        target = self.resolve(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target


#: Section ids a child receives from ``architecture.md`` (format doc: sections 0-3). The
#: interface contract (5a) is not here: it reaches children once, as ``contract.md``.
CHILD_DOC_SECTIONS: tuple[str, ...] = ("0", "1", "2", "3", "3.1")

_SECTION_OPEN = re.compile(r"<!--\s*nebuko:section\b([^>]*?)-->")
_SECTION_CLOSE = re.compile(r"<!--\s*/nebuko:section\s*-->")


def extract_child_sections(text: str) -> str:
    """The sections a child receives, selected by their ``<!-- nebuko:section <id> -->`` markers.

    A section runs to its closing marker, the next opening marker, or the end of the text.
    A document without any matching section is returned whole, so the child still gets it.
    """
    opens = list(_SECTION_OPEN.finditer(text))
    kept: list[str] = []
    for index, opened in enumerate(opens):
        ids = opened.group(1).split()
        if not ids or ids[0] not in CHILD_DOC_SECTIONS:
            continue
        end = opens[index + 1].start() if index + 1 < len(opens) else len(text)
        body = text[opened.end() : end]
        closed = _SECTION_CLOSE.search(body)
        if closed is not None:
            body = body[: closed.start()]
        kept.append(body.strip())
    return "\n\n".join(kept) if kept else text
