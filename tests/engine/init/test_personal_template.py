"""The personal-repo template: one renderer for the template repo and ``nebuko init``."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nebuko.engine.init import claude_code_repo as ccr
from nebuko.engine.init.personal_template import (
    MOVING_REF,
    PROVIDER_SECRETS,
    TOKEN_SECRET,
    USER_WORKFLOW_PATH,
    render_template_files,
    render_workflow,
)

REUSABLE_PATH = Path(__file__).resolve().parents[3] / ".github/workflows/nebuko-workflow.yaml"
SHA = "a" * 40
LOGIN = "octocat"
SECRET_SHAPES = re.compile(r"sk-ant-|ghp_|github_pat_|-----BEGIN")


def _reusable_call() -> dict:
    doc = yaml.safe_load(REUSABLE_PATH.read_text(encoding="utf-8"))
    # PyYAML reads the bare ``on`` key as a boolean True.
    return (doc.get(True) or doc["on"])["workflow_call"]


def _caller() -> dict:
    return yaml.safe_load(render_workflow(SHA))["jobs"]["agent"]


class _Fake:
    """Answers the lookups the create flow needs; records every ``gh`` call."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args, capture_output=True, text=True, input=None):  # noqa: A002
        self.calls.append((list(args), input))
        out = ""
        if args[:3] == ["gh", "api", "user"]:
            out = LOGIN
        elif args[:2] == ["gh", "repo"] and args[2] == "view":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        elif args[:2] == ["gh", "api"] and "commits/" in args[2]:
            out = SHA
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


def _created_files() -> dict[str, bytes]:
    fake = _Fake()
    code, _ = ccr.run_claude_code_repo(runner=fake, env={ccr.TOKEN_SECRET: "t"})
    assert code == 0
    prefix = f"repos/{LOGIN}/{ccr.USER_REPO_NAME}/contents/"
    return {
        a[4].removeprefix(prefix): base64.b64decode(json.loads(i)["content"])
        for a, i in fake.calls
        if "--method" in a and "PUT" in a
    }


def test_template_matches_cli_render(tmp_path: Path) -> None:
    created = _created_files()
    code, _ = ccr.render_to(str(tmp_path), SHA)
    assert code == 0
    rendered = {p.relative_to(tmp_path).as_posix(): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert rendered == created


def test_moving_ref_is_refused_outside_the_template_render() -> None:
    with pytest.raises(ValueError):
        render_workflow("latest")
    with pytest.raises(ValueError):
        render_template_files("latest")
    with pytest.raises(ValueError):
        render_workflow("main", allow_moving=True)


def test_template_render_pins_latest_and_nothing_else_moves(tmp_path: Path) -> None:
    code, _ = ccr.render_to(str(tmp_path), "latest")
    assert code == 0
    text = "\n".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("*") if p.is_file())
    assert re.findall(r"@([^\s#]+)", text) == ["latest"]
    assert "nebuko-workflow.yaml@latest" in text


def test_caller_forwards_every_provider_secret() -> None:
    expected = {TOKEN_SECRET, *PROVIDER_SECRETS}
    # NEBUKO_CREDENTIALS is a token-broker map, not a provider secret.
    forwarded = set(_caller()["secrets"]) - {"GH_PAT", "NEBUKO_CREDENTIALS"}
    assert forwarded == expected
    assert expected <= set(_reusable_call()["secrets"])


def test_caller_keys_exist_in_the_reusable_workflow_call() -> None:
    # Rendered from the shared renderer at the moving ref, so the caller's keys
    # are checked against the reusable workflow this checkout ships.
    caller = yaml.safe_load(render_workflow(MOVING_REF, allow_moving=True))["jobs"]["agent"]
    call = _reusable_call()
    assert caller["with"], "the caller forwards no inputs"
    assert set(caller["with"]) <= set(call.get("inputs", {}))
    # NEBUKO_CREDENTIALS is declared on the reusable call by the workflow patch (#1506).
    assert set(caller["secrets"]) - {"NEBUKO_CREDENTIALS"} <= set(call.get("secrets", {}))


def test_caller_pins_the_reusable_workflow_to_a_full_sha() -> None:
    assert _caller()["uses"] == f"nebuko/nebuko/.github/workflows/nebuko-workflow.yaml@{SHA}"


def test_nebuko_yaml_has_agent_config_as_its_only_key() -> None:
    config = yaml.safe_load(render_template_files(SHA)[".nebuko/nebuko.yaml"])
    assert config == {"agent_config": None}


def test_template_carries_no_secret_values() -> None:
    for content in render_template_files("latest", allow_moving=True).values():
        assert not SECRET_SHAPES.search(content)


def test_workflow_path_is_the_one_the_update_command_rewrites() -> None:
    assert USER_WORKFLOW_PATH in render_template_files(SHA)
