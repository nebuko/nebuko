"""Cross-repo credential routing: map, git helper, gh shim, installer, git push scope."""

from __future__ import annotations

import dataclasses
import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nebuko.engine.lib.cross_repo import gh_wrapper
from nebuko.engine.lib.cross_repo.credentials import (
    MAP_ENV,
    Credential,
    CredentialMap,
    CredentialResolver,
)
from nebuko.engine.lib.cross_repo.git_helper import main as helper_main
from nebuko.engine.lib.cross_repo.gh_wrapper import GhInvocation, GhWrapper
from nebuko.engine.lib.cross_repo.installer import (
    CrossRepoInstaller,
    install_from_environment,
)
from nebuko.engine.lib.git.git_session import GitSessionGuard
from nebuko.engine.lib.secret_env import _is_reserved

READ_TOKEN = "read-token-value"
WRITE_TOKEN = "write-token-value"
MAP = {
    "credentials": [
        {
            "host": "github.com",
            "repos": ["acme/project"],
            "access": "write",
            "token": WRITE_TOKEN,
        },
        {
            "host": "github.com",
            "repos": ["acme/project", "acme/extra"],
            "access": "read",
            "token": READ_TOKEN,
        },
    ]
}


def _write_map(path: Path, payload: dict = MAP) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)
    return path


def _resolver(tmp_path: Path) -> CredentialResolver:
    cmap = CredentialMap.load(_write_map(tmp_path / "map.json"))
    assert cmap is not None
    return CredentialResolver(cmap)


# ── credential map and resolver ──────────────────────────────────


def test_load_returns_none_when_unset_or_absent(tmp_path: Path) -> None:
    assert CredentialMap.load(None) is None
    assert CredentialMap.load(tmp_path / "missing.json") is None


def test_load_skips_invalid_entries(tmp_path: Path) -> None:
    path = _write_map(
        tmp_path / "map.json",
        {"credentials": [{"host": "github.com", "repos": "x", "access": "read"}, "bad"]},
    )
    cmap = CredentialMap.load(path)
    assert cmap is not None and cmap.credentials == ()


def test_resolver_gives_read_token_to_extra_repo_and_write_to_project(tmp_path: Path) -> None:
    resolver = _resolver(tmp_path)
    assert resolver.resolve("github.com", "acme/extra", "read").token == READ_TOKEN
    assert resolver.resolve("github.com", "acme/extra", "write") is None
    assert resolver.resolve("github.com", "acme/project", "write").token == WRITE_TOKEN
    assert resolver.resolve("github.com", "acme/project", "read").token == READ_TOKEN


def test_resolver_prefers_exact_pattern_over_owner_wildcard(tmp_path: Path) -> None:
    payload = {
        "credentials": [
            {"host": "github.com", "repos": ["acme/*"], "access": "read", "token": "wild"},
            {"host": "github.com", "repos": ["acme/exact"], "access": "read", "token": "exact"},
        ]
    }
    resolver = CredentialResolver(CredentialMap.load(_write_map(tmp_path / "m.json", payload)))
    assert resolver.resolve("github.com", "acme/exact", "read").token == "exact"
    assert resolver.resolve("github.com", "acme/other", "read").token == "wild"
    assert resolver.resolve("github.com", "other/exact", "read") is None


def test_resolver_without_matching_host_returns_none(tmp_path: Path) -> None:
    assert _resolver(tmp_path).resolve("gitlab.com", "acme/extra", "read") is None


# ── git credential helper ────────────────────────────────────────


def _helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str], stdin: str
) -> str:
    monkeypatch.setenv(MAP_ENV, str(_write_map(tmp_path / "map.json")))
    out = io.StringIO()
    assert helper_main(argv, io.StringIO(stdin), out) == 0
    return out.getvalue()


def test_helper_answers_get_with_the_best_token(monkeypatch, tmp_path: Path) -> None:
    stdin = "protocol=https\nhost=github.com\npath=acme/project.git\n\n"
    out = _helper(monkeypatch, tmp_path, ["get"], stdin)
    assert out == f"username=x-access-token\npassword={WRITE_TOKEN}\n"


def test_helper_falls_back_to_read_token_for_extra_repo(monkeypatch, tmp_path: Path) -> None:
    stdin = "protocol=https\nhost=github.com\npath=acme/extra\n\n"
    out = _helper(monkeypatch, tmp_path, ["get"], stdin)
    assert out == f"username=x-access-token\npassword={READ_TOKEN}\n"


def test_helper_is_silent_for_other_operations_and_unknown_repos(monkeypatch, tmp_path: Path) -> None:
    stdin = "host=github.com\npath=acme/project\n\n"
    assert _helper(monkeypatch, tmp_path, ["store"], stdin) == ""
    assert _helper(monkeypatch, tmp_path, ["get"], "host=github.com\npath=other/repo\n\n") == ""


# ── gh call classification ───────────────────────────────────────


@pytest.mark.parametrize(
    "args",
    [
        ["api", "repos/acme/extra/issues"],
        ["api", "graphql", "-f", "query=query { viewer { login } }"],
        ["api", "-X", "GET", "repos/acme/extra/pulls", "-f", "state=open"],
        ["issue", "list", "--search", "bug"],
        ["search", "prs", "--repo", "acme/extra"],
        ["pr", "view", "12", "-R", "acme/extra"],
        ["status"],
    ],
)
def test_read_only_calls(args: list[str]) -> None:
    assert GhInvocation(tuple(args), Path(".")).is_read_only()


@pytest.mark.parametrize(
    "args",
    [
        ["api", "repos/acme/extra/issues", "-f", "title=x"],  # -f defaults to POST
        ["api", "repos/acme/extra/issues", "-F", "title=x"],
        ["api", "graphql", "-f", "query=mutation { addStar(input: {}) { clientMutationId } }"],
        ["api", "repos/acme/extra/issues", "-X", "POST"],
        ["api", "repos/acme/extra/issues/1", "-X", "PATCH"],
        ["api", "repos/acme/extra/issues/1", "--method=DELETE"],
        ["api", "repos/acme/extra/issues", "--input", "body.json"],
        ["api", "graphql", "-F", "query=@query.graphql"],
        ["issue", "create", "--title", "x"],
        ["pr", "merge", "1"],
        ["some-future-subcommand"],
        [],
    ],
)
def test_mutating_and_unknown_calls_are_writes(args: list[str]) -> None:
    assert not GhInvocation(tuple(args), Path(".")).is_read_only()


def test_target_repo_from_flag_path_or_cwd_remote() -> None:
    cwd = Path(".")
    assert GhInvocation(("pr", "view", "-R", "acme/extra"), cwd).target_repo(None) == "acme/extra"
    assert GhInvocation(("pr", "view", "--repo=acme/extra"), cwd).target_repo(None) == "acme/extra"
    assert GhInvocation(("api", "/repos/acme/extra/pulls"), cwd).target_repo(None) == "acme/extra"
    remote = "git@github.com:acme/project.git"
    assert GhInvocation(("issue", "list"), cwd).target_repo(remote) == "acme/project"
    assert GhInvocation(("issue", "list"), cwd).target_repo(None) is None


@pytest.mark.parametrize(
    "args",
    [
        ("api", "--cache", "1h", "repos/o/r/issues"),
        ("issue", "list", "-S", "is:open", "-l", "bug", "-A", "me", "-a", "you", "-R", "o/r"),
        ("pr", "create", "-b", "body text", "-m", "v1", "-p", "x", "--body-file", "f", "-R", "o/r"),
        ("pr", "list", "--json", "number", "-R", "o/r"),
    ],
)
def test_value_flags_do_not_shift_positionals(args) -> None:
    assert GhInvocation(args, Path(".")).target_repo(None) == "o/r"


def test_main_fallback_repo_is_the_project_repo(tmp_path, monkeypatch) -> None:
    captured: dict = {}

    class _Recorder:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def run(self, inv):
            return 0

    monkeypatch.setattr(gh_wrapper, "_real_gh", lambda: Path("/usr/bin/gh"))
    monkeypatch.setattr(gh_wrapper, "GhWrapper", _Recorder)
    monkeypatch.setenv(MAP_ENV, str(_write_map(tmp_path / "map.json")))
    monkeypatch.setenv("GITHUB_REPOSITORY", "olivier/nebuko-personal")
    monkeypatch.setenv("REPO_NAME", "acme/project")
    assert gh_wrapper.main(["issue", "list"]) == 0
    assert captured["current_repo"] == "acme/project"
    monkeypatch.delenv("REPO_NAME")
    assert gh_wrapper.main(["issue", "list"]) == 0
    assert captured["current_repo"] == "olivier/nebuko-personal"


# ── gh wrapper routing ───────────────────────────────────────────


@pytest.fixture
def fake_subprocess(monkeypatch):
    calls: list[dict] = []

    def fake_run(argv, **kwargs):
        if argv[0] == "git":
            return SimpleNamespace(returncode=1, stdout="")
        calls.append({"argv": argv, "env": kwargs.get("env", {})})
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(gh_wrapper.subprocess, "run", fake_run)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    return calls


def _wrapper(tmp_path: Path) -> GhWrapper:
    return GhWrapper(
        resolver=_resolver(tmp_path),
        real_gh=Path("/usr/bin/gh"),
        current_repo="acme/project",
    )


def test_read_only_call_on_extra_repo_uses_read_token(tmp_path, fake_subprocess) -> None:
    inv = GhInvocation(("pr", "view", "1", "-R", "acme/extra"), tmp_path)
    assert _wrapper(tmp_path).run(inv) == 0
    assert fake_subprocess[0]["env"]["GH_TOKEN"] == READ_TOKEN


def test_write_to_extra_repo_keeps_gh_token_and_is_not_retried(tmp_path, monkeypatch, fake_subprocess) -> None:
    monkeypatch.setenv("GH_TOKEN", "static-token")
    inv = GhInvocation(("issue", "create", "-R", "acme/extra", "--title", "x"), tmp_path)
    _wrapper(tmp_path).run(inv)
    assert [call["env"]["GH_TOKEN"] for call in fake_subprocess] == ["static-token"]


def test_mutation_is_never_retried_or_upgraded(tmp_path, monkeypatch, fake_subprocess) -> None:
    monkeypatch.setenv("GH_TOKEN", "static-token")
    inv = GhInvocation(("api", "graphql", "-R", "acme/extra", "-f", "query=mutation { m }"), tmp_path)
    _wrapper(tmp_path).run(inv)
    assert len(fake_subprocess) == 1
    assert fake_subprocess[0]["env"]["GH_TOKEN"] == "static-token"


def test_ambiguous_read_uses_current_repo_read_token(tmp_path, fake_subprocess) -> None:
    inv = GhInvocation(("api", "graphql", "-f", "query=query { viewer { login } }"), tmp_path)
    _wrapper(tmp_path).run(inv)
    assert fake_subprocess[0]["env"]["GH_TOKEN"] == READ_TOKEN


# ── installer ────────────────────────────────────────────────────


def _restore_env(monkeypatch) -> None:
    for name in (MAP_ENV, "NEBUKO_CROSS_REPO_SHIM_DIR", "GIT_CONFIG_COUNT",
                 "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_KEY_1",
                 "GIT_CONFIG_VALUE_1", "GIT_CONFIG_KEY_2", "GIT_CONFIG_VALUE_2"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))


def test_installer_is_a_no_op_without_a_map(tmp_path, monkeypatch) -> None:
    _restore_env(monkeypatch)
    before = dict(os.environ)
    installer = CrossRepoInstaller(tmp_path / "missing.json", tmp_path / "bin")
    assert installer.install() is False
    assert dict(os.environ) == before
    assert not (tmp_path / "bin").exists()
    assert install_from_environment({}) is False


def test_installer_prepends_shim_and_wires_helper(tmp_path, monkeypatch) -> None:
    _restore_env(monkeypatch)
    map_path = _write_map(tmp_path / "map.json")
    shim_dir = tmp_path / "bin"
    assert CrossRepoInstaller(map_path, shim_dir).install() is True
    assert os.environ["PATH"].split(os.pathsep)[0] == str(shim_dir)
    assert os.environ[MAP_ENV] == str(map_path)
    assert os.environ["GIT_CONFIG_KEY_1"] == "credential.helper"
    assert os.environ["GIT_CONFIG_VALUE_1"].startswith("!")
    assert "git_helper" in os.environ["GIT_CONFIG_VALUE_1"]
    assert os.environ["GIT_CONFIG_VALUE_2"] == "true"
    shim = shim_dir / "gh"
    assert shim.stat().st_mode & 0o111
    assert "gh_wrapper" in shim.read_text(encoding="utf-8")


def test_installer_keeps_existing_git_config_entries(tmp_path, monkeypatch) -> None:
    _restore_env(monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "someone")
    CrossRepoInstaller(_write_map(tmp_path / "map.json"), tmp_path / "bin").install()
    assert os.environ["GIT_CONFIG_COUNT"] == "4"
    assert os.environ["GIT_CONFIG_KEY_0"] == "user.name"
    assert os.environ["GIT_CONFIG_KEY_1"] == "credential.helper"


def test_claude_code_harness_subprocess_sees_shim_first(tmp_path, monkeypatch) -> None:
    from nebuko.engine.harness.claude_code import ClaudeCodeHarness

    _restore_env(monkeypatch)
    shim_dir = tmp_path / "bin"
    CrossRepoInstaller(_write_map(tmp_path / "map.json"), shim_dir).install()
    cfg = SimpleNamespace(tools=["terminal"], mcp_servers=[], model_ref=None)
    built = ClaudeCodeHarness().build_agent(
        role_name="dev", agent_cfg=cfg, prompt="p", agent_context=None
    )
    assert built.session.options.env["PATH"].split(os.pathsep)[0] == str(shim_dir)


# ── git push header scope ────────────────────────────────────────


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/acme/project.git"],
        check=True,
    )
    return repo


def _extraheader_keys(repo: Path) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(repo), "config", "--local", "--name-only", "--get-regexp", "extraheader"],
        capture_output=True,
        text=True,
        check=False,
    )
    return [line for line in out.stdout.splitlines() if line]


def test_push_header_is_host_wide_without_a_map(tmp_path) -> None:
    repo = _git_repo(tmp_path)
    session = GitSessionGuard(repo, env={"GH_TOKEN": WRITE_TOKEN})
    assert session._install_credentials() is True
    assert _extraheader_keys(repo) == ["http.https://github.com/.extraheader"]


def test_push_header_is_scoped_to_repo_with_a_map(tmp_path) -> None:
    repo = _git_repo(tmp_path)
    env = {"GH_TOKEN": WRITE_TOKEN, MAP_ENV: str(_write_map(tmp_path / "map.json"))}
    session = GitSessionGuard(repo, env=env)
    assert session._install_credentials() is True
    assert _extraheader_keys(repo) == ["http.https://github.com/acme/project.extraheader"]


# ── reserved names ───────────────────────────────────────────────


def test_credential_transport_names_are_reserved() -> None:
    assert _is_reserved(MAP_ENV)
    assert _is_reserved("NEBUKO_CREDENTIALS")


def test_credential_dataclass_is_frozen() -> None:
    cred = Credential(host="github.com", repos=("a/b",), access="read", token="t")
    with pytest.raises(dataclasses.FrozenInstanceError):
        cred.token = "other"  # type: ignore[misc]
