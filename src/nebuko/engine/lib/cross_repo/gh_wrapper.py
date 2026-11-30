"""``gh`` shim: picks the token per call from the credential map.

Routing is by call kind, not by retrying on failure. A read-only call uses the
read credential for its target repo; anything else uses the write credential,
which is ``GH_TOKEN`` unless the map names one for the target. A target with no
matching credential keeps ``GH_TOKEN``, so it fails as it does without a map.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from nebuko.engine.lib.cross_repo.credentials import (
    Access,
    CredentialMap,
    CredentialResolver,
)
from nebuko.engine.lib.cross_repo.git_helper import MAP_ENV

SHIM_DIR_ENV = "NEBUKO_CROSS_REPO_SHIM_DIR"

_HOST_ENV = "GH_HOST"
_DEFAULT_HOST = "github.com"

# Flags that consume the following argument. Misreading one only shifts the
# positionals, and the classifier then errs toward "write", which is safe.
_VALUE_FLAGS = frozenset(
    {
        "-R", "--repo", "-H", "--hostname", "-X", "--method", "-f", "-F",
        "--field", "--raw-field", "--header", "-q", "--jq", "-t", "--template",
        "--input", "-L", "--limit", "-s", "--state",
        "--json", "-S", "--search", "-l", "--label", "-A", "--author",
        "-a", "--assignee", "-b", "--body", "--body-file", "-m", "--milestone",
        "--cache", "-p", "--preview",
    }
)  # fmt: skip
_FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field")
_READ_ONLY_TOP = frozenset({"search", "status"})
_READ_ONLY_NESTED: dict[str, frozenset[str]] = {
    "issue": frozenset({"view", "list", "status"}),
    "pr": frozenset({"view", "list", "status", "diff", "checks"}),
    "repo": frozenset({"view"}),
    "release": frozenset({"view", "list"}),
    "run": frozenset({"view", "list"}),
    "workflow": frozenset({"view", "list"}),
    "gist": frozenset({"view", "list"}),
}
_REPOS_PATH = re.compile(r"^/?repos/([^/\s]+)/([^/\s?]+)")
_MUTATION = re.compile(r"\bmutation\b", re.IGNORECASE)
_REMOTE = re.compile(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$")


def _parse(args: Sequence[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Split args into positionals and ``(flag, value)`` pairs."""
    positionals: list[str] = []
    options: list[tuple[str, str]] = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            positionals.extend(args[i:])
            break
        if not arg.startswith("-") or arg == "-":
            positionals.append(arg)
            continue
        if arg.startswith("--"):
            name, has_eq, value = arg.partition("=")
            if has_eq:
                options.append((name, value))
                continue
        else:
            name, value = arg[:2], arg[2:]
            if value:
                options.append((name, value))
                continue
        if name in _VALUE_FLAGS and i < len(args):
            options.append((name, args[i]))
            i += 1
        else:
            options.append((name, ""))
    return positionals, options


def _values(options: list[tuple[str, str]], names: tuple[str, ...]) -> list[str]:
    return [value for name, value in options if name in names]


def _owner_repo(value: str) -> Optional[str]:
    parts = value.split("/")
    return "/".join(parts[-2:]) if len(parts) >= 2 and all(parts[-2:]) else None


def _repo_from_remote(url: str) -> Optional[str]:
    match = _REMOTE.search(url.strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


def _graphql_is_read_only(fields: list[str]) -> bool:
    query: Optional[str] = None
    for field in fields:
        key, _, value = field.partition("=")
        if key == "query":
            query = value
    if query is None or query.startswith("@"):
        return False
    return not _MUTATION.search(query)


@dataclass(frozen=True)
class GhInvocation:
    args: tuple[str, ...]
    cwd: Path

    def target_repo(self, cwd_remote: Optional[str]) -> Optional[str]:
        """``owner/repo`` from ``-R``, a ``repos/{o}/{r}`` API path, or the cwd remote."""
        positionals, options = _parse(self.args)
        explicit = _values(options, ("-R", "--repo"))
        if explicit:
            return _owner_repo(explicit[-1])
        if positionals[:1] == ["api"] and len(positionals) > 1:
            match = _REPOS_PATH.match(positionals[1])
            if match:
                return f"{match.group(1)}/{match.group(2)}"
        return _repo_from_remote(cwd_remote) if cwd_remote else None

    def is_read_only(self) -> bool:
        """True only for calls known not to mutate; unknown subcommands count as writes."""
        positionals, options = _parse(self.args)
        if not positionals:
            return False
        top = positionals[0]
        if top == "api":
            return _api_is_read_only(positionals, options)
        if top in _READ_ONLY_TOP:
            return True
        sub = positionals[1] if len(positionals) > 1 else ""
        return sub in _READ_ONLY_NESTED.get(top, frozenset())


def _api_is_read_only(positionals: list[str], options: list[tuple[str, str]]) -> bool:
    if _values(options, ("--input",)):
        return False
    endpoint = positionals[1] if len(positionals) > 1 else ""
    methods = _values(options, ("-X", "--method"))
    method = methods[-1].upper() if methods else None
    fields = _values(options, _FIELD_FLAGS)
    if endpoint == "graphql":
        if method not in (None, "POST"):
            return False
        return _graphql_is_read_only(fields)
    if method is not None:
        return method == "GET"
    return not fields


@dataclass(frozen=True)
class GhWrapper:
    resolver: CredentialResolver
    real_gh: Path
    current_repo: str

    def run(self, inv: GhInvocation) -> int:
        repo = inv.target_repo(_git_remote(inv.cwd)) or self.current_repo
        need: Access = "read" if inv.is_read_only() else "write"
        cred = self.resolver.resolve(os.environ.get(_HOST_ENV) or _DEFAULT_HOST, repo, need)
        env = dict(os.environ)
        if cred is not None:
            env["GH_TOKEN"] = cred.token
        completed = subprocess.run(
            [str(self.real_gh), *inv.args], cwd=str(inv.cwd), env=env, check=False
        )
        return completed.returncode


def _git_remote(cwd: Path) -> Optional[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    url = completed.stdout.strip()
    return url if completed.returncode == 0 and url else None


def _real_gh() -> Optional[Path]:
    """The first ``gh`` on PATH that is not the shim directory."""
    shim = os.environ.get(SHIM_DIR_ENV)
    shim_real = os.path.realpath(shim) if shim else None
    kept = [
        entry
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and (shim_real is None or os.path.realpath(entry) != shim_real)
    ]
    found = shutil.which("gh", path=os.pathsep.join(kept))
    return Path(found) if found else None


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = tuple(sys.argv[1:] if argv is None else argv)
    real = _real_gh()
    if real is None:
        sys.stderr.write("gh: the GitHub CLI is not installed or not on PATH\n")
        return 127
    map_path = os.environ.get(MAP_ENV)
    cmap = CredentialMap.load(Path(map_path)) if map_path else None
    if cmap is None or not cmap.credentials:
        return subprocess.run([str(real), *args], check=False).returncode
    wrapper = GhWrapper(
        resolver=CredentialResolver(cmap),
        real_gh=real,
        # REPO_NAME is the engine's project repo; GITHUB_REPOSITORY is the runner's
        # repo, which on the personal lane is the owner's nebuko-personal checkout.
        current_repo=os.environ.get("REPO_NAME") or os.environ.get("GITHUB_REPOSITORY", ""),
    )
    return wrapper.run(GhInvocation(args=args, cwd=Path.cwd()))


if __name__ == "__main__":
    raise SystemExit(main())
