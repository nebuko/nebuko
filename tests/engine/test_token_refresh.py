"""Broker token refresh between single-job steps (issue #1635)."""

from __future__ import annotations

import base64
import json
import logging
import os
import stat
import subprocess
from types import SimpleNamespace

import pytest

from nebuko.engine.lib.cross_repo.credentials import MAP_ENV
from nebuko.engine.lib.git.token_refresh import (
    DEFAULT_BROKER_URL,
    RefreshedToken,
    TokenRefreshError,
    TokenRefresher,
)
from nebuko.engine.models import ExitCode, RunOutcome
from nebuko.engine.step_driver import DriverConfig, StepDriver

OIDC_URL = "https://oidc.example/token?api-version=2"
BROKER_URL = "https://broker.example/token"
OLD_TOKEN = "ghs_old_token_value"
NEW_TOKEN = "ghs_new_token_value"


def _env(tmp_path, **extra):
    env = {
        "NEBUKO_TOKEN_SOURCE": "broker",
        "NEBUKO_BROKER_URL": BROKER_URL,
        "ACTIONS_ID_TOKEN_REQUEST_URL": OIDC_URL,
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-secret-value",
        "GITHUB_TOKEN": "gh-contents-value",
        "GITHUB_REPOSITORY": "acme/app",
        "GITHUB_SHA": "abc123",
        "GITHUB_WORKSPACE": str(tmp_path),
        "GH_TOKEN": OLD_TOKEN,
    }
    env.update(extra)
    return env


def _fake_http(broker_status=200, broker_body=None, access_yaml="access:\n  - acme/shared\n"):
    calls: list[dict] = []
    broker_body = broker_body or {
        "token": NEW_TOKEN,
        "credentials": [{"repo": "acme/shared", "token": "ghs_cred_value"}],
    }

    def http(method, url, headers, body):
        calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        if method == "GET" and url.startswith(OIDC_URL):
            return 200, json.dumps({"value": "jwt-secret-value"})
        if method == "GET" and "/contents/.nebuko/nebuko.yaml" in url:
            return (200, access_yaml) if access_yaml is not None else (404, "")
        if method == "POST":
            return broker_status, json.dumps(broker_body)
        raise AssertionError(f"unexpected request {method} {url}")

    return http, calls


@pytest.fixture
def isolated_git(tmp_path, monkeypatch):
    """A real repo whose global git config lives in tmp_path, never the runner's."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


class TestTokenRefresher:
    def test_success_sets_gh_token_and_requests_access_repos(self, tmp_path):
        http, calls = _fake_http()
        env = _env(tmp_path)
        refresher = TokenRefresher(env, http=http, run_git=lambda args: (1, ""))

        refresher.refresh(env)

        assert env["GH_TOKEN"] == NEW_TOKEN
        oidc, access, broker = calls
        assert oidc["url"] == f"{OIDC_URL}&audience=nebuko-broker"
        assert oidc["headers"]["Authorization"] == "bearer req-secret-value"
        assert access["headers"]["Authorization"] == "Bearer gh-contents-value"
        assert broker["headers"]["Authorization"] == "Bearer jwt-secret-value"
        assert json.loads(broker["body"]) == {"extra_repos": ["acme/shared"]}

    def test_no_access_list_sends_no_body(self, tmp_path):
        http, calls = _fake_http(access_yaml=None)
        refresher = TokenRefresher(_env(tmp_path), http=http, run_git=lambda args: (1, ""))

        refresher.fetch()

        assert calls[-1]["body"] is None
        assert "Content-Type" not in calls[-1]["headers"]

    def test_default_broker_url_when_unset(self, tmp_path):
        http, calls = _fake_http()
        env = _env(tmp_path)
        del env["NEBUKO_BROKER_URL"]
        TokenRefresher(env, http=http, run_git=lambda args: (1, "")).fetch()

        assert calls[-1]["url"] == DEFAULT_BROKER_URL

    def test_broker_refusal_raises_without_body_or_token(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG)
        http, _ = _fake_http(
            broker_status=403,
            broker_body={"error": "forbidden", "message": "App not installed", "token": "ghs_leaked"},
        )
        refresher = TokenRefresher(_env(tmp_path), http=http, run_git=lambda args: (1, ""))

        with pytest.raises(TokenRefreshError) as info:
            refresher.refresh({})

        assert "403" in str(info.value) and "forbidden" in str(info.value)
        assert "ghs_leaked" not in str(info.value)

    def test_missing_oidc_env_raises_before_any_request(self, tmp_path):
        http, calls = _fake_http()
        env = _env(tmp_path)
        del env["ACTIONS_ID_TOKEN_REQUEST_URL"]

        with pytest.raises(TokenRefreshError, match="OIDC"):
            TokenRefresher(env, http=http, run_git=lambda args: (1, "")).fetch()

        assert calls == []

    def test_transport_error_is_a_refresh_error(self, tmp_path):
        def down(method, url, headers, body):
            raise OSError("connection reset")

        refresher = TokenRefresher(_env(tmp_path), http=down, run_git=lambda args: (1, ""))

        with pytest.raises(TokenRefreshError, match="OIDC request failed"):
            refresher.fetch()

    def test_credentials_written_to_map_file_0600(self, tmp_path):
        map_file = tmp_path / "creds" / "nebuko-credentials.json"
        env = _env(tmp_path, **{MAP_ENV: str(map_file)})
        http, _ = _fake_http()
        refresher = TokenRefresher(env, http=http, run_git=lambda args: (1, ""))

        refresher.refresh(env)

        assert stat.S_IMODE(os.stat(map_file).st_mode) == 0o600
        assert json.loads(map_file.read_text()) == {
            "credentials": [{"repo": "acme/shared", "token": "ghs_cred_value"}]
        }
        assert [p.name for p in map_file.parent.iterdir()] == ["nebuko-credentials.json"]

    def test_map_file_untouched_without_credentials(self, tmp_path):
        map_file = tmp_path / "nebuko-credentials.json"
        map_file.write_text('{"credentials": []}')
        env = _env(tmp_path, **{MAP_ENV: str(map_file)})
        http, _ = _fake_http(broker_body={"token": NEW_TOKEN})

        TokenRefresher(env, http=http, run_git=lambda args: (1, "")).refresh(env)

        assert map_file.read_text() == '{"credentials": []}'

    def test_no_token_in_logs(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG)
        env = _env(tmp_path, **{MAP_ENV: str(tmp_path / "map.json")})
        http, _ = _fake_http()

        TokenRefresher(env, http=http, run_git=lambda args: (1, "")).refresh(env)

        for secret in (NEW_TOKEN, "ghs_cred_value", "jwt-secret-value", "req-secret-value"):
            assert secret not in caplog.text

    def test_from_env_only_for_broker_source(self, tmp_path):
        assert TokenRefresher.from_env(_env(tmp_path, NEBUKO_TOKEN_SOURCE="pat")) is None
        assert TokenRefresher.from_env({}) is None
        assert isinstance(TokenRefresher.from_env(_env(tmp_path)), TokenRefresher)

    def test_git_config_holds_new_token_not_old(self, isolated_git):
        tmp_path = isolated_git
        old = base64.b64encode(f"x-access-token:{OLD_TOKEN}".encode()).decode()
        subprocess.run(
            ["git", "-C", str(tmp_path), "config", "--local",
             "http.https://github.com/.extraheader", f"AUTHORIZATION: basic {old}"],
            check=True,
        )
        subprocess.run(
            ["git", "config", "--global", "http.https://github.com/.extraheader",
             f"AUTHORIZATION: basic {old}"],
            check=True,
        )
        env = _env(tmp_path)
        http, _ = _fake_http(broker_body={"token": NEW_TOKEN})
        # Default runner: real git, in the checkout, with the global config in tmp_path.
        TokenRefresher(env, http=http).refresh(env)

        new = base64.b64encode(f"x-access-token:{NEW_TOKEN}".encode()).decode()
        for scope in (["--local"], ["--global"]):
            value = subprocess.run(
                ["git", "-C", str(tmp_path), "config", *scope,
                 "http.https://github.com/.extraheader"],
                capture_output=True, text=True, check=True,
            ).stdout
            assert new in value and old not in value

    def test_refresh_adds_no_extraheader_when_none_exists(self, isolated_git):
        tmp_path = isolated_git
        env = _env(tmp_path)
        http, _ = _fake_http(broker_body={"token": NEW_TOKEN})

        TokenRefresher(env, http=http).refresh(env)

        listed = subprocess.run(
            ["git", "-C", str(tmp_path), "config", "--get-regexp", r"^http\..*extraheader$"],
            capture_output=True, text=True,
        )
        assert listed.returncode == 1 and listed.stdout == ""


def _outcome(code: ExitCode) -> RunOutcome:
    return RunOutcome(
        exit_code=code, turn_outcome=None, prompt=None, posted_body=None, state=None, phases=()
    )


class _Clock:
    """Each engine step takes ``step_s`` of job time."""

    def __init__(self, step_s: float) -> None:
        self.now = 0.0
        self.step_s = step_s

    def tick(self) -> None:
        self.now += self.step_s


def _run_driver(
    cfg, clock, *, refresher=None, last_step=5, notices=None, events=None, frozen_clock=False
):
    seen_tokens: list[str] = []

    def engine_factory(index):
        def run():
            seen_tokens.append(os.environ.get("GH_TOKEN", ""))
            if events is not None:
                events.append(f"step{index}")
            clock.tick()
            code = ExitCode.ADVANCE if index < last_step else ExitCode.HOLD
            return _outcome(code)

        return SimpleNamespace(run=run)

    driver = StepDriver(
        cfg,
        engine_factory=engine_factory,
        adapter_probe=frozenset,
        # The epic child driver passes a constant clock (clock=0.0): only refresh bounds it.
        clock=(lambda: 0.0) if frozen_clock else (lambda: clock.now),
        notify=(notices if notices is not None else []).append,
        origin=0.0,
        refresher=refresher,
    )
    return driver.run(), seen_tokens


class TestDriverTokenRefresh:
    def test_broker_run_refreshes_before_step_2_and_passes_50_minutes(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", OLD_TOKEN)
        cfg = DriverConfig.from_env(
            {"NEBUKO_TOKEN_SOURCE": "broker"}, lane="user-repo", event="repository_dispatch"
        )
        clock = _Clock(step_s=20 * 60)
        events: list[str] = []

        def refresher(env):
            events.append("refresh")
            env["GH_TOKEN"] = NEW_TOKEN

        outcome, tokens = _run_driver(cfg, clock, refresher=refresher, events=events)

        # Step 2 starts after the refresh; the run passes the old 50-minute mark at step 3.
        assert events[:3] == ["step1", "refresh", "step2"]
        assert clock.now > 50 * 60
        assert tokens[1:] == [NEW_TOKEN] * 4
        assert outcome.exit_code is ExitCode.HOLD

    def test_failed_refresh_stops_with_token_expired_notice(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", OLD_TOKEN)
        cfg = DriverConfig.from_env(
            {"NEBUKO_TOKEN_SOURCE": "broker"}, lane="user-repo", event="repository_dispatch"
        )
        clock = _Clock(step_s=60)
        notices: list[str] = []
        ran: list[str] = []

        def refresher(env):
            raise TokenRefreshError("token broker returned no token (HTTP 503)")

        _run_driver(cfg, clock, refresher=refresher, notices=notices, events=ran)

        assert ran == ["step1"]
        assert len(notices) == 1
        assert "Token expiring, re-dispatch" in notices[0]

    def test_pat_run_keeps_50_minute_budget(self):
        cfg = DriverConfig.from_env(
            {"NEBUKO_TOKEN_SOURCE": "pat"}, lane="user-repo", event="repository_dispatch"
        )
        clock = _Clock(step_s=20 * 60)
        events: list[str] = []

        _run_driver(cfg, clock, refresher=None, events=events)

        assert cfg.wall_clock_s == 50 * 60
        assert events == ["step1", "step2"]

    def test_broker_defaults_and_overrides(self):
        broker = DriverConfig.from_env(
            {"NEBUKO_TOKEN_SOURCE": "broker"}, lane="user-repo", event="repository_dispatch"
        )
        assert broker.wall_clock_s == 5.5 * 60 * 60
        assert broker.max_steps == 20

        overridden = DriverConfig.from_env(
            {
                "NEBUKO_TOKEN_SOURCE": "broker",
                "WORKFLOW_WALL_CLOCK_S": "600",
                "WORKFLOW_MAX_STEPS": "3",
            },
            lane="user-repo",
            event="repository_dispatch",
        )
        assert overridden.wall_clock_s == 600.0
        assert overridden.max_steps == 3


class TestEpicChildRefresh:
    def test_epic_style_driver_continues_past_50_minutes_with_refresh(self):
        # The epic child driver uses clock=0 and no wall clock: refresh alone must carry it.
        cfg = DriverConfig(enabled=True, step_budget_s=0.0, max_steps=50)
        clock = _Clock(step_s=20 * 60)
        events: list[str] = []
        refreshes: list[int] = []

        def refresher(env):
            refreshes.append(1)
            env["GH_TOKEN"] = NEW_TOKEN

        outcome, tokens = _run_driver(
            cfg, clock, refresher=refresher, last_step=6, events=events, frozen_clock=True
        )

        assert len(refreshes) == 5 and clock.now > 50 * 60
        assert set(tokens[1:]) == {NEW_TOKEN}
        assert outcome.exit_code is ExitCode.HOLD
