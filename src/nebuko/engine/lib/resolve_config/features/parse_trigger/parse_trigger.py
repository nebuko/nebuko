"""Trigger parsing feature.

String-parsing helpers that extract command flags and workflow state from the
raw trigger body. The ``@@`` mention regex is derived from the live agent
roster (the layered agent config), falling back to a canonical roster when the
config cannot be read.
"""

import re
import sys
from typing import Optional, Tuple

from nebuko.engine.lib.config import load_agent_names
from nebuko.engine.lib.workflow_state import extract_state_from_body

from ...sub_domains.trigger_commands.trigger_commands import TriggerCommands
from ...sub_domains.workflow_command.workflow_command import (
    WorkflowCommand,
    parse_workflow_command,
)

__all__ = [
    "UNIVERSAL_BOT_MARKER",
    "is_bot_comment",
    "has_universal_bot_marker",
    "is_plain_mention_trigger",
    "extract_plain_mention_agent",
    "extract_mention_agent",
    "extract_machine_trigger",
    "LEGACY_AGENT_NAMES",
    "canonical_agent_name",
    "parse_workflow_command",
    "WorkflowCommand",
    "normalize_resume_input",
    "BARE_RESUME_INPUT",
    "MACHINE_TOKENS",
    "AGENT_ANSWER_MARKER_PREFIX",
    "is_routable_agent_answer",
    "is_machine_comment",
    "extract_debug_flag",
    "extract_history_flag",
    "_parse_trigger_body",
    "build_trigger_commands",
]

#: Tokens that mark a comment as machine-authored. A body carrying any of
#: them is ineligible to carry a gate decision (issue #648), even when its
#: author passes the identity check — defence in depth against a compromised
#: human account echoing agent output.
#:
#: ``AGENT_RUN_CONFIG`` is kept as a stale-echo guard (issue #964): the
#: sentinel is no longer produced or read, but a comment echoing the deleted
#: marker is still machine-authored output and must not carry a gate decision.
MACHINE_TOKENS: tuple[str, ...] = (
    "<!-- bot-workflow-terminal -->",
    "<!-- bot-agent-",
    "<!-- bot-trigger",
    "<!-- bot-summarizer-trigger -->",
    "<!-- bot-answer-continuation -->",
    "AGENT_RUN_CONFIG",
)

#: Universal bot marker prefixed to every CI-posted comment (issue #474).
UNIVERSAL_BOT_MARKER = "<!-- bot-workflow-terminal -->"

#: Marks a comment as a *continuation part* of a multi-part answer (issue
#: #1002). The answer's trigger payload rides on part 1 only; a body carrying
#: this token is inert by construction — it must never route an agent, even if
#: it reaches the engine (the GHA gate rejects it too). Mirrors
#: ``prepare_comment.ANSWER_CONTINUATION_TOKEN``, which stays the single
#: producer-side source of truth; a parity test pins the two literals.
ANSWER_CONTINUATION_MARKER = "<!-- bot-answer-continuation -->"

#: Opening of an agent-answer machine-token comment (``<!-- bot-agent-``).
#: A bot-published agent answer part 1 carries this marker; it is the only
#: bot marker whose presence may allow a comment to re-enter the engine
#: routing (see :func:`is_routable_agent_answer`).
AGENT_ANSWER_MARKER_PREFIX: str = "<!-- bot-agent-"


def is_routable_agent_answer(body: str) -> bool:
    """True when body is part 1 of a bot-published agent answer (routable).

    Loopsafety: continuation parts and AGENT_RUN_CONFIG carriers are never
    routable, even when they also carry the agent-answer marker.

    Args:
        body: Raw comment body text.

    Returns:
        True if the body carries the agent-answer marker and none of the
        inertness tokens (continuation marker, ``AGENT_RUN_CONFIG``).
    """
    return (
        AGENT_ANSWER_MARKER_PREFIX in body
        and ANSWER_CONTINUATION_MARKER not in body
        and "AGENT_RUN_CONFIG" not in body
    )


def is_answer_continuation(trigger_body: str) -> bool:
    """True when the body is a continuation part of a split answer (issue #1002).

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        True if the body carries the continuation stamp.
    """
    return ANSWER_CONTINUATION_MARKER in trigger_body


def has_universal_bot_marker(trigger_body: str) -> bool:
    """Check the first 5 lines for the universal bot marker.

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        True if the universal marker is within the first 5 lines.
    """
    first_lines = "\n".join(trigger_body.split("\n")[:5])
    return UNIVERSAL_BOT_MARKER in first_lines


def is_bot_comment(trigger_body: str) -> bool:
    """Check if trigger body carries a bot marker.

    Primary check: the universal bot marker (<!-- bot-workflow-terminal -->)
    on any of the first 5 lines. Fallback (legacy): the agent marker
    (<!-- bot-agent-...) within the same window, for pre-existing issues
    posted before the universal marker was introduced.

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        True if the body is identifiable as bot-generated.
    """
    first_lines = "\n".join(trigger_body.split("\n")[:5])
    return has_universal_bot_marker(trigger_body) or (
        "<!-- bot-agent-" in first_lines
    )


def is_machine_comment(trigger_body: str) -> bool:
    """Check whether a body carries any machine-token marker.

    Unlike :func:`is_bot_comment` (which only inspects the first lines for the
    universal/agent marker), this scans the whole body for every known
    machine token — the gate-decision path must reject a comment that merely
    *echoes* an agent token anywhere in its text (issue #648).

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        True if any token from :data:`MACHINE_TOKENS` appears in the body.
    """
    return any(token in trigger_body for token in MACHINE_TOKENS)


def is_plain_mention_trigger(trigger_body: str) -> bool:
    """Check if trigger body is a plain CI command trigger.

    A plain trigger consists solely of an @@mention plus optional
    HTML-comment markers (bot marker, ...), with no other prose. This
    identifies CI-posted command triggers (e.g. the "@@architect" sub-issue
    bootstrap) that carry the universal bot marker but must still be routed
    to the mentioned agent — as opposed to agent answer comments, whose
    prose body disqualifies them here.

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        True if the body is a mention plus markers only.

    Shape detection only: deliberately checks the raw body (not
    ``extract_mention_agent``), so CI machine triggers carrying the universal
    bot marker are recognized even though bot bodies never yield a routed
    mention (issue #478). Routing for those bodies still goes through the
    dedicated machine-token / ci_mention branches.
    """
    if extract_plain_mention_agent(trigger_body) is None:
        return False
    without_markers = re.sub(r"<!--.*?-->", " ", trigger_body, flags=re.DOTALL)
    without_mentions = re.sub(_mention_re(), " ", without_markers)
    return not without_mentions.strip()


def extract_plain_mention_agent(trigger_body: str) -> Optional[str]:
    """Extract the last @@mention from a trigger body without bot gating.

    Unlike :func:`extract_mention_agent`, this never refuses on bot markers;
    it is a shape helper used to pin the agent for CI plain-mention triggers
    that the ci_mention routing branch has already validated (issue #478).

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        Last mentioned agent name (canonicalised), or None when no mention is
        present.
    """
    agents = re.findall(_mention_re(), trigger_body)
    if agents:
        return canonical_agent_name(agents[-1].replace("@@", ""))
    return None


#: Deprecated agent names kept resolvable for a transition window (issue #828).
#: ``genius``/``ctx`` were renamed to ``architect``/``context``; the published
#: external reference contract (docs/reference.md) and historical ``@@``
#: mentions may still use the old spellings, so they are accepted and mapped.
LEGACY_AGENT_NAMES: dict[str, str] = {"genius": "architect", "ctx": "context"}


def canonical_agent_name(name: str) -> str:
    """Map a deprecated agent name to its canonical roster name.

    Args:
        name: Agent name as it appeared in the trigger body.

    Returns:
        The canonical name, or ``name`` unchanged when it is not deprecated.
    """
    return LEGACY_AGENT_NAMES.get(name, name)


_mention_re_cache: Optional["re.Pattern[str]"] = None


def _mention_re() -> "re.Pattern[str]":
    """Compiled ``@@`` mention regex built from the live agent roster (cached).

    Names are ordered longest-first so a longer name is matched before any of
    its prefixes (no prefix shadowing). The non-capturing group keeps
    ``re.findall`` returning the whole ``@@name`` token, exactly as the
    previous hard-coded pattern did. Deprecated names (issue #828) are matched
    too so historical mentions keep routing.
    """
    global _mention_re_cache
    if _mention_re_cache is None:
        names = sorted(
            set(load_agent_names()) | set(LEGACY_AGENT_NAMES),
            key=len,
            reverse=True,
        )
        alternatives = "|".join(re.escape(name) for name in names)
        _mention_re_cache = re.compile(rf"@@(?:{alternatives})(?![A-Za-z0-9_-])")
    return _mention_re_cache


def extract_mention_agent(trigger_body: str) -> Optional[str]:
    """Extract the last @@mention agent name from a *human* trigger body.

    Bot comments (``<!-- bot-agent-... -->`` marker) NEVER yield a mention:
    agents communicate via the typed ``call_agent`` tool call, and a stray
    ``@@`` in bot prose must not re-route execution (issue #478).
    Ignored mentions are logged to stderr for diagnosability.

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        Agent name string or None.
    """
    if is_bot_comment(trigger_body):
        ignored = re.findall(_mention_re(), trigger_body)
        if ignored:
            print(
                f"Warning: ignoring @@mention(s) {ignored} in bot comment "
                f"(bots must use function_call; issue #478)",
                file=sys.stderr,
            )
        return None
    agents = re.findall(_mention_re(), trigger_body)
    if agents:
        return canonical_agent_name(agents[-1].replace("@@", ""))
    return None


# Machine trigger token posted by the CI pipeline itself (issue #478).
# This replaces the legacy machine-posted "@@architect" comments now that
# @@mentions are blocked for bot-triggered runs.
_GENERIC_TRIGGER_RE = re.compile(r"<!--\s*bot-trigger:\s*([a-z][a-z-]*)\s*-->")


def extract_machine_trigger(trigger_body: str) -> Optional[str]:
    """Extract a CI-posted machine trigger token from the trigger body.

    Recognized token:
      - ``<!-- bot-trigger: agent -->`` → "agent"

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        Agent name string, or None when no machine token is present.
    """
    match = _GENERIC_TRIGGER_RE.search(trigger_body)
    if match:
        return canonical_agent_name(match.group(1))
    return None


#: Sentinel value for a bare `/nebuko resume` (no feedback text). It keeps the
#: resume's feedback channel distinguishable from "no resume at all" so a
#: bare resume still carries human input forward. It no longer has any
#: gate-authorization meaning (issue #648): a human_gate hold is released only
#: by an engine-owned GateDecision from `/nebuko approve gate` /
#: `/nebuko reject gate`.
BARE_RESUME_INPUT = "__resumed__"


def normalize_resume_input(resume_text: Optional[str]) -> str:
    """Map raw /nebuko resume text to the HUMAN_RESUME_INPUT value.

    A bare resume (None or blank text) yields the BARE_RESUME_INPUT sentinel;
    otherwise the stripped human text is returned unchanged.

    Args:
        resume_text: Raw resume feedback (may be None when the trigger
            is not a resume command).

    Returns:
        Human feedback text, or the sentinel for a bare resume.
    """
    if resume_text is None:
        return ""
    text = resume_text.strip()
    return text if text else BARE_RESUME_INPUT


def extract_debug_flag(trigger_body: str) -> bool:
    """Extract DEBUG=true flag from trigger body.

    Looks for 'DEBUG=true' (case-insensitive) anywhere in the comment body,
    including as part of /nebuko commands like '/nebuko default DEBUG=true'.

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        True if DEBUG=true is found, False otherwise.
    """
    return bool(re.search(r"DEBUG\s*=\s*true", trigger_body, re.IGNORECASE))


# ── Helper methods for resolve_config ──────────────────────────────────────



def extract_history_flag(trigger_body: str) -> Optional[str]:
    """The ``--history last|full`` flag of an ``@@agent`` mention (#1577).

    The ``@@`` shortcut is free text, not the slash grammar, so the flag is
    matched anywhere in the body. The slash form of the same flag for
    ``/nebuko run agent`` is parsed from ``WorkflowCommand.params`` instead.

    Returns:
        ``"last"``, ``"full"``, or ``None`` when the flag is absent or carries
        any other value.
    """
    match = re.search(r"--history\s+(\S+)", trigger_body)
    if match is None:
        return None
    value = match.group(1).strip().lower()
    return value if value in ("last", "full") else None


def _parse_trigger_body(trigger_body: str) -> tuple:
    """Extract workflow state and its turn outcome from the trigger body.

    Args:
        trigger_body: Raw trigger body text.

    Returns:
        Tuple of (prev_state, turn_outcome).
    """
    prev_state = extract_state_from_body(trigger_body)
    turn_outcome = prev_state.turn_outcome if prev_state else None
    return (prev_state, turn_outcome)


def build_trigger_commands(body: str) -> TriggerCommands:
    """Bundle all command flags extracted from a trigger body.

    Convenience wrapper returning a single typed value object instead of
    calling each extractor separately.

    Args:
        body: Raw trigger body text.

    Returns:
        TriggerCommands with all extracted fields.
    """
    return TriggerCommands(
        is_bot=is_bot_comment(body),
        mention_agent=extract_mention_agent(body),
        workflow_command=parse_workflow_command(body),
        debug=extract_debug_flag(body),
        history=extract_history_flag(body),
    )

