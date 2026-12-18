"""Run-time and step-cap limits of the single-job driver (issue #1636).

One parser and one resolver serve both the manifest validators and the driver,
so lint and runtime cannot disagree. Precedence is env > personal manifest >
repo manifest > built-in default. ``0`` means no limit at every layer.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger(__name__)

WALL_CLOCK_ENV = "WORKFLOW_WALL_CLOCK_S"
MAX_STEPS_ENV = "WORKFLOW_MAX_STEPS"
JOB_CEILING_ENV = "WORKFLOW_JOB_CEILING_S"
GITHUB_HOSTED = "github-hosted"
# GitHub-hosted runners kill a job at 6 h; the margin covers runner setup before main().
GITHUB_HOSTED_JOB_LIMIT_S = 6 * 3600.0
RUNNER_SAFETY_MARGIN_S = 600.0
# The org token lives one hour; the default budget keeps the job inside it (issue #1457).
TOKEN_LIFE_S = 3600.0
_DEFAULT_MAX_STEPS = 6
_DEFAULT_WALL_CLOCK_S = 50 * 60.0
# A broker token is re-minted between steps, so the job can outlive one token;
# 5 h 30 min stays under the 6 h limit of GitHub-hosted runners.
_BROKER_WALL_CLOCK_S = 5.5 * 60 * 60.0
_BROKER_MAX_STEPS = 20

_UNIT_S = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0}
_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)([smh]?)")


@dataclass(frozen=True)
class RunLimits:
    """The resolved budgets: ``0`` means no limit."""

    wall_clock_s: float
    max_steps: int


@dataclass(frozen=True)
class JobClock:
    """What the epic loop needs to bound its child tasks by the job's run time."""

    started: float  # ``time.monotonic()`` when the job started
    limit_s: float  # the tighter of the token budget and the runner ceiling; 0 = none
    step_budget_s: float  # one step's worst case


class LimitSource(Protocol):
    """A manifest or personal layer carrying the two keys, raw or validated."""

    max_run_time: object
    max_run_steps: object


def default_run_limits() -> RunLimits:
    """The built-in limits when no layer sets them."""
    return RunLimits(wall_clock_s=_DEFAULT_WALL_CLOCK_S, max_steps=_DEFAULT_MAX_STEPS)


def broker_run_limits() -> RunLimits:
    """The defaults for a broker token, which is re-minted between steps (issue #1635)."""
    return RunLimits(wall_clock_s=_BROKER_WALL_CLOCK_S, max_steps=_BROKER_MAX_STEPS)


def parse_duration_s(raw: object) -> float:
    """Seconds for ``0``, a number of seconds, or ``30m`` / ``5h`` / ``90m`` / ``45s``."""
    if isinstance(raw, bool):
        raise ValueError(f"{raw!r} is not a duration")
    if isinstance(raw, (int, float)):
        seconds = float(raw)
    elif isinstance(raw, str):
        match = _DURATION_RE.fullmatch(raw.strip().lower())
        if match is None:
            raise ValueError(f"{raw!r} is not a duration (use 0, seconds, or e.g. 30m, 5h)")
        number, unit = match.groups()
        seconds = float(number) * _UNIT_S[unit]
    else:
        raise ValueError(f"{raw!r} is not a duration")
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"{raw!r} is not a duration")
    return seconds


def parse_step_cap(raw: object) -> int:
    """A non-negative step count; ``0`` means no cap."""
    if isinstance(raw, bool):
        raise ValueError(f"{raw!r} is not a step count")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise ValueError(f"{raw!r} is not a step count")
    if value < 0:
        raise ValueError(f"{raw!r} is not a step count")
    return value


def resolve_run_limits(
    env: Mapping[str, str],
    personal: LimitSource | None,
    repo: LimitSource | None,
    defaults: RunLimits | None = None,
) -> RunLimits:
    """Each budget from the first layer that sets it validly; invalid values fall through."""
    if defaults is None:
        defaults = default_run_limits()
    return RunLimits(
        wall_clock_s=_first_valid(
            (
                (WALL_CLOCK_ENV, env.get(WALL_CLOCK_ENV)),
                ("personal manifest max_run_time", _value(personal, "max_run_time")),
                ("repo manifest max_run_time", _value(repo, "max_run_time")),
            ),
            parse_duration_s,
            defaults.wall_clock_s,
        ),
        max_steps=_first_valid(
            (
                (MAX_STEPS_ENV, env.get(MAX_STEPS_ENV)),
                ("personal manifest max_run_steps", _value(personal, "max_run_steps")),
                ("repo manifest max_run_steps", _value(repo, "max_run_steps")),
            ),
            parse_step_cap,
            defaults.max_steps,
        ),
    )


def job_ceiling_s(env: Mapping[str, str]) -> float:
    """The latest the job may run; ``0`` means none.

    GitHub-hosted runners kill a job at 6 h, so the ceiling is that minus a margin.
    ``WORKFLOW_JOB_CEILING_S`` overrides it, which self-hosted runners need.
    """
    raw = env.get(JOB_CEILING_ENV)
    if raw is not None and raw.strip():
        try:
            return parse_duration_s(raw)
        except ValueError:
            log.warning("ignoring %s: %s", JOB_CEILING_ENV, raw)
    if (env.get("RUNNER_ENVIRONMENT") or "").strip() == GITHUB_HOSTED:
        return GITHUB_HOSTED_JOB_LIMIT_S - RUNNER_SAFETY_MARGIN_S
    return 0.0


def bounded_by(*limits: float) -> float:
    """The tightest of the given limits, ignoring ``0`` (no limit); ``0`` when all are unset."""
    bounds = [limit for limit in limits if limit > 0]
    return min(bounds) if bounds else 0.0


def fits_before(elapsed_s: float, budget_s: float, limit_s: float) -> bool:
    """True when a step of ``budget_s`` started at ``elapsed_s`` ends by ``limit_s``."""
    return limit_s <= 0 or elapsed_s + budget_s <= limit_s


_job: JobClock | None = None


def begin_job(clock: JobClock) -> None:
    """Record the job clock for the epic loop, which runs its children in one step."""
    global _job
    _job = clock


def child_can_start(clock: JobClock | None = None) -> bool:
    """False when the next child task would outlive the job's run time."""
    job = clock if clock is not None else _job
    if job is None:
        return True
    return fits_before(time.monotonic() - job.started, job.step_budget_s, job.limit_s)


def _value(layer: LimitSource | None, key: str) -> object:
    return getattr(layer, key, None) if layer is not None else None


def _first_valid(
    layers: tuple[tuple[str, object], ...],
    parse: Callable[[object], float | int],
    default: float | int,
) -> float | int:
    for name, raw in layers:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        try:
            return parse(raw)
        except ValueError as exc:
            log.warning("ignoring invalid %s (%s); using the next layer", name, exc)
    return default
