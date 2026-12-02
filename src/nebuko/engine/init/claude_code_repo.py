"""``nebuko init claude-code-repo`` — the per-user Lane D credential repo (ADR-0017).

Creates a private ``<login>/nebuko-personal`` repository, stores the
client's own ``CLAUDE_CODE_OAUTH_TOKEN`` as its secret, writes the template files
pinned to the reusable workflow's commit SHA, and prints the GitHub App
installation link. The token is never stored, logged or passed in argv: it
travels only on the stdin of ``gh secret set``.

``--update`` re-renders the workflow file in an existing repo and opens a pull
request for it. ``--render-to`` writes the template files to a directory for the
template repository.
"""

from __future__ import annotations

import base64
import getpass
import json
import os
import pathlib
import re
import subprocess
from typing import Callable, Sequence

from nebuko.engine.init.personal_template import (
    MOVING_REF,
    REUSABLE_WORKFLOW_REPO,
    TOKEN_SECRET,
    USER_WORKFLOW_PATH,
    render_template_files,
    render_workflow,
    write_template,
)
from nebuko.engine.init.ports import SetupError, UsageError
from nebuko.engine.init.setup import EXIT_ERRORS, EXIT_OK, EXIT_USAGE

USER_REPO_NAME = "nebuko-personal"
APP_INSTALL_URL = "https://github.com/apps/nebuko/installations/new"
DEFAULT_PIN_REF = "main"
UPDATE_BRANCH = "nebuko/update-pin"
_PIN = re.compile(r"nebuko-workflow\.yaml@(\S+)")

GhRunner = Callable[..., subprocess.CompletedProcess]


def resolve_reusable_sha(runner: GhRunner, ref: str) -> str:
    """The commit SHA the reusable workflow is pinned to; ``uses:`` never tracks a branch."""
    out = _gh(
        runner,
        ["api", f"repos/{REUSABLE_WORKFLOW_REPO}/commits/{ref}", "--jq", ".sha"],
    ).stdout.strip()
    return out


def _gh(runner: GhRunner, args: Sequence[str], *, stdin: str | None = None, check: bool = True):
    result = runner(["gh", *args], capture_output=True, text=True, input=stdin)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise SetupError(f"gh {args[0]} failed: {detail}")
    return result


def _login(runner: GhRunner) -> str:
    login = _gh(runner, ["api", "user", "--jq", ".login"]).stdout.strip()
    if not login:
        raise SetupError("could not determine the GitHub login from `gh api user`")
    return login


def _repo_exists(runner: GhRunner, slug: str) -> bool:
    return _gh(runner, ["repo", "view", slug, "--json", "name"], check=False).returncode == 0


def _read_token(env: dict[str, str] | None = None, secret_fn: Callable[[str], str] | None = None) -> str:
    env = os.environ if env is None else env
    token = env.get(TOKEN_SECRET, "").strip()
    if token:
        return token
    token = (secret_fn or getpass.getpass)(
        f"{TOKEN_SECRET} (from `claude setup-token`): "
    ).strip()
    if not token:
        raise UsageError(f"{TOKEN_SECRET} is required (run `claude setup-token`)")
    return token


def _file_sha(runner: GhRunner, slug: str, path: str) -> str:
    """The blob SHA of a file on the default branch, or ``""`` when it does not exist."""
    result = _gh(runner, ["api", f"repos/{slug}/contents/{path}", "--jq", ".sha"], check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def _put_file(
    runner: GhRunner,
    slug: str,
    path: str,
    content: str,
    *,
    message: str,
    sha: str = "",
    branch: str = "",
) -> None:
    payload = {"message": message, "content": base64.b64encode(content.encode()).decode()}
    if sha:
        payload["sha"] = sha
    if branch:
        payload["branch"] = branch
    _gh(runner, ["api", "--method", "PUT", f"repos/{slug}/contents/{path}", "--input", "-"],
        stdin=json.dumps(payload))


def run_claude_code_repo(
    pin_ref: str = DEFAULT_PIN_REF,
    *,
    runner: GhRunner = subprocess.run,
    secret_fn: Callable[[str], str] | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Create the user repo and return ``(exit_code, message)``; never raises setup errors."""
    try:
        login = _login(runner)
        slug = f"{login}/{USER_REPO_NAME}"
        if _repo_exists(runner, slug):
            raise SetupError(f"{slug} already exists; delete it or choose another name first")
        token = _read_token(env, secret_fn)
        sha = resolve_reusable_sha(runner, pin_ref)
        if not sha:
            raise SetupError(f"could not resolve {REUSABLE_WORKFLOW_REPO}@{pin_ref}")
        files = render_template_files(sha)
        _gh(runner, ["repo", "create", slug, "--private", "--add-readme",
                     "--description", "Nebuko personal credential repo"])
        _gh(runner, ["secret", "set", TOKEN_SECRET, "--repo", slug], stdin=token)
        del token
        for path, content in files.items():
            # --add-readme created README.md, so its blob SHA is needed to replace it.
            _put_file(runner, slug, path, content, message=f"Add {path}",
                      sha=_file_sha(runner, slug, path))
    except UsageError as exc:
        return EXIT_USAGE, f"nebuko init: {exc}"
    except SetupError as exc:
        return EXIT_ERRORS, f"nebuko init: {exc}"
    message = (
        f"Created private repository {slug} with the {TOKEN_SECRET} secret and {USER_WORKFLOW_PATH}\n"
        f"pinned to {REUSABLE_WORKFLOW_REPO}@{sha}.\n"
        f"Install the Nebuko GitHub App on {slug}: {APP_INSTALL_URL}"
    )
    return EXIT_OK, message


def _require_workflow_scope(runner: GhRunner) -> None:
    """Changing a workflow file needs the ``workflow`` scope.

    Only classic tokens report scopes in a header; fine-grained tokens send none, so the
    check passes and a missing permission surfaces on the write.
    """
    out = _gh(runner, ["api", "--include", "user"]).stdout
    for line in out.splitlines():
        name, _, value = line.partition(":")
        if name.strip().lower() == "x-oauth-scopes":
            scopes = {scope.strip() for scope in value.split(",") if scope.strip()}
            if "workflow" not in scopes:
                raise SetupError(
                    "the gh token lacks the `workflow` scope, which is needed to change "
                    "`.github/workflows`; run `gh auth refresh -s workflow` and retry"
                )
            return


def _read_workflow(runner: GhRunner, slug: str) -> tuple[str, str]:
    data = json.loads(_gh(runner, ["api", f"repos/{slug}/contents/{USER_WORKFLOW_PATH}"]).stdout)
    return base64.b64decode(data["content"]).decode(), data["sha"]


def _open_update_pr(runner: GhRunner, slug: str, workflow: str, blob_sha: str, pin: str) -> str:
    base = _gh(runner, ["repo", "view", slug, "--json", "defaultBranchRef",
                        "--jq", ".defaultBranchRef.name"]).stdout.strip()
    head = _gh(runner, ["api", f"repos/{slug}/git/ref/heads/{base}", "--jq", ".object.sha"]).stdout.strip()
    branch_ref = f"repos/{slug}/git/refs/heads/{UPDATE_BRANCH}"
    if _gh(runner, ["api", f"repos/{slug}/git/ref/heads/{UPDATE_BRANCH}"], check=False).returncode == 0:
        # The update branch belongs to this command: reset it to the base before committing.
        _gh(runner, ["api", "--method", "PATCH", branch_ref, "--input", "-"],
            stdin=json.dumps({"sha": head, "force": True}))
    else:
        _gh(runner, ["api", "--method", "POST", f"repos/{slug}/git/refs", "--input", "-"],
            stdin=json.dumps({"ref": f"refs/heads/{UPDATE_BRANCH}", "sha": head}))
    _put_file(runner, slug, USER_WORKFLOW_PATH, workflow,
              message=f"Update the Nebuko run workflow to {pin}",
              sha=blob_sha, branch=UPDATE_BRANCH)
    open_url = _gh(runner, ["pr", "list", "--repo", slug, "--head", UPDATE_BRANCH,
                            "--state", "open", "--json", "url", "--jq", ".[0].url"]).stdout.strip()
    if open_url:
        return open_url
    return _gh(runner, ["pr", "create", "--repo", slug, "--base", base, "--head", UPDATE_BRANCH,
                        "--title", f"Update the Nebuko run workflow to {pin}",
                        "--body", f"Re-renders `{USER_WORKFLOW_PATH}` at {pin}. "
                                  "No other file changes."]).stdout.strip()


def run_update(
    pin_ref: str | None = None,
    *,
    pin_release: bool = False,
    runner: GhRunner = subprocess.run,
) -> tuple[int, str]:
    """Re-render the workflow in an existing personal repo and open a PR for it.

    Without ``pin_ref`` a SHA-pinned repo keeps its current pin and only the workflow body
    is refreshed. A repo that follows ``latest`` is left alone unless ``pin_release``
    rewrites it to the current release commit SHA, with the release tag as a comment.
    """
    try:
        login = _login(runner)
        slug = f"{login}/{USER_REPO_NAME}"
        _require_workflow_scope(runner)
        if not _repo_exists(runner, slug):
            raise SetupError(f"{slug} does not exist; run `nebuko init claude-code-repo` first")
        current, blob_sha = _read_workflow(runner, slug)
        match = _PIN.search(current)
        if match is None:
            raise SetupError(f"{USER_WORKFLOW_PATH} has no reusable-workflow pin")
        if pin_release:
            version = _gh(runner, ["api", f"repos/{REUSABLE_WORKFLOW_REPO}/releases/latest",
                                   "--jq", ".tag_name"]).stdout.strip()
            if not version:
                raise SetupError(f"could not resolve the latest release of {REUSABLE_WORKFLOW_REPO}")
            sha = resolve_reusable_sha(runner, version)
            workflow = render_workflow(sha, version=version)
            pin = f"{version} ({sha})"
        else:
            if match.group(1) == MOVING_REF:
                return EXIT_OK, (
                    f"Nothing to update: {slug} follows `{MOVING_REF}`. "
                    "Run with --pin to pin it to the current release."
                )
            ref = pin_ref or match.group(1)
            sha = resolve_reusable_sha(runner, ref)
            if not sha:
                raise SetupError(f"could not resolve {REUSABLE_WORKFLOW_REPO}@{ref}")
            workflow = render_workflow(sha)
            pin = sha
        if workflow == current:
            return EXIT_OK, f"Nothing to update: {slug} is already pinned to {pin}."
        url = _open_update_pr(runner, slug, workflow, blob_sha, pin)
    except UsageError as exc:
        return EXIT_USAGE, f"nebuko init: {exc}"
    except SetupError as exc:
        return EXIT_ERRORS, f"nebuko init: {exc}"
    return EXIT_OK, f"Opened a pull request in {slug} to pin the workflow to {pin}: {url}"


def render_to(dest: str, ref: str) -> tuple[int, str]:
    """Write the template files to ``dest`` with no GitHub calls (for the template repository)."""
    try:
        files = render_template_files(ref, allow_moving=True)
    except ValueError as exc:
        return EXIT_USAGE, f"nebuko init: {exc}"
    write_template(pathlib.Path(dest), files)
    return EXIT_OK, f"Rendered {len(files)} files to {dest} at {ref}."
