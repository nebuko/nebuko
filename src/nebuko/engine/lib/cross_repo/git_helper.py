"""Git credential helper: answers ``get`` from the credential map.

git runs ``<helper> get`` with ``protocol``/``host``/``path`` on stdin (the
path is present because ``credential.useHttpPath=true``). Writes go to the
write token when the map has one for the repo, otherwise the read token, so
fetches of an extra repo still work. Any other operation, or no match, prints
nothing and lets git fall back to its own auth.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TextIO

from nebuko.engine.lib.cross_repo.credentials import (
    MAP_ENV,
    CredentialMap,
    CredentialResolver,
)


def repo_from_path(path: str) -> str | None:
    """``owner/repo`` from a git URL path such as ``/owner/repo.git``."""
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) < 2:
        return None
    name = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
    return f"{parts[0]}/{name}"


def main(argv: list[str], stdin: TextIO, stdout: TextIO) -> int:
    if not argv or argv[0] != "get":
        return 0
    fields: dict[str, str] = {}
    for line in stdin:
        line = line.rstrip("\n")
        if not line:
            break
        key, _, value = line.partition("=")
        fields[key] = value
    host = fields.get("host", "")
    repo = repo_from_path(fields.get("path", ""))
    map_path = os.environ.get(MAP_ENV)
    if not host or repo is None or not map_path:
        return 0
    cmap = CredentialMap.load(Path(map_path))
    if cmap is None:
        return 0
    resolver = CredentialResolver(cmap)
    cred = resolver.resolve(host, repo, "write") or resolver.resolve(host, repo, "read")
    if cred is None:
        return 0
    stdout.write(f"username=x-access-token\npassword={cred.token}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], sys.stdin, sys.stdout))
