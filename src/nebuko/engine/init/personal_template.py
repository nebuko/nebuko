"""The personal-repo template: the single renderer for ``nebuko-personal``.

``render_template_files`` is the only place the caller workflow and the starter
files of a personal repo are defined. ``nebuko init claude-code-repo`` writes
them into the user's repo, and ``--render-to`` writes them to a directory, which
is how the template repository is published (by the release job, or by hand).
"""

from __future__ import annotations

import pathlib
import re
from typing import Mapping

REUSABLE_WORKFLOW_REPO = "nebuko/nebuko"
REUSABLE_WORKFLOW_PATH = ".github/workflows/nebuko-workflow.yaml"
USER_WORKFLOW_PATH = ".github/workflows/nebuko-run.yaml"
TOKEN_SECRET = "CLAUDE_CODE_OAUTH_TOKEN"
# Moving ref: a tag in nebuko/nebuko that the release job moves to each stable release.
MOVING_REF = "latest"
# Provider secrets the reusable workflow accepts. Forwarded by name because
# `secrets: inherit` does not work across organizations.
PROVIDER_SECRETS = (
    "MISTRAL_API_KEY",
    "OPENROUTER_API_KEY",
    "COMMANDCODE_API_KEY",
    "CHEAPERINFERENCE_API_KEY",
    "OPENCODE_GO_API_KEY",
    "LOCAL_VLLM_API_TOKEN",
    "BRAVE_API_KEY",
)
_FULL_SHA = re.compile(r"[0-9a-f]{40}")

_CONFIG_FILE = """\
# Only agent_config is honoured. The setup page writes it after the repo is created.
agent_config:
"""

_README = """\
# nebuko-personal

Your personal Nebuko repository: it runs the workflow for you only, with your own
Claude Code credential.

1. Add your token as the `CLAUDE_CODE_OAUTH_TOKEN` secret (`claude setup-token`).
2. Install the Nebuko GitHub App on this repository only.
3. Start a run from an issue with `/nebuko run workflow --personal`.

`.github/workflows/nebuko-run.yaml` refuses to run unless the triggering actor is
the repository owner. Update it with `nebuko init claude-code-repo --update`.
"""


def is_full_sha(ref: str) -> bool:
    return _FULL_SHA.fullmatch(ref) is not None


def render_workflow(ref: str, *, allow_moving: bool = False, version: str | None = None) -> str:
    """The user-repo workflow: owner guard first, then the reusable run pinned to ``ref``.

    A moving ref is accepted only when ``allow_moving`` is set (the template render).
    """
    if not (allow_moving and ref == MOVING_REF) and not is_full_sha(ref):
        raise ValueError(f"reusable workflow pin must be a full commit SHA, got {ref!r}")
    pin_comment = f"  # nebuko {version}" if version else ""
    forwarded = "".join(
        f"      {name}: ${{{{ secrets.{name} }}}}\n" for name in (TOKEN_SECRET, *PROVIDER_SECRETS)
    )
    return f"""\
name: Nebuko (claude-code, per-user)

# Written by `nebuko init claude-code-repo`. Only the repository owner may run
# here; the owner assert below is guard 4 of ADR-0017 and runs before any job
# that can reach the token.
on:
  repository_dispatch:
    types: [nebuko-run]

permissions:
  contents: read

jobs:
  owner-guard:
    runs-on: ubuntu-latest
    steps:
      - name: Assert the triggering actor is the repository owner
        env:
          ACTOR: ${{{{ github.event.client_payload.actor }}}}
          OWNER: ${{{{ github.repository_owner }}}}
        run: |
          if [ -z "$ACTOR" ] || [ "$ACTOR" != "$OWNER" ]; then
            echo "::error::actor '$ACTOR' is not the owner '$OWNER' of this repository" >&2
            exit 1
          fi

  agent:
    needs: owner-guard
    uses: {REUSABLE_WORKFLOW_REPO}/{REUSABLE_WORKFLOW_PATH}@{ref}{pin_comment}
    with:
      prompt_body: ${{{{ github.event.client_payload.prompt_body }}}}
      org_repo: ${{{{ github.event.client_payload.org_repo }}}}
      issue_number: ${{{{ github.event.client_payload.issue_number }}}}
      agent_config_path: agent-config-anthropic.yaml
      wake: ${{{{ github.event.client_payload.wake }}}}
      wake_reason: ${{{{ github.event.client_payload.wake_reason }}}}
      child_run: ${{{{ github.event.client_payload.child_run }}}}
      child_issue: ${{{{ github.event.client_payload.child_issue }}}}
      wake_note: ${{{{ github.event.client_payload.wake_note }}}}
      review_rounds: ${{{{ github.event.client_payload.review_rounds }}}}
    secrets:
{forwarded}      GH_PAT: ${{{{ github.event.client_payload.gh_token }}}}
      NEBUKO_CREDENTIALS: ${{{{ toJSON(github.event.client_payload.credentials) }}}}
    permissions:
      contents: write
      pull-requests: write
      issues: write
      id-token: write
      actions: write
"""


def render_template_files(ref: str, *, allow_moving: bool = False) -> dict[str, str]:
    """Every file of a personal repo, keyed by its path in the repo."""
    return {
        USER_WORKFLOW_PATH: render_workflow(ref, allow_moving=allow_moving),
        ".nebuko/nebuko.yaml": _CONFIG_FILE,
        ".nebuko/agents/.gitkeep": "",
        "README.md": _README,
    }


def write_template(dest: pathlib.Path, files: Mapping[str, str]) -> None:
    for rel, content in files.items():
        path = dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
