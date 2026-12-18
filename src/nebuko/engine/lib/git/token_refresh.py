"""Mint a fresh GitHub App token from the OIDC broker between steps (issue #1635).

The installation token the workflow's "Acquire GitHub token (OIDC broker)" step
mints lives one hour. A single-job run outlives it, so :class:`TokenRefresher`
repeats the same exchange from Python at each step boundary and rewrites
everything that holds the old token: ``GH_TOKEN``, the credential map file and
git's ``http.<url>.extraheader``.

The exchange exists twice on purpose: this module and the broker step in
``.github/workflows/nebuko-workflow.yaml``. Change them together.

Tokens never reach logs. :class:`TokenRefreshError` messages carry only HTTP
statuses and the broker's ``error``/``message`` fields, never a raw body.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from nebuko.engine.lib.cross_repo.credentials import MAP_ENV
from nebuko.engine.lib.git.git_session import extraheader_value

log = logging.getLogger(__name__)

BROKER_AUDIENCE = "nebuko-broker"
# Mirrors the workflow's default for NEBUKO_BROKER_URL (vars override it there).
DEFAULT_BROKER_URL = "https://token-broker.nebuko.dev/token"
TOKEN_SOURCE_ENV = "NEBUKO_TOKEN_SOURCE"
BROKER_SOURCE = "broker"
_TIMEOUT_S = 15
_GIT_TIMEOUT_S = 30
_ACCESS_REPO = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_EXTRAHEADER_KEY = r"^http\..*\.extraheader$"

# (method, url, headers, body) -> (status, text). Raises OSError on transport failure.
HttpSend = Callable[[str, str, Mapping[str, str], Optional[bytes]], tuple[int, str]]
# args (after ``git``) -> (returncode, stdout)
GitRunner = Callable[[list[str]], tuple[int, str]]


class TokenRefreshError(RuntimeError):
    """The broker refused, or the exchange could not run. Never carries a token."""


@dataclass(frozen=True)
class RefreshedToken:
    token: str = field(repr=False)
    credentials: Optional[list[dict]] = field(default=None, repr=False)


def _default_http(
    method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]
) -> tuple[int, str]:
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _default_git(cwd: Optional[str]) -> GitRunner:
    def run(args: list[str]) -> tuple[int, str]:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            cwd=cwd,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        return result.returncode, result.stdout

    return run


class TokenRefresher:
    """Exchanges the job's OIDC token for a fresh broker token and applies it."""

    def __init__(
        self,
        env: Mapping[str, str],
        http: Optional[HttpSend] = None,
        run_git: Optional[GitRunner] = None,
    ) -> None:
        self._env = env
        self._http = http or _default_http
        self._run_git = run_git or _default_git(env.get("GITHUB_WORKSPACE") or None)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Optional["TokenRefresher"]:
        """``None`` unless the run's token came from the broker."""
        if str(env.get(TOKEN_SOURCE_ENV, "")).strip().lower() != BROKER_SOURCE:
            return None
        return cls(env)

    def fetch(self) -> RefreshedToken:
        oidc = self._oidc_jwt()
        extra_body = self._extra_repos_body()
        broker_url = (self._env.get("NEBUKO_BROKER_URL") or "").strip() or DEFAULT_BROKER_URL
        headers = {"Authorization": f"Bearer {oidc}", "Accept": "application/json"}
        body = None
        if extra_body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(extra_body).encode("utf-8")
        status, text = self._send("POST", broker_url, headers, body, "token broker")
        try:
            data = json.loads(text)
        except ValueError:
            data = {}
        token = data.get("token") if isinstance(data, dict) else None
        if not 200 <= status < 300 or not isinstance(token, str) or not token:
            detail = _broker_detail(data)
            raise TokenRefreshError(
                f"token broker returned no token (HTTP {status}{', ' + detail if detail else ''})"
            )
        credentials = data.get("credentials")
        return RefreshedToken(
            token=token,
            credentials=credentials if isinstance(credentials, list) else None,
        )

    def apply(self, fresh: RefreshedToken, env: MutableMapping[str, str]) -> None:
        env["GH_TOKEN"] = fresh.token
        if fresh.credentials is not None:
            map_path = (env.get(MAP_ENV) or self._env.get(MAP_ENV) or "").strip()
            if map_path:
                _write_private_json(Path(map_path), {"credentials": fresh.credentials})
        self._rewrite_extraheaders(fresh.token)

    def refresh(self, env: MutableMapping[str, str]) -> None:
        """Fetch and apply a fresh token. Raises :class:`TokenRefreshError`."""
        self.apply(self.fetch(), env)
        log.info("[token] refreshed the broker token for the next step")

    def _oidc_jwt(self) -> str:
        url = self._env.get("ACTIONS_ID_TOKEN_REQUEST_URL") or ""
        request_token = self._env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN") or ""
        if not url or not request_token:
            raise TokenRefreshError(
                "no OIDC token request available (is id-token: write granted?)"
            )
        status, text = self._send(
            "GET",
            f"{url}&audience={BROKER_AUDIENCE}",
            {"Authorization": f"bearer {request_token}"},
            None,
            "OIDC request",
        )
        try:
            value = json.loads(text).get("value")
        except (ValueError, AttributeError):
            value = None
        if not isinstance(value, str) or not value:
            raise TokenRefreshError(f"could not obtain an OIDC JWT (HTTP {status})")
        return value

    def _extra_repos_body(self) -> Optional[dict]:
        """The project's ``access:`` list, read like the workflow step does.

        Any failure means no body, which is the behaviour without ``access:``.
        """
        token = self._env.get("GITHUB_TOKEN") or ""
        repo = self._env.get("GITHUB_REPOSITORY") or ""
        sha = self._env.get("GITHUB_SHA") or ""
        if not token or not repo or not sha:
            return None
        api = (self._env.get("GITHUB_API_URL") or "").strip() or "https://api.github.com"
        url = f"{api}/repos/{repo}/contents/.nebuko/nebuko.yaml?ref={sha}"
        try:
            status, text = self._http(
                "GET",
                url,
                {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github.raw"},
                None,
            )
        except OSError:
            return None
        if status != 200 or not text:
            return None
        try:
            access = (yaml.safe_load(text) or {}).get("access") or []
        except yaml.YAMLError:
            log.warning(".nebuko/nebuko.yaml could not be parsed: the access: list is not read")
            return None
        if not isinstance(access, list):
            return None
        repos = sorted(
            {
                item
                for item in access
                if isinstance(item, str)
                and _ACCESS_REPO.match(item)
                and all(part not in (".", "..") for part in item.split("/"))
            }
        )
        return {"extra_repos": repos} if repos else None

    def _rewrite_extraheaders(self, token: str) -> None:
        """Rewrite each ``http.*.extraheader`` that already exists, in its own scope.

        Nothing is added: a checkout without a token header keeps its own auth.
        """
        header = extraheader_value(token)
        for scope in ("global", "local"):
            code, out = self._run_git(
                ["config", f"--{scope}", "--name-only", "--get-regexp", _EXTRAHEADER_KEY]
            )
            if code != 0:  # exit 1: no such key in this scope (or no repo for local)
                continue
            for key in {line.strip() for line in out.splitlines() if line.strip()}:
                code, _ = self._run_git(["config", f"--{scope}", key, header])
                if code != 0:
                    raise TokenRefreshError(f"could not rewrite git {scope} extraheader")

    def _send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Optional[bytes],
        label: str,
    ) -> tuple[int, str]:
        try:
            return self._http(method, url, headers, body)
        except OSError as exc:
            raise TokenRefreshError(f"{label} failed ({type(exc).__name__})") from None


def _broker_detail(data: object) -> str:
    """Only the broker's ``error``/``message`` fields; never the raw body."""
    if not isinstance(data, dict):
        return ""
    parts = [str(data[key]) for key in ("error", "message") if data.get(key) is not None]
    return ": ".join(parts)


def _write_private_json(path: Path, payload: dict) -> None:
    """Atomically replace ``path`` with ``payload`` at mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


__all__ = [
    "BROKER_SOURCE",
    "DEFAULT_BROKER_URL",
    "RefreshedToken",
    "TOKEN_SOURCE_ENV",
    "TokenRefreshError",
    "TokenRefresher",
]
