"""Resolve policy routing from live host evidence without consuming Bridge credentials."""

import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .permission_store import PermissionStore
from .permissions import PermissionSet

_event: ContextVar[tuple | None] = ContextVar("agy_policy_event", default=None)
_connectivity: ContextVar[object] = ContextVar("agy_policy_test", default=None)


@dataclass(slots=True)
class _ToolRoute:
    host: Any
    event: Any
    umo: str | None
    turn_cancel: asyncio.Event
    rpc_cancel: asyncio.Event
    deadline: float
    owner: asyncio.Task
    active: bool = True

    def valid(self, host: Any) -> bool:
        return (
            self.active
            and self.host is host
            and not self.owner.cancelling()
            and not self.turn_cancel.is_set()
            and not self.rpc_cancel.is_set()
            and time.monotonic() < self.deadline
            and getattr(self.event, "_execution_active", True)
            and self.umo == getattr(self.event, "unified_msg_origin", None)
        )


_tool_route: ContextVar[_ToolRoute | None] = ContextVar("agy_tool_route", default=None)


@contextmanager
def tool_route(host, event, turn_cancel, rpc_cancel, deadline):
    """Expose only policy routing across the HTTP task boundary, including awaited children."""
    route = _ToolRoute(
        host,
        event,
        getattr(event, "unified_msg_origin", None),
        turn_cancel,
        rpc_cancel,
        deadline,
        asyncio.current_task(),
    )
    token = _tool_route.set(route)
    try:
        yield
    finally:
        # Reset alone cannot revoke a context copied by a detached task.
        route.active = False
        _tool_route.reset(token)


def bind_event(host: Any, event: Any) -> None:
    _event.set((host, event, asyncio.current_task()))


def clear_event() -> None:
    _event.set(None)


def _host_values():
    try:
        from astrbot.core.config.runtime import current_message_config

        scope = current_message_config.get()
    except (ImportError, AttributeError):
        scope = None
    try:
        from astrbot.core.platform.astr_message_event import current_message_event

        event = current_message_event.get()
    except (ImportError, AttributeError):
        event = None
    return scope, event


def config_id(host: Any) -> str | None:
    try:
        scope, event = _host_values()
        manager = host.astrbot_config_mgr
        route = _tool_route.get()
        if route is not None and (
            not route.valid(host)
            or (event is not None and route.event is not event)
            or (scope is not None and route.umo != scope.umo)
        ):
            return None
        if scope is not None:
            if (
                not scope.active
                or scope.context.plugin_manager.context.astrbot_config_mgr is not manager
            ):
                return None
            if event is not None and (
                not event._execution_active or event.unified_msg_origin != scope.umo
            ):
                return None
            umo = scope.umo
        elif event is not None:
            if not getattr(event, "_execution_active", False):
                return None
            umo = event.unified_msg_origin
        elif route is not None:
            umo = route.umo
        else:
            bound = _event.get()
            if bound is None or bound[0] is not host or bound[2] is not asyncio.current_task():
                return None
            if not getattr(bound[1], "_execution_active", True):
                return None
            umo = bound[1].unified_msg_origin
        if isinstance(umo, str) and umo.strip():
            profile = manager.get_conf_info(umo)["id"]
            if isinstance(profile, str) and profile.strip():
                return profile
    except Exception:
        # Legacy hosts may lack the manager. No user-controlled session string as a substitute.
        return None
    return None


@dataclass(frozen=True, slots=True)
class PermissionRuntime:
    store: PermissionStore
    host: Any

    @property
    def blocked_reason(self) -> str:
        return "policy_closed" if self.store.closed else "policy_damaged"

    def capture(self) -> tuple[PermissionSet, str | None, bool]:
        state = self.store.state
        if self.store.closed or state.status == "blocked":
            return state.policies, None, True
        if _connectivity.get() is asyncio.current_task():
            return PermissionSet(), None, False
        return state.policies, config_id(self.host) if state.policies.bindings else None, False
