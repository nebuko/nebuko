"""Repo-wide pytest configuration (applies to both ``testpaths``).

``tests/conftest.py`` only covers ``tests/``; the co-located unit tests under
``src/nebuko/engine/lib`` need the same isolation, so the fixture lives here.
"""

from __future__ import annotations

import os

import pytest

from nebuko.engine.lib.resolve_workflow import STEP_PROMPT_DIR_ENV


#: Variables that identify the live run a test process may be started from (a
#: nebuko ``run_tests`` step inherits the runner's environment). The engine reads
#: them as facts about the current run: ``GITHUB_REPOSITORY`` ending in
#: ``/nebuko-personal`` makes every ``resolve_config`` call a personal-lane run
#: that needs a ``.nebuko-personal`` checkout, so a personal-lane ``run_tests``
#: on this repo failed ~200 tests that pass in CI. Tests that need one set it.
_LIVE_RUN_ENV = (
    "GITHUB_REPOSITORY",
    "GITHUB_REPOSITORY_OWNER",
    "GITHUB_EVENT_NAME",
    "GITHUB_EVENT_PATH",
    "GITHUB_ACTOR",
    "REPO_NAME",
    "TARGET_NUMBER",
    "PROMPT_BODY",
    "BOT_MARKER",
    "ENGINE_ADAPTER",
    "AGENT_CONFIG_PATH",
    "TRIGGER_AUTHOR_LOGIN",
    "TRIGGER_AUTHOR_TYPE",
    "TRIGGER_AUTHOR_ASSOCIATION",
    "TRIGGER_COMMENT_ID",
    # Set in-process by the single-job driver (step_driver.py) so the posted
    # comments carry no continue token; inherited, it fails ~26 marker tests.
    "WORKFLOW_NO_CONTINUE",
    # Set in-process by the epic/single-job loop (loop_step.py) and read by the
    # artifact stager; inherited, it switches timings.json to the per-step list.
    "WORKFLOW_LOOP_STEP",
    # Run-limit overrides: inherited from a live run they change the driver budgets.
    "WORKFLOW_WALL_CLOCK_S",
    "WORKFLOW_MAX_STEPS",
)


@pytest.fixture(autouse=True)
def _tests_do_not_inherit_the_live_run(monkeypatch):
    """Run every test as if no nebuko or Actions run were around it.

    Covers ``_LIVE_RUN_ENV`` and every ``NEBUKO_*`` variable (the step prompt
    directory is set again by the fixture below).
    """
    for name in list(os.environ):
        if name in _LIVE_RUN_ENV or name.startswith("NEBUKO_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _step_prompt_file_is_private_to_each_test(_tests_do_not_inherit_the_live_run, tmp_path, monkeypatch):
    """Give every test its own step prompt directory.

    The resolver writes the step prompt to one fixed path (``/tmp/step_prompt.md``)
    and removes it when a step has no prompt. With ``pytest -n`` two workers
    resolving workflows at once raced on that file: one saw it vanish between
    its ``exists`` and ``remove`` (``FileNotFoundError``) or read another
    test's prompt. A per-test directory makes the tests independent of the
    worker they land on and of any file a previous run left in ``/tmp``.
    """
    monkeypatch.setenv(STEP_PROMPT_DIR_ENV, str(tmp_path))
