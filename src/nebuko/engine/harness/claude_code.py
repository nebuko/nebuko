"""Claude Code harness — the official SDK behind the port (issue #1368).

``claude-agent-sdk`` drives the plain ``claude`` binary in headless mode and can
host an **in-process** MCP server, which is what lets ``finalize`` (and the other
engine tools) reach Claude Code with a schema and without a sidecar.

The SDK's client is async; :class:`ClaudeCodeSession` bridges it to the
synchronous :class:`~nebuko.engine.harness.base.HarnessSession` protocol with a
daemon thread, a private event loop and a queue.
"""

from __future__ import annotations

import asyncio
import json
import contextlib
import dataclasses
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Optional

from nebuko.engine.finalize import OutputContract
from nebuko.engine.ledger import LEDGER_RETRY_PROMPT
from nebuko.engine.lib.run_context import RunContext

from .base import (
    BuiltAgent,
    ClosingResult,
    HarnessCapabilities,
    HarnessEvent,
    build_closing_prompt,
    drive_turn,
)
from .engine_tools import MCP_SERVER_NAME, TOOL_PREFIX, EngineToolServer, FinalizeSink
from .mcp import resolve_mcp_env

__all__ = [
    "ClaudeCodeClosingChannel",
    "ClaudeCodeConversation",
    "ClaudeCodeHarness",
    "ClaudeCodeSession",
]

log = logging.getLogger(__name__)

#: The only tool the closing turn may call.
FINALIZE_TOOL = f"{TOOL_PREFIX}finalize"
#: The SDK's structured-output tool; advertised only on a client that sets ``output_format``.
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"
#: Appended to the closing prompt when the closing turn also fills the output schema.
STRUCTURED_CLOSING_NOTE = (
    "Also fill the StructuredOutput tool with the same sections. Call finalize first: "
    "StructuredOutput ends the turn, so it must come last."
)

#: Engine tool name -> the Claude Code built-in that serves the same role.
#: A name missing here (``think``, ``finish``) has no Claude Code equivalent and
#: is served by the engine MCP server only when it is an engine tool.
BUILTIN_TOOLS: dict[str, str] = {
    "terminal": "Bash",
    "read": "Read",
    "edit": "Edit",
    "write": "Write",
    "file_editor": "Edit",
    "task_tracker": "TodoWrite",
}

#: Engine tools the in-process MCP server exposes.
ENGINE_TOOL_NAMES = frozenset(
    {
        "finalize",
        "terminal_batch",
        "complexity_review",
        "fetch_comment_bodies",
        "report_scaffold_branch",
    }
)

CLOSING_PROMPT = build_closing_prompt(finalize_tool=FINALIZE_TOOL)


class _ToolPolicy:
    """The session's current tool allow-list, shared with the SDK hook."""

    def __init__(self, structured_ready: Callable[[], bool] | None = None) -> None:
        self._allow: frozenset[str] | None = None
        self._lock = threading.Lock()
        # StructuredOutput ends the turn, so it is allowed only after the closing
        # turn has called finalize, and never on a work turn (``allow is None``).
        self._structured_ready = structured_ready or (lambda: False)

    def set(self, allow: frozenset[str] | None) -> None:
        with self._lock:
            self._allow = allow

    def permits(self, tool_name: str) -> bool:
        with self._lock:
            allow = self._allow
        if tool_name == STRUCTURED_OUTPUT_TOOL:
            return allow is not None and tool_name in allow and self._structured_ready()
        return allow is None or tool_name in allow


class ClaudeCodeSession:
    """A live ``ClaudeSDKClient`` behind the :class:`HarnessSession` protocol."""

    def __init__(
        self, options: Any, sink: FinalizeSink, policy: "_ToolPolicy | None" = None
    ) -> None:
        self.options = options
        self.sink = sink
        self.policy = policy or _ToolPolicy()
        self._client: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._callbacks: list[Callable[[HarnessEvent], None]] = []
        # Wall-clock window of the run's SDK queries (ISO-8601, UTC).
        self.started_at: str | None = None
        self.finished_at: str | None = None
        # Set by each turn's ResultMessage: the resume target and the closing output.
        self.session_id: str | None = None
        self.structured_output: Any = None
        self.structured_failure: str | None = None

    def open_structured_closing(self, output_format: dict[str, Any]) -> None:
        """Resume this session in a fresh client whose turns carry ``output_format``.

        ``output_format`` is a client-level option, so a live client cannot turn it on
        for the closing turn alone: it would also constrain every work turn before it.
        """
        if not self.session_id:
            raise RuntimeError("no Claude Code session id to resume")
        if self._client is not None:
            with contextlib.suppress(Exception):
                self._submit(self._client.disconnect(), timeout=30.0)
        self._client = None
        self.options = dataclasses.replace(
            self.options, resume=self.session_id, output_format=output_format
        )

    # ── HarnessSession ───────────────────────────────────────────
    def send_message(self, text: str) -> None:
        self._ensure_client()
        self._submit(self._client.query(text))

    def run(self, timeout_s: float | None = None) -> None:
        self._ensure_client()
        self.started_at = self.started_at or _utc_now()
        try:
            self._submit(self._receive(), timeout=timeout_s)
        except TimeoutError:
            log.warning("[phase:agent] claude turn exceeded its budget - interrupting")
            self.interrupt()
            raise
        finally:
            self.finished_at = _utc_now()

    def interrupt(self) -> None:
        """Stop the in-flight turn, keeping the session usable for a wind-down."""
        if self._client is None:
            return
        with contextlib.suppress(Exception):
            self._submit(self._client.interrupt(), timeout=30.0)

    def close(self) -> None:
        client, loop = self._client, self._loop
        if client is None or loop is None:
            return
        try:
            self._submit(client.disconnect(), timeout=30.0)
        except Exception as exc:  # noqa: BLE001 - close must never raise
            log.warning("[phase:agent] claude session close failed: %s", exc)
        loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(10.0)
        self._client = None

    def on_event(self, callback: Callable[[HarnessEvent], None]) -> None:
        self._callbacks.append(callback)

    def set_tool_policy(self, allow: frozenset[str] | None) -> None:
        """Restrict the tools this session may call (``None`` = all)."""
        self.policy.set(allow)

    # ── the run path's soft-timeout contract ─────────────────────
    # ``run_agent`` interrupts rather than closes on a soft timeout so the
    # wind-down turn still has a live session.

    def permits(self, tool_name: str) -> bool:
        """True when ``tool_name`` is allowed by the current policy."""
        return self.policy.permits(tool_name)

    # ── async bridge ─────────────────────────────────────────────
    def _ensure_client(self) -> None:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=self._loop.run_forever, daemon=True, name="claude-sdk-loop"
            )
            self._thread.start()
        if self._client is not None:
            return
        from claude_agent_sdk import ClaudeSDKClient  # noqa: PLC0415

        self._client = ClaudeSDKClient(self.options)
        self._submit(self._client.connect())

    def _submit(self, coro: Any, timeout: float | None = None) -> Any:
        """Run ``coro`` on the private loop and wait for its result."""
        assert self._loop is not None
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout)

    async def _receive(self) -> None:
        """Consume one turn's messages, emitting normalised events."""
        from claude_agent_sdk import ResultMessage  # noqa: PLC0415

        auth_refused = False
        async for message in self._client.receive_response():
            auth_refused = auth_refused or _is_auth_error(message)
            if isinstance(message, ResultMessage):
                self.session_id = getattr(message, "session_id", None) or self.session_id
                self.structured_output = getattr(message, "structured_output", None)
                self.structured_failure = _structured_failure(message)
            for event in _events_of(message):
                self._emit(event)
        if auth_refused:
            # Lazy: the runtime-only failure module is not needed to import this one.
            from nebuko.engine.lib.agent_script.features.run_agent.run_failure import (  # noqa: PLC0415
                HarnessAuthError,
            )

            raise HarnessAuthError()

    def _emit(self, event: HarnessEvent) -> None:
        for callback in self._callbacks:
            callback(event)


#: Lower-cased fragments of a claude-code error result that mean the credential
#: was refused (issue #1434). Matched only on ``is_error`` results.
_AUTH_REFUSAL_MARKERS = (
    "api error: 401",
    "failed to authenticate",
    "oauth access token",
    "invalid x-api-key",
)


def _is_auth_error(message: Any) -> bool:
    """True when ``message`` is an error result refusing the credential."""
    if not getattr(message, "is_error", False):
        return False
    text = str(getattr(message, "result", "") or "").lower()
    return any(marker in text for marker in _AUTH_REFUSAL_MARKERS)


def _structured_failure(message: Any) -> str | None:
    """Why a turn's structured output cannot be used, or ``None`` when it can."""
    if getattr(message, "is_error", False):
        return "is_error"
    if getattr(message, "subtype", None) == "error_max_structured_output_retries":
        return "error_max_structured_output_retries"
    if getattr(message, "structured_output", None) is None:
        return "missing structured_output"
    return None


def _events_of(message: Any) -> list[HarnessEvent]:
    """Normalise one SDK message into zero or more :class:`HarnessEvent`s."""
    from claude_agent_sdk import (  # noqa: PLC0415
        AssistantMessage,
        ResultMessage,
        TextBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    events: list[HarnessEvent] = []
    if isinstance(message, AssistantMessage):
        model = message.model or ""
        for block in message.content or []:
            if isinstance(block, TextBlock):
                events.append(
                    HarnessEvent(kind="commentary", text=block.text, data={"model": model})
                )
            elif isinstance(block, ToolUseBlock):
                events.append(
                    HarnessEvent(
                        kind="action",
                        text=block.name,
                        data={"input": block.input, "model": model, "tool_use_id": block.id},
                    )
                )
    elif isinstance(message, UserMessage):
        # Tool results arrive on the user side of the stream, not the assistant's.
        content = message.content if isinstance(message.content, list) else []
        for block in content:
            if isinstance(block, ToolResultBlock):
                events.append(
                    HarnessEvent(
                        kind="observation",
                        text=_block_text(block.content),
                        data={
                            "is_error": bool(block.is_error),
                            "tool_use_id": block.tool_use_id,
                        },
                    )
                )
    elif isinstance(message, ResultMessage):
        events.append(
            HarnessEvent(
                kind="error" if message.is_error else "result",
                text=message.result or "",
                data={
                    "session_id": getattr(message, "session_id", ""),
                    "usage": message.usage or {},
                    "total_cost_usd": message.total_cost_usd or 0.0,
                    "model_usage": message.model_usage or {},
                    "subtype": getattr(message, "subtype", ""),
                    "structured_output": getattr(message, "structured_output", None),
                    "duration_api_ms": message.duration_api_ms or 0,
                },
            )
        )
    return events


class ClaudeCodeClosingChannel:
    """Elicit the closing result from the in-process ``finalize`` tool.

    With ``structured_output`` the closing turn also fills the contract's JSON schema
    through the SDK's ``output_format``; ``finalize`` still routes the turn, and any
    structured failure falls back to the prose markers.
    """

    def __init__(self, *, structured_output: bool = False) -> None:
        self.structured_output = structured_output

    def elicit(
        self, session: Any, contract: OutputContract | None
    ) -> ClosingResult:
        sink: FinalizeSink = session.sink
        prompt = CLOSING_PROMPT.format(
            sections=contract.prompt_block() if contract is not None else ""
        )
        schema = self._schema(contract)
        if schema is not None:
            prompt = f"{prompt}\n\n{STRUCTURED_CLOSING_NOTE}"
            try:
                session.open_structured_closing({"type": "json_schema", "schema": schema})
            except Exception as error:  # noqa: BLE001 - the prose markers still answer
                log.warning(
                    "[phase:agent] claude structured closing unavailable (%s); using prose markers",
                    error,
                )
                schema = None
        # The closing report is gated with the run's target, as the OpenHands path gates it (#1559).
        # With a structured payload the prose report only routes the turn: a marker failure
        # there must not drop the outcome, and _structured_report validates the payload.
        sink.contract = contract if schema is None else None
        sink.ctx = RunContext.from_env(os.environ)
        allow = (
            frozenset({FINALIZE_TOOL, STRUCTURED_OUTPUT_TOOL})
            if schema is not None
            else frozenset({FINALIZE_TOOL})
        )
        result = ClosingResult()
        # One retry for a ledger-less report, then a visible notice (ADR-0016, #1313).
        for attempt in (1, 2):
            sink.reset()
            sink.require_report = True
            session.set_tool_policy(allow)
            try:
                drive_turn(session, prompt)
            except Exception as error:  # noqa: BLE001 - degrade, never abort
                log.warning("[phase:agent] claude finalize turn failed: %s", error)
                return ClosingResult()
            finally:
                session.set_tool_policy(None)
                sink.require_report = False
            recorded = sink.result()
            structured = (
                self._structured_report(session, contract) if schema is not None else None
            )
            if recorded is None and structured is None:
                return ClosingResult()
            report = structured if structured is not None else recorded.report
            outcome = recorded.outcome if recorded is not None else None
            if contract is None or not contract.ledger_gap(report):
                return ClosingResult(report=report, outcome=outcome)
            result = ClosingResult(report=report, outcome=outcome)
            if attempt == 1:
                log.warning("[phase:agent] claude finalize report has no ledger rows; retrying once")
                prompt = f"{prompt}\n\n{LEDGER_RETRY_PROMPT}"
        log.error("[phase:agent] claude finalize report has no ledger rows after retry; noting it")
        return ClosingResult(
            report=contract.with_ledger_notice(result.report),
            outcome=result.outcome,
        )

    def _schema(self, contract: OutputContract | None) -> dict[str, Any] | None:
        """The output schema for this closing turn, or ``None`` when it stays prose."""
        if not self.structured_output or contract is None or not contract.fields:
            return None
        return contract.json_schema()

    @staticmethod
    def _structured_report(session: Any, contract: OutputContract) -> str | None:
        """The report rendered from the turn's structured output, or ``None`` to fall back."""
        failure = getattr(session, "structured_failure", "no structured output")
        data = getattr(session, "structured_output", None)
        if failure is not None or not isinstance(data, dict):
            log.warning(
                "[phase:agent] claude structured output unusable (%s); using prose markers",
                failure or "not an object",
            )
            return None
        try:
            sections = contract.sections_from_structured(data)
            contract.validate_sections(sections)
        except ValueError as error:
            log.warning(
                "[phase:agent] claude structured output rejected (%s); using prose markers",
                error,
            )
            return None
        return contract.report_from_sections(sections)


class ClaudeCodeStats:
    """The stats surface the metrics collector and recovery trace read.

    Mirrors the OpenHands ``conversation_stats.get_combined_metrics()`` shape.
    The SDK reports session-cumulative usage and cost on each result message,
    so the latest result replaces the totals rather than adding to them.
    """

    def __init__(self, session: "ClaudeCodeSession") -> None:
        self._session = session
        self.model_name = "unknown"
        self.accumulated_cost = 0.0
        self.accumulated_token_usage = SimpleNamespace(
            prompt_tokens=0,
            completion_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            context_window=0,
        )
        self.token_usages: list[Any] = []
        self.response_latencies: list[Any] = []
        self.cache_hit_rate: float | None = None
        session.on_event(self._observe)

    def get_combined_metrics(self) -> "ClaudeCodeStats":
        return self

    @property
    def started_at(self) -> str | None:
        return self._session.started_at

    @property
    def finished_at(self) -> str | None:
        return self._session.finished_at

    def _observe(self, event: HarnessEvent) -> None:
        model = event.data.get("model")
        if model:
            self.model_name = model
        if event.kind in ("result", "error") and "usage" in event.data:
            self._record_result(event.data)

    def _record_result(self, data: dict[str, Any]) -> None:
        # Token definition (shared with the governor's high-token-burn signal):
        # prompt_tokens = input + cache_read + cache_creation, the OpenHands
        # convention. The split stays on cache_read_tokens / cache_write_tokens.
        usage = data.get("usage") or {}
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        cache_write = int(usage.get("cache_creation_input_tokens") or 0)
        # Anthropic reports cache buckets apart from input_tokens; the cost
        # model expects prompt_tokens to include them (OpenAI-style).
        self.accumulated_token_usage = SimpleNamespace(
            prompt_tokens=int(usage.get("input_tokens") or 0) + cache_read + cache_write,
            completion_tokens=int(usage.get("output_tokens") or 0),
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            context_window=0,
        )
        self.accumulated_cost = float(data.get("total_cost_usd") or 0.0)
        model_usage = data.get("model_usage") or {}
        if model_usage:
            self.model_name = next(iter(model_usage))
        # API time is the LLM time; wall-clock duration_ms includes tool execution.
        # duration_api_ms is session-cumulative like total_cost_usd (the CLI writes
        # the same session total into both), so the latest result replaces it.
        api_ms = float(data.get("duration_api_ms") or 0)
        if api_ms > 0:
            self.response_latencies = [SimpleNamespace(latency=api_ms / 1000)]


class ClaudeCodeConversation:
    """Conversation-shaped view of a Claude Code run for the legacy assembly.

    ``run_agent`` returns an OpenHands ``Conversation`` to the assembly, which
    reads ``id``, ``state.events``, ``execution_status`` and ``run_outcome``.
    This adapter exposes the same read-only surface over a harness session, so
    metrics, answer capture and ``build_output`` run unchanged. The session and
    its closing channel ride along for the host's closing turn (issue #1368).
    """

    def __init__(
        self,
        *,
        session: "ClaudeCodeSession",
        closing_channel: "ClaudeCodeClosingChannel",
        workspace: str,
        run_id: str | None = None,
    ) -> None:
        self.id = run_id or uuid.uuid4().hex
        self.harness_session = session
        self.harness_closing_channel = closing_channel
        self.state = SimpleNamespace(
            events=[],
            workspace=SimpleNamespace(working_dir=workspace),
            env_observation_persistence_dir=None,
        )
        self.execution_status = SimpleNamespace(value="finished")
        self.run_outcome = None
        self.conversation_stats = ClaudeCodeStats(session)
        self._pending_actions: dict[str, Any] = {}
        session.on_event(self._record)

    def _record(self, event: HarnessEvent) -> None:
        """Mirror agent text turns and tool calls into the legacy event stream.

        Tool uses become ``ActionEvent``s and their results ``ObservationEvent``s,
        the shapes ``collect_llm_metrics`` counts for ``nb_tool_calls``,
        ``tool_calls_per_tool`` and the tool error rate.
        """
        if event.kind == "action":
            self._record_action(event)
            return
        if event.kind == "observation":
            self._record_observation(event)
            return
        if event.kind not in ("commentary", "result") or not event.text:
            return
        from openhands.sdk.event import MessageEvent  # noqa: PLC0415
        from openhands.sdk.llm.message import Message, TextContent  # noqa: PLC0415

        self.state.events.append(
            MessageEvent(
                source="agent",
                llm_message=Message(
                    role="assistant", content=[TextContent(text=event.text)]
                ),
            )
        )

    def _record_action(self, event: HarnessEvent) -> None:
        from openhands.sdk.event.llm_convertible.action import ActionEvent  # noqa: PLC0415
        from openhands.sdk.llm.message import MessageToolCall  # noqa: PLC0415

        tool_call_id = str(event.data.get("tool_use_id") or uuid.uuid4().hex)
        action = ActionEvent(
            source="agent",
            thought=[],
            tool_name=event.text,
            tool_call_id=tool_call_id,
            tool_call=MessageToolCall(
                id=tool_call_id,
                name=event.text,
                arguments=json.dumps(event.data.get("input") or {}, default=str),
                origin="completion",
            ),
            llm_response_id=tool_call_id,
        )
        self._pending_actions[tool_call_id] = action
        self.state.events.append(action)

    def _record_observation(self, event: HarnessEvent) -> None:
        from openhands.sdk.event.llm_convertible.observation import (  # noqa: PLC0415
            ObservationEvent,
        )
        from openhands.sdk.mcp.definition import MCPToolObservation  # noqa: PLC0415

        tool_use_id = str(event.data.get("tool_use_id") or "")
        action = self._pending_actions.pop(tool_use_id, None)
        tool_name = action.tool_name if action else "unknown"
        self.state.events.append(
            ObservationEvent(
                source="environment",
                tool_name=tool_name,
                tool_call_id=tool_use_id or uuid.uuid4().hex,
                # Generic tool-result carrier: the SDK base ``Observation`` is abstract
                # for pydantic's discriminator; ``is_error`` is what the metrics read.
                observation=MCPToolObservation(
                    tool_name=tool_name, is_error=bool(event.data.get("is_error"))
                ),
                action_id=action.id if action else uuid.uuid4().hex,
            )
        )


class ClaudeCodeHarness:
    """Claude Code driven through ``claude-agent-sdk``."""

    name = "claude-code"

    def capabilities(self) -> HarnessCapabilities:
        return HarnessCapabilities(
            backend=self.name,
            native_tools=False,
            response_schema=True,
            engine_tools="mcp",
            mcp="full",
            tool_narrowing=True,
            condenser=False,
            # The SDK's ``skills`` catalog is not wired here: a discover-mode
            # skill on this backend is a config error, not a silent drop.
            skills_discover=False,
            # The run path implements the bounded missing-outcome recall for
            # harness sessions too: an empty sink after the work turn is the
            # same "no decision" signal the OpenHands path reads.
            dispatch_recall=True,
            publication_guard=False,
            closing_channel="tool",
            structured_output=True,
        )

    def build_agent(
        self,
        *,
        role_name: str,
        agent_cfg: Any,
        prompt: str,
        agent_context: Any,
    ) -> BuiltAgent:
        from claude_agent_sdk import ClaudeAgentOptions  # noqa: PLC0415

        sink = FinalizeSink()
        server = EngineToolServer(
            role_name=role_name,
            agent_cfg=agent_cfg,
            agent_context=agent_context,
            sink=sink,
        )
        policy = _ToolPolicy(structured_ready=lambda: sink.result() is not None)
        builtins, engine_tools = _declared_tools(agent_cfg)
        mcp_servers = {MCP_SERVER_NAME: server.as_sdk_server()}
        mcp_servers.update(_stdio_servers(agent_cfg))
        options = ClaudeAgentOptions(
            system_prompt=prompt,
            mcp_servers=mcp_servers,
            tools=builtins,
            # Headless Claude Code denies every tool outside ``allowed_tools``.
            allowed_tools=[*builtins, *engine_tools],
            hooks={"PreToolUse": [_policy_hook(policy)]},
            model=_model_alias(agent_cfg),
            cwd=os.environ.get("GFA_REPO_ROOT") or os.getcwd(),
            # The cross-repo gh shim must win on PATH; the SDK merges os.environ underneath.
            env={"PATH": os.environ.get("PATH", "")},
            permission_mode="acceptEdits",
        )
        return BuiltAgent(
            session=ClaudeCodeSession(options, sink, policy), prompt=prompt
        )

    def build_conversation(
        self, *, role_name: str, agent_cfg: Any, prompt: str, agent_context: Any
    ) -> "ClaudeCodeConversation":
        """Build the agent and wrap it in the assembly's conversation view."""
        built = self.build_agent(
            role_name=role_name,
            agent_cfg=agent_cfg,
            prompt=prompt,
            agent_context=agent_context,
        )
        return ClaudeCodeConversation(
            session=built.session,
            closing_channel=self.make_closing_channel(
                structured_output=bool(getattr(agent_cfg, "structured_output", False)),
            ),
            workspace=str(getattr(agent_context, "workspace", "") or os.getcwd()),
            run_id=getattr(agent_context, "id", None),
        )

    def make_closing_channel(self, *, structured_output: bool = False) -> ClaudeCodeClosingChannel:
        return ClaudeCodeClosingChannel(structured_output=structured_output)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _declared_tools(agent_cfg: Any) -> tuple[list[str], list[str]]:
    """Split a role's declared tools into Claude built-ins and engine MCP tools."""
    declared = getattr(agent_cfg, "tools", None) or ()
    builtins: list[str] = []
    engine_tools: list[str] = []
    for name in declared:
        if name in ENGINE_TOOL_NAMES:
            engine_tools.append(f"{TOOL_PREFIX}{name}")
        elif name in BUILTIN_TOOLS:
            builtin = BUILTIN_TOOLS[name]
            if builtin not in builtins:
                builtins.append(builtin)
    # Every step ends through ``finalize``; it must be callable even when the
    # role's static tool list predates it (mirrors the OpenHands run path).
    if FINALIZE_TOOL not in engine_tools:
        engine_tools.append(FINALIZE_TOOL)
    return builtins, engine_tools


def _stdio_servers(agent_cfg: Any) -> dict[str, Any]:
    """The role's declared MCP servers as SDK stdio configs."""
    servers: dict[str, Any] = {}
    for spec in getattr(agent_cfg, "mcp_servers", None) or ():
        env, missing = resolve_mcp_env(spec.env)
        if missing:
            log.warning(
                f"MCP server '{spec.name}' skipped — unset env var(s): "
                f"{', '.join(missing)}"
            )
            continue
        servers[spec.name] = {
            "type": "stdio",
            "command": spec.command,
            "args": list(spec.args),
            "env": env,
        }
    return servers


def _policy_hook(policy: "_ToolPolicy") -> Any:
    """A ``PreToolUse`` hook enforcing ``policy`` on every tool call.

    ``can_use_tool`` is shadowed by ``allowed_tools`` / ``permission_mode``, so
    it cannot narrow a session that already allows a tool; a ``PreToolUse`` hook
    sees every call and can deny it.
    """
    from claude_agent_sdk import HookMatcher  # noqa: PLC0415

    async def _guard(input_data: Any, tool_use_id: Any, context: Any) -> Any:
        name = str(input_data.get("tool_name", ""))
        if policy.permits(name):
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"tool '{name}' is not allowed during this turn"
                ),
            }
        }

    return HookMatcher(matcher=None, hooks=[_guard])


def _block_text(content: Any) -> str:
    """Flatten a tool result's content (string or block list) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict)
        )
    return "" if content is None else str(content)


def _model_alias(agent_cfg: Any) -> Optional[str]:
    """The Claude Code model alias from the resolved ``model_path``."""
    model = getattr(agent_cfg, "model_ref", None)
    path = getattr(model, "model_path", "") or ""
    return path.rsplit("/", 1)[-1] or None
