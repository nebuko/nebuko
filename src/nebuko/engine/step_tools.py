"""Step-scoped tool union (issue #1630).

A workflow step's ``tools:`` adds names to its agent's declared tools for that
step only; it never removes any. The resolver hands the step's names to the
runtime as the comma-separated ``STEP_TOOLS`` env value, and each harness
unions them with the agent's own tools through the helpers below. Pure: no SDK
imports, so the resolver, the harnesses and the team-context builder share it.
"""

from collections.abc import Iterable


def parse_step_tools(env_value: str) -> tuple[str, ...]:
    """Split the comma-separated ``STEP_TOOLS`` value into tool names."""
    return tuple(name.strip() for name in env_value.split(",") if name.strip())


def merge_tools(agent_tools: Iterable[str], step_tools: Iterable[str]) -> list[str]:
    """Union of agent and step tools: ordered, deduplicated, agent order first."""
    return list(dict.fromkeys([*agent_tools, *step_tools]))
