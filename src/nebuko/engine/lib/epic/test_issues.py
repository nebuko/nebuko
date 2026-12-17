"""Child issue body with and without the epic document links (epic artifacts)."""

from nebuko.engine.lib.epic.artifacts import EpicDocLinks
from nebuko.engine.lib.epic.issues import build_body, marker
from nebuko.engine.lib.epic.plan import PlanTask

REPO = "owner/repo"


def _task(**overrides):
    fields = {"id": "T1", "repo": REPO, "title": "Set up storage", "body": "Do it."}
    fields.update(overrides)
    return PlanTask(**fields)


def test_body_without_docs_is_unchanged():
    expected = "\n".join(
        ["Do it.", "", f"Part of {REPO}#7", "Depends on: owner/repo#3", "", marker(REPO, 7, "T1")]
    )
    assert build_body(_task(), REPO, 7, ["owner/repo#3"]) == expected
    assert build_body(_task(), REPO, 7, ["owner/repo#3"], docs=None) == expected


def test_body_with_docs_links_the_architecture_and_the_task_file():
    docs = EpicDocLinks(repo=REPO, epic=7, ref="abc123")
    body = build_body(_task(), REPO, 7, [], docs=docs)
    assert (
        "Epic architecture: https://github.com/owner/repo/blob/abc123/.nebuko/epics/7/architecture.md"
        in body
    )
    assert (
        "Epic task file: https://github.com/owner/repo/blob/abc123/"
        ".nebuko/epics/7/tasks/T1-set-up-storage.md" in body
    )
    assert body.endswith(marker(REPO, 7, "T1"))
