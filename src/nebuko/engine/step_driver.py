"""Single-job driver for the user-repo lane (issue #1457).

While the lane is ``user-repo`` the whole workflow runs in one job: each step
is a fresh :class:`Engine` (and a fresh adapter, so the thread snapshot is
re-read), and the driver decides after every step whether the next one may
start. The decision is the pure :class:`StopPolicy`; the driver only sequences
steps, resets process state and posts the notices for stops it causes itself.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from nebuko.engine.lib.git.token_refresh import (
    BROKER_SOURCE,
    TOKEN_SOURCE_ENV,
    TokenRefreshError,
)
from nebuko.engine.lib.loop_step import LOOP_STEP_ENV
from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
    personal_snapshot_scope,
)
from nebuko.engine.models import (
    ExitCode,
    RunOutcome,
    SkipKind,
    base_snapshot_scope,
    session_workspace,
)

if TYPE_CHECKING:  # pragma: no cover - import bootstrap only
    from nebuko.engine.run_loop import Engine

log = logging.getLogger(__name__)

_DEFAULT_MAX_STEPS = 6
# The org token lives one hour; the budget keeps the job inside it (issue #1457).
_DEFAULT_WALL_CLOCK_S = 50 * 60.0
# A broker token is re-minted between steps (issue #1635), so the job can outlive one
# token; 5 h 30 min stays under the 6 h limit of GitHub-hosted runners.
_BROKER_WALL_CLOCK_S = 5.5 * 60 * 60.0
_BROKER_MAX_STEPS = 20
_TRUE_VALUES = ("1", "true", "yes")
_FALSE_VALUES = ("0", "false", "no")


class StopReason(Enum):
    """Why the driver stopped before the workflow reached its own end."""

    NOT_ADVANCING = "not_advancing"  # engine error / refusal / provider failure
    HOLD = "hold"  # human gate or awaiting_input hold: the engine already said so
    TERMINAL = "terminal"  # terminal step or no next agent: the workflow ended
    HUMAN_COMMENT = "human_comment"  # a human posted on the issue during the run
    STEP_CAP = "step_cap"
    WALL_CLOCK = "wall_clock"  # next step would outlive the org token
    TOKEN_EXPIRED = "token_expired"  # the thread probe was rejected (401)
    PROBE_FAILED = "probe_failed"  # thread unreadable: cannot rule out a human comment


_WORKFLOW_END_SKIPS = frozenset({SkipKind.NO_NEXT_AGENT, SkipKind.TERMINAL})

# Stops the driver causes itself; every other stop is announced by the engine.
_DRIVER_NOTICE_REASONS = frozenset(
    {
        StopReason.HUMAN_COMMENT,
        StopReason.STEP_CAP,
        StopReason.WALL_CLOCK,
        StopReason.TOKEN_EXPIRED,
        StopReason.PROBE_FAILED,
    }
)


@dataclass(frozen=True)
class DriverConfig:
    """Opt-in and budgets for single-job mode (env ``WORKFLOW_*``)."""

    enabled: bool
    # Always derived from the engine budget (``_step_budget_s``): no default, so no drift.
    step_budget_s: float
    max_steps: int = _DEFAULT_MAX_STEPS
    # Token life fallback: the step budget must fit before this elapsed mark.
    wall_clock_s: float = _DEFAULT_WALL_CLOCK_S

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str],
        lane: str | None,
        event: str,
        payload: Mapping[str, object] | None = None,
    ) -> "DriverConfig":
        """On for the user-repo lane on a dispatch; ``WORKFLOW_SINGLE_JOB`` overrides.

        A dispatch with ``client_payload.single_step`` (or ``WORKFLOW_SINGLE_STEP``)
        runs exactly one step, as before the loop existed.
        """
        forced = str(env.get("WORKFLOW_SINGLE_JOB", "")).strip().lower()
        if forced in _TRUE_VALUES:
            enabled = True
        elif forced in _FALSE_VALUES:
            enabled = False
        else:
            enabled = lane == "user-repo" and event == "repository_dispatch"
        single_step = bool((payload or {}).get("single_step")) or (
            str(env.get("WORKFLOW_SINGLE_STEP", "")).strip().lower() in _TRUE_VALUES
        )
        if single_step:
            enabled = False
        broker = str(env.get(TOKEN_SOURCE_ENV, "")).strip().lower() == BROKER_SOURCE
        return cls(
            enabled=enabled,
            max_steps=_positive_int(
                env.get("WORKFLOW_MAX_STEPS"),
                _BROKER_MAX_STEPS if broker else _DEFAULT_MAX_STEPS,
            ),
            wall_clock_s=_positive_float(
                env.get("WORKFLOW_WALL_CLOCK_S"),
                _BROKER_WALL_CLOCK_S if broker else _DEFAULT_WALL_CLOCK_S,
            ),
            step_budget_s=_step_budget_s(env),
        )


@dataclass(frozen=True)
class BoundaryContext:
    """What the policy knows at a step boundary."""

    step_index: int  # 1-based number of the step that just finished
    elapsed_s: float
    comment_ids_at_start: frozenset[str] = frozenset()
    comment_ids_now: frozenset[str] = frozenset()

    @property
    def new_human_comments(self) -> frozenset[str]:
        return self.comment_ids_now - self.comment_ids_at_start


class StopPolicy:
    """Pure stop decision; the driver calls it once per boundary."""

    def __init__(self, cfg: DriverConfig) -> None:
        self._cfg = cfg

    def decide(self, outcome: RunOutcome, ctx: BoundaryContext) -> StopReason | None:
        """``None`` when the next step may start in this job."""
        code = ExitCode(outcome.exit_code)
        if code is ExitCode.HOLD:
            return StopReason.HOLD
        if code is ExitCode.TERMINAL or outcome.skip_kind in _WORKFLOW_END_SKIPS:
            # A benign skip exits ADVANCE, so the kind is what tells "no next agent"
            # from "step completed" (the engine posted the terminal notice itself).
            return StopReason.TERMINAL
        if outcome.skip_kind is not None or code is not ExitCode.ADVANCE:
            # Any other skip ran no agent (e.g. an inert gate command): stop, the engine said why.
            return StopReason.NOT_ADVANCING
        if _is_standalone_turn(outcome):
            # No workflow and no pending hand-off: a standalone agent run is one
            # turn, so re-resolving the same trigger would only re-run it (#1594).
            return StopReason.TERMINAL
        if ctx.new_human_comments:
            return StopReason.HUMAN_COMMENT
        if ctx.step_index >= self._cfg.max_steps:
            return StopReason.STEP_CAP
        if ctx.elapsed_s + self._cfg.step_budget_s > self._cfg.wall_clock_s:
            return StopReason.WALL_CLOCK
        return None


class StepDriver:
    """Runs steps in one process until :class:`StopPolicy` says stop."""

    def __init__(
        self,
        cfg: DriverConfig,
        engine_factory: Callable[[int], "Engine"],
        adapter_probe: Callable[[], frozenset[str]],
        clock: Callable[[], float],
        notify: Callable[[str], None],
        origin: float,
        refresher: Callable[[MutableMapping[str, str]], None] | None = None,
    ) -> None:
        self._cfg = cfg
        # Re-mints the token at each boundary that continues; ``None`` keeps the token.
        self._refresher = refresher
        self._policy = StopPolicy(cfg)
        self._engine_factory = engine_factory
        self._probe = adapter_probe
        self._clock = clock
        # The org token's life starts when the job mints it, before this driver exists.
        self._origin = origin
        self._notify = notify
        self._env_snapshot: dict[str, str] = {}
        self.step_timings: list[dict[str, float]] = []

    def run(self) -> RunOutcome:
        """Run the workflow; returns the outcome of the last step run.

        The base branch is resolved inside one snapshot scope before the first
        step, so no agent step of the run can move the refs script steps read (issue #1475).
        """
        with base_snapshot_scope(), personal_snapshot_scope(session_workspace()):
            if not self._cfg.enabled:
                # Outside the loop the step runs exactly as before: same env, same token.
                return self._run_step(1, looping=False)
            self._env_snapshot = dict(os.environ)
            try:
                return self._run_loop()
            finally:
                # The driver's own exports must not outlive it (in-process callers).
                os.environ.clear()
                os.environ.update(self._env_snapshot)

    def _run_loop(self) -> RunOutcome:
        started = self._origin
        try:
            baseline = frozenset(self._probe())
        except Exception as exc:  # noqa: BLE001 - no baseline, no loop: one step only
            log.warning("[driver] thread probe failed; running one step", exc_info=True)
            # Looping=True keeps the continue token off the wire: the lane never posts one.
            outcome = self._run_step(1, looping=True)
            # Gates, holds and failures stop with their own handling; only a step that
            # would have continued needs the notice explaining why the loop did not.
            if _continues(outcome) and not _is_standalone_turn(outcome):
                # A standalone run ends regardless; the notice would only mislead.
                reason = (
                    StopReason.TOKEN_EXPIRED if _is_auth_error(exc) else StopReason.PROBE_FAILED
                )
                self._post_stop_notice(
                    reason,
                    _NoticeContext(step_index=1, elapsed_s=self._clock() - started),
                    lane=_outcome_lane(outcome),
                )
            return outcome
        index = 1
        outcome = self._run_step(index, looping=True)
        while True:
            elapsed = self._clock() - started
            reason, notice_ctx = self._boundary(outcome, index, elapsed, baseline)
            if reason is None and self._refresher is not None:
                reason = self._refresh_token()
            if reason is None:
                index += 1
                outcome = self._run_step(index, looping=True)
                continue
            if reason in _DRIVER_NOTICE_REASONS:
                self._post_stop_notice(reason, notice_ctx, lane=_outcome_lane(outcome))
            return outcome

    def _refresh_token(self) -> StopReason | None:
        """Refresh before the next step; a failed refresh stops the run, never a step."""
        assert self._refresher is not None
        try:
            # The snapshot is what the next step's reset restores, so the new token must land there.
            self._refresher(self._env_snapshot)
        except TokenRefreshError as exc:
            log.error("[driver] token refresh failed: %s", exc)
            return StopReason.TOKEN_EXPIRED
        return None

    def _boundary(
        self, outcome: RunOutcome, index: int, elapsed: float, baseline: frozenset[str]
    ) -> tuple[StopReason | None, "_NoticeContext"]:
        """Decide the stop at a boundary; probes the thread only after an ADVANCE."""
        notice = _NoticeContext(step_index=index, elapsed_s=elapsed)
        now = baseline
        if _continues(outcome):
            try:
                now = frozenset(self._probe())
            except Exception as exc:  # noqa: BLE001 - classify, then stop
                return (
                    StopReason.TOKEN_EXPIRED
                    if _is_auth_error(exc)
                    else StopReason.PROBE_FAILED
                ), notice
        ctx = BoundaryContext(
            step_index=index,
            elapsed_s=elapsed,
            comment_ids_at_start=baseline,
            comment_ids_now=now,
        )
        return self._policy.decide(outcome, ctx), notice

    def _run_step(self, index: int, *, looping: bool) -> RunOutcome:
        if looping:
            self._reset_process_state(index)
        outcome = self._engine_factory(index).run()
        timings = getattr(outcome, "timings", None)
        if isinstance(timings, Mapping):
            self.step_timings.append({"step": index, **timings})
        if looping and outcome.state is not None:
            # The next step reads this hand-off instead of the posted comment.
            from nebuko.engine.lib.workflow_state.state_codec import WorkflowStateCodec

            WorkflowStateCodec().save_prev(outcome.state)
        return outcome

    def _reset_process_state(self, index: int) -> None:
        """Undo what the previous step exported; keep the continue token off the loop."""
        os.environ.clear()
        os.environ.update(self._env_snapshot)
        os.environ["WORKFLOW_NO_CONTINUE"] = "1"
        os.environ[LOOP_STEP_ENV] = str(index)
        from nebuko.engine.lib.resolve_workflow import step_prompt_path

        Path(step_prompt_path()).unlink(missing_ok=True)

    def _post_stop_notice(
        self, reason: StopReason, ctx: "_NoticeContext", *, lane: str | None
    ) -> None:
        from nebuko.engine.lib.prepare_comment import BOT_MARKER

        approve_gate = (
            "`/nebuko approve gate --personal`"
            if lane == "user-repo"
            else "`/nebuko approve gate`"
        )
        text = _NOTICE_TEXT[reason].format(
            step=ctx.step_index, minutes=ctx.elapsed_s / 60, approve_gate=approve_gate
        )
        # The marker keeps the notice out of the trigger path; no continue token.
        try:
            self._notify(f"{BOT_MARKER}\n{text}")
        except Exception:  # noqa: BLE001 - a notice must not fail the run
            log.error("[driver] could not post the %s notice", reason.value, exc_info=True)


@dataclass(frozen=True)
class _NoticeContext:
    step_index: int
    elapsed_s: float


# What works today: a `step` dispatch (the org's `/nebuko resume` is refused by
# the lane-binding guard until token-broker#53 routes human comments to dispatches).
_CONTINUE_TODAY = (
    "To continue, dispatch the next step with `step=<next step>` "
    "(if a gate is armed, first dispatch {approve_gate} to the personal repo; "
    "ADR-0017, issue #1482). "
    "`/nebuko resume` is the route once human comments are routed to dispatches."
)

_NOTICE_TEXT: dict[StopReason, str] = {
    StopReason.HUMAN_COMMENT: (
        "Single-job run paused after step {step}: a new human comment on the issue "
        "was not acted on. " + _CONTINUE_TODAY
    ),
    StopReason.STEP_CAP: (
        "Single-job run stopped after step {step} (step cap reached). " + _CONTINUE_TODAY
    ),
    StopReason.WALL_CLOCK: (
        "Token expiring, re-dispatch: the single-job run stopped after step {step} "
        "({minutes:.0f} min) so the next step does not outlive the credential. "
        + _CONTINUE_TODAY
    ),
    StopReason.TOKEN_EXPIRED: (
        "Token expiring, re-dispatch: the credential was rejected before step "
        "{step} + 1 started. " + _CONTINUE_TODAY
    ),
    StopReason.PROBE_FAILED: (
        "Single-job run stopped after step {step}: the issue thread could not be read "
        "to check for new human comments. " + _CONTINUE_TODAY
    ),
}


def _continues(outcome: RunOutcome) -> bool:
    """True for a step that completed and may hand over to the next one."""
    return ExitCode(outcome.exit_code) is ExitCode.ADVANCE and outcome.skip_kind is None


def _is_standalone_turn(outcome: RunOutcome) -> bool:
    """True for a turn of a run with no workflow and no pending hand-off (issue #1594)."""
    state = outcome.state
    return (
        state is not None
        and (state.workflow or "").strip() == ""
        and state.function_call is None
    )


def _outcome_lane(outcome: RunOutcome) -> str | None:
    """The run's lane as recorded in its state, not the process environment."""
    return getattr(outcome.state, "lane", None)


def _is_auth_error(exc: BaseException) -> bool:
    """True for an HTTP 401 from the API (GitHub's body says "Bad credentials")."""
    response = getattr(exc, "response", None)
    status = getattr(exc, "status", None) or getattr(response, "status_code", None)
    return status == 401 or "Bad credentials" in str(exc)


def _positive_int(raw: str | None, default: int) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _positive_float(raw: str | None, default: float) -> float:
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _step_budget_s(env: Mapping[str, str]) -> float:
    """One step's worst case: the engine's soft run plus its wind-down (same source)."""
    from nebuko.engine.lib.agent_script.features.run_agent.timeout_budget import (
        resolve_timeout_budget,
    )

    budget = resolve_timeout_budget(dict(env))
    return budget.soft_timeout_s + budget.wind_down_timeout_s


def read_dispatch_payload(env: Mapping[str, str]) -> dict[str, object]:
    """``client_payload`` of the event file, ``{}`` when absent or unreadable."""
    path = env.get("GITHUB_EVENT_PATH", "")
    if not path:
        return {}
    try:
        event = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    payload = event.get("client_payload") if isinstance(event, dict) else None
    return dict(payload) if isinstance(payload, dict) else {}


__all__ = [
    "BoundaryContext",
    "DriverConfig",
    "StepDriver",
    "StopPolicy",
    "StopReason",
    "read_dispatch_payload",
]
