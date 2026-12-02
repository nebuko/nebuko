"""Credential map: which token may reach which GitHub repositories.

The map is a JSON file ``{"credentials": [{"host", "repos", "access", "token",
"expires_at"}]}``. ``repos`` holds ``owner/repo`` or ``owner/*`` patterns.
This module is a pure value layer; file reads are limited to :meth:`CredentialMap.load`.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

logger = logging.getLogger(__name__)

Access = Literal["read", "write"]

#: Environment variable naming the credential map file (outside the workspace).
MAP_ENV = "NEBUKO_CREDENTIAL_MAP_FILE"

_EXACT = 2
_OWNER_WILDCARD = 1


@dataclass(frozen=True)
class Credential:
    host: str
    repos: tuple[str, ...]
    access: Access
    token: str
    expires_at: Optional[str] = None

    def specificity(self, host: str, repo: str) -> Optional[int]:
        """``2`` for an exact ``owner/repo`` pattern, ``1`` for ``owner/*``, else ``None``."""
        if self.host.lower() != host.lower() or "/" not in repo:
            return None
        owner, _, name = repo.lower().partition("/")
        best: Optional[int] = None
        for pattern in self.repos:
            p_owner, _, p_name = pattern.lower().partition("/")
            if p_owner != owner:
                continue
            if p_name == "*":
                score = _OWNER_WILDCARD
            elif p_name == name:
                score = _EXACT
            else:
                continue
            best = score if best is None else max(best, score)
        return best


@dataclass(frozen=True)
class CredentialMap:
    credentials: tuple[Credential, ...]

    @classmethod
    def load(cls, path: Optional[Path]) -> Optional["CredentialMap"]:
        """Read the map; ``None`` when the path is unset or absent or unreadable."""
        if path is None or not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("cross-repo credential map is unreadable; ignoring it")
            return None
        entries = raw.get("credentials") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            logger.warning("cross-repo credential map has no credentials list; ignoring it")
            return None
        parsed = [cred for cred in (_parse_entry(entry) for entry in entries) if cred]
        return cls(tuple(parsed))

    def tokens(self) -> list[str]:
        """Every token in the map, for masking in logs."""
        return [cred.token for cred in self.credentials]


@dataclass(frozen=True)
class CredentialResolver:
    cmap: CredentialMap

    def resolve(self, host: str, repo: str, need: Access) -> Optional[Credential]:
        """The most specific credential for ``repo``; a ``write`` need never gets a read token.

        Ties on specificity prefer the credential whose access matches ``need``,
        so reads use the read token and writes the write token.
        """
        best: Optional[tuple[tuple[int, int], Credential]] = None
        for cred in self.cmap.credentials:
            if need == "write" and cred.access != "write":
                continue
            score = cred.specificity(host, repo)
            if score is None:
                continue
            key = (score, 1 if cred.access == need else 0)
            if best is None or key > best[0]:
                best = (key, cred)
        return best[1] if best else None


def _parse_entry(entry: object) -> Optional[Credential]:
    if not isinstance(entry, dict):
        return None
    host, repos, access, token = (
        entry.get("host"),
        entry.get("repos"),
        entry.get("access"),
        entry.get("token"),
    )
    valid = (
        isinstance(host, str)
        and bool(host)
        and isinstance(repos, list)
        and all(isinstance(r, str) and "/" in r for r in repos)
        and access in ("read", "write")
        and isinstance(token, str)
        and bool(token)
    )
    if not valid:
        logger.warning("cross-repo credential map has an invalid entry; skipping it")
        return None
    expires = entry.get("expires_at")
    return Credential(
        host=host,
        repos=tuple(repos),
        access=access,
        token=token,
        expires_at=expires if isinstance(expires, str) else None,
    )
