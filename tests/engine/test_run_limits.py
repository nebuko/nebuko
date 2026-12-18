"""Run-time and step-cap limits (issue #1636): parsing, precedence, lint and the stop policy."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from nebuko.engine.config_lint import ConfigLinter
from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
    PersonalSnapshot,
)
from nebuko.engine.models import ExitCode, NebukoManifest, PersonalManifest
from nebuko.engine.run_limits import (
    JobClock,
    bounded_by,
    child_can_start,
    default_run_limits,
    job_ceiling_s,
    parse_duration_s,
    parse_step_cap,
    resolve_run_limits,
)
from nebuko.engine.step_driver import (
    BoundaryContext,
    DriverConfig,
    StepDriver,
    StopPolicy,
    StopReason,
    token_life_warning,
)


@dataclass
class _Layer:
    max_run_time: object = None
    max_run_steps: object = None


def _outcome() -> SimpleNamespace:
    # The policy reads only the exit code, the skip kind and the state.
    return SimpleNamespace(exit_code=ExitCode.ADVANCE, skip_kind=None, state=None)


def _policy(**overrides) -> StopPolicy:
    base = {"enabled": True, "max_steps": 6, "wall_clock_s": 3000.0, "step_budget_s": 1200.0}
    base.update(overrides)
    return StopPolicy(DriverConfig(**base))


def _ctx(step: int = 1, elapsed: float = 0.0) -> BoundaryContext:
    return BoundaryContext(step_index=step, elapsed_s=elapsed)


class TestParsing:
    @pytest.mark.parametrize(
        ("raw", "seconds"),
        [("30m", 1800.0), ("5h", 18000.0), ("90m", 5400.0), ("45s", 45.0), (600, 600.0), ("0", 0.0), (0, 0.0)],
    )
    def test_parse_duration_accepts_formats(self, raw, seconds):
        assert parse_duration_s(raw) == seconds

    @pytest.mark.parametrize("raw", ["5x", "", "-1h", "h", True, None, "inf", -5, "1h30m"])
    def test_parse_duration_rejects_others(self, raw):
        with pytest.raises(ValueError):
            parse_duration_s(raw)

    def test_parse_step_cap_accepts_counts_and_zero(self):
        assert parse_step_cap(6) == 6
        assert parse_step_cap("0") == 0

    @pytest.mark.parametrize("raw", [-1, "-2", "six", True, 1.5, None])
    def test_parse_step_cap_rejects_others(self, raw):
        with pytest.raises(ValueError):
            parse_step_cap(raw)


class TestResolution:
    def test_default_is_todays_budget(self):
        limits = resolve_run_limits({}, None, None)
        assert limits.wall_clock_s == 3000.0
        assert limits.max_steps == 6
        assert limits == default_run_limits()

    def test_precedence_env_personal_repo_default(self):
        repo = _Layer(max_run_time="90m", max_run_steps=4)
        personal = _Layer(max_run_time="5h", max_run_steps=10)
        env = {"WORKFLOW_WALL_CLOCK_S": "600", "WORKFLOW_MAX_STEPS": "2"}

        both = resolve_run_limits(env, personal, repo)
        assert (both.wall_clock_s, both.max_steps) == (600.0, 2)

        no_env = resolve_run_limits({}, personal, repo)
        assert (no_env.wall_clock_s, no_env.max_steps) == (18000.0, 10)

        repo_only = resolve_run_limits({}, None, repo)
        assert (repo_only.wall_clock_s, repo_only.max_steps) == (5400.0, 4)

    def test_env_zero_means_unlimited_not_default(self):
        limits = resolve_run_limits({"WORKFLOW_WALL_CLOCK_S": "0", "WORKFLOW_MAX_STEPS": "0"}, None, None)
        assert limits.wall_clock_s == 0.0
        assert limits.max_steps == 0

    def test_invalid_personal_value_falls_back_to_repo(self, caplog):
        personal = _Layer(max_run_time="soon", max_run_steps="many")
        repo = _Layer(max_run_time="2h", max_run_steps=3)
        limits = resolve_run_limits({}, personal, repo)
        assert (limits.wall_clock_s, limits.max_steps) == (7200.0, 3)
        assert "personal manifest max_run_time" in caplog.text

    def test_invalid_env_value_falls_back_to_next_layer(self):
        limits = resolve_run_limits({"WORKFLOW_WALL_CLOCK_S": "nope"}, _Layer(max_run_time="1h"), None)
        assert limits.wall_clock_s == 3600.0

    def test_blank_env_is_unset(self):
        limits = resolve_run_limits({"WORKFLOW_WALL_CLOCK_S": "  "}, None, None)
        assert limits.wall_clock_s == 3000.0

    def test_from_env_takes_limits_from_the_layers(self):
        cfg = DriverConfig.from_env(
            {},
            lane="user-repo",
            event="repository_dispatch",
            repo=_Layer(max_run_time="2h", max_run_steps=0),
            personal=_Layer(max_run_time="5h"),
        )
        assert cfg.wall_clock_s == 18000.0
        assert cfg.max_steps == 0


class TestRunnerCeiling:
    def test_github_hosted_ceiling_leaves_a_margin_under_six_hours(self):
        assert job_ceiling_s({"RUNNER_ENVIRONMENT": "github-hosted"}) == 6 * 3600 - 600

    def test_self_hosted_has_no_ceiling_unless_set(self):
        assert job_ceiling_s({"RUNNER_ENVIRONMENT": "self-hosted"}) == 0.0
        assert job_ceiling_s({"WORKFLOW_JOB_CEILING_S": "2h"}) == 7200.0

    def test_bounded_by_takes_the_tightest_set_limit(self):
        assert bounded_by(0.0, 0.0) == 0.0
        assert bounded_by(0.0, 21000.0) == 21000.0
        assert bounded_by(18000.0, 21000.0) == 18000.0


class TestStopPolicyFakeClock:
    def test_unset_keeps_the_3000_second_budget(self):
        policy = _policy()
        assert policy.decide(_outcome(), _ctx(elapsed=1800)) is None
        assert policy.decide(_outcome(), _ctx(elapsed=1801)) is StopReason.WALL_CLOCK

    def test_five_hours_lets_steps_start_past_the_old_mark(self):
        policy = _policy(wall_clock_s=18000.0, max_steps=0)
        assert policy.decide(_outcome(), _ctx(step=3, elapsed=4000)) is None
        assert policy.decide(_outcome(), _ctx(step=3, elapsed=18000 - 1200 + 1)) is StopReason.WALL_CLOCK

    def test_zero_never_stops_on_wall_clock(self):
        policy = _policy(wall_clock_s=0.0)
        assert policy.decide(_outcome(), _ctx(step=2, elapsed=10 ** 9)) is None

    def test_zero_never_stops_on_step_count(self):
        policy = _policy(max_steps=0, wall_clock_s=0.0)
        assert policy.decide(_outcome(), _ctx(step=100)) is None

    def test_step_cap_still_applies_when_set(self):
        assert _policy().decide(_outcome(), _ctx(step=6)) is StopReason.STEP_CAP

    def test_runner_ceiling_stops_a_step_that_would_not_fit(self):
        policy = _policy(wall_clock_s=0.0, job_ceiling_s=21000.0, max_steps=0)
        assert policy.decide(_outcome(), _ctx(elapsed=19800)) is None
        assert policy.decide(_outcome(), _ctx(elapsed=19801)) is StopReason.RUNNER_LIMIT


class TestTokenLifeWarning:
    def test_warns_above_the_token_life(self):
        text = token_life_warning(DriverConfig(enabled=True, step_budget_s=0, wall_clock_s=18000.0))
        assert text == (
            "max_run_time 5h exceeds the token life; the run may stop with an expired token"
        )

    def test_warns_when_unlimited(self):
        text = token_life_warning(DriverConfig(enabled=True, step_budget_s=0, wall_clock_s=0.0))
        assert text is not None and "exceeds the token life" in text

    def test_no_warning_within_the_token_life(self):
        assert token_life_warning(DriverConfig(enabled=True, step_budget_s=0)) is None

    def test_runner_ceiling_alone_can_trip_the_warning(self):
        cfg = DriverConfig(enabled=True, step_budget_s=0, wall_clock_s=0.0, job_ceiling_s=21000.0)
        assert token_life_warning(cfg) is not None

    def test_no_warning_when_refresh_is_available(self):
        cfg = DriverConfig(
            enabled=True, step_budget_s=0, wall_clock_s=0.0, token_refresh_available=True
        )
        assert token_life_warning(cfg) is None

    def test_warning_is_prepended_to_the_first_notice_only(self):
        posted: list[str] = []
        driver = StepDriver.__new__(StepDriver)
        driver._notify = posted.append
        driver._pending_warning = "max_run_time 5h exceeds the token life"
        from nebuko.engine.step_driver import _NoticeContext

        driver._post_stop_notice(StopReason.STEP_CAP, _NoticeContext(1, 60), lane=None)
        driver._post_stop_notice(StopReason.STEP_CAP, _NoticeContext(2, 120), lane=None)

        assert len(posted) == 2
        assert posted[0].count("exceeds the token life") == 1
        assert "exceeds the token life" not in posted[1]

    def test_run_posts_the_warning_once_in_the_first_notice(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        posted: list[str] = []
        cfg = DriverConfig(enabled=True, step_budget_s=0, max_steps=1, wall_clock_s=18000.0)
        driver = StepDriver(
            cfg,
            engine_factory=lambda _i: SimpleNamespace(run=_outcome),
            adapter_probe=frozenset,
            clock=lambda: 0.0,
            notify=posted.append,
            origin=0.0,
        )

        driver.run()

        assert len(posted) == 1
        assert "exceeds the token life" in posted[0]


class TestManifestValidation:
    def test_repo_manifest_rejects_an_invalid_run_time(self):
        with pytest.raises(ValueError):
            NebukoManifest.model_validate({"max_run_time": "5x"})

    def test_repo_manifest_accepts_the_documented_formats(self):
        manifest = NebukoManifest.model_validate({"max_run_time": "5h", "max_run_steps": 0})
        assert manifest.max_run_time == "5h" and manifest.max_run_steps == 0

    def test_repo_manifest_rejects_a_negative_step_cap(self):
        with pytest.raises(ValueError):
            NebukoManifest.model_validate({"max_run_steps": -1})

    def test_personal_manifest_drops_an_invalid_value_with_a_warning(self, tmp_path, caplog):
        path = tmp_path / "nebuko.yaml"
        path.write_text("max_run_time: soon\nmax_run_steps: 0\nworkflows: x\n", encoding="utf-8")
        manifest, ignored = PersonalManifest.load(path)
        assert manifest.max_run_time is None
        assert manifest.max_run_steps == 0
        assert ignored == ["workflows"]
        assert "max_run_time" in caplog.text

    def test_lint_flags_an_invalid_run_limit_and_nothing_else(self, tmp_path):
        path = tmp_path / "nebuko.yaml"
        path.write_text("max_run_time: 5x\nmax_run_steps: many\nmerge_main: nope\n", encoding="utf-8")
        issues = ConfigLinter().lint_manifest(path)
        assert {issue.rule for issue in issues} == {"C13-run-limits"}
        assert {issue.location.split(": ")[1] for issue in issues} == {"max_run_time", "max_run_steps"}
        assert all(issue.severity == "error" for issue in issues)

    def test_lint_passes_a_valid_manifest(self, tmp_path):
        path = tmp_path / "nebuko.yaml"
        path.write_text("max_run_time: 0\nmax_run_steps: 0\n", encoding="utf-8")
        assert ConfigLinter().lint_manifest(path) == []


class TestPersonalSnapshot:
    def test_run_limits_round_trip_through_the_child_env(self):
        snapshot = PersonalSnapshot(
            root="/ws/.nebuko-personal",
            agents={},
            config_name=None,
            layer=None,
            secret_names=(),
            max_run_time="5h",
            max_run_steps=0,
        )
        restored = PersonalSnapshot.from_env(snapshot.to_env())
        assert restored.max_run_time == "5h"
        assert restored.max_run_steps == 0


class TestEpicChildClock:
    def _clock(self, limit: float, budget: float = 1200.0) -> JobClock:
        return JobClock(started=0.0, limit_s=limit, step_budget_s=budget)

    def test_child_starts_only_when_its_step_budget_fits(self, monkeypatch):
        import nebuko.engine.run_limits as run_limits

        monkeypatch.setattr(run_limits, "time", SimpleNamespace(monotonic=lambda: 1800.0))
        assert child_can_start(self._clock(3000.0)) is True
        monkeypatch.setattr(run_limits, "time", SimpleNamespace(monotonic=lambda: 1801.0))
        assert child_can_start(self._clock(3000.0)) is False

    def test_no_limit_never_blocks(self, monkeypatch):
        import nebuko.engine.run_limits as run_limits

        monkeypatch.setattr(run_limits, "time", SimpleNamespace(monotonic=lambda: 10 ** 9))
        assert child_can_start(self._clock(0.0)) is True

    def test_no_job_clock_never_blocks(self, monkeypatch):
        import nebuko.engine.run_limits as run_limits

        monkeypatch.setattr(run_limits, "_job", None)
        assert child_can_start() is True
