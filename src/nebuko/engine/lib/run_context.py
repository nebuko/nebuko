"""The facts a run knows about its target: the project repo, the epic and the runner repo.

The finalize validators, the epic scripts and the prompts read the same facts, so
they resolve them in one place. Repo precedence matches the scripts:
``--repo``, then ``REPO_NAME``, then ``GITHUB_REPOSITORY``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional


def target_repo_from_env(env: Mapping[str, str]) -> str:
    """The project repo (``owner/repo``), or ``""`` when the env names none."""
    return (env.get("REPO_NAME") or env.get("GITHUB_REPOSITORY") or "").strip()


def target_number_from_env(env: Mapping[str, str]) -> Optional[int]:
    raw = (env.get("TARGET_NUMBER") or "").strip()
    return int(raw) if raw.isdigit() else None


def target_issue_from_env(env: Mapping[str, str]) -> Optional[int]:
    """The issue this run acts on when it is not the triggering one (issue #1606).

    An epic subcall triggered on issue E runs its workflow against a child
    issue N; ``TARGET_ISSUE=N`` makes every adapter read/write and every
    branch/PR-related variable follow N. ``None`` keeps the trigger's issue.
    """
    raw = (env.get("TARGET_ISSUE") or "").strip()
    return int(raw) if raw.isdigit() else None


@dataclass(frozen=True)
class RunContext:
    """The target of one run. ``runner_repo`` is set only on the personal lane."""

    target_repo: str
    target_number: Optional[int]
    runner_repo: Optional[str] = None
    # The issue this run acts on when it is not the trigger's (issue #1606).
    target_issue: Optional[int] = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "RunContext":
        # Imported here: the resolver imports the workflow config, which imports the finalize validators.
        from nebuko.engine.lib.resolve_config.features.resolve_route.agent_config_resolver import (  # noqa: PLC0415
            personal_run_from_env,
        )

        runner = (env.get("GITHUB_REPOSITORY") or "").strip()
        return cls(
            target_repo=target_repo_from_env(env),
            target_number=target_number_from_env(env),
            runner_repo=runner if runner and personal_run_from_env(env) else None,
            target_issue=target_issue_from_env(env),
        )

    def target_ref(self) -> str:
        """``owner/repo#N`` for the issue the run acts on, or the repo alone."""
        number = self.target_issue if self.target_issue is not None else self.target_number
        if number is None:
            return self.target_repo
        return f"{self.target_repo}#{number}"

    def facts_block(self) -> str:
        """The target facts the ``plan`` prompt states, as a bullet list."""
        number = self.target_issue if self.target_issue is not None else self.target_number
        number = number if number is not None else "unknown"
        lines = [
            f"- Target epic issue: `{self.target_ref()}` (the issue this plan is for; epic number {number}).",
            f"- Project repo: `{self.target_repo or 'unknown'}`. It is the repo of every task, and the default `repo` of a task.",
            "- Repo resolution, as the scripts do it: `--repo`, then `REPO_NAME`, then `GITHUB_REPOSITORY`.",
        ]
        if self.runner_repo:
            lines.append(
                f"- The runner repo `{self.runner_repo}` (the personal lane) is never a task repo."
            )
        lines.append(
            "- `epic` and `repo` may be omitted from the `<epicPlan>` JSON; the engine fills them in. "
            f"A given `epic` must be {number}."
        )
        return "\n".join(lines)
