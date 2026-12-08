"""Resolve the epic issue (repo and number) for the epic scripts.

Repo precedence: ``--repo``, then ``REPO_NAME``, then ``GITHUB_REPOSITORY``.
"""

from __future__ import annotations

import argparse
import os


def add_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--epic", type=int, default=None, help="Epic issue number (default: TARGET_NUMBER)")
    parser.add_argument("--repo", default=None, help="owner/repo (default: REPO_NAME, then GITHUB_REPOSITORY)")


def resolve_target(args: argparse.Namespace) -> tuple[str, int]:
    """Return ``(repo, number)``; raises ValueError when either is missing."""
    repo = (args.repo or os.environ.get("REPO_NAME", "") or os.environ.get("GITHUB_REPOSITORY", "")).strip()
    if not repo:
        raise ValueError("no repo: pass --repo or set GITHUB_REPOSITORY")
    number = args.epic
    if number is None:
        raw = os.environ.get("TARGET_NUMBER", "").strip()
        number = int(raw) if raw.isdigit() else None
    if not number:
        raise ValueError("no epic issue: pass --epic or set TARGET_NUMBER")
    return repo, number
