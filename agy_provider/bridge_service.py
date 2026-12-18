"""Process credentials and turn-scoped authorization for the local MCP transport."""

from __future__ import annotations

import asyncio
import errno
import hmac
import json
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import web
from astrbot.api import logger

from .bridge_context import BridgeChatIdentity
from .media import ImageBudget, MediaCacheManager

SUPPORTED_MCP_PROTOCOL_VERSIONS = ("2025-11-25", "2024-11-05")
RpcId = str | int


@dataclass(slots=True)
class ActiveTurnBinding:
    turn_id: str
    session_id: str
    event: Any
    run_context: Any
    host_tools_by_name: dict[str, Any]
    deadline: float
    cancel_event: asyncio.Event
    media_cache_dir: Path | None
    content_safety_response_enabled: bool
    principal: tuple[str, str, str]
    exec_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_tasks: dict[RpcId, asyncio.Task] = field(default_factory=dict)
    rpc_cancellations: dict[RpcId, asyncio.Event] = field(default_factory=dict)
    early_cancellations: set[RpcId] = field(default_factory=set)
    had_tool_timeout: bool = False
    had_tool_cancelled: bool = False
    media_cache: MediaCacheManager | None = None
    group_origin: str | None = None
    image_budget: ImageBudget | None = None
    permission_denied: bool = False
    delivered: bool = False
    policy_host: Any = field(default=None, repr=False)
    tool_sources: tuple[tuple[str, str], ...] = ()

    @property
    def is_group_chat(self) -> bool:
        return self.group_origin is not None


@dataclass(slots=True)
class ProcessBridgeSession:
    slot_id: str
    provider_id: str
    session_id: str
    allowed_tool_names: frozenset[str]
    media_cache_dir: Path | None
    bootstrap_token: str = field(repr=False)
    bootstrap_expires: float
    process_token: str = field(default="", repr=False)
    chat_scope: tuple[str, str, str] | None = None
    active_turn: ActiveTurnBinding | None = field(default=None, repr=False)
    revoked: bool = False
    tainted: bool = False


BridgeExecutorFn = Callable[
    [ProcessBridgeSession, ActiveTurnBinding, str, dict, asyncio.Event], Awaitable[dict]
]
SchemaBuilder = Callable[[ProcessBridgeSession, ActiveTurnBinding | None], list[dict]]


def _error_result(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _rpc_error(req_id: RpcId | None, code: int, message: str) -> web.Response:
    return web.json_response(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
    )


class BridgeService:
    def __init__(self, executor: BridgeExecutorFn, schema_builder: SchemaBuilder):
        self._executor = executor
        self._schemas = schema_builder
        self._slots: dict[str, ProcessBridgeSession] = {}
        # Pending nonces confer no rights. An early handshake invalidates the blank.
        self._pending: set[str] = set()
        self._runner: web.AppRunner | None = None
        self._lifecycle = asyncio.Lock()
        self._port = 0
        self.last_error = ""

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}" if self._port else ""

    async def start(self, whitelist_count: int = 0, group_whitelist_count: int = 0) -> bool:
        async with self._lifecycle:
            if self._port:
                return True
            self.last_error = ""
            app = web.Application(middlewares=[self._guard], client_max_size=2 * 1024 * 1024)
            app.router.add_post("/bridge/handshake", self._handshake)
            app.router.add_post("/bridge/mcp", self._mcp)
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=1.0)
            try:
                await runner.setup()
                await web.TCPSite(runner, "127.0.0.1", 0).start()
                self._port = runner.addresses[0][1]
            except BaseException as exc:
                await runner.cleanup()
                if not isinstance(exc, Exception):
                    raise
                # OS error identifiers give an actionable reason without reflecting exception text.
                self.last_error = type(exc).__name__
                if isinstance(exc, OSError) and exc.errno is not None:
                    self.last_error += f" ({errno.errorcode.get(exc.errno, exc.errno)})"
                logger.warning("Agy MCP Bridge could not start (%s)", self.last_error)
                return False
            self._runner = runner
            logger.info(
                "Agy MCP Bridge listening on %s (private_whitelist=%d, group_whitelist=%d)",
                self.url,
                whitelist_count,
                group_whitelist_count,
            )
            return True

    async def stop(self) -> None:
        async with self._lifecycle:
            self._port = 0
            self._pending.clear()
            await asyncio.gather(*(self.revoke_process_slot(key) for key in tuple(self._slots)))
            if self._runner:
                await self._runner.cleanup()
                self._runner = None

    def reserve_bootstrap(self) -> str:
        if not self._port:
            raise ValueError("Bridge unavailable")
        token = secrets.token_urlsafe(32)
        self._pending.add(token)
        return token

    def discard_bootstrap(self, token: str) -> None:
        self._pending.discard(token)

    def allocate_process_slot(
        self,
        provider_id: str,
        session_id: str,
        allowed_tool_names: Iterable[str],
        media_cache_dir: Path | None,
        *,
        chat_scope: tuple[str, str, str] | None = None,
        pending_token: str | None = None,
    ) -> ProcessBridgeSession:
        if not self._port or not session_id:
            raise ValueError("Bridge is unavailable for this session")
        if pending_token is not None:
            if pending_token not in self._pending:
                raise ValueError("Standby Bridge reservation expired")
            self._pending.remove(pending_token)
        slot = ProcessBridgeSession(
            secrets.token_hex(16),
            provider_id,
            session_id,
            frozenset(allowed_tool_names),
            media_cache_dir,
            pending_token or secrets.token_urlsafe(32),
            time.monotonic() + 30,
            chat_scope=chat_scope,
        )
        self._slots[slot.slot_id] = slot
        return slot

    def bind_turn(self, slot_id: str, binding: ActiveTurnBinding) -> bool:
        slot = self._slots.get(slot_id)
        if not slot or slot.revoked or slot.tainted or slot.active_turn is not None:
            return False
        if (
            slot.session_id != binding.session_id
            or slot.media_cache_dir != binding.media_cache_dir
            or not isinstance(binding.principal, tuple)
            or len(binding.principal) != 3
            or not all(isinstance(value, str) and value.strip() for value in binding.principal)
            or binding.principal[1] != binding.session_id
            or (binding.is_group_chat and not binding.group_origin.strip())
        ):
            slot.tainted = True
            return False
        platform, _, sender = binding.principal
        scope = BridgeChatIdentity(platform, sender, binding.group_origin).scope
        if slot.chat_scope is not None and slot.chat_scope != scope:
            slot.tainted = True
            return False
        slot.chat_scope = scope
        slot.active_turn = binding
        return True

    async def close_turn(self, slot_id: str, turn_id: str, *, force_taint: bool = False) -> bool:
        slot = self._slots.get(slot_id)
        if not slot or not slot.active_turn or slot.active_turn.turn_id != turn_id:
            return False
        bound = slot.active_turn
        slot.active_turn = None
        bound.cancel_event.set()
        tasks = tuple(bound.active_tasks.values())
        if force_taint or tasks or bound.had_tool_cancelled or bound.had_tool_timeout:
            slot.tainted = True
        if tasks:
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks, timeout=1.0)
        return not (slot.tainted or slot.revoked)

    async def revoke_process_slot(self, slot_id: str) -> None:
        slot = self._slots.get(slot_id)
        if slot:
            slot.revoked = True
            slot.bootstrap_token = slot.process_token = ""
            if slot.active_turn:
                await self.close_turn(slot_id, slot.active_turn.turn_id, force_taint=True)
            self._slots.pop(slot_id, None)

    @web.middleware
    async def _guard(self, request: web.Request, handler) -> web.StreamResponse:
        hosts = request.headers.getall("Host", [])
        if hosts not in ([f"127.0.0.1:{self._port}"], [f"localhost:{self._port}"]):
            response = web.Response(status=403)
        else:
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                response = web.Response(status=exc.status)
            except (ValueError, UnicodeError, RecursionError):
                response = web.Response(status=400)
            except Exception:
                logger.warning("Agy MCP Bridge request failed")
                response = web.Response(status=500)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            }
        )
        return response

    async def _handshake(self, request: web.Request) -> web.Response:
        data = json.loads(await request.read())
        token = data.get("bootstrap_token") if isinstance(data, dict) else None
        if isinstance(token, str) and token and token.isascii():
            self._pending.discard(token)
            for slot in self._slots.values():
                if (
                    not slot.revoked
                    and slot.bootstrap_expires > time.monotonic()
                    and hmac.compare_digest(slot.bootstrap_token, token)
                ):
                    slot.bootstrap_token = ""
                    slot.process_token = secrets.token_urlsafe(32)
                    return web.json_response({"process_token": slot.process_token})
        return web.Response(status=401)

    async def _mcp(self, request: web.Request) -> web.Response:
        raw = await request.read()
        auth = request.headers.getall("Authorization", [])
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            return web.Response(status=401)
        token = auth[0][7:]
        if not token or not token.isascii():
            return web.Response(status=401)
        slot = next(
            (
                s
                for s in self._slots.values()
                if not s.revoked and hmac.compare_digest(token, s.process_token)
            ),
            None,
        )
        if not slot:
            return web.Response(status=401)
        try:
            req = json.loads(raw)
        except (ValueError, RecursionError):
            return _rpc_error(None, -32700, "Parse error")
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "Invalid request")
        method, rid, params = req.get("method"), req.get("id"), req.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            return _rpc_error(None, -32600, "Invalid request")
        bound = slot.active_turn
        if "id" not in req:
            cancel_id = params.get("requestId")
            if method == "notifications/cancelled" and bound and type(cancel_id) in (str, int):
                bound.had_tool_cancelled = True
                if cancel_id in bound.active_tasks:
                    bound.rpc_cancellations[cancel_id].set()
                    bound.active_tasks[cancel_id].cancel()
                elif len(bound.early_cancellations) < 64:
                    bound.early_cancellations.add(cancel_id)
                else:
                    # Bounded memory even if a client sends unmatched cancellations.
                    slot.tainted = True
            return web.Response(status=204)
        if type(rid) not in (str, int):
            return _rpc_error(None, -32600, "Invalid request ID")
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version
                if version in SUPPORTED_MCP_PROTOCOL_VERSIONS
                else SUPPORTED_MCP_PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "astrbot_bridge", "version": "2"},
                "instructions": (
                    "Bridge for allowlisted AstrBot host tools in the active chat turn. "
                    "Call tools directly via call_mcp_tool using each tool's schema."
                ),
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self._schemas(slot, bound)}
        elif method == "tools/call":
            if not bound:
                slot.tainted = True
                result = _error_result("No active turn")
            elif slot.tainted or bound.cancel_event.is_set() or time.monotonic() >= bound.deadline:
                result = _error_result("Turn authorization expired")
            elif rid in bound.active_tasks:
                return _rpc_error(rid, -32600, "Duplicate active request ID")
            elif rid in bound.early_cancellations:
                result = _error_result("Tool call cancelled")
            else:
                name, args = params.get("name"), params.get("arguments", {})
                if not isinstance(name, str) or not isinstance(args, dict):
                    return _rpc_error(rid, -32602, "Invalid tool call")
                if name not in slot.allowed_tool_names or name not in bound.host_tools_by_name:
                    bound.permission_denied = True
                    result = _error_result("Tool unavailable for this turn")
                else:
                    result = await self._call(slot, bound, name, args, rid)
        else:
            return _rpc_error(rid, -32601, "Method not found")
        return web.json_response({"jsonrpc": "2.0", "id": rid, "result": result})

    async def _call(self, slot, bound, name, arguments, rid) -> dict:
        cancelled = asyncio.Event()
        task = asyncio.create_task(self._executor(slot, bound, name, arguments, cancelled))
        bound.active_tasks[rid] = task
        bound.rpc_cancellations[rid] = cancelled
        try:
            return await task
        except asyncio.CancelledError:
            bound.had_tool_cancelled = True
            return _error_result("Tool call cancelled")
        except TimeoutError:
            bound.had_tool_timeout = True
            return _error_result("Tool call timed out")
        except Exception:
            return _error_result("Tool execution failed")
        finally:
            bound.active_tasks.pop(rid, None)
            bound.rpc_cancellations.pop(rid, None)
