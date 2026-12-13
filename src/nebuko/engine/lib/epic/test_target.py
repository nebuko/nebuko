import argparse

import pytest

from nebuko.engine.lib.epic.target import add_target_args, resolve_target


def _args(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    add_target_args(parser)
    return parser.parse_args(list(argv))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("REPO_NAME", "GITHUB_REPOSITORY", "TARGET_NUMBER"):
        monkeypatch.delenv(name, raising=False)


def test_repo_name_takes_precedence_over_github_repository(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "login/nebuko-personal")
    monkeypatch.setenv("REPO_NAME", "org/repo")
    assert resolve_target(_args("--epic", "7")) == ("org/repo", 7)


def test_repo_flag_takes_precedence_over_env(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "login/nebuko-personal")
    monkeypatch.setenv("REPO_NAME", "org/repo")
    assert resolve_target(_args("--repo", "flag/repo", "--epic", "7")) == ("flag/repo", 7)


def test_github_repository_is_the_fallback(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "login/nebuko-personal")
    assert resolve_target(_args("--epic", "7")) == ("login/nebuko-personal", 7)


def test_number_comes_from_target_number(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "login/nebuko-personal")
    monkeypatch.setenv("TARGET_NUMBER", "12")
    assert resolve_target(_args()) == ("login/nebuko-personal", 12)


def test_missing_repo_raises(monkeypatch):
    with pytest.raises(ValueError, match="no repo"):
        resolve_target(_args("--epic", "7"))
