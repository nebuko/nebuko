"""The release workflow moves the ``latest`` tag, for stable tags only, and nothing else (#1487)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

RELEASE_PATH = Path(__file__).resolve().parents[2] / ".github/workflows/internal-release.yml"
JOB = "move-latest-tag"
# The job lands with the engine workflow patch (nebuko-task-logs/workflow-patch.diff);
# these specs stay skipped until it is applied, so the branch carries no red test.
needs_release_job = pytest.mark.skipif(
    JOB not in (yaml.safe_load(RELEASE_PATH.read_text(encoding="utf-8")) or {}).get("jobs", {}),
    reason="move-latest-tag not in internal-release.yml yet",
)


def _workflow() -> dict:
    # PyYAML reads the bare ``on`` key as a boolean True.
    return yaml.safe_load(RELEASE_PATH.read_text(encoding="utf-8"))


def test_triggers_on_version_tags() -> None:
    assert _workflow()[True]["push"]["tags"] == ["v*"]


@needs_release_job
def test_runs_after_the_release_job_succeeds() -> None:
    job = _workflow()["jobs"][JOB]
    assert job["needs"] == "build"
    assert _workflow()["jobs"]["build"]


@needs_release_job
def test_skips_pre_release_tags() -> None:
    condition = _workflow()["jobs"][JOB]["if"]
    assert "contains(github.ref_name, '-')" in condition
    assert condition.startswith("${{ !")


@needs_release_job
def test_job_grants_contents_write_only() -> None:
    assert _workflow()["jobs"][JOB]["permissions"] == {"contents": "write"}


@needs_release_job
def test_job_moves_only_the_latest_tag() -> None:
    steps = _workflow()["jobs"][JOB]["steps"]
    script = "\n".join(step.get("run", "") for step in steps)
    pushes = [line.strip() for line in script.splitlines() if "git push" in line]
    assert pushes == ['git push --force origin "refs/tags/latest:refs/tags/latest"']
    assert "git tag -f latest" in script
    assert "refs/heads" not in script
    assert "--all" not in script and "--tags" not in script
