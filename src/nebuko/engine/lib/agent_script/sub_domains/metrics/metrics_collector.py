"""LLM metrics collection — pure functions for extracting metrics from conversations."""

from dataclasses import dataclass
from datetime import datetime, timezone

from openhands.sdk import get_logger
from openhands.sdk.event.llm_convertible.action import ActionEvent
from openhands.sdk.event.llm_convertible.observation import ObservationEvent

import os

from nebuko.engine.lib.metrics_schema import Metrics

from nebuko.engine.lib.pricing.features.resolve_model_rates.resolve_model_rates import (
    resolve_model_rates,
)

from nebuko.engine.lib.agent_script.sub_domains.metrics.cost import CostRates, SessionCost
from nebuko.engine.lib.agent_script.sub_domains.metrics.token_telemetry import (
    CallHealth,
    TokenTelemetry,
)
from nebuko.engine.lib.agent_script.sub_domains.metrics.token_telemetry_collector import (
    get_active_collector,
)

logger = get_logger(__name__)


@dataclass(frozen=True)
class _CapturedTelemetry:
    """One drain of the capture seam: provider-health means + cache totals."""

    tokens_per_second: float | None
    time_to_first_token: float | None
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    health: CallHealth = CallHealth()


def _drain_captured_telemetry() -> "_CapturedTelemetry":
    """Drain the capture collector once, returning health means + cache totals.

    Drains the active capture collector (issue #829) so it can feed both the
    provider-health indicators and the cache-token tiers cost accounting needs.
    Returns an all-empty record when no collector was installed or nothing was
    observable.
    """
    collector = get_active_collector()
    if collector is None:
        return _CapturedTelemetry(None, None, 0, 0)
    observations = collector.drain()
    retries = collector.drain_retry_waits()
    mean_ttft, mean_tps = TokenTelemetry.aggregate(observations)
    return _CapturedTelemetry(
        tokens_per_second=mean_tps,
        time_to_first_token=mean_ttft,
        cache_read_tokens=sum(obs.cache_read_tokens for obs in observations),
        cache_write_tokens=sum(obs.cache_write_tokens for obs in observations),
        health=TokenTelemetry.call_health(observations, retries),
    )


def _cache_token_counts(accumulated_usage, captured: "_CapturedTelemetry") -> tuple[int, int]:
    """Cache-read/cache-write counts, preferring whichever source saw more.

    The SDK's accumulated ``cache_write_tokens`` is empty for OpenAI-shaped
    responses: it reads ``cache_creation_tokens``, a field litellm's
    ``PromptTokensDetails`` does not define (it carries ``cache_write_tokens``).
    The capture seam reads that field correctly, so it supplies the cache-write
    tier when the SDK is silent (issue #714 review).
    """
    sdk_read = int(getattr(accumulated_usage, "cache_read_tokens", 0) or 0)
    sdk_write = int(getattr(accumulated_usage, "cache_write_tokens", 0) or 0)
    return (
        max(sdk_read, captured.cache_read_tokens),
        max(sdk_write, captured.cache_write_tokens),
    )


def _effective_model_ref(agent_cfg):
    """The LLMConfig whose prices apply, honoring the active complexity tier."""
    if agent_cfg is None:
        return None
    complexity = os.environ.get("CONFIG_COMPLEXITY", "").lower()
    if complexity in ("low", "medium", "high"):
        overrides = getattr(agent_cfg, "complexity_overrides", None) or {}
        tier = overrides.get(complexity)
        if tier is not None and tier.model_ref is not None:
            return tier.model_ref
    return agent_cfg.model_ref


def _resolve_price(agent_cfg, price_table):
    """Merge configured prices with the default price table for the session model."""
    model_ref = _effective_model_ref(agent_cfg)
    if model_ref is None:
        return None
    return resolve_model_rates(model_ref, price_table)


def _provider_label(agent_cfg) -> str:
    """The provider base URL the run's model calls went to (issue #1375).

    Read from the resolved provider config (honoring the active complexity
    tier, like the price and model lookups) so the metrics of two runs on
    different providers are comparable. Empty when no provider resolves.
    """
    model_ref = _effective_model_ref(agent_cfg)
    provider = (
        getattr(model_ref, "provider_ref", None) if model_ref is not None else None
    )
    return str(getattr(provider, "api_url", "") or "")


def _effective_model_name(agent_cfg, combined_metrics):
    """The model the run actually used, for report-time pricing (issue #928).

    Prefers the effective model ref (honoring the complexity tier) over the
    SDK's placeholder ``"default"`` so the summarize job can price the entry by
    identity; falls back to the SDK value when no config/model is resolvable.
    """
    model_ref = _effective_model_ref(agent_cfg)
    model_path = getattr(model_ref, "model_path", None) if model_ref is not None else None
    return model_path or combined_metrics.model_name


# @stub-protected: signature defined by architect — do not modify
def _session_cost(
    combined_metrics,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    model_price,
) -> float:
    """Cost for the session: SDK-reported, else tokens × resolved model rates."""
    rates = None
    if model_price is not None:
        rates = CostRates.from_prices(
            model_price.input_price,
            model_price.output_price,
            model_price.cache_read_price,
            model_price.cache_write_price,
        )
    sdk_reported = float(getattr(combined_metrics, "accumulated_cost", 0.0) or 0.0)
    return SessionCost(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        rates=rates,
        sdk_reported_cost=sdk_reported,
    ).total()


def _compute_tool_calls_per_tool(conversation):
    """
    Group ActionEvents by tool_name to produce per-tool call counts.

    Args:
        conversation: The OpenHands Conversation object

    Returns:
        dict: Mapping of tool_name to call count
    """
    action_events = [e for e in conversation.state.events if isinstance(e, ActionEvent)]
    agent_tool_calls = [e for e in action_events if e.source == "agent"]

    tool_counts = {}
    for event in agent_tool_calls:
        tool_name = event.tool_name if hasattr(event, 'tool_name') else "unknown"
        tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1

    return tool_counts


def _duration_ms(start_iso: str, end_iso: str) -> float:
    """
    Milliseconds between two ISO-8601 timestamps.

    SDK event timestamps are naive local ISO while ``end_time`` is UTC-aware,
    so naive values are read as local time (``astimezone()``) to keep mixed
    pairs subtractable. Unparseable or negative deltas yield 0.0.
    """
    start = _parse_iso(start_iso)
    end = _parse_iso(end_iso)
    if start is None or end is None:
        return 0.0
    return max((end - start).total_seconds() * 1000.0, 0.0)


def _parse_iso(value):
    """Parse an ISO-8601 string into an aware datetime, or None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _compute_tool_time_per_tool(conversation):
    """
    Sum tool execution time per tool_name from action→observation deltas.

    Each agent ActionEvent is matched to its ObservationEvent through
    ``action_id`` → ``ActionEvent.id``; the delta is an upper bound on the
    tool's own execution time (it includes SDK and hook overhead). Parallel
    calls overlap, so the per-call sums may exceed wall-clock time.

    Args:
        conversation: The OpenHands Conversation object

    Returns:
        dict: Mapping of tool_name to {"total_ms": float, "count": int}
    """
    events = getattr(getattr(conversation, "state", None), "events", None) or []

    obs_map = {}
    for event in events:
        if isinstance(event, ObservationEvent) and getattr(event, "action_id", None):
            obs_map[event.action_id] = event

    tool_time = {}
    for event in events:
        if not isinstance(event, ActionEvent) or event.source != "agent":
            continue
        observation = obs_map.get(getattr(event, "id", None))
        if observation is None:
            continue
        tool_name = getattr(event, "tool_name", None) or "unknown"
        bucket = tool_time.setdefault(tool_name, {"total_ms": 0.0, "count": 0})
        bucket["total_ms"] += _duration_ms(event.timestamp, observation.timestamp)
        bucket["count"] += 1

    for bucket in tool_time.values():
        bucket["total_ms"] = round(bucket["total_ms"], 2)

    return tool_time


def _compute_errors_per_tool(conversation):
    """
    Count observation errors per tool_name.

    Args:
        conversation: The OpenHands Conversation object

    Returns:
        dict: Mapping of tool_name to error count
    """
    events = getattr(getattr(conversation, "state", None), "events", None) or []

    # Observations only carry the id of their originating action, so resolve
    # the tool name through ActionEvent.id -> tool_name.
    action_tool_names = {}
    for event in events:
        if isinstance(event, ActionEvent):
            action_tool_names[getattr(event, "id", None)] = (
                getattr(event, "tool_name", None) or "unknown"
            )

    errors_per_tool = {}
    for event in events:
        if not isinstance(event, ObservationEvent):
            continue
        # Check if this observation is an error
        if hasattr(event, 'observation') and hasattr(event.observation, 'is_error') and event.observation.is_error:
            tool_name = action_tool_names.get(getattr(event, "action_id", None), "unknown")
            errors_per_tool[tool_name] = errors_per_tool.get(tool_name, 0) + 1

    return errors_per_tool


def _compute_tokens_per_tool(combined_metrics):
    """
    Compute token usage per tool from combined metrics.

    Args:
        combined_metrics: The combined metrics object from conversation

    Returns:
        dict: Mapping of tool_name to token usage dict
    """
    if not combined_metrics.token_usages:
        return {}

    tokens_per_tool = {}
    for usage in combined_metrics.token_usages:
        tool_name = getattr(usage, 'tool_name', 'unknown') or 'unknown'
        bucket = tokens_per_tool.setdefault(tool_name, {
            'input': 0, 'output': 0, 'cache_hit': 0, 'reasoning': 0,
        })
        bucket['input'] += getattr(usage, 'prompt_tokens', 0) or 0
        bucket['output'] += getattr(usage, 'completion_tokens', 0) or 0
        bucket['cache_hit'] += getattr(usage, 'cache_read_tokens', 0) or 0
        bucket['reasoning'] += getattr(usage, 'reasoning_tokens', 0) or 0

    return tokens_per_tool


def _cache_hit_rate(combined_metrics):
    """
    Read the SDK's cache-hit ratio as a fraction in [0.0, 1.0].

    ``combined_metrics.cache_hit_rate`` is already a derived ratio (issue #888);
    it is None when no input tokens were measurable, which maps to 0.0.

    Args:
        combined_metrics: The combined metrics object from conversation

    Returns:
        float: Cache-hit fraction, or 0.0 when unavailable
    """
    rate = getattr(combined_metrics, 'cache_hit_rate', None)
    return float(rate) if rate is not None else 0.0


def _reasoning_tokens(combined_metrics):
    """
    Sum reasoning tokens across all per-call usages.

    Args:
        combined_metrics: The combined metrics object from conversation

    Returns:
        int: Cumulative reasoning tokens (0 when none reported)
    """
    return sum(
        getattr(usage, 'reasoning_tokens', 0) or 0
        for usage in (combined_metrics.token_usages or [])
    )


def collect_llm_metrics(conversation, agent_cfg=None, price_table=None):
    """
    Collect LLM metrics from a conversation after it has completed.

    Args:
        conversation: The OpenHands Conversation object
        agent_cfg: Optional AgentConfig whose ``model_ref`` seeds the
            deterministic cost fallback (its configured prices win per field).
        price_table: Optional default :class:`PriceTable` supplying prices the
            config does not set, so subscription-provider models are costed.

    Returns:
        Metrics: Metrics object containing all collected metrics
    """
    try:
        # Get combined metrics across all LLMs
        combined_metrics = conversation.conversation_stats.get_combined_metrics()

        # Count tool calls
        action_events = [e for e in conversation.state.events if isinstance(e, ActionEvent)]
        agent_tool_calls = [e for e in action_events if e.source == "agent"]
        nb_tool_calls = len(agent_tool_calls)

        # Count tool call errors
        observation_events = [e for e in conversation.state.events if isinstance(e, ObservationEvent)]
        total_observations = len(observation_events)
        error_observations = len([e for e in observation_events if hasattr(e, 'observation') and hasattr(e.observation, 'is_error') and e.observation.is_error])

        # Calculate error rate (avoid division by zero)
        tool_call_error_rate = 0.0
        if total_observations > 0:
            tool_call_error_rate = (error_observations / total_observations) * 100

        # Calculate average latency (latency is in seconds, convert to milliseconds)
        tool_call_latency_ms = 0.0
        if combined_metrics.response_latencies:
            latencies = [lat.latency for lat in combined_metrics.response_latencies]
            total_latency = sum(latencies)
            # Convert from seconds to milliseconds
            tool_call_latency_ms = (total_latency / len(latencies)) * 1000
            # Total LLM runtime (sum of all call latencies in ms)
            agent_runtime_ms = round(total_latency * 1000, 2)
            # Individual call latencies in ms
            agent_runtimes_per_call_ms = [round(l * 1000, 2) for l in latencies]
        else:
            agent_runtime_ms = 0.0
            agent_runtimes_per_call_ms = []

        # Get token usage (including the SDK's cache buckets)
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        cache_write_tokens = 0
        max_context_window = 0

        # Drain the capture seam once — it feeds both the provider-health means
        # and, when the SDK's cache-write bucket is empty (litellm field-name
        # mismatch), the cache-write tier cost accounting needs.
        captured = _drain_captured_telemetry()

        if combined_metrics.accumulated_token_usage:
            input_tokens = combined_metrics.accumulated_token_usage.prompt_tokens
            output_tokens = combined_metrics.accumulated_token_usage.completion_tokens
            cache_read_tokens, cache_write_tokens = _cache_token_counts(
                combined_metrics.accumulated_token_usage, captured
            )
            max_context_window = combined_metrics.accumulated_token_usage.context_window

        # Session cost: the SDK's accumulated_cost when it priced the model,
        # otherwise tokens × resolved rates (config over the default price
        # table; 0.0 only when neither source knows the model).
        model_price = _resolve_price(agent_cfg, price_table)
        cost = _session_cost(
            combined_metrics,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            model_price,
        )

        # Compute per-tool statistics
        tool_calls_per_tool = _compute_tool_calls_per_tool(conversation)
        errors_per_tool = _compute_errors_per_tool(conversation)
        tokens_per_tool = _compute_tokens_per_tool(combined_metrics)
        tool_time_per_tool = _compute_tool_time_per_tool(conversation)
        tool_runtime_ms = round(
            sum(bucket["total_ms"] for bucket in tool_time_per_tool.values()), 2
        )

        # Provider cache/reasoning signals (issue #888).
        cache_hit_rate = _cache_hit_rate(combined_metrics)
        reasoning_tokens = _reasoning_tokens(combined_metrics)

        # Get start time (first event timestamp or current time)
        start_time = datetime.now(timezone.utc).isoformat()
        if conversation.state.events:
            first_event = conversation.state.events[0]
            if hasattr(first_event, 'timestamp'):
                start_time = first_event.timestamp
        end_time = datetime.now(timezone.utc).isoformat()
        # A harness that times its own SDK queries reports the real run window.
        run_started = getattr(combined_metrics, "started_at", None)
        run_finished = getattr(combined_metrics, "finished_at", None)
        if run_started and run_finished:
            start_time, end_time = run_started, run_finished
        wall_clock_ms = round(_duration_ms(start_time, end_time), 2)

        # Provider-health indicators captured over the run's LLM calls (#829),
        # plus the stall/retry signals that make a hung call visible (#1352).
        tokens_per_second = captured.tokens_per_second
        time_to_first_token = captured.time_to_first_token
        health = captured.health

        # Build Metrics object
        role_name = os.environ.get("ROLE_NAME", "unknown")
        metrics = Metrics(
            run_id=str(conversation.id),
            model_name=_effective_model_name(agent_cfg, combined_metrics),
            agent_role=role_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            max_context_window=max_context_window,
            cache_hit_rate=cache_hit_rate,
            cache_hit_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
            cost=cost,
            complexity=os.environ.get("COMPLEXITY", "N/A"),
            tool_call_latency_ms=tool_call_latency_ms,
            agent_runtime_ms=agent_runtime_ms,
            agent_runtimes_per_call_ms=agent_runtimes_per_call_ms,
            nb_tool_calls=nb_tool_calls,
            tool_call_error_rate=tool_call_error_rate,
            start_time=start_time,
            end_time=end_time,
            tool_calls_per_tool=tool_calls_per_tool,
            errors_per_tool=errors_per_tool,
            tokens_per_tool=tokens_per_tool,
            tool_time_per_tool=tool_time_per_tool,
            tool_runtime_ms=tool_runtime_ms,
            wall_clock_ms=wall_clock_ms,
            tokens_per_second=tokens_per_second,
            time_to_first_token=time_to_first_token,
            llm_retry_count=health.retry_count,
            llm_max_call_latency_ms=health.max_call_latency_ms,
            llm_stall_count=health.stall_count,
            llm_call_retry_counts=list(health.call_retry_counts),
            provider=_provider_label(agent_cfg),
            provider_retry_wait_ms=health.retry_wait_ms,
        )

        logger.info(f"Collected LLM metrics for run {metrics.run_id}")
        return metrics

    except Exception as e:
        logger.error(f"Failed to collect LLM metrics: {e}")
        # Return minimal metrics on error
        return Metrics(
            run_id=str(conversation.id) if conversation else "unknown",
            model_name="unknown",
            agent_role=os.environ.get("ROLE_NAME", "unknown"),
            input_tokens=0,
            output_tokens=0,
            complexity=os.environ.get("COMPLEXITY", "N/A"),
            tool_call_latency_ms=0.0,
            nb_tool_calls=0,
            tool_call_error_rate=0.0,
            start_time=datetime.now(timezone.utc).isoformat(),
            end_time=datetime.now(timezone.utc).isoformat(),
            error=str(e),
        )
