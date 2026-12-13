"""Load agent names feature module.

Derives the invocable-agent roster from the layered agent config so that
``@@`` mention parsing stays in sync with the agents actually registered —
adding an agent to ``agent-config.yaml`` is enough to make it mentionable.

A bare config name is resolved through the run's lane resolver (ADR 0017), not
through ``<cwd>/.nebuko/agents``: a personal run reads the personal checkout and
the shipped defaults only, so a stale project override cannot supply its roster.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...config import CONFIG_DEFAULT_PATH
from ...features.load_config.load_config import load_config

if TYPE_CHECKING:
    from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
        AgentConfigResolver,
    )

logger = logging.getLogger(__name__)

#: Canonical roster used when the agent config cannot be read. It is never the
#: source of truth (the config is) — it only keeps mention parsing from crashing
#: a run when the file is missing or malformed.
DEFAULT_AGENT_NAMES: frozenset[str] = frozenset({
    "architect", "context", "dev", "review", "po",
})

#: ``(resolved config file, layer)`` -> roster. The same file can be reached
#: through different layers (an explicit path and the shipped default), and the
#: layer is part of what the roster reports.
_roster_cache: dict[tuple[str, str], "AgentRoster"] = {}


@dataclass(frozen=True)
class AgentRoster:
    """The agent names a config declares, and where that config came from.

    Attributes:
        names: The declared agent names (``DEFAULT_AGENT_NAMES`` on failure).
        config_file: The config file the roster was read from.
        layer: The layer that provided it: ``"personal"``, ``"project"``,
            ``"shipped"``, ``"explicit"``, or a fallback description.
        searched: Layers consulted, when no layer could supply the roster.
    """

    names: frozenset[str]
    config_file: str
    layer: str
    searched: tuple[str, ...] = ()

    def describe(self) -> str:
        """One clause naming the config file and the layer it was read from."""
        return f"roster from {self.config_file}, layer {self.layer}"


# @stub-protected
def lane_resolver_for_roster() -> "AgentConfigResolver":
    """The agent-config resolver for this run's lane, built as the run builds it.

    Mirrors ``resolve_config._agent_config_selection``: the lane comes from
    ``GITHUB_REPOSITORY``, the caller root from the caller's workspace, and the
    personal layer's files come from the run's frozen snapshot.
    """
    from nebuko.engine.lib.default_paths import checkout_root
    from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
        PERSONAL_CHECKOUT_DIR,
        AgentConfigResolver,
        current_personal_snapshot,
        personal_run_from_env,
    )
    from nebuko.engine.paths import ConfigPathAnchor

    caller_root = ConfigPathAnchor.resolve_caller_root(os.environ)
    personal_root = caller_root / PERSONAL_CHECKOUT_DIR
    personal_lane = personal_run_from_env(os.environ)
    personal_present = personal_lane and (
        current_personal_snapshot() is not None or personal_root.is_dir()
    )
    return AgentConfigResolver.for_run(
        "personal" if personal_lane else "project",
        caller_root,
        personal_root if personal_present else None,
        checkout_root() / "defaults" / "agents",
    )


def _is_path_like(name: str) -> bool:
    return os.path.isabs(name) or "/" in name or os.sep in name


def _resolve_roster_config(path: str) -> tuple[str, str, tuple[str, ...]]:
    """``(config file, layer, searched)`` for the roster's config.

    The default path is the run's config name (``AGENT_CONFIG_PATH`` or
    ``agent-config.yaml``). A bare name goes through the lane resolver; a
    path-like value names a file directly.
    """
    name = path
    if path == CONFIG_DEFAULT_PATH:
        name = (os.environ.get("AGENT_CONFIG_PATH") or CONFIG_DEFAULT_PATH).strip()
        name = name or CONFIG_DEFAULT_PATH
    if path != CONFIG_DEFAULT_PATH or _is_path_like(name):
        from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (
            current_personal_snapshot,
        )

        snapshot = current_personal_snapshot()
        layer = "personal" if snapshot is not None and snapshot.text_for(name) is not None else "explicit"
        return name, layer, ()
    resolved = lane_resolver_for_roster().resolve(name)
    return str(resolved.path), resolved.layer, tuple(resolved.searched)


def _warn_fallback(config_file: str, exc: Exception) -> None:
    """Say that the roster fell back to the canonical names, and why."""
    logger.warning(
        "agent roster unreadable from %s (%s); falling back to DEFAULT_AGENT_NAMES: %s",
        config_file,
        exc,
        ", ".join(sorted(DEFAULT_AGENT_NAMES)),
    )


# @stub-protected
def load_agent_roster(path: str = CONFIG_DEFAULT_PATH) -> AgentRoster:
    """The agent roster, plus the config file and layer it came from.

    Default path is ``$AGENT_CONFIG_PATH`` (falling back to
    ``agent-config.yaml``), resolved through the run's lane resolver. Any
    failure (missing file, unresolvable refs, bad schema) warns and returns
    ``DEFAULT_AGENT_NAMES`` so mention parsing never crashes a run. Result
    cached per resolved config file.
    """
    fallback_name = path
    if path == CONFIG_DEFAULT_PATH:
        fallback_name = os.environ.get("AGENT_CONFIG_PATH") or CONFIG_DEFAULT_PATH

    try:
        config_file, layer, searched = _resolve_roster_config(path)
    except Exception as exc:  # noqa: BLE001 - mention parsing must be non-fatal
        searched = tuple(getattr(exc, "searched", ()))
        layer = f"not found (searched: {', '.join(searched)})" if searched else "unresolved"
        _warn_fallback(fallback_name, exc)
        return AgentRoster(
            names=DEFAULT_AGENT_NAMES, config_file=fallback_name, layer=layer, searched=searched
        )

    cached = _roster_cache.get((config_file, layer))
    if cached is not None:
        return cached

    try:
        # A valid config may declare an explicitly empty ``agents:`` map; an
        # empty roster would turn the derived mention pattern into a bare ``@@``
        # matcher, so fall back to the canonical roster in that case too.
        names = frozenset(load_config(config_file).agents.keys())
        roster = AgentRoster(
            names=names or DEFAULT_AGENT_NAMES,
            config_file=config_file,
            layer=layer,
            searched=searched,
        )
    except Exception as exc:  # noqa: BLE001 - mention parsing must be non-fatal
        _warn_fallback(config_file, exc)
        # Not cached: the failure (a missing or half-written file) may clear up.
        return AgentRoster(
            names=DEFAULT_AGENT_NAMES, config_file=config_file, layer=layer, searched=searched
        )

    _roster_cache[(config_file, layer)] = roster
    return roster


def load_agent_names(path: str = CONFIG_DEFAULT_PATH) -> frozenset[str]:
    """Agent names declared in the layered agent config (config.agents.keys()).

    Default path is ``$AGENT_CONFIG_PATH`` (falling back to ``agent-config.yaml``),
    resolved through the run's lane resolver (ADR 0017). Any failure (missing
    file, unresolvable refs, bad schema) warns and returns
    ``DEFAULT_AGENT_NAMES`` so mention parsing never crashes a run. Result cached.
    """
    return load_agent_roster(path).names
