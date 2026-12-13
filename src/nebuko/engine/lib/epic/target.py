"""Resolve the epic issue (repo and number) for the epic scripts.

Repo precedence: ``--repo``, then ``REPO_NAME``, then ``GITHUB_REPOSITORY``.
"""

from __future__ import annotations

import argparse
import os
from typing import NamedTuple

from nebuko.engine.lib.run_context import target_number_from_env, target_repo_from_env


class EpicRef(NamedTuple):
    repo: str
    number: int

    def __str__(self) -> str:
        return f"{self.repo}#{self.number}"


def add_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--epic", type=int, default=None, help="Epic issue number (default: TARGET_NUMBER)")
    parser.add_argument("--repo", default=None, help="owner/repo (default: REPO_NAME, then GITHUB_REPOSITORY)")


def resolve_target(args: argparse.Namespace) -> tuple[str, int]:
    """Return ``(repo, number)``; raises ValueError when either is missing."""
    repo = (args.repo or target_repo_from_env(os.environ)).strip()
    if not repo:
        raise ValueError("no repo: pass --repo or set GITHUB_REPOSITORY")
    number = args.epic
    if number is None:
        number = target_number_from_env(os.environ)
    if not number:
        raise ValueError("no epic issue: pass --epic or set TARGET_NUMBER")
    return repo, number
