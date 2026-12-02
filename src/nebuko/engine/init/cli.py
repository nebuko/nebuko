"""``nebuko init`` — the command surface (issue #991).

Reached as ``nebuko init`` (dispatched by ``run_loop.py``). Interactive by
default; ``--non-interactive`` takes every answer from flags and
``NEBUKO_SECRET_<NAME>`` environment variables. Exit codes follow the
``lint-config`` contract: ``0`` success, ``1`` failure, ``2`` usage/preflight.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Callable, Sequence

from nebuko.engine.init.claude_code_repo import (
    DEFAULT_PIN_REF,
    USER_REPO_NAME,
    render_to,
    run_claude_code_repo,
    run_update,
)
from nebuko.engine.init.personal_template import MOVING_REF
from nebuko.engine.init.core import SecretTarget
from nebuko.engine.init.ports import (
    InitAnswers,
    PreflightReport,
    SetupError,
    SetupTarget,
    UsageError,
)
from nebuko.engine.init.providers import (
    DEFAULT_PROVIDER_NAME,
    PROVIDER_PROFILES,
    provider_by_name,
)
from nebuko.engine.init.setup import (
    EXIT_ERRORS,
    EXIT_OK,
    EXIT_USAGE,
    PAT_INSTRUCTIONS,
    SECRET_ENV_PREFIX,
    SetupContext,
    build_setup,
    next_steps_message,
    preflight_message,
    run_init,
)
DEFAULT_RUNS_ON = "ubuntu-latest"
DEFAULT_BASE_BRANCH = "main"
SECRET_SCOPE_REPOSITORY = "repository"
SECRET_SCOPE_ORGANIZATION = "organization"
SECRET_EXISTS_MESSAGE = "{name} already setup in {scope} [ skipping, use --force to update value ]"
WORDMARK = """
███╗   ██╗███████╗██████╗ ██╗   ██╗██╗  ██╗ ██████╗
████╗  ██║██╔════╝██╔══██╗██║   ██║██║ ██╔╝██╔═══██╗
██╔██╗ ██║█████╗  ██████╔╝██║   ██║█████╔╝ ██║   ██║
██║╚██╗██║██╔══╝  ██╔══██╗██║   ██║██╔═██╗ ██║   ██║
██║ ╚████║███████╗██████╔╝╚██████╔╝██║  ██╗╚██████╔╝
╚═╝  ╚═══╝╚═════╝╚═════╝  ╚═════╝ ╚═╝  ╚═╝ ╚═════╝
"""
GH_MISSING_MESSAGE = """\
nebuko init: the GitHub CLI (gh) is required but was not found on PATH.
Install it from https://cli.github.com and run `gh auth login`."""
APP_INSTALL_URL = "https://github.com/apps/nebuko/installations/new"
APP_MISSING_MESSAGE = f"""
The Nebuko GitHub App is not installed on the target repository.

Install it first: {APP_INSTALL_URL}
Then re-run this command — or run it with `--pat` to use a fine-grained
Personal Access Token instead of the App.
"""


class InitPrompter:
    """The terminal adapter: text, choice, hidden secret and confirmation."""

    def __init__(
        self,
        input_fn: Callable[[str], str] | None = None,
        secret_fn: Callable[[str], str] | None = None,
    ) -> None:
        self._input = input_fn or input
        self._secret = secret_fn or getpass.getpass

    # @stub-protected
    def ask_text(self, label: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        answer = self._input(f"{label}{suffix}: ").strip()
        return answer or default

    # @stub-protected
    def ask_choice(self, label: str, options: Sequence[str], default: str = "") -> str:
        print(label)
        for index, option in enumerate(options, start=1):
            print(f"  {index}) {option}")
        while True:
            answer = self._input(f"Choice [{default}]: ").strip()
            if not answer and default:
                return default
            if answer in options:
                return answer
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return options[int(answer) - 1]
            print(f"Please answer with a number between 1 and {len(options)}.")

    # @stub-protected
    def ask_secret(self, name: str) -> str:
        return self._secret(f"{name}: ")

    # @stub-protected
    def confirm(self, label: str, default: bool = False) -> bool:
        hint = "Y/n" if default else "y/N"
        answer = self._input(f"{label} [{hint}]: ").strip().lower()
        if not answer:
            return default
        return answer in ("y", "yes")


def _no_input(prompt: str) -> str:
    raise SetupError("no interactive input available (use --non-interactive with flags)")


class NonInteractivePrompter(InitPrompter):
    """No TTY: never confirm an overwrite, and fail loudly on any prompt."""

    def __init__(self) -> None:
        super().__init__(input_fn=_no_input, secret_fn=_no_input)

    def confirm(self, label: str, default: bool = False) -> bool:
        return False


# @stub-protected
def main(argv: Sequence[str] | None = None) -> int:
    """Collect the answers and run the setup flow; return the exit code."""
    raw = list(argv) if argv is not None else sys.argv[1:]
    if raw[:1] == ["claude-code-repo"]:
        return _run_claude_code_repo(raw[1:])
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return _run(args)
    except UsageError as exc:
        print(f"nebuko init: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except SetupError as exc:
        print(f"nebuko init: {exc}", file=sys.stderr)
        return EXIT_ERRORS


def _run_claude_code_repo(argv: Sequence[str]) -> int:
    """``nebuko init claude-code-repo``: the per-user Lane D credential repo (ADR-0017)."""
    parser = argparse.ArgumentParser(
        prog="nebuko init claude-code-repo",
        description=f"Create a private {USER_REPO_NAME} repo with your Claude Code token and workflow.",
    )
    parser.add_argument(
        "--pin-ref",
        dest="pin_ref",
        default=None,
        help=f"nebuko ref whose commit SHA the workflow pins (default: {DEFAULT_PIN_REF}; "
        "with --update, the repo's current pin)",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="re-render the workflow in your existing repo and open a pull request for it",
    )
    parser.add_argument(
        "--pin",
        action="store_true",
        help="with --update: pin the workflow to the current release commit (rewrites latest)",
    )
    parser.add_argument(
        "--render-to",
        dest="render_to",
        metavar="DIR",
        help="write the template files to DIR, with no GitHub calls (publishes the template)",
    )
    parser.add_argument(
        "--render-ref",
        dest="render_ref",
        default=MOVING_REF,
        help=f"with --render-to: a full commit SHA or {MOVING_REF} (default: {MOVING_REF})",
    )
    args = parser.parse_args(list(argv))
    if args.render_to and (args.update or args.pin):
        parser.error("--render-to cannot be combined with --update or --pin")
    if args.pin and not args.update:
        parser.error("--pin requires --update")
    print(WORDMARK)
    if args.render_to:
        code, message = render_to(args.render_to, args.render_ref)
    elif args.update:
        code, message = run_update(args.pin_ref, pin_release=args.pin)
    else:
        code, message = run_claude_code_repo(args.pin_ref or DEFAULT_PIN_REF)
    print(message, file=sys.stderr if code else sys.stdout)
    return code


def _run(args: argparse.Namespace) -> int:
    print(WORDMARK)
    context = build_setup(
        pin_ref=args.pin_ref,
        template_dir=Path(args.template_dir) if args.template_dir else None,
    )
    host = context.host
    if host is None or not host.gh_available():
        # Fail before any prompt: without `gh` nothing else can work.
        print(GH_MISSING_MESSAGE, file=sys.stderr)
        return EXIT_USAGE
    prompter: InitPrompter = NonInteractivePrompter() if args.non_interactive else InitPrompter()
    target = _resolve_target(args, prompter)
    report = host.preflight(target)
    if not report.ok:
        # Check the token before asking for any secret value: the client can
        # refresh the scope and re-run without re-entering the values.
        print(preflight_message(report), file=sys.stderr)
        return EXIT_USAGE
    target = _resolve_secret_scope(args, prompter, target)
    # Org-scope checks run before any secret prompt or write (D3): --force at
    # org scope and an org not matching the repo owner are both hard stops.
    if target.org:
        if args.force:
            raise UsageError(
                "org secrets cannot be force-updated yet (see #1315)"
            )
        if target.org != target.owner:
            raise UsageError(
                f"organization {target.org!r} does not match the repository owner "
                f"{target.owner!r}; org secrets can only be written for the owner's org"
            )
    app_mode = _app_mode(args, context, target)
    if not app_mode and not args.assume_pat:
        # Not a deliberate PAT run: point the client at the App install first.
        print(APP_MISSING_MESSAGE, file=sys.stderr)
        return EXIT_USAGE
    # N38: no fallback — run_init can never receive a non-client.
    client = context.client
    if client is None:
        raise SetupError("no GitHubInitClient wired; build_setup must provide one")
    provider = _resolve_provider(args, prompter)
    answers = InitAnswers(
        target=target,
        provider=provider,
        runs_on=_resolve_runs_on(args, prompter),
        test_command=_resolve_test_command(args, prompter),
        base_branch=_resolve_base_branch(args, prompter),
        pin_ref=args.pin_ref or (context.refs.latest() if context.refs else ""),
        force=args.force,
    )
    pat_mode = bool(args.assume_pat)
    outcome = run_init(
        answers,
        context.source,
        client,
        prompter,
        pat_mode=pat_mode,
        non_interactive=args.non_interactive,
    )
    if outcome.code == EXIT_OK:
        print(next_steps_message(outcome.pr_url, target.slug))
    return outcome.code


def _app_mode(args: argparse.Namespace, context: SetupContext, target: SetupTarget) -> bool:
    """Whether the App is installed; ``--assume-*`` overrides the detection."""
    if args.assume_app:
        return True
    if args.assume_pat:
        return False
    if context.resolver is not None:
        return context.resolver.is_installed()
    if hasattr(context.host, "app_installed"):
        return context.host.app_installed(target)
    return False


def _resolve_target(args: argparse.Namespace, prompter: InitPrompter) -> SetupTarget:
    repo = args.repo
    if not repo:
        if args.non_interactive:
            raise UsageError("--repo is required in non-interactive mode")
        repo = prompter.ask_text("Target repository (owner/name)")
    owner, _, name = repo.partition("/")
    if not owner or not name:
        raise UsageError(f"invalid repository {repo!r}; expected owner/name")
    return SetupTarget(host="github.com", owner=owner, repo=name)


def _resolve_secret_scope(
    args: argparse.Namespace, prompter: InitPrompter, target: SetupTarget
) -> SetupTarget:
    """Where the secrets land: repository level (default) or organization level."""
    if args.org:
        return replace(target, org=args.org)
    if args.non_interactive:
        return target
    scope = prompter.ask_choice(
        "Store the secrets at repository level or organization level?",
        (SECRET_SCOPE_REPOSITORY, SECRET_SCOPE_ORGANIZATION),
        default=SECRET_SCOPE_REPOSITORY,
    )
    if scope != SECRET_SCOPE_ORGANIZATION:
        return target
    return replace(target, org=prompter.ask_text("Organization", target.owner))


def _resolve_provider(args: argparse.Namespace, prompter: InitPrompter):
    if args.provider:
        return provider_by_name(args.provider)
    if args.non_interactive:
        return provider_by_name(DEFAULT_PROVIDER_NAME)
    names = [profile.name for profile in PROVIDER_PROFILES]
    return provider_by_name(prompter.ask_choice("LLM provider", names, default=DEFAULT_PROVIDER_NAME))


def _resolve_test_command(args: argparse.Namespace, prompter: InitPrompter) -> str:
    if args.test_command is not None:
        return args.test_command.strip()
    if args.non_interactive:
        return ""
    answer = prompter.ask_text("Test command (blank for none)").strip()
    if answer:
        print("If the tests need variables that are not passed by default, list them as test_env in .nebuko/nebuko.yaml.")
    return answer


def _resolve_base_branch(args: argparse.Namespace, prompter: InitPrompter) -> str:
    if args.base_branch:
        return args.base_branch.strip()
    if args.non_interactive:
        return DEFAULT_BASE_BRANCH
    return prompter.ask_text("Default branch", DEFAULT_BASE_BRANCH).strip()


def _resolve_runs_on(args: argparse.Namespace, prompter: InitPrompter) -> str:
    if args.runs_on:
        return args.runs_on
    if args.non_interactive:
        return DEFAULT_RUNS_ON
    return prompter.ask_text("Runner labels", DEFAULT_RUNS_ON)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nebuko init",
        description="Prepare a repository (or organization) for Nebuko.",
    )
    parser.add_argument("--repo", help="target repository as owner/name")
    parser.add_argument(
        "--org",
        help="store the secrets at organization level (skips the interactive scope prompt)",
    )
    parser.add_argument(
        "--provider",
        choices=[profile.name for profile in PROVIDER_PROFILES],
        help="LLM provider profile",
    )
    parser.add_argument(
        "--runs-on",
        dest="runs_on",
        help=f"runner labels for the workflow jobs (default: {DEFAULT_RUNS_ON})",
    )
    parser.add_argument(
        "--test-command",
        dest="test_command",
        help="shell command that runs the repo's tests, written to .nebuko/nebuko.yaml (default: none)",
    )
    parser.add_argument(
        "--base-branch",
        dest="base_branch",
        help=f"default branch written to .nebuko/nebuko.yaml (default: {DEFAULT_BASE_BRANCH})",
    )
    parser.add_argument(
        "--pin-ref",
        dest="pin_ref",
        help="release tag the generated workflow pins (default: the latest tag)",
    )
    parser.add_argument(
        "--template-dir",
        dest="template_dir",
        help="read the provider templates from a local checkout instead of HTTPS",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="take every answer from flags and NEBUKO_SECRET_* environment variables",
    )
    parser.add_argument(
        "--assume-app",
        dest="assume_app",
        action="store_true",
        help="treat the Nebuko App as installed without probing GitHub (offline)",
    )
    parser.add_argument(
        "--pat",
        "--assume-pat",
        dest="assume_pat",
        action="store_true",
        help="force PAT mode even when the App is installed (offline)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing files and secrets without asking",
    )
    return parser
