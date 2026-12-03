"""``nebuko init claude-code-repo --update``: pin changes arrive as a pull request."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

from nebuko.engine.init import claude_code_repo as ccr
from nebuko.engine.init.personal_template import USER_WORKFLOW_PATH, render_workflow

LOGIN = "octocat"
OLD_SHA = "b" * 40
NEW_SHA = "c" * 40
SLUG = f"{LOGIN}/{ccr.USER_REPO_NAME}"


class _Gh:
    """Answers each ``gh`` call with the first route whose needle it contains."""

    def __init__(self, routes: list[tuple[str, int, str]]) -> None:
        self.routes = routes
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args, capture_output=True, text=True, input=None):  # noqa: A002
        self.calls.append((list(args), input))
        joined = " ".join(args)
        for needle, rc, out in self.routes:
            if needle in joined:
                return SimpleNamespace(returncode=rc, stdout=out, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def puts(self) -> list[tuple[str, dict]]:
        return [
            (a[4], json.loads(i))
            for a, i in self.calls
            if "--method" in a and "PUT" in a
        ]

    def posts(self) -> list[list[str]]:
        return [a for a, _ in self.calls if "--method" in a and "POST" in a]


def _routes(
    current: str,
    *,
    scopes: str = "repo, workflow",
    exists: bool = True,
    branch_exists: bool = False,
) -> list[tuple[str, int, str]]:
    content = base64.b64encode(current.encode()).decode()
    return [
        ("--include user", 0, f"HTTP/2 200\nx-oauth-scopes: {scopes}\n\n{{}}"),
        ("api user --jq", 0, LOGIN),
        ("--json name", 0 if exists else 1, ""),
        ("--method PUT", 0, "{}"),
        ("contents/.github", 0, json.dumps({"content": content, "sha": "blob1"})),
        ("releases/latest", 0, "v1.2.0"),
        ("commits/", 0, NEW_SHA),
        ("defaultBranchRef", 0, "main"),
        ("git/ref/heads/main", 0, "basesha"),
        ("git/ref/heads/nebuko/update-pin", 0 if branch_exists else 1, ""),
        ("git/refs", 0, "{}"),
        ("pr list", 0, ""),
        ("pr create", 0, "https://github.com/octocat/nebuko-personal/pull/1"),
    ]


def test_missing_workflow_scope_fails_before_any_write() -> None:
    fake = _Gh(_routes(render_workflow(OLD_SHA), scopes="repo"))
    code, message = ccr.run_update(runner=fake)
    assert code == 1
    assert "workflow" in message and "gh auth refresh" in message
    assert fake.puts() == [] and fake.posts() == []


def test_repo_following_latest_is_left_alone() -> None:
    fake = _Gh(_routes(render_workflow("latest", allow_moving=True)))
    code, message = ccr.run_update(runner=fake)
    assert code == 0
    assert "Nothing to update" in message and "latest" in message
    assert fake.puts() == []


def test_pinned_repo_keeps_its_pin_and_gets_a_pull_request_that_touches_only_the_workflow() -> None:
    stale = "# stale template\n" + render_workflow(OLD_SHA)
    fake = _Gh([(f"commits/{OLD_SHA}", 0, OLD_SHA), *_routes(stale)])
    code, _ = ccr.run_update(runner=fake)
    assert code == 0
    [(path, payload)] = fake.puts()
    assert path == f"repos/{SLUG}/contents/{USER_WORKFLOW_PATH}"
    assert payload["branch"] == ccr.UPDATE_BRANCH
    assert payload["sha"] == "blob1"
    assert base64.b64decode(payload["content"]).decode() == render_workflow(OLD_SHA)
    assert any(a[1:3] == ["pr", "create"] for a, _ in fake.calls)


def test_explicit_pin_ref_moves_the_pin() -> None:
    fake = _Gh(_routes(render_workflow(OLD_SHA)))
    code, _ = ccr.run_update("main", runner=fake)
    assert code == 0
    [(_, payload)] = fake.puts()
    assert base64.b64decode(payload["content"]).decode() == render_workflow(NEW_SHA)


def test_pin_release_rewrites_latest_to_the_release_commit_with_a_version_comment() -> None:
    fake = _Gh(_routes(render_workflow("latest", allow_moving=True)))
    code, _ = ccr.run_update(pin_release=True, runner=fake)
    assert code == 0
    [(_, payload)] = fake.puts()
    workflow = base64.b64decode(payload["content"]).decode()
    assert f"nebuko-workflow.yaml@{NEW_SHA}  # nebuko v1.2.0" in workflow


def test_identical_pin_is_a_no_op() -> None:
    fake = _Gh(_routes(render_workflow(NEW_SHA)))
    code, message = ccr.run_update(runner=fake)
    assert code == 0
    assert "already pinned" in message
    assert fake.puts() == []


def test_missing_repo_is_refused_before_any_write() -> None:
    fake = _Gh(_routes(render_workflow(OLD_SHA), exists=False))
    code, message = ccr.run_update(runner=fake)
    assert code == 1
    assert "does not exist" in message
    assert fake.puts() == [] and fake.posts() == []


def test_existing_update_branch_is_reset_not_recreated() -> None:
    fake = _Gh(_routes(render_workflow(OLD_SHA), branch_exists=True))
    code, _ = ccr.run_update(runner=fake)
    assert code == 0
    assert fake.posts() == []
    patch = [json.loads(i) for a, i in fake.calls if "PATCH" in a]
    assert patch == [{"sha": "basesha", "force": True}]
