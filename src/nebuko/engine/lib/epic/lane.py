"""How the epic engine starts runs in the project repo (the dispatch lanes).

The personal lane has no token that can start a run in the project repo, so it
asks the token broker, which checks the request and dispatches with a fresh token.
The user-repo lane sends ``repository_dispatch`` itself. Callers only use ``Lane``.
Tokens are never logged or put in error messages.
"""

from __future__ import annotations

import json
from typing import Mapping, Protocol
from urllib import error, parse, request

from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
    personal_run_from_env,
)
from nebuko.engine.lib.run_context import target_repo_from_env

GITHUB_API = "https://api.github.com"
TIMEOUT_SECONDS = 30


class LaneError(RuntimeError):
    """A dispatch was not accepted; the message never contains a token."""


class Lane(Protocol):
    def send(self, event_type: str, payload: dict) -> str:
        """Start a run for ``event_type``; returns a link to it."""
        ...


def _post_json(url: str, body: dict, headers: dict) -> bytes:
    data = json.dumps(body).encode("utf-8")
    req = request.Request(url, data=data, method="POST", headers={
        **headers,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        with request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.read()
    except error.HTTPError as exc:
        raise LaneError(f"dispatch refused with HTTP {exc.code}") from None
    except (error.URLError, OSError) as exc:
        raise LaneError(f"dispatch failed: {type(exc).__name__}") from None


class BrokerLane:
    """Personal lane: POST the dispatch to the broker with the run's OIDC token."""

    def __init__(self, broker_url: str, oidc_token: str, repo: str):
        self._url = broker_url.rstrip("/") + "/dispatch"
        self._token = oidc_token
        self._repo = repo

    def send(self, event_type: str, payload: dict) -> str:
        body = {"repo": self._repo, "event_type": event_type, "client_payload": payload}
        raw = _post_json(self._url, body, {"Authorization": f"Bearer {self._token}"})
        try:
            return str(json.loads(raw or b"{}").get("run_url") or "")
        except (ValueError, AttributeError):
            return ""


class RepoLane:
    """User-repo lane: ``repository_dispatch`` on the project repo."""

    def __init__(self, repo: str, token: str):
        self._url = f"{GITHUB_API}/repos/{repo}/dispatches"
        self._token = token
        self._repo = repo

    def send(self, event_type: str, payload: dict) -> str:
        body = {"event_type": event_type, "client_payload": payload}
        _post_json(self._url, body, {
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        return f"https://github.com/{self._repo}/actions"


def _fetch_oidc_token(env: Mapping[str, str], audience: str) -> str:
    """Mint an OIDC token from the Actions runner for the broker audience."""
    url = (env.get("ACTIONS_ID_TOKEN_REQUEST_URL") or "").strip()
    bearer = (env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN") or "").strip()
    if not url or not bearer:
        raise LaneError("no OIDC token available: the workflow needs id-token: write")
    query = parse.urlencode({"audience": audience})
    req = request.Request(f"{url}&{query}", headers={"Authorization": f"Bearer {bearer}"})
    try:
        with request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            value = json.loads(resp.read() or b"{}").get("value")
    except (error.URLError, OSError, ValueError) as exc:
        raise LaneError(f"could not mint OIDC token: {type(exc).__name__}") from None
    if not value:
        raise LaneError("could not mint OIDC token: empty response")
    return str(value)


def resolve_lane(env: Mapping[str, str]) -> Lane:
    """Pick the lane for this run from ``GITHUB_REPOSITORY`` (personal or user repo)."""
    repo = target_repo_from_env(env)
    if not repo:
        raise LaneError("no project repo: REPO_NAME or GITHUB_REPOSITORY is unset")
    if personal_run_from_env(env):
        broker_url = (env.get("NEBUKO_BROKER_URL") or "").strip()
        if not broker_url:
            raise LaneError("personal lane needs NEBUKO_BROKER_URL")
        return BrokerLane(broker_url, _fetch_oidc_token(env, broker_url), repo)
    token = (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or "").strip()
    if not token:
        raise LaneError("user-repo lane needs GH_TOKEN or GITHUB_TOKEN")
    return RepoLane(repo, token)
