"""``publish_docs``: the epic folder on its docs branch, one draft PR, never merged (#1616)."""

import os
import subprocess

import pytest

from nebuko.engine.lib.epic import publish_docs as pd
from nebuko.engine.lib.epic.state import EpicState

REPO = "owner/repo"
EPIC = 7
BRANCH = "epic/7-docs"
PR_URL = "https://github.com/owner/repo/pull/{}"


def _git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _write_epic(checkout, files):
    scope = checkout / ".nebuko" / "epics" / str(EPIC)
    for rel, text in files.items():
        path = scope / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return scope


class FakeGh:
    """Stands in for ``gh``: PRs live in memory, every call is recorded."""

    def __init__(self):
        self.calls = []
        self.prs = {}

    def run(self, args, **kwargs):
        self.calls.append(list(args))
        if args[:2] == ["pr", "create"]:
            head = args[args.index("--head") + 1]
            number = 12 + len(self.prs)
            self.prs[head] = number
            return PR_URL.format(number) + "\n"
        if args[:2] == ["pr", "close"]:
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    def find(self, branch, **kwargs):
        number = self.prs.get(branch)
        return PR_URL.format(number) if number else None

    def created(self):
        return [c for c in self.calls if c[:2] == ["pr", "create"]]


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    for name, value in {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.test",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.test",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GFA_REPO_ROOT", raising=False)
    origin = tmp_path / "origin.git"
    work = tmp_path / "checkout"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-b", "main", str(work))
    _git(work, "remote", "add", "origin", str(origin))
    (work / "README.md").write_text("project\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "-u", "origin", "main")
    return work


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(pd, "_run_gh", fake.run)
    monkeypatch.setattr(pd, "_find_pr_for_branch", fake.find)
    monkeypatch.setattr(pd, "_default_base", lambda **kwargs: "main")
    return fake


def _remote_files(origin, branch=BRANCH):
    return set(_git(origin, "ls-tree", "-r", "--name-only", branch).splitlines())


class TestRun:
    def test_publishes_the_folder_and_opens_one_draft_pr(self, checkout, gh):
        _write_epic(checkout, {"architecture.md": "# arch\n", "tasks/T1-a.md": "task\n"})
        head_before = _git(checkout, "rev-parse", "HEAD")

        published = pd.run(REPO, EPIC, root=checkout)

        origin = checkout.parent / "origin.git"
        assert published.branch == BRANCH
        assert published.pr == 12
        assert {".nebuko/epics/7/architecture.md", ".nebuko/epics/7/tasks/T1-a.md"} <= _remote_files(origin)
        assert _git(checkout, "rev-parse", "HEAD") == head_before
        created = gh.created()
        assert len(created) == 1
        assert "--draft" in created[0]
        body = created[0][created[0].index("--body") + 1]
        assert "Closes" not in body
        assert "do not merge" in created[0][created[0].index("--title") + 1].lower()

    def test_records_the_commit_the_links_pin(self, checkout, gh):
        _write_epic(checkout, {"architecture.md": "# arch\n"})

        published = pd.run(REPO, EPIC, root=checkout)

        sha = _git(checkout.parent / "origin.git", "rev-parse", BRANCH)
        assert published.links.ref == sha
        assert published.links.blob_url("architecture.md") == (
            f"https://github.com/{REPO}/blob/{sha}/.nebuko/epics/7/architecture.md"
        )
        assert f"blob/{BRANCH}" not in published.links.blob_url("architecture.md")

    def test_second_run_reuses_the_open_pr(self, checkout, gh):
        scope = _write_epic(checkout, {"architecture.md": "# v1\n"})
        first = pd.run(REPO, EPIC, root=checkout)

        (scope / "architecture.md").write_text("# v2\n", encoding="utf-8")
        second = pd.run(REPO, EPIC, root=checkout)

        assert len(gh.created()) == 1
        assert second.pr == first.pr
        assert _git(checkout.parent / "origin.git", "show", f"{BRANCH}:.nebuko/epics/7/architecture.md") == "# v2"
        # the default branch's init commit, then one commit per publish that changed the folder
        assert _git(checkout.parent / "origin.git", "rev-list", "--count", BRANCH) == "3"

    def test_rerun_without_changes_adds_no_commit(self, checkout, gh):
        _write_epic(checkout, {"architecture.md": "# same\n"})
        pd.run(REPO, EPIC, root=checkout)
        origin = checkout.parent / "origin.git"
        before = _git(origin, "rev-parse", BRANCH)

        published = pd.run(REPO, EPIC, root=checkout)

        assert _git(origin, "rev-parse", BRANCH) == before
        assert published.links.ref == before

    def test_stale_task_files_are_removed_from_the_branch(self, checkout, gh):
        scope = _write_epic(checkout, {"tasks/T1-a.md": "a\n", "tasks/T2-b.md": "b\n"})
        pd.run(REPO, EPIC, root=checkout)

        (scope / "tasks" / "T2-b.md").unlink()
        pd.run(REPO, EPIC, root=checkout)

        assert ".nebuko/epics/7/tasks/T2-b.md" not in _remote_files(checkout.parent / "origin.git")
        assert ".nebuko/epics/7/tasks/T1-a.md" in _remote_files(checkout.parent / "origin.git")

    def test_missing_epic_folder_raises_before_any_write(self, checkout, gh):
        with pytest.raises(LookupError):
            pd.run(REPO, EPIC, root=checkout)
        assert gh.calls == []

    def test_restores_gfa_repo_root_after_success(self, checkout, gh, monkeypatch):
        _write_epic(checkout, {"architecture.md": "# arch\n"})
        monkeypatch.setenv("GFA_REPO_ROOT", "/previous/root")

        pd.run(REPO, EPIC, root=checkout)

        assert os.environ["GFA_REPO_ROOT"] == "/previous/root"

    def test_restores_gfa_repo_root_when_publishing_fails(self, checkout, gh, monkeypatch):
        _write_epic(checkout, {"architecture.md": "# arch\n"})
        monkeypatch.delenv("GFA_REPO_ROOT", raising=False)

        def failing_pr(*args, **kwargs):
            raise RuntimeError("gh is down")

        monkeypatch.setattr(pd, "_docs_pr", failing_pr)

        with pytest.raises(RuntimeError):
            pd.run(REPO, EPIC, root=checkout)
        assert "GFA_REPO_ROOT" not in os.environ


class TestClose:
    def test_closes_the_pr_and_never_merges_or_deletes_the_branch(self, gh):
        pd.close(REPO, 12)

        assert gh.calls == [["pr", "close", "12", "--repo", REPO]]
        assert not any("merge" in part or "--delete-branch" in part for call in gh.calls for part in call)


def test_pr_body_says_to_wait_then_merge_after_refactoring_or_close():
    _, body = pd._pr_text(7)

    assert "Do not merge until the epic is complete." in body
    assert "Then either merge it after refactoring the docs into project documentation, or close it." in body
    assert "not to be merged" not in body


class TestSeedDocsFolder:
    """``seed_docs_folder``: the checkout starts from the docs branch's epic folder (#1650)."""

    def test_copies_the_whole_branch_folder_over_a_stale_local_one(self, checkout, gh, monkeypatch):
        _write_epic(checkout, {"architecture.md": "# arch\n", "tasks/T1-a.md": "task\n", "plan.json": "{}\n"})
        pd.run(REPO, EPIC, root=checkout)
        fresh = checkout.parent / "fresh"
        _git(checkout.parent, "clone", "--quiet", str(checkout.parent / "origin.git"), str(fresh))
        _write_epic(fresh, {"stale.md": "old\n"})
        monkeypatch.setattr(pd, "recorded_state", lambda *a, **k: EpicState(docs_pr=12))

        assert pd.seed_docs_folder(REPO, EPIC, fresh) is True

        scope = fresh / ".nebuko" / "epics" / str(EPIC)
        files = sorted(p.relative_to(scope).as_posix() for p in scope.rglob("*") if p.is_file())
        assert files == ["architecture.md", "plan.json", "tasks/T1-a.md"]
        assert (scope / "architecture.md").read_text(encoding="utf-8") == "# arch\n"

    def test_is_a_no_op_without_a_docs_pr(self, checkout, gh, monkeypatch):
        scope = _write_epic(checkout, {"stale.md": "keep\n"})
        monkeypatch.setattr(pd, "recorded_state", lambda *a, **k: EpicState())

        assert pd.seed_docs_folder(REPO, EPIC, checkout) is False
        assert (scope / "stale.md").read_text(encoding="utf-8") == "keep\n"
        assert gh.created() == []

    def test_republishing_an_unchanged_tree_adds_no_commit(self, checkout, gh):
        _write_epic(checkout, {"architecture.md": "# arch\n"})
        first = pd.run(REPO, EPIC, root=checkout)
        origin = checkout.parent / "origin.git"
        tip = _git(origin, "rev-parse", BRANCH)

        second = pd.run(REPO, EPIC, root=checkout)

        assert _git(origin, "rev-parse", BRANCH) == tip
        assert second.links.ref == first.links.ref

