"""Anthropic subscription credentials are bound to the Claude Code binary.

ADR 0017 rule 1: a ``CLAUDE_CODE_OAUTH_TOKEN`` (or a ``claude-code/*`` model
path) may only be exercised through the *unmodified* Claude Code binary. Running
the same subscription token through the OpenHands/litellm loop would violate
Anthropic's terms, so the offline linter (rule ``C12``) and the run path both
reject the combination — and the converse, a ``claude-code`` backend fed by a
non-Claude provider.

The rule is pure (no config or SDK imports) so both consumers share exactly one
implementation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Literal, Optional

__all__ = [
    "CLAUDE_CODE_BACKEND",
    "CLAUDE_CODE_MODEL_PREFIX",
    "DEFAULT_BACKEND",
    "SUBSCRIPTION_TOKEN_ENVS",
    "CONTINUATION_CALLER_ASSOCIATIONS",
    "CONTINUATION_MARKERS",
    "ClaudeCredentialError",
    "ContinuationContext",
    "ContinuationDecision",
    "authorize_bot_continuation",
    "backend_credentials_error",
    "enforce_backend_credentials",
    "is_bot_actor",
    "is_claude_code_model",
    "is_subscription_token",
    "scrub_subscription_tokens",
    "should_skip_bot_continuation",
    "uses_claude_code_credentials",
]

CLAUDE_CODE_BACKEND = "claude-code"
DEFAULT_BACKEND = "openhands"

#: Provider ``api_token_env`` names that carry an Anthropic *subscription*
#: credential rather than a metered API key.
SUBSCRIPTION_TOKEN_ENVS: frozenset[str] = frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})

#: ``model_path`` prefix that routes a model through the Claude Code binary.
CLAUDE_CODE_MODEL_PREFIX = "claude-code/"

#: ``WORKFLOW_STATE.lane`` of a workflow dispatched into the user's own
#: ``<login>/nebuko-personal`` repo (Lane D). Its continuations must run there.
USER_REPO_LANE = "user-repo"

#: Lane recorded once a user-repo workflow is re-baselined (the starter moved it
#: to a non-subscription config). Any value other than ``USER_REPO_LANE`` releases
#: the binding; the explicit name keeps the state self-describing.
SHARED_LANE = "shared"


class ClaudeCredentialError(RuntimeError):
    """A config pairs Claude Code credentials with another backend (ADR 0017).

    Deliberately *not* an ``EngineAgentUnavailable``: that error makes the engine
    fall back to the legacy subprocess seam, which would run the same illegal
    pairing a second time. This one is terminal.
    """


def is_subscription_token(api_token_env: str | None) -> bool:
    """True when ``api_token_env`` names an Anthropic subscription token."""
    return bool(api_token_env) and api_token_env in SUBSCRIPTION_TOKEN_ENVS


def scrub_subscription_tokens(env: MutableMapping[str, str]) -> tuple[str, ...]:
    """Remove every subscription token from a process environment.

    ADR 0017 A3: the token is exported into the job environment of *every*
    comment-triggered run, and a backend whose tools spawn subprocesses (the
    OpenHands ``terminal``) hands the engine's own ``os.environ`` to them. A
    prompt-injected agent on such a backend could therefore read and exfiltrate
    the token — masking covers logs, not exfiltration. Only the Claude Code
    binary needs the credential, so every other backend drops it first.

    Returns:
        The names that were present and removed (for one log line).
    """
    removed: list[str] = []
    for name in sorted(SUBSCRIPTION_TOKEN_ENVS):
        if env.pop(name, None):
            removed.append(name)
    return tuple(removed)


def is_claude_code_model(model_path: str | None) -> bool:
    """True when ``model_path`` selects a Claude Code model alias."""
    return bool(model_path) and model_path.startswith(CLAUDE_CODE_MODEL_PREFIX)


def uses_claude_code_credentials(
    model_path: str | None = None, api_token_env: str | None = None
) -> bool:
    """True when the llm/provider pair is Claude Code-only."""
    return is_subscription_token(api_token_env) or is_claude_code_model(model_path)


def backend_credentials_error(
    backend: str | None,
    model_path: str | None = None,
    api_token_env: str | None = None,
) -> str | None:
    """The ADR 0017 violation for one (backend, model, provider) triple.

    Returns ``None`` when the pairing is legal, otherwise a one-sentence
    explanation naming both sides of the mismatch.
    """
    name = backend or DEFAULT_BACKEND
    claude_credentials = uses_claude_code_credentials(model_path, api_token_env)
    if name == CLAUDE_CODE_BACKEND and not claude_credentials:
        # A metered Anthropic key is a legal Claude Code credential (ADR 0017
        # Lane K), so the fix is always the model path, never the key name.
        return (
            f"backend '{CLAUDE_CODE_BACKEND}' needs a Claude Code model "
            f"(model_path '{CLAUDE_CODE_MODEL_PREFIX}*'); a subscription token "
            f"(api_token_env '{sorted(SUBSCRIPTION_TOKEN_ENVS)[0]}') also "
            f"implies it, and a metered key such as 'ANTHROPIC_API_KEY' is fine "
            f"as long as the model path is '{CLAUDE_CODE_MODEL_PREFIX}*'; got "
            f"model_path '{model_path or ''}' with api_token_env "
            f"'{api_token_env or ''}'"
        )
    if name != CLAUDE_CODE_BACKEND and claude_credentials:
        return (
            f"backend '{name}' must not use Claude Code credentials (model_path "
            f"'{model_path or ''}', api_token_env '{api_token_env or ''}'): an "
            f"Anthropic subscription token may only run through the "
            f"'{CLAUDE_CODE_BACKEND}' backend (ADR 0017)"
        )
    return None


def enforce_backend_credentials(
    backend: str | None,
    model_path: str | None = None,
    api_token_env: str | None = None,
) -> None:
    """Raise :class:`ClaudeCredentialError` on an ADR 0017 violation.

    The run-time twin of the ``C12`` lint rule: a config that bypasses the
    linter still fails here, before the provider is called.
    """
    message = backend_credentials_error(backend, model_path, api_token_env)
    if message is not None:
        raise ClaudeCredentialError(message)


#: Markers a bot-authored continuation comment must carry in its first lines.
#: Matched on the header only: a quoted marker deeper in the body does not
#: count (issue #1361).
CONTINUATION_MARKERS: tuple[str, ...] = ("<!-- workflow-continue -->", "<!-- bot-trigger:")

#: Lines of the trigger comment that are inspected for a continuation marker.
CONTINUATION_HEADER_LINES = 2

#: Associations that may keep a bot continuation alive (the CALLER_AUTH rule).
CONTINUATION_CALLER_ASSOCIATIONS: frozenset[str] = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

_API_KEY_LANE_HINT = (
    " Use the API-key lane instead: a provider API key secret with a "
    "non-claude-code backend in the agent config."
)


def is_bot_actor(login: str | None, actor_type: str | None = None) -> bool:
    """True for a GitHub ``Bot`` account or a ``*[bot]`` login."""
    name = (login or "").strip()
    return (actor_type or "").strip() == "Bot" or name.endswith("[bot]")


@dataclass(frozen=True)
class ContinuationContext:
    """Facts behind a bot-triggered claude-code run (ADR 0017, #1424).

    Attributes:
        trigger_login: Login of the comment author that triggered the run.
        trigger_type: GitHub account type of that author (``Bot`` / ``User``).
        trusted_bots: Bot logins allowed to continue a human-started workflow.
        comment_header: The trigger comment's first lines; only these are
            searched for a continuation marker.
        started_by: ``started_by`` of the previous WORKFLOW_STATE, if any.
        credential_owner: Login bound to the credential in the per-user lane;
            ``None`` in the shared lane, where no owner binding applies.
        lane: ``WORKFLOW_LANE`` of this run; ``None`` when unset (shared lane).
        previous_lane: ``lane`` of the previous WORKFLOW_STATE, if any.
        previous_credential_owner: ``credential_owner`` of the previous
            WORKFLOW_STATE, if any.
        untrusted_only: True when the thread has only state comments from
            untrusted authors (no trusted state). The lane is then assumed, not
            read, and the refusal says so rather than naming a lane violation.
        lane_action: The lane decision the engine made for this comment
            (:class:`LaneDecision` action), empty when none. A decided takeover
            or move-back is authentic, so the binding check accepts it.
    """

    trigger_login: str
    trigger_type: str
    trusted_bots: tuple[str, ...]
    comment_header: str
    started_by: str | None
    credential_owner: str | None = None
    lane: str | None = None
    previous_lane: str | None = None
    previous_credential_owner: str | None = None
    untrusted_only: bool = False
    lane_action: str = ""


#: Lane decisions the engine takes from an authenticated human comment (issue #1479).
DECIDED_LANE_ACTIONS: frozenset[str] = frozenset({"takeover", "move_to_project", "switch_to_personal"})


@dataclass(frozen=True)
class ContinuationDecision:
    """Outcome of :func:`authorize_bot_continuation`.

    ``failed_rule`` names the first rule that refused the run; empty when
    allowed. ``api_key_lane_applies`` is set only where the API-key lane is the
    right answer (untrusted author, or no human-started workflow behind it).
    """

    allowed: bool
    failed_rule: str = ""
    api_key_lane_applies: bool = False
    detail: str = ""

    def refusal_message(self) -> str:
        """The terminal message for a refused run; names the failed rule."""
        hint = _API_KEY_LANE_HINT if self.api_key_lane_applies else ""
        return (
            f"run refused: rule '{self.failed_rule}' "
            f"failed ({self.detail}).{hint}"
        )


def authorize_bot_continuation(
    ctx: ContinuationContext,
    association_of: Callable[[str], str | None],
) -> ContinuationDecision:
    """Decide whether a bot-triggered claude-code run may proceed.

    Allowed only when the author is a trusted bot, the header carries a
    continuation marker, the previous state was started by a non-bot human who
    still holds a CALLER_AUTH association, and (per-user lane) that human is the
    credential owner. ``association_of`` maps a login to its association or
    ``None`` when the lookup fails; a failed lookup refuses.
    """
    if not is_bot_actor(ctx.trigger_login, ctx.trigger_type) or ctx.trigger_login not in ctx.trusted_bots:
        return ContinuationDecision(
            False, "trusted-bot", True, f"author '{ctx.trigger_login}' is not a trusted bot"
        )

    header = "\n".join(ctx.comment_header.splitlines()[:CONTINUATION_HEADER_LINES])
    if not any(marker in header for marker in CONTINUATION_MARKERS):
        return ContinuationDecision(
            False, "continuation-marker", False, "no continuation marker in the comment header"
        )

    started_by = (ctx.started_by or "").strip()
    if not started_by or is_bot_actor(started_by):
        return ContinuationDecision(
            False, "human-started-state", True, "no human-started workflow state behind the comment"
        )

    association = association_of(started_by)
    if association is None or association not in CONTINUATION_CALLER_ASSOCIATIONS:
        return ContinuationDecision(
            False,
            "caller-association",
            False,
            f"'{started_by}' is no longer OWNER/MEMBER/COLLABORATOR (association {association or 'unknown'})",
        )

    if ctx.credential_owner is not None and ctx.credential_owner != started_by:
        return ContinuationDecision(
            False,
            "credential-owner",
            False,
            f"started_by '{started_by}' differs from the credential owner '{ctx.credential_owner}'",
        )

    return ContinuationDecision(True)


def authorize_lane_rebaseline(
    ctx: ContinuationContext,
    subscription_free: bool,
    association_of: Callable[[str], str | None],
) -> ContinuationDecision:
    """Let the human who started a user-repo workflow move it off its lane.

    The escape hatch for an owner whose private repo is unavailable. Only the
    recorded ``started_by`` human, resuming from their own comment, with a
    CALLER_AUTH association still held, and a resolved config that bills no
    subscription may re-baseline. Never a bot trigger, never another human.
    """
    if ctx.previous_lane != USER_REPO_LANE:
        return ContinuationDecision(True)
    login = (ctx.trigger_login or "").strip()
    if not login or is_bot_actor(login, ctx.trigger_type):
        return ContinuationDecision(
            False, "rebaseline-trigger", False, "a bot trigger cannot re-baseline a lane"
        )
    if ctx.untrusted_only:
        return ContinuationDecision(
            False,
            "rebaseline-untrusted",
            False,
            "no trusted starter is on record to re-baseline the lane",
        )
    started_by = (ctx.started_by or "").strip()
    if not started_by or login != started_by:
        return ContinuationDecision(
            False,
            "rebaseline-owner",
            False,
            f"only the workflow starter may re-baseline; '{login}' did not start it",
        )
    if not subscription_free:
        return ContinuationDecision(
            False,
            "rebaseline-config",
            False,
            "re-baselining needs a non-subscription --config",
        )
    association = association_of(login)
    if association is None or association not in CONTINUATION_CALLER_ASSOCIATIONS:
        return ContinuationDecision(
            False,
            "caller-association",
            False,
            f"'{login}' no longer holds OWNER/MEMBER/COLLABORATOR (association {association or 'unknown'})",
        )
    return ContinuationDecision(True)


def authorize_lane_binding(ctx: ContinuationContext) -> ContinuationDecision:
    """Refuse a continuation of a user-repo workflow that leaves its user's lane.

    A workflow started in ``<login>/nebuko-personal`` bills that user's
    subscription for every step. A bot continuation may proceed only in the
    same lane and for the same credential owner; any other lane (the org repo,
    a shared token, an API-key profile) would move the payer silently (ADR 0017).
    Applies to every backend, not only claude-code, because a silent change of
    model is the same violation.
    """
    if ctx.previous_lane != USER_REPO_LANE:
        return ContinuationDecision(True)
    if ctx.lane_action in DECIDED_LANE_ACTIONS:
        return ContinuationDecision(True)
    owner = (ctx.previous_credential_owner or "").strip()
    if ctx.lane == USER_REPO_LANE and owner and ctx.credential_owner == owner:
        return ContinuationDecision(True)
    if ctx.untrusted_only:
        return ContinuationDecision(
            False,
            "lane-binding",
            False,
            "no trusted workflow state was found on this thread: the state comments "
            "were not written by this engine's identity (nebuko[bot]), so the user-repo "
            "lane cannot be verified. This is not a lane violation, and it can follow a "
            "token or identity change. To proceed, resume in the owner's "
            "nebuko-personal repo, or start over with /nebuko run workflow",
        )
    resume_in = f"{owner}/nebuko-personal" if owner else "the user's nebuko-personal repo"
    return ContinuationDecision(
        False,
        "lane-binding",
        False,
        f"the workflow runs in the user-repo lane; this run's lane is "
        f"'{ctx.lane or 'shared'}'. To proceed: resume in {resume_in}; or have the "
        "starter re-baseline the lane by resuming with a non-subscription --config; "
        "or start over with /nebuko run workflow",
    )


def should_skip_bot_continuation(ctx: ContinuationContext) -> bool:
    """True when a bot comment must not start a run on a user-repo thread (issue #1501).

    The shared-lane run would otherwise execute the next deterministic step next
    to the personal job and then refuse its agent step with ``lane-binding``. The
    skip is for the shared lane only: a run already in the user-repo lane is the
    personal job itself, and a human trigger keeps the explicit refusal.
    """
    return (
        ctx.previous_lane == USER_REPO_LANE
        and is_bot_actor(ctx.trigger_login, ctx.trigger_type)
        and ctx.lane != USER_REPO_LANE
        and ctx.lane_action not in DECIDED_LANE_ACTIONS
    )


@dataclass(frozen=True)
class LaneDecision:
    """Outcome of a lane flag on a human comment (issue #1479).

    Attributes:
        action: ``"allow"`` (continue in the current lane), ``"refuse"`` (a
            flagless comment on a personal thread), ``"takeover"`` (another
            person runs on their own credential), ``"move_to_project"`` or
            ``"switch_to_personal"``.
        message: Refusal text when ``action == "refuse"``; empty otherwise.
        notice: Thread notice for an action that changes the lane or owner.
    """

    action: Literal["allow", "refuse", "takeover", "move_to_project", "switch_to_personal"]
    message: str = ""
    notice: Optional[str] = None


def decide_lane(
    previous_lane: Optional[str],
    previous_owner: Optional[str],
    flag: Optional[Literal["personal", "project"]],
    actor: str,
) -> LaneDecision:
    """Stickiness and takeover rules for a human comment (issue #1479).

    A run that started personal stays personal: a flagless comment on its
    thread is refused, whoever wrote it. ``--personal`` by someone else is a
    takeover; ``--project`` moves the run back. A project run given
    ``--personal`` switches. Refusal and notice texts avoid the engine's
    marker literals.
    """
    owner = (previous_owner or "").strip()
    if previous_lane != USER_REPO_LANE:
        if flag == "personal":
            return LaneDecision(
                "switch_to_personal",
                notice=f"lane switched to the personal credential of {actor}",
            )
        return LaneDecision("allow")
    if flag == "project":
        return LaneDecision("move_to_project", notice="lane moved back to the project")
    if flag == "personal":
        if actor == owner:
            return LaneDecision("allow")
        return LaneDecision(
            "takeover",
            notice=f"credential owner changed from {owner or 'unknown'} to {actor}",
        )
    return LaneDecision(
        "refuse",
        message=(
            f"this run is on the personal lane of {owner or 'its credential owner'}, "
            "and the comment has no lane flag. Add --personal to continue on that "
            "credential (or on your own, as a takeover), or --project to move the run "
            "to the project lane."
        ),
    )


def check_personal_secrets(
    config_name: str, required_envs: list[str], env: Mapping[str, str]
) -> Optional[str]:
    """The stop message when a personal config needs a secret the lane lacks.

    A personal run never receives the project's secrets, so only the personal
    environment is consulted. Returns ``None`` when every name is set.
    """
    for name in required_envs:
        if not (env.get(name) or "").strip():
            return (
                f"config {config_name} needs secret {name}, not available in the personal lane"
            )
    return None

