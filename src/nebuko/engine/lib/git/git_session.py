"""Engine-owned git session guard: fail closed on credentials and leftovers.

Two silent failures let a credentials-less run finish green (issue #1089, run
39625740695): git auth lived only in the workflow, so every ``git push`` could
fail while ``gh`` (``GH_TOKEN``) succeeded, and nothing guaranteed that a
session ended with everything committed and pushed.

:class:`GitSessionGuard` closes both, engine-side, so external callers get the
same guarantee without declaring anything:

* :meth:`GitSessionGuard.preflight` runs before the agent phase — it writes the
  repo-local commit identity, then *proves* auth with ``git ls-remote``. The
  caller's own auth (SSH, ``credential.helper``, a checkout extraheader, or an
  external app token) is left untouched: a token is installed only when the
  probe fails on a github.com HTTPS remote.
* :meth:`GitSessionGuard.finalize` runs after the agent phase — it commits and
  pushes anything still pending, then verifies the tree is clean *and* the
  branch is fully pushed. Before pushing it re-proves auth and installs the
  env token when the probe fails, so it never depends on ambient credentials
  surviving the session (issue #1134).

Both entry points never raise: a failure is returned as data, and the engine
turns it into an ``ExitCode.ERROR`` run.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from nebuko.engine.lib.cross_repo.credentials import MAP_ENV, CredentialMap
from nebuko.engine.lib.redaction import (
    is_evidence_path,
    redact_worktree,
    scan_git_range,
)
from nebuko.engine.lib.workflow_state.sub_domains.secret_scan.secret_scan import (
    SecretFinding,
)
from nebuko.engine.paths import secret_scan_enabled

# Plain stdlib logger: ``openhands.sdk.get_logger`` is ``logging.getLogger`` plus
# ``propagate = True`` (the default), and importing it at module top dragged the
# whole SDK (~5s) onto the engine's pre-first-log path (issue #1266).
logger = logging.getLogger(__name__)

#: Commit identity for engine-authored commits (issue #1306).
#:
#: GitHub links a commit to a user profile from the commit's author/committer
#: email alone, so naming the ``nebuko-agent`` user here attributes the engine's
#: git work to a real account while the push keeps using the ``nebuko[bot]``
#: App token. The numeric prefix is the account id (``GET /users/nebuko-agent``).
# @stub-protected
GIT_IDENTITY_NAME: str = "nebuko-agent"
# @stub-protected
GIT_IDENTITY_EMAIL: str = "350013676+nebuko-agent@users.noreply.github.com"


def git_identity_args(env: Optional[Mapping[str, str]] = None) -> list[str]:
    """``git -c`` flags for engine-authored commits, honouring the env override.

    ``NEBUKO_GIT_AUTHOR_NAME`` / ``NEBUKO_GIT_AUTHOR_EMAIL`` (set by the
    workflow, so a deployment can name its own account) win over the
    ``GIT_IDENTITY_*`` constants. ``env`` defaults to ``os.environ``.
    """
    source = os.environ if env is None else env
    name = source.get("NEBUKO_GIT_AUTHOR_NAME") or GIT_IDENTITY_NAME
    email = source.get("NEBUKO_GIT_AUTHOR_EMAIL") or GIT_IDENTITY_EMAIL
    return ["-c", f"user.name={name}", "-c", f"user.email={email}"]

#: Skip reasons a guard cannot act on: no remote or a detached HEAD means
#: there is nothing to publish.
# @stub-protected
BENIGN_SKIPS: tuple[str, ...] = ("no git remote", "detached HEAD")

#: Env vars carrying push credentials, in precedence order.
_TOKEN_ENV_VARS: tuple[str, ...] = ("NEBUKO_GIT_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")


def extraheader_value(token: str) -> str:
    """The ``http.<url>.extraheader`` value for a token (basic ``x-access-token:<token>``).

    Shared with the broker token refresher so both write the same header encoding.
    """
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return f"AUTHORIZATION: basic {encoded}"

#: Patch-only paths (mirrors ``workflow_patch.WORKFLOW_DIR``).
_WORKFLOW_DIR = ".github/workflows/"

#: Epic documents: published to their own epic branch by ``epic.publish_docs``,
#: never committed to the run's branch (mirrors
#: ``ensure_pr.ENGINE_EXCLUDED_PREFIXES``; that module is not imported here
#: because it loads the agent SDK).
_EPICS_DIR = ".nebuko/epics/"

#: Pathspecs that keep the session's own commit and clean-tree check off the
#: paths another publisher owns: workflow files (a patch) and epic documents.
_ENGINE_OWNED_PATHSPECS: tuple[str, ...] = (
    f":(exclude){_WORKFLOW_DIR}",
    f":(exclude){_EPICS_DIR}",
)

_GIT_TIMEOUT_S = 30
_PUSH_TIMEOUT_S = 120
#: Prefixes of the remotes a token extraheader can authenticate.
_TOKEN_HOSTS: tuple[str, ...] = ("https://github.com/",)


_GITHUB_REMOTE = re.compile(r"github\.com[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$")


def _dedent(text: str) -> str:
    """Collapse a multi-line git error into one log-friendly line."""
    return " ".join(text.split())


def _wrong_branch(branch: str, expected_branch: str) -> GuardResult:
    """The failure for a checkout that is not on the scaffolded branch."""
    detached = " (detached HEAD)" if branch in ("", "HEAD") else ""
    return GuardResult(
        ok=False,
        detail=(
            f"the session ended on {branch or '<unknown>'!r}{detached}, "
            f"not on the scaffolded branch {expected_branch!r}"
        ),
    )


@dataclass(frozen=True)
class GuardResult:
    """Outcome of one guard pass.

    ``ok`` is the pass/fail verdict; ``skipped`` marks the benign case where
    there was nothing to guard (``ok`` is then True and ``detail`` explains
    why); ``detail`` is actionable prose — it names the env vars to set or the
    remote to configure, never a token. ``auto_commit`` is the short SHA of the
    commit finalize made for work the agent left uncommitted, empty when none.
    ``secret_findings`` are the credentials the pre-push scan redacted (file,
    line and rule only — never the value, issue #1347).
    """

    ok: bool
    skipped: bool = False
    detail: str = ""
    auto_commit: str = ""
    secret_findings: tuple[SecretFinding, ...] = ()


@dataclass(frozen=True)
class ReattachOutcome:
    """What :meth:`GitSessionGuard._reattach_detached_head` did, and why.

    ``kind`` names the case: ``at_tip`` (HEAD is the branch tip),
    ``behind_local`` (HEAD is the origin tip and the local branch is ahead of
    it; the local branch is checked out unchanged), ``descendant`` (HEAD is
    above the tip; the branch moved to it, keeping its commits), ``unrelated``
    (HEAD is elsewhere; nothing changed) or ``failed`` (the checkout itself
    failed; nothing changed). ``detail`` is the sentence ``finalize`` reports.
    """

    kind: Literal["at_tip", "behind_local", "descendant", "unrelated", "failed"]
    detail: str = ""

    @property
    def problem(self) -> bool:
        return self.kind in ("unrelated", "failed")


class GitSessionGuard:
    """Prove git auth before a session and a clean, pushed tree after it.

    Args:
        repo_root: The real checkout (``GFA_REPO_ROOT`` / the engine's
            ``repo_root``) — the agent host may run under a temporary cwd.
        env: The run's environment, read for the token and the optional
            identity overrides.
        remote: The remote every git command targets.
    """

    # @stub-protected
    def __init__(
        self,
        repo_root: Path,
        env: Mapping[str, str],
        remote: str = "origin",
        secret_scan: bool | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.env = env
        self.remote = remote
        #: Whether the pre-push scan runs (``features.secret_scan`` in
        #: ``.nebuko/nebuko.yaml``, disabled by default). ``None`` resolves it
        #: from this checkout's manifest on first use.
        self._secret_scan = secret_scan
        #: Set when this guard installed the token extraheader itself.
        self._token_installed = False

    @property
    def repo(self) -> str:
        """This checkout, for error details."""
        return str(self.repo_root)

    # ── Entry points ──────────────────────────────────────────────

    # @stub-protected
    def preflight(self) -> GuardResult:
        """Identity, then prove auth; install a token only if the probe fails.

        Returns:
            ``ok=True`` when the remote is reachable (the caller's auth is
            untouched), a benign skip when there is no remote, and
            ``ok=False`` with actionable detail otherwise.
        """
        if not self._is_git_checkout():
            return GuardResult(ok=False, detail=f"{self.repo} is not a git checkout")
        remote_url = self._remote_url()
        if remote_url is None:
            return GuardResult(ok=True, skipped=True, detail="no git remote")
        # A detached HEAD is not skipped: preflight runs before the branch
        # scaffold, which fetches and merges from a pinned-SHA (detached)
        # checkout and needs the identity and auth in place.

        self._configure_identity()

        probe_failure = self._ensure_push_auth()
        if probe_failure is not None:
            return GuardResult(
                ok=False, detail=self._auth_failure_detail(remote_url, probe_failure)
            )
        if self._token_installed:
            return GuardResult(
                ok=True, detail=f"{self.remote} authenticated with a token"
            )
        return GuardResult(ok=True, detail=f"{self.remote} authenticated")

    def check_branch(self, expected_branch: str) -> GuardResult:
        """Prove the checkout is still on the scaffolded branch, before the PR is opened (#1650).

        A HEAD detached at the branch tip is re-attached first, as ``finalize`` does. Any other
        branch, or a HEAD that cannot be re-attached, fails here rather than in ``finalize``.
        """
        if self._remote_url() is None:
            return GuardResult(ok=True, skipped=True, detail="no git remote")
        branch = self._current_branch()
        if branch in ("", "HEAD"):
            reflog = self._reflog_note()
            reattach = self._reattach_detached_head(expected_branch)
            if reattach.problem:
                return GuardResult(ok=False, detail=reattach.detail + reflog)
            branch = self._current_branch()
        if branch != expected_branch:
            return _wrong_branch(branch, expected_branch)
        return GuardResult(ok=True)

    # @stub-protected
    def finalize(
        self, expected_branch: str = "", head_before: str = ""
    ) -> GuardResult:
        """Commit and push any leftovers, then prove the session fully published.

        ``expected_branch`` is the branch the engine scaffolded for the
        session: ending on a detached HEAD or another branch is then a failure,
        not a benign skip (the agent, or a test it ran, moved the checkout and
        its work would never reach the PR). A HEAD detached at the branch tip
        is re-attached first (issue #1351): a read-only check such as
        ``use-session-branch.sh``'s ``git checkout --detach origin/<branch>``
        loses nothing, so failing the run there would punish a legitimate
        verification. A HEAD detached anywhere else still fails.
        ``head_before`` is the HEAD SHA recorded before the agent ran; when it
        is unchanged the success detail says so, so "committed and pushed" can
        be checked against fact.

        Auth is re-proven first and the env token installed when the probe
        fails on a github.com HTTPS remote (issue #1134): finalize never
        depends on ambient credentials surviving the session. On a token host
        a failed probe is fatal; elsewhere the push is still attempted, since
        the probe may lack the caller's own credentials.

        Returns:
            ``ok=True`` when the tree is clean and the branch SHA matches the
            remote's, a benign skip for no remote/detached HEAD, and
            ``ok=False`` with actionable detail otherwise.
        """
        if self._remote_url() is None:
            return GuardResult(ok=True, skipped=True, detail="no git remote")
        branch = self._current_branch()
        reattach: ReattachOutcome | None = None
        reflog = ""
        if expected_branch and branch in ("", "HEAD"):
            reflog = self._reflog_note()
            reattach = self._reattach_detached_head(expected_branch)
            if reattach.problem:
                return GuardResult(ok=False, detail=reattach.detail + reflog)
            branch = self._current_branch()
        if expected_branch and branch != expected_branch:
            return _wrong_branch(branch, expected_branch)
        if branch in ("", "HEAD"):
            return GuardResult(ok=True, skipped=True, detail="detached HEAD")
        if not expected_branch and self._is_base_branch(branch):
            return GuardResult(
                ok=False,
                detail=(
                    f"refusing to push the base branch {branch!r}: the session is "
                    "not on a feature branch"
                ),
            )

        self._configure_identity()

        auth_failure = self._ensure_push_auth()
        if auth_failure is not None:
            remote_url = self._remote_url()
            if remote_url is not None and self._is_token_remote(remote_url):
                return GuardResult(
                    ok=False,
                    detail=self._auth_failure_detail(remote_url, auth_failure),
                )
            logger.warning(
                "git session: could not verify %s auth before the push: %s",
                self.remote,
                auth_failure,
            )

        problems: list[str] = []
        auto_commit = ""
        secret_findings: tuple[SecretFinding, ...] = ()
        try:
            auto_commit = self._commit_all_pending()
        except RuntimeError as exc:
            problems.append(str(exc))
        if self._pending_paths(exclude_engine_owned=True):
            problems.append(
                "the working tree still holds uncommitted changes after the "
                "automatic commit (see `git status`)"
            )
        if not problems:
            if self.secret_scan_enabled():
                secret_findings, scan_problem = self._redact_unpublished(branch)
                if scan_problem:
                    problems.append(scan_problem)
        if not problems:
            push_problem = self._push_branch(branch)
            if push_problem:
                problems.append(push_problem)
            else:
                push_problem = self._is_fully_pushed(branch)
                if push_problem:
                    problems.append(push_problem)
        if problems:
            return GuardResult(
                ok=False,
                detail="; ".join(problems)
                + self._token_hint(),
                auto_commit=auto_commit,
                secret_findings=secret_findings,
            )
        detail = f"{branch} is clean and pushed"
        if reattach is not None:
            detail += f" ({reattach.detail})"
        detail += reflog
        if secret_findings:
            sources = sorted(
                {f.file for f in secret_findings if not is_evidence_path(f.file)}
            )
            detail += (
                f" ({len(secret_findings)} secret(s) redacted from the "
                "unpublished commits)"
            )
            if sources:
                # A redaction in source code is louder than one in a pasted
                # log: the agent wrote it there deliberately (issue #1347).
                detail += " — including source file(s): " + ", ".join(sources)
        if head_before and self.head_sha() == head_before:
            detail += " (no new commit this session)"
        return GuardResult(
            ok=True,
            detail=detail,
            auto_commit=auto_commit,
            secret_findings=secret_findings,
        )

    def secret_scan_enabled(self) -> bool:
        """Whether the pre-push scan is on for this checkout (issue #1347)."""
        if self._secret_scan is None:
            self._secret_scan = secret_scan_enabled(self.repo_root)
        return self._secret_scan

    # @stub-protected
    def _branch_tips(self, branch: str) -> tuple[str, str]:
        """The local and ``origin/<branch>`` tip SHAs, ``""`` when missing."""

        def tip(ref: str) -> str:
            try:
                return self._run_git(["rev-parse", "--verify", "-q", ref]).strip()
            except (RuntimeError, OSError):
                return ""

        return (
            tip(f"refs/heads/{branch}"),
            tip(f"refs/remotes/{self.remote}/{branch}"),
        )

    # @stub-protected
    def _reattach_detached_head(self, branch: str) -> ReattachOutcome:
        """Re-attach a detached HEAD that is at or above the branch tip.

        The tip is the local ``branch`` when it exists, else ``origin/<branch>``.
        HEAD at the tip, or a descendant of it, is re-attached with
        ``checkout -B <branch> <HEAD>``: a descendant's commits are kept, the
        branch simply moves up to them (issue #1351 for the tip; issue #1532 for
        descendants). HEAD at the origin tip while the local branch is ahead is
        re-attached with a plain ``checkout`` (issue #1351), so the local commits
        are not moved back. Any other HEAD is ``unrelated`` and nothing is changed:
        moving the branch there would drop its commits. An ancestry check that
        errors counts as unrelated (``_is_ancestor``), so the step fails safe.
        """
        head = self.head_sha()
        local_tip, origin_tip = self._branch_tips(branch)
        short = head[:12]
        tip = local_tip or origin_tip
        if not head or not tip:
            return ReattachOutcome(
                kind="unrelated",
                detail=(
                    f"detached HEAD at {short or '<unknown>'} cannot be matched to "
                    f"{branch}: the branch exists neither locally nor on "
                    f"{self.remote}; nothing was changed"
                ),
            )
        move = True
        if head == tip:
            kind = "at_tip"
            note = "re-attached from detached HEAD (at branch tip)"
        elif local_tip and head == origin_tip and self._is_ancestor(head, local_tip):
            # The local branch already holds HEAD: a plain checkout, so it is not moved back.
            kind = "behind_local"
            move = False
            note = (
                "re-attached from detached HEAD (at origin tip; the local branch "
                "keeps its unpushed commits)"
            )
        elif self._is_ancestor(tip, head):
            kind = "descendant"
            note = (
                "re-attached from detached HEAD (on a descendant of the tip; "
                f"branch moved to {short})"
            )
        else:
            return ReattachOutcome(
                kind="unrelated",
                detail=(
                    f"detached HEAD at {short} is not at or above the tip of "
                    f"{branch} (unrelated commit); nothing was changed"
                ),
            )
        args = ["checkout", "-B", branch, head] if move else ["checkout", branch]
        try:
            self._run_git(args)
        except (RuntimeError, OSError) as exc:
            return ReattachOutcome(
                kind="failed",
                detail=(
                    f"could not re-attach the detached HEAD to {branch}: "
                    f"{_dedent(str(exc))}"
                ),
            )
        current = self._current_branch()
        if current != branch:
            return ReattachOutcome(
                kind="failed",
                detail=f"checked out {branch} but HEAD is on {current!r}",
            )
        logger.info("git session: %s detached HEAD %s to %s", note, short, branch)
        return ReattachOutcome(kind=kind, detail=note)

    # @stub-protected
    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """Whether ``ancestor`` is reachable from ``descendant``; False on any error."""
        try:
            self._run_git(["merge-base", "--is-ancestor", ancestor, descendant])
        except (RuntimeError, OSError):
            return False
        return True

    def _reflog_note(self) -> str:
        """The last HEAD moves, naming the command behind each, for the detail.

        The 20 entries go to the log; the last 5 go to the detail so a detached
        HEAD's trigger (the checkout that detached it) is on record. Empty when
        the reflog cannot be read.
        """
        try:
            lines = self._run_git(["reflog", "-n", "20", "--date=iso"]).splitlines()
        except (RuntimeError, OSError):
            return ""
        if not lines:
            return ""
        logger.info("git session: HEAD reflog at finalize:\n%s", "\n".join(lines))
        return "; HEAD reflog: " + " | ".join(line.strip() for line in lines[:5])

    def head_sha(self) -> str:
        """The current HEAD SHA, empty when it cannot be read."""
        try:
            return self._run_git(["rev-parse", "HEAD"]).strip()
        except (RuntimeError, OSError):
            return ""

    def pending_paths(self) -> tuple[str, ...]:
        """Uncommitted paths in the checkout, best-effort (issue #1322).

        An uninspectable tree reads as pending, so a caller that uses this to
        decide whether work still needs committing never drops it silently.
        """
        return self._pending_paths()

    # ── Identity and credentials ──────────────────────────────────

    # @stub-protected
    def _configure_identity(self) -> None:
        """Write the repo-local commit identity (``GIT_IDENTITY_*``).

        Repo-local so a bare checkout with no global identity still commits;
        the env overrides keep the two constants the single source of truth.
        Never raises: a failure surfaces at commit time with git's own message.
        """
        name = self.env.get("NEBUKO_GIT_AUTHOR_NAME") or GIT_IDENTITY_NAME
        email = self.env.get("NEBUKO_GIT_AUTHOR_EMAIL") or GIT_IDENTITY_EMAIL
        try:
            self._run_git(["config", "user.name", name])
            self._run_git(["config", "user.email", email])
        except RuntimeError as exc:
            logger.warning("git session: could not write the git identity: %s", exc)

    # @stub-protected
    def _resolve_token(self) -> Optional[str]:
        """The first non-empty push token in the environment, if any."""
        for name in _TOKEN_ENV_VARS:
            value = (self.env.get(name) or "").strip()
            if value:
                return value
        return None

    # @stub-protected
    def _install_credentials(self) -> bool:
        """Install the token as a repo-local ``http`` extraheader.

        Same encoding the workflow uses (basic ``x-access-token:<token>``).
        With a cross-repo credential map installed the header is scoped to this
        repo's URL, so the write token never reaches other github.com paths.
        Returns False when no token is available or the write fails. The token
        is never logged.
        """
        token = self._resolve_token()
        if token is None:
            return False
        scope = "https://github.com/"
        if self._credential_map_present():
            scope = self._github_repo_url()
            if scope is None:
                return False
        try:
            self._run_git(["config", f"http.{scope}.extraheader", extraheader_value(token)])
        except RuntimeError as exc:
            logger.warning("git session: could not install the push token: %s", exc)
            return False
        return True

    def _credential_map_present(self) -> bool:
        """True when the engine installed a non-empty cross-repo credential map."""
        raw = (self.env.get(MAP_ENV) or "").strip()
        cmap = CredentialMap.load(Path(raw)) if raw else None
        return cmap is not None and bool(cmap.credentials)

    def _github_repo_url(self) -> Optional[str]:
        """``https://github.com/<owner>/<repo>`` for the remote, or ``None``."""
        remote_url = self._remote_url()
        match = _GITHUB_REMOTE.search(remote_url or "")
        if match is None:
            return None
        return f"https://github.com/{match.group(1)}/{match.group(2)}"

    # @stub-protected
    def _verify_remote(self) -> Optional[str]:
        """Probe the remote; return the failure detail, or ``None`` on success."""
        try:
            self._run_git(["ls-remote", "--heads", self.remote])
        except RuntimeError as exc:
            return _dedent(str(exc))
        return None

    # @stub-protected
    def _ensure_push_auth(self) -> Optional[str]:
        """Prove push auth, installing the env token when the probe fails.

        Shared by preflight and finalize so neither depends on ambient
        credentials surviving the session (issue #1134). Returns the probe
        failure detail, or ``None`` when the remote authenticates. A token is
        installed only for a github.com HTTPS remote, and only when the probe
        failed — the caller's own auth is left untouched otherwise.
        """
        probe_failure = self._verify_remote()
        if probe_failure is None:
            return None
        remote_url = self._remote_url()
        if remote_url is None or not self._is_token_remote(remote_url):
            return probe_failure
        if not self._install_credentials():
            return probe_failure
        probe_failure = self._verify_remote()
        if probe_failure is not None:
            return probe_failure
        self._token_installed = True
        logger.info("git session: installed the push token for %s", self.remote)
        return None

    # ── Publication ───────────────────────────────────────────────

    # @stub-protected
    def _commit_all_pending(self) -> str:
        """Commit everything git reports once. Returns the short sha, or ``""``.

        ``.gitignore`` still applies, so generated files never ride along, and
        ``.github/workflows/*`` is excluded: the agent token cannot push it
        (the publisher delivers it as a patch, issue #1080). ``.nebuko/epics/``
        is excluded too: epic documents are published to their own epic branch
        and must never reach the run's branch (#1627). An already-clean
        tree returns ``""``. Raises ``RuntimeError`` with actionable prose when
        the commit could not be made (unresolved conflicts, no identity, a
        hook refusal).
        """
        if not self._pending_paths():
            return ""
        unmerged = self._run_git(["ls-files", "--unmerged"])
        if unmerged:
            paths = sorted({line.split("\t", 1)[-1] for line in unmerged.splitlines()})
            raise RuntimeError(
                "unresolved merge conflicts, refusing to commit: " + ", ".join(paths)
            )
        try:
            self._run_git(["add", "-A", "--", ".", *_ENGINE_OWNED_PATHSPECS])
            if not self._run_git(["diff", "--cached", "--name-only"]):
                return ""  # only workflow or epic-doc paths were pending
            self._run_git(
                [
                    # ``--no-verify``: the scaffold's workflow hook targets
                    # agent commits; this one already excludes those paths.
                    "commit",
                    "--no-verify",
                    "-m",
                    "chore: engine: commit changes forgotten by agent (nebuko)\n\n"
                    "The engine commits anything the session left behind so the "
                    "work is not lost (issue #1089).",
                ]
            )
            return self._run_git(["rev-parse", "--short", "HEAD"])
        except RuntimeError as exc:
            raise RuntimeError(
                f"automatic session commit failed: {_dedent(str(exc))}"
            ) from exc

    # @stub-protected
    def _redact_unpublished(
        self, branch: str
    ) -> tuple[tuple[SecretFinding, ...], str]:
        """Scan the unpublished commits and redact any credential (issue #1347).

        Only *unpublished* history may be rewritten: the scan covers
        ``<remote tip>..HEAD``, and a hit resets the branch onto that tip,
        redacts the working tree and recommits as one commit. Published history
        is never touched — the value is already out there and rewriting it
        would break every clone.

        Returns:
            ``(findings, problem)``: the redactions (file/line/rule only) and
            an actionable problem string, empty when the scan is clean or the
            rewrite succeeded.
        """
        base = self._unpublished_base(branch)
        if not base:
            return (), ""
        rev_range = f"{base}..HEAD"
        try:
            findings = scan_git_range(self.repo_root, rev_range)
        except Exception as exc:  # noqa: BLE001 - the scan never crashes the guard
            return (), f"could not scan the unpublished commits: {_dedent(str(exc))}"
        if not findings:
            return (), ""
        message = self._head_message()
        try:
            self._run_git(["reset", "--soft", base])
            redacted = redact_worktree(self.repo_root, {f.file for f in findings})
            if redacted:
                self._run_git(["add", "-A", "--", ".", *_ENGINE_OWNED_PATHSPECS])
            self._run_git(["commit", "--no-verify", "-m", message])
            remaining = scan_git_range(self.repo_root, rev_range)
        except (RuntimeError, OSError) as exc:
            return (
                tuple(f.as_state() for f in findings),
                f"could not redact the unpublished commits: {_dedent(str(exc))}",
            )
        if remaining:
            rules = ", ".join(sorted({f.rule for f in remaining}))
            return (
                tuple(f.as_state() for f in findings),
                f"{len(remaining)} secret(s) still match after redaction ({rules})",
            )
        logger.warning(
            "git session: redacted %d secret(s) from the unpublished commits of %s",
            len(findings),
            branch,
        )
        return tuple(f.as_state() for f in findings), ""

    def _unpublished_base(self, branch: str) -> str:
        """The commit the unpublished range starts at, empty when unknown.

        The remote branch when it exists; otherwise the merge base with the
        remote's default branch, so a brand-new branch still scans everything
        it added. The remote is consulted directly (``ls-remote``) because the
        guard never fetches: a stale or missing remote-tracking ref would
        otherwise hide the range and skip the scan.
        """
        for ref in (
            f"refs/heads/{branch}",
            "refs/heads/main",
            "refs/heads/master",
        ):
            sha = self._ls_remote(ref)
            if not sha:
                continue
            try:
                return self._run_git(["merge-base", sha, "HEAD"]).strip()
            except (RuntimeError, OSError):
                continue
        return ""

    def _ls_remote(self, ref: str) -> str:
        """The remote's SHA for ``ref``, empty when it does not exist."""
        try:
            out = self._run_git(["ls-remote", self.remote, ref])
        except (RuntimeError, OSError):
            return ""
        return out.split()[0] if out.split() else ""

    def _head_message(self) -> str:
        """The current HEAD commit message, so a rewrite keeps it."""
        try:
            return self._run_git(["log", "-1", "--format=%B"]).strip()
        except (RuntimeError, OSError):
            return "chore: engine: redact secrets from unpublished commits"

    # @stub-protected
    def _is_fully_pushed(self, branch: str) -> Optional[str]:
        """True when the remote branch SHA equals local HEAD. Returns a problem.

        Compiled against ``git ls-remote`` rather than the upstream ref, because
        the publication ``push`` never sets one.
        """
        try:
            head = self._run_git(["rev-parse", "HEAD"]).strip()
            out = self._run_git(
                ["ls-remote", self.remote, f"refs/heads/{branch}"]
            )
        except RuntimeError as exc:
            return f"could not verify the push of {branch}: {_dedent(str(exc))}"
        remote_sha = out.split()[0] if out.split() else ""
        if remote_sha != head:
            return (
                f"branch {branch} is not fully pushed: remote "
                f"{remote_sha[:12] or '<missing>'} != local {head[:12]}"
            )
        return None

    # ── Plumbing ─────────────────────────────────────────────────

    # @stub-protected
    def _run_git(self, args: list[str], timeout: int = _GIT_TIMEOUT_S) -> str:
        """Run a git command in ``repo_root``; return stdout, raise on failure."""
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(self.repo_root),
            # Never block on a credentials prompt: fail fast instead (no TTY
            # in CI, so a prompt would hang until the timeout).
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} failed ({result.returncode}): "
                f"{result.stderr.strip()}"
            )
        return result.stdout.strip()

    def _is_git_checkout(self) -> bool:
        try:
            self._run_git(["rev-parse", "--is-inside-work-tree"])
        except (RuntimeError, OSError):
            return False
        return True

    def _remote_url(self) -> Optional[str]:
        """The configured URL of ``self.remote``, or ``None`` when it is absent."""
        try:
            out = self._run_git(["remote", "get-url", self.remote]).strip()
        except (RuntimeError, OSError):
            return None
        return out or None

    def _current_branch(self) -> str:
        try:
            return self._run_git(["rev-parse", "--abbrev-ref", "HEAD"]).strip()
        except (RuntimeError, OSError):
            return ""

    def _pending_paths(self, *, exclude_engine_owned: bool = False) -> tuple[str, ...]:
        args = ["status", "--porcelain"]
        if exclude_engine_owned:
            # Workflow leftovers are the publisher's patch to deliver and epic
            # documents go to their own epic branch, never this guard's
            # commit — they cannot fail the clean-tree check.
            args += ["--", ".", *_ENGINE_OWNED_PATHSPECS]
        try:
            out = self._run_git(args)
        except (RuntimeError, OSError):
            # An uninspectable tree is reported as pending: the caller turns it
            # into a failure instead of reading it as "clean".
            return ("<uninspectable>",)
        return tuple(line for line in out.splitlines() if line.strip())

    def _is_base_branch(self, branch: str) -> bool:
        """Whether ``branch`` is a protected base branch that must never be pushed.

        ``main``/``master`` are always protected; ``NEBUKO_BASE_BRANCH`` in the run's
        environment adds the repo's configured base.
        """
        protected = {"main", "master"}
        configured = (self.env.get("NEBUKO_BASE_BRANCH") or "").strip()
        if configured:
            protected.add(configured)
        return branch in protected

    def _push_branch(self, branch: str) -> str:
        """Push ``HEAD`` to ``refs/heads/<branch>``. Returns a problem or ``""``.

        ``HEAD:refs/heads/<branch>`` needs no upstream, so it works on the first
        push of a fresh branch as well.
        """
        try:
            self._run_git(
                ["push", self.remote, f"HEAD:refs/heads/{branch}"],
                timeout=_PUSH_TIMEOUT_S,
            )
        except RuntimeError as exc:
            return f"could not push {branch}: {_dedent(str(exc))}"
        return ""

    def _is_token_remote(self, remote_url: str) -> bool:
        return remote_url.startswith(_TOKEN_HOSTS)

    def _token_hint(self) -> str:
        if self._resolve_token() is not None:
            return ""
        return (
            " — set NEBUKO_GIT_TOKEN (or GH_TOKEN / GITHUB_TOKEN) with repo write "
            "access"
        )

    def _auth_failure_detail(self, remote_url: str, probe_failure: str) -> str:
        """Actionable prose naming the fix, never the credentials themselves."""
        target = _strip_credentials(remote_url)
        if self._is_token_remote(remote_url):
            what = (
                "no usable push token: set NEBUKO_GIT_TOKEN (preferred), "
                "GH_TOKEN or GITHUB_TOKEN with contents write access"
            )
        else:
            what = f"configure credentials for {target} (ssh key or credential.helper)"
        return f"cannot authenticate to {target} — {what} ({probe_failure})"


def _strip_credentials(remote_url: str) -> str:
    """Drop ``user:token@`` from an HTTPS remote before it reaches a log line."""
    if "://" not in remote_url:
        return remote_url
    scheme, _, rest = remote_url.partition("://")
    if "@" in rest:
        _, _, rest = rest.partition("@")
    return f"{scheme}://{rest}"
