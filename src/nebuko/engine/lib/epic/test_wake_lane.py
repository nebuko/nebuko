import json

import pytest

from nebuko.engine.lib.epic import lane as lane_mod
from nebuko.engine.lib.epic.lane import BrokerLane, LaneError, RepoLane, resolve_lane
from nebuko.engine.lib.epic.limits import EpicLimits
from nebuko.engine.lib.epic.target import EpicRef
from nebuko.engine.models import NebukoManifest

EPIC = EpicRef("owner/project", 7)


class RecordingLane:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    def send(self, event_type, payload):
        if self.fail:
            raise LaneError("refused")
        self.sent.append((event_type, payload))
        return ""


class _Response:
    def __init__(self, body=b"{}"):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def test_epic_limits_forbid_unknown_keys_and_load_from_manifest():
    with pytest.raises(ValueError):
        EpicLimits(max_childs=3)
    manifest = NebukoManifest.model_validate({"epic": {"max_child_runs": 3}})
    assert manifest.epic.max_child_runs == 3
    assert NebukoManifest().epic == EpicLimits()


def test_resolve_lane_picks_broker_on_personal_repo(monkeypatch):
    env = {
        "GITHUB_REPOSITORY": "olivier/nebuko-personal",
        "REPO_NAME": "owner/project",
        "NEBUKO_BROKER_URL": "https://broker.example.test",
    }
    monkeypatch.setattr(lane_mod, "_fetch_oidc_token", lambda env, audience: "oidc")
    chosen = resolve_lane(env)
    assert isinstance(chosen, BrokerLane)


def test_resolve_lane_uses_repo_dispatch_on_user_repo():
    env = {"GITHUB_REPOSITORY": "owner/project", "GH_TOKEN": "tok"}
    assert isinstance(resolve_lane(env), RepoLane)


def test_resolve_lane_without_a_token_refuses():
    with pytest.raises(LaneError):
        resolve_lane({"GITHUB_REPOSITORY": "owner/project"})


def test_repo_lane_posts_repository_dispatch(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data)
        seen["auth"] = req.get_header("Authorization")
        return _Response()

    monkeypatch.setattr(lane_mod.request, "urlopen", fake_urlopen)
    link = RepoLane("owner/project", "tok").send("nebuko-run", {"task": "t1"})
    assert seen["url"] == "https://api.github.com/repos/owner/project/dispatches"
    assert seen["body"] == {"event_type": "nebuko-run", "client_payload": {"task": "t1"}}
    assert seen["auth"] == "Bearer tok"
    assert link == "https://github.com/owner/project/actions"


def test_refusal_error_never_carries_the_token(monkeypatch):
    import urllib.error

    def refuse(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(lane_mod.request, "urlopen", refuse)
    with pytest.raises(LaneError) as info:
        BrokerLane("https://broker.example.test", "secret-oidc", "owner/project").send("nebuko-run", {})
    assert "secret-oidc" not in str(info.value)
    assert "403" in str(info.value)
