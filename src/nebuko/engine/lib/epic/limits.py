"""Per-epic budget for autonomous child runs (phase 2 of #1543).

``EpicLimits`` is the ``epic:`` block of ``.nebuko/nebuko.yaml``; ``Totals`` are the
counters kept in the epic state. ``reached`` names the first limit that stops the loop;
``fold_child_totals`` turns one child issue into the counters it contributes.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class EpicLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Opt-in: the epic `run` step starts no child run while this is false.
    autonomous: bool = False
    max_child_runs: int = 20
    max_agent_turns: int = 400
    max_cost_usd: float | None = None
    # Kept for state compatibility; the loop is strictly sequential (K1).
    max_concurrent: int = 2
    max_attempts_per_task: int = 5
    max_review_rounds: int = 4
    # A claimed task whose child has not reported back within this time is stale.
    claim_timeout_minutes: int = 180


class Totals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    child_runs: int = 0
    agent_turns: int = 0
    cost_usd: float = 0.0


def fold_child_totals(history, comments) -> Totals:
    """The counters one child issue contributes to the epic's totals.

    Agent turns reuse the circuit-breaker rule (``bot_markers // 2`` on the child
    thread), so both counters agree; cost sums the ``StateMetrics.cost`` recorded
    on the child's history entries. Unmeasured spend stays 0 — nothing is estimated.
    """
    from nebuko.engine.lib.circuit_breaker import count_bot_markers

    cost = 0.0
    for entry in history or ():
        metrics = getattr(entry, "metrics", None)
        if metrics is not None:
            cost += float(getattr(metrics, "cost", 0.0) or 0.0)
    return Totals(agent_turns=count_bot_markers(list(comments or ())) // 2, cost_usd=cost)


def reached(limits: EpicLimits, totals: Totals) -> str | None:
    """Return a human-readable reason when a budget is used up, else None."""
    if totals.child_runs >= limits.max_child_runs:
        return f"child run limit reached ({totals.child_runs}/{limits.max_child_runs})"
    if totals.agent_turns >= limits.max_agent_turns:
        return f"agent turn limit reached ({totals.agent_turns}/{limits.max_agent_turns})"
    if limits.max_cost_usd is not None and totals.cost_usd >= limits.max_cost_usd:
        return f"cost limit reached (${totals.cost_usd:.2f}/${limits.max_cost_usd:.2f})"
    return None
