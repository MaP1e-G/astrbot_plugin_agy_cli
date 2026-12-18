"""Task-local host authorization, separate from pre-tool progress delivery."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from astrbot.api import logger


@dataclass(slots=True)
class BridgeContext:
    event: Any
    host: Any
    keys: frozenset[str]
    content_safety_response_enabled: bool
    host_tools_by_name: dict[str, Any]
    proven: bool
    run_context: Any = None
    consumed: bool = False
    service: Any = None

    def chat_identity(self, *, allow_group: bool) -> BridgeChatIdentity | None:
        return event_identity(self.event, allow_group=allow_group)


def event_identity(event: Any, *, allow_group: bool) -> BridgeChatIdentity | None:
    """Read the actual host event. Non-private events can also be system events."""
    private = getattr(event, "is_private_chat", lambda: None)()
    group_origin = None
    if private is not True:
        if private is not False:
            logger.debug("Skipping MCP Bridge: host could not identify the chat type")
            return None
        if not allow_group:
            return None
        message_type = getattr(event, "get_message_type", lambda: None)()
        if getattr(message_type, "value", message_type) != "GroupMessage":
            logger.debug("Skipping group MCP Bridge: host message type is not GroupMessage")
            return None
        group_origin = getattr(event, "unified_msg_origin", None)
        if not isinstance(group_origin, str) or not group_origin.strip():
            logger.debug("Skipping group MCP Bridge: missing group origin")
            return None
    platform = getattr(event, "get_platform_id", lambda: None)()
    sender = getattr(event, "get_sender_id", lambda: None)()
    if not all(isinstance(v, str) and v.strip() for v in (platform, sender)):
        logger.debug("Skipping MCP Bridge: missing platform or sender ID")
        return None
    return BridgeChatIdentity(platform, sender, group_origin)


@dataclass(frozen=True, slots=True)
class BridgeChatIdentity:
    platform: str
    sender: str
    group_origin: str | None

    @property
    def scope(self) -> tuple[str, str, str]:
        if self.group_origin is not None:
            return self.platform, "group", self.group_origin
        return self.platform, "private", self.sender


_active: ContextVar[BridgeContext | None] = ContextVar("agy_bridge_context", default=None)


def matches_event(event: Any) -> bool:
    current = _active.get()
    return current is not None and current.event is event and not current.consumed


def clear_context() -> None:
    current = _active.get()
    if current is not None:
        current.consumed = True
    _active.set(None)


def _tools(scope: Any) -> dict[str, Any]:
    return {t.name: t for t in getattr(scope, "tools", ()) if getattr(t, "name", None)}


def capture_request(
    event: Any, request: Any, host: Any, reviewed: bool, service: Any = None
) -> None:
    clear_context()
    keys = (
        getattr(request, "session_id", None),
        getattr(event, "unified_msg_origin", None),
        getattr(event, "session_id", None),
    )
    scope = getattr(request, "func_tool", None)
    _active.set(
        BridgeContext(
            event,
            host,
            frozenset(k for k in keys if k),
            reviewed,
            _tools(scope),
            hasattr(scope, "tools"),
            service=service,
        )
    )


def capture_run(event: Any, run_context: Any) -> BridgeContext | None:
    current = _active.get()
    if current is None or event is not current.event or run_context.context.event is not event:
        clear_context()
        return
    current.run_context = run_context
    if hasattr(run_context, "tools"):
        current.host_tools_by_name = _tools(run_context.tools)
        current.proven = True
    return current if current.proven else None


def consume_context(session_id: str | None) -> BridgeContext | None:
    current = _active.get()
    if (
        current is None
        or current.consumed
        or not current.proven
        or not session_id
        or session_id not in current.keys
    ):
        return None
    current.consumed = True
    _active.set(None)
    if current.run_context is None:
        try:
            from astrbot.core.agent.run_context import ContextWrapper
            from astrbot.core.astr_agent_context import AstrAgentContext
        except ImportError:
            current.run_context = SimpleNamespace(
                context=SimpleNamespace(context=current.host, event=current.event),
                tool_call_timeout=60,
            )
        else:
            current.run_context = ContextWrapper(
                context=AstrAgentContext(context=current.host, event=current.event)
            )
    return current
