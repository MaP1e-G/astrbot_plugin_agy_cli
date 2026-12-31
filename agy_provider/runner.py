"""Process pool, stream-json turn orchestration, and failure semantics for agy CLI."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import shutil
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextvars import Context
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import astrbot.core.message.components as Comp
from astrbot.api import logger
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.entities import LLMResponse

from . import bridge_tools, cli_exec, search_guard
from .attachment_notices import NoticeIndex
from .attachments import ProactiveAttachment, TurnAttachmentManager
from .bridge_context import BridgeChatIdentity, BridgeContext
from .bridge_service import ActiveTurnBinding, BridgeService, ProcessBridgeSession
from .call_log_telemetry import (
    CallLogRecorder,
    CallLogRecorderProtocol,
    SessionTracker,
    TurnTelemetryCollector,
    get_shared_call_log_recorder,
    set_shared_call_log_recorder,
)
from .cli_exec import (
    CircuitBreaker,
    build_cli_args,
    build_subprocess_env,
    kill_process_tree,
    resolve_agy_command,
)
from .config import (
    DEFAULT_MODEL_EFFORT_SENTINEL,
    AgyProviderError,
    EffectiveProviderOptions,
    PluginRuntimeConfig,
    ResolvedCliModelEffort,
    RuntimeConfigStore,
    resolve_cli_model_and_effort,
    strip_model_effort_suffix,
)
from .context_sync import (
    MAX_FORWARD_IMAGES_PER_TURN,
    ContextSyncPayload,
    ContextSyncPlan,
    WarmSessionSnapshot,
    build_sync_payload,
    get_astrbot_attachment_temp_dir,
    get_default_astrbot_temp_dir,
    plan_context_sync,
    render_prompt_for_agy,
)
from .media import ImageBudget, ImageStats, MediaCacheManager, get_shared_attachment_leases
from .permission_source import _connectivity
from .permissions import (
    PermissionDecision,
    PermissionSet,
    Profile,
    bridge_candidates,
    resolve_permissions,
)
from .prewarm import Launch
from .protocol import UsageTracker
from .replay import PromptLayout, ReplayRounds
from .search_guard import SearchGuard, SearchUnavailable
from .security import (
    McpDiscoveryRoots,
    WorkspacePaths,
    audit_global_settings,
    build_settings_dict,
    compute_media_scope,
    discover_mcp_servers,
    ensure_bridge_workspace,
    ensure_nomcp_workspace,
    filter_native_mcp,
    init_workspace,
    is_valid_media_scope,
    prune_bridge_workspaces,
    prune_settings_files,
    validate_clean_workspace,
    write_settings_file,
)
from .summary import SummaryStep
from .turn_stream import (
    EMPTY_REPLY_FOLLOWUP_PROMPT,
    PromptAttemptState,
    PromptFrame,
    PromptTooLarge,
    RequestAbortedError,
    await_io,
    evaluate_turn_result,
    stream_single_prompt,
)

__all__ = [
    "AgyProcessPool",
    "CallLogRecorder",
    "CallLogRecorderProtocol",
    "CircuitBreaker",
    "KillProcessTreeFn",
    "ProcessFactoryFn",
    "SessionHandle",
    "build_cli_args",
    "build_subprocess_env",
    "get_shared_call_log_recorder",
    "kill_process_tree",
    "resolve_agy_command",
    "set_shared_call_log_recorder",
]

ProcessFactoryFn = Callable[..., Awaitable[Any]]
KillProcessTreeFn = Callable[[Any], Awaitable[None]]

_STREAM_READER_LIMIT = 10 * 1024 * 1024
_STDERR_DRAIN_WAIT_SECONDS = 0.5


@dataclass(slots=True)
class SessionHandle:
    """Mutable runtime handle for an active agy subprocess."""

    key: tuple[str, str] | None
    proc: Any
    config_sig: str
    system_hash: str
    astrbot_conversation_id: str | None
    last_used_at: float
    agy_conversation_id: str = ""
    # Full host prefix for alignment, including any omitted cold history.
    committed_fps: tuple[str, ...] = ()
    dropped_prefix_count: int = 0
    num_turns: int = 0
    usage_tracker: UsageTracker = field(default_factory=UsageTracker)
    stderr_lines: deque[tuple[int, str]] = field(default_factory=lambda: deque(maxlen=50))
    stderr_seq: int = 0
    stderr_task: asyncio.Task[None] | None = None
    media_cache_dir: Path | None = None
    settings_path: Path | None = None
    closed: bool = False
    bridge_service: BridgeService | None = None
    bridge_slot: ProcessBridgeSession | None = field(default=None, repr=False)
    bridge_workspace: WorkspacePaths | None = None
    has_media_context: bool = False
    pending_token: str = field(default="", repr=False)
    media_binding: tuple[str, bool] | None = None
    from_standby: bool = False
    trace_generation: str = ""
    search_guard: SearchGuard | None = None

    @property
    def alive(self) -> bool:
        return getattr(self.proc, "returncode", None) is None

    def to_snapshot(self) -> WarmSessionSnapshot:
        return WarmSessionSnapshot(
            pid=int(getattr(self.proc, "pid", 0) or 0),
            agy_conversation_id=self.agy_conversation_id,
            astrbot_conversation_id=self.astrbot_conversation_id,
            config_sig=self.config_sig,
            system_hash=self.system_hash,
            committed_fps=self.committed_fps,
            dropped_prefix_count=self.dropped_prefix_count,
            num_turns=self.num_turns,
            alive=self.alive,
        )

    def stderr_delta_since(self, start_seq: int) -> list[str]:
        return [line for seq, line in self.stderr_lines if seq >= start_seq]


@dataclass(frozen=True, slots=True)
class _TurnSecuritySetup:
    workspace_dir: Path
    media_cache_dir: Path
    media_sessions_root: Path
    media_scope: str
    settings_path: Path
    settings_hash: str
    mcp_sources_hash: str
    bridge_workspace: WorkspacePaths | None
    search_guard: SearchGuard | None = None
    deny_rules: tuple[str, ...] = ()
    native_mcp: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _TurnPermissions:
    decision: PermissionDecision
    profile: Profile | None
    guard: SearchGuard | None
    executable: str | None
    strict_durations: frozenset[str]
    system_prompt: str | None


@dataclass(frozen=True, slots=True)
class _TurnBridge:
    context: BridgeContext
    session_id: str
    chat: BridgeChatIdentity
    names: tuple[str, ...]
    sources: tuple[tuple[str, str], ...]

    @property
    def service(self) -> BridgeService:
        return self.context.service

    def new_binding(
        self, media_cache: MediaCacheManager, budget: ImageBudget, remaining: float
    ) -> ActiveTurnBinding:
        chat = self.chat
        return ActiveTurnBinding(
            turn_id=uuid.uuid4().hex,
            session_id=self.session_id,
            event=self.context.event,
            policy_host=self.context.host,
            tool_sources=self.sources,
            run_context=self.context.run_context,
            host_tools_by_name=self.context.host_tools_by_name,
            deadline=time.monotonic() + max(0.0, remaining),
            cancel_event=asyncio.Event(),
            media_cache_dir=media_cache.media_cache_dir,
            media_cache=media_cache,
            image_budget=budget,
            content_safety_response_enabled=self.context.content_safety_response_enabled,
            principal=(chat.platform, self.session_id, chat.sender),
            group_origin=chat.group_origin,
        )


def _guard_for(decision: PermissionDecision) -> SearchGuard:
    media = decision.attachments
    return SearchGuard.build(
        decision.image_read
        or media.enable_video_read
        or media.enable_audio_read
        or media.enable_file_read
    )


def _bridge_inventory(names, profile, host, *, actual=None):
    """Share static provenance checks. Only a real request supplies live tools."""
    manager = getattr(host, "get_llm_tool_manager", None)
    if not names or (not profile and not callable(manager)):
        return names, ()
    inventory = bridge_tools.permission_origins(manager() if callable(manager) else None)
    pins = dict(profile.sources) if profile else {}
    # Legacy unbound sessions may expose request-only tools. An ambiguous
    # catalog entry, unlike an absent entry, is always rejected.
    allowed = tuple(
        name
        for name in names
        if (not profile and name not in inventory)
        or (
            bridge_tools.matches_origin(
                name, inventory, pins, actual.get(name) if actual is not None else None
            )
            and (actual is None or "bridge_tools:" + name not in pins or name in actual)
        )
    )
    sources = tuple(
        ("bridge_tools:" + name, inventory[name]) for name in allowed if name in inventory
    )
    return allowed, sources


def _prepare_bridge(
    context: BridgeContext | None,
    session_id: str | None,
    runtime: PluginRuntimeConfig,
    options: EffectiveProviderOptions,
    profile: Profile | None,
) -> _TurnBridge | None:
    if not (
        session_id
        and runtime.bridge_enabled
        and context
        and context.proven
        and session_id in context.keys
        and context.service
        and context.service.url
    ):
        return None
    chat = context.chat_identity(allow_group=runtime.bridge_allow_group_chat)
    if chat is None:
        return None
    names = bridge_candidates(options, chat.group_origin is not None)
    names, sources = _bridge_inventory(
        names, profile, context.host, actual=context.host_tools_by_name
    )
    return _TurnBridge(context, session_id, chat, names, sources) if names else None


class AgyProcessPool:
    """Manages warm (provider_id, session_id) agy CLI subprocesses and stateless turns."""

    def __init__(
        self,
        config_store: RuntimeConfigStore,
        *,
        data_dir: Path,
        process_factory: ProcessFactoryFn | None = None,
        kill_process_tree_fn: KillProcessTreeFn | None = None,
        clock: Callable[[], float] | None = None,
        mcp_discovery_roots: McpDiscoveryRoots | None = None,
        temp_dir: Path | None = None,
        allowed_attachment_dir: Path | None = None,
        graceful_close_timeout: float = 2.0,
        idle_reap_poll_max_seconds: float = 5.0,
        settings_max_files: int = 128,
        settings_max_age_seconds: float = 86400.0,
        call_log_recorder: CallLogRecorder | None = None,
    ) -> None:
        self._config_store = config_store
        self._data_dir = data_dir
        self._process_factory = process_factory
        self._kill_process_tree_fn = kill_process_tree_fn
        self._clock = clock or time.monotonic
        self._mcp_discovery_roots = mcp_discovery_roots
        self._temp_dir = temp_dir
        self._allowed_attachment_dir = allowed_attachment_dir
        self._graceful_close_timeout = max(0.01, float(graceful_close_timeout))
        self._idle_reap_poll_max_seconds = max(0.01, float(idle_reap_poll_max_seconds))
        self._settings_max_files = max(1, int(settings_max_files))
        self._settings_max_age_seconds = max(0.0, float(settings_max_age_seconds))
        self._call_log_recorder = call_log_recorder
        self._session_tracker = SessionTracker(config_store, call_log_recorder)

        self.circuit_breaker = CircuitBreaker(clock=self._clock)
        self._warm_pool: OrderedDict[tuple[str, str], SessionHandle] = OrderedDict()
        self._active_handles: dict[int, SessionHandle] = {}
        self._pending_warm_spawns: int = 0
        self._session_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._session_lock_refs: dict[tuple[str, str], int] = {}
        self._attachment_notice_index = NoticeIndex()
        self._attachment_leases = get_shared_attachment_leases(self._data_dir / "media_sessions")
        self._pool_lock = asyncio.Lock()
        self._models_without_effort: set[str] = set()
        self._audited_global_settings: bool = False

        self._closing: bool = False
        self._terminated: bool = False
        self._lifecycle_lock = asyncio.Lock()
        self._pool_epoch: int = 0
        self._shutdown_event = asyncio.Event()
        self._in_flight_turns: int = 0
        self._in_flight_drained = asyncio.Event()
        self._in_flight_drained.set()
        self._reaper_task: asyncio.Task[None] | None = None
        self._standby = config_store.standby
        self._standby.owners.add(self)
        self._startup_tasks: set[asyncio.Task] = set()

        initial_cfg = config_store.get()
        self._semaphore_limit = max(1, initial_cfg.max_concurrent_requests)
        self._semaphore = asyncio.Semaphore(self._semaphore_limit)
        self._active_requests = 0

    def _resolve_workspace_dir(self, runtime_cfg: PluginRuntimeConfig) -> Path:
        if runtime_cfg.workspace_dir:
            return Path(runtime_cfg.workspace_dir)
        return self._data_dir / "workspace"

    def _get_semaphore(self, runtime_cfg: PluginRuntimeConfig) -> asyncio.Semaphore:
        target = max(1, runtime_cfg.max_concurrent_requests)
        if target != self._semaphore_limit and self._active_requests == 0:
            self._semaphore_limit = target
            self._semaphore = asyncio.Semaphore(target)
        return self._semaphore

    async def _drain_stderr(self, sp: SessionHandle) -> None:
        stderr = getattr(sp.proc, "stderr", None)
        if stderr is None:
            return
        try:
            while True:
                raw = await stderr.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    sp.stderr_lines.append((sp.stderr_seq, text))
                    sp.stderr_seq += 1
                    logger.debug("[agy stderr pid=%s] %s", getattr(sp.proc, "pid", "?"), text[:300])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("stderr drain stopped for pid=%s: %s", getattr(sp.proc, "pid", "?"), exc)

    async def _drain_stderr_briefly(
        self, sp: SessionHandle, *, timeout: float = _STDERR_DRAIN_WAIT_SECONDS
    ) -> None:
        """Give _drain_stderr a brief window to collect buffered stderr lines on fast exit."""
        stdin = getattr(sp.proc, "stdin", None)
        if stdin is not None and not getattr(stdin, "closed", False):
            is_closing = getattr(stdin, "is_closing", None)
            if not (callable(is_closing) and is_closing()):
                with contextlib.suppress(Exception):
                    stdin.close()
        if sp.stderr_task is not None and not sp.stderr_task.done():
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(sp.stderr_task), timeout=timeout)

    async def _kill_process_tree(self, proc: Any) -> None:
        if isinstance(proc, cli_exec.LinuxProcess):
            await kill_process_tree(proc)
            return
        if getattr(proc, "returncode", None) is not None:
            return
        if self._kill_process_tree_fn is not None:
            with contextlib.suppress(Exception):
                await self._kill_process_tree_fn(proc)
            return
        await kill_process_tree(proc, use_taskkill=self._process_factory is None)

    async def _close_handle(self, sp: SessionHandle, *, force: bool = False) -> None:
        self._active_handles.pop(id(sp), None)
        if sp.closed:
            if sp.stderr_task is not None and not sp.stderr_task.done():
                sp.stderr_task.cancel()
                await asyncio.gather(sp.stderr_task, return_exceptions=True)
            return
        sp.closed = True
        if sp.bridge_service and sp.pending_token:
            sp.bridge_service.discard_bootstrap(sp.pending_token)
            sp.pending_token = ""
        if sp.bridge_service is not None and sp.bridge_slot is not None:
            await sp.bridge_service.revoke_process_slot(sp.bridge_slot.slot_id)

        stdin = getattr(sp.proc, "stdin", None)
        if stdin is not None and not getattr(stdin, "closed", False):
            is_closing = getattr(stdin, "is_closing", None)
            if not (callable(is_closing) and is_closing()):
                with contextlib.suppress(Exception):
                    stdin.close()

        try:
            if force:
                await self._terminate_handle(sp)
                return
            try:
                await asyncio.wait_for(sp.proc.wait(), timeout=self._graceful_close_timeout)
            except Exception:
                with contextlib.suppress(ProcessLookupError, OSError):
                    sp.proc.terminate()
                try:
                    await asyncio.wait_for(sp.proc.wait(), timeout=self._graceful_close_timeout)
                except Exception:
                    await self._kill_process_tree(sp.proc)
        except asyncio.CancelledError:
            # Steering during replacement must stop this request before it claims
            # a standby or writes a superseded prompt to a fresh process.
            await self._run_shielded(self._terminate_handle(sp))
            raise
        finally:
            if isinstance(sp.proc, cli_exec.LinuxProcess):
                sp.proc.close_pipes()
            if sp.stderr_task is not None:
                sp.stderr_task.cancel()
                await asyncio.gather(sp.stderr_task, return_exceptions=True)

    async def _terminate_handle(self, sp: SessionHandle) -> None:
        with contextlib.suppress(ProcessLookupError, OSError):
            sp.proc.terminate()
        await self._kill_process_tree(sp.proc)

    def _get_session_lock(self, key: tuple[str, str]) -> asyncio.Lock:
        lock = self._session_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[key] = lock
        return lock

    @contextlib.asynccontextmanager
    async def _acquire_session_lock(
        self, key: tuple[str, str] | None
    ) -> AsyncGenerator[None, None]:
        if key is None:
            yield
            return
        lock = self._get_session_lock(key)
        self._session_lock_refs[key] = self._session_lock_refs.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._session_lock_refs.get(key, 1) - 1
            if remaining <= 0:
                self._session_lock_refs.pop(key, None)
                self._prune_session_lock(key)
            else:
                self._session_lock_refs[key] = remaining

    def _is_session_locked(self, key: tuple[str, str]) -> bool:
        key_lock = self._session_locks.get(key)
        return (key_lock is not None and key_lock.locked()) or self._session_lock_refs.get(
            key, 0
        ) > 0

    def _prune_session_lock(self, key: tuple[str, str]) -> None:
        key_lock = self._session_locks.get(key)
        if (
            key_lock is not None
            and not key_lock.locked()
            and self._session_lock_refs.get(key, 0) == 0
            and key not in self._warm_pool
        ):
            self._session_locks.pop(key, None)

    def _pop_warm(
        self, key: tuple[str, str], reason: str, call_id: str | None = None
    ) -> SessionHandle:
        """Record only the handle actually leaving the pool, before asynchronous cleanup."""
        handle = self._warm_pool.pop(key)
        idle = None
        if reason in {"idle_timeout", "capacity"}:
            idle = round(max(0.0, self._clock() - handle.last_used_at), 1)
        self._session_tracker.record(handle, reason=reason, idle_seconds=idle, call_id=call_id)
        return handle

    async def _discard_warm_session(
        self,
        key: tuple[str, str],
        expected: SessionHandle | None = None,
        *,
        force: bool = True,
        reason: str = "unknown",
        call_id: str | None = None,
    ) -> None:
        target: SessionHandle | None = None
        async with self._pool_lock:
            current = self._warm_pool.get(key)
            if current is not None and (expected is None or current is expected):
                target = self._pop_warm(key, reason, call_id)
            self._prune_session_lock(key)
        handle_to_close = target if target is not None else expected
        if handle_to_close is not None:
            await self._close_handle(handle_to_close, force=force)

    async def _dispose_handle(
        self,
        warm_key: tuple[str, str] | None,
        handle: SessionHandle | None,
        *,
        force: bool = True,
        reason: str,
        call_id: str | None = None,
    ) -> None:
        if handle is None:
            return
        if warm_key is not None:
            await self._discard_warm_session(
                warm_key, handle, force=force, reason=reason, call_id=call_id
            )
        else:
            await self._close_handle(handle, force=force)

    def _is_handle_expired(self, sp: SessionHandle, runtime_cfg: PluginRuntimeConfig) -> bool:
        deadline = runtime_cfg.idle_deadline(sp.last_used_at)
        return not sp.alive or (deadline is not None and self._clock() >= deadline)

    def _ensure_reaper_started(self, runtime_cfg: PluginRuntimeConfig) -> None:
        if self._closing or runtime_cfg.idle_ttl_seconds <= 0:
            return
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        self._reaper_task = asyncio.create_task(self._idle_reaper_loop())

    async def _idle_reaper_loop(self) -> None:
        try:
            while not self._closing:
                runtime_cfg = self._config_store.get()
                ttl = runtime_cfg.idle_ttl_seconds
                async with self._pool_lock:
                    if not self._warm_pool or ttl <= 0:
                        return
                    now = self._clock()
                    delays = [
                        max(0.0, (sp.last_used_at + ttl) - now)
                        for k, sp in self._warm_pool.items()
                        if not self._is_session_locked(k)
                    ]
                if not delays:
                    sleep_for = min(float(ttl), self._idle_reap_poll_max_seconds)
                else:
                    min_delay = min(delays)
                    if min_delay <= 0.0:
                        await self._evict_idle_and_excess(runtime_cfg, reserve_for_spawn=False)
                        continue
                    sleep_for = min(max(min_delay, 0.01), self._idle_reap_poll_max_seconds)
                await asyncio.sleep(sleep_for)
                await self._evict_idle_and_excess(self._config_store.get(), reserve_for_spawn=False)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Idle warm reaper loop exited unexpectedly.", exc_info=True)

    async def _evict_idle_and_excess(
        self,
        runtime_cfg: PluginRuntimeConfig,
        *,
        reserve_for_spawn: bool = False,
    ) -> bool:
        """Evict expired/excess warm sessions; reserve a slot when reserve_for_spawn=True."""
        to_close: list[SessionHandle] = []
        reserved = False
        async with self._pool_lock:
            expired_keys = [
                k
                for k, sp in self._warm_pool.items()
                if not self._is_session_locked(k) and self._is_handle_expired(sp, runtime_cfg)
            ]
            for k in expired_keys:
                reason = "idle_timeout" if self._warm_pool[k].alive else "process_dead"
                to_close.append(self._pop_warm(k, reason))
                self._prune_session_lock(k)

            limit = runtime_cfg.max_warm_processes
            while (
                (len(self._warm_pool) + self._pending_warm_spawns >= limit)
                if reserve_for_spawn
                else (len(self._warm_pool) > limit)
            ):
                evict_key = next(
                    (k for k in self._warm_pool if not self._is_session_locked(k)),
                    None,
                )
                if evict_key is None:
                    break
                to_close.append(self._pop_warm(evict_key, "capacity"))
                self._prune_session_lock(evict_key)

            if reserve_for_spawn and (len(self._warm_pool) + self._pending_warm_spawns) < limit:
                self._pending_warm_spawns += 1
                reserved = True

        remaining = iter(to_close)
        try:
            for sp in remaining:
                await self._close_handle(sp, force=False)
            await self._prune_after_eviction(reserve_for_spawn, bool(to_close))
        except BaseException:
            # The caller only owns the reservation once this method returns.
            if reserved:
                self._pending_warm_spawns = max(0, self._pending_warm_spawns - 1)
            for sp in remaining:
                await self._run_shielded(self._close_handle(sp, force=True))
            raise
        return reserved

    async def _prune_after_eviction(self, reserve_for_spawn: bool, evicted: bool) -> None:
        if evicted:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(
                    prune_settings_files,
                    self._data_dir / "settings",
                    protected_paths=self._collect_protected_settings_paths(),
                    max_files=self._settings_max_files,
                    max_age_seconds=self._settings_max_age_seconds,
                )
        if (reserve_for_spawn or evicted) and (self._data_dir / "workspace_bridges").is_dir():
            with contextlib.suppress(OSError):
                await asyncio.to_thread(prune_bridge_workspaces, self._data_dir, ())

    def _collect_protected_media_dirs(self, extra: Path | None = None) -> tuple[Path, ...]:
        dirs: list[Path] = []
        if extra is not None:
            dirs.append(extra)
        for sp in self._warm_pool.values():
            if sp.media_cache_dir is not None:
                dirs.append(sp.media_cache_dir)
        for pool in self._standby.owners:
            for sp in pool._active_handles.values():
                if sp.media_cache_dir is not None:
                    dirs.append(sp.media_cache_dir)
        return tuple(dirs)

    def _collect_protected_settings_paths(self, extra: Path | None = None) -> tuple[Path, ...]:
        paths: list[Path] = []
        if extra is not None:
            paths.append(extra)
        for sp in self._warm_pool.values():
            if sp.settings_path is not None:
                paths.append(sp.settings_path)
        for pool in self._standby.owners:
            for sp in pool._active_handles.values():
                if sp.settings_path is not None:
                    paths.append(sp.settings_path)
        return tuple(paths)

    @staticmethod
    async def _run_shielded(coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def _cleanup_turn_handle(
        self,
        warm_key: tuple[str, str] | None,
        active_handle: SessionHandle,
        *,
        is_stateless: bool,
        pooled: bool,
        collector: TurnTelemetryCollector,
        reused: bool,
    ) -> None:
        turn_completed = collector.turn_completed
        if not (is_stateless or not pooled or not turn_completed or self._closing):
            return
        reason = self._turn_retirement_reason(collector, active_handle)
        await self._dispose_handle(
            warm_key if pooled else None,
            active_handle,
            force=not turn_completed or self._closing,
            reason=reason,
            call_id=collector.call_id if collector.attempt_written else None,
        )
        if reused and not turn_completed:
            logger.debug("Discarded interrupted warm session for %s", warm_key)

    def _turn_retirement_reason(
        self, collector: TurnTelemetryCollector, handle: SessionHandle | None
    ) -> str:
        if self._closing:
            return "shutdown" if self._terminated else "reset"
        if collector.terminal_status == "aborted":
            return (
                "cancelled_after_write" if collector.attempt_written else "cancelled_before_write"
            )
        if collector.terminal_status == "timeout":
            return "timeout"
        return "process_dead" if handle and not handle.alive else "turn_error"

    def _prepare_security_setup(
        self,
        runtime_cfg: PluginRuntimeConfig,
        *,
        enable_url_read: bool,
        enabled_mcp_servers: tuple[str, ...] | None = None,
        bridge_enabled_for_turn: bool = False,
        media_scope: str,
        fresh: bool = False,
        sources: tuple[tuple[str, str], ...] = (),
        guard: SearchGuard | None = None,
    ) -> _TurnSecuritySetup:
        ws_dir = self._resolve_workspace_dir(runtime_cfg)
        if bridge_enabled_for_turn or guard:
            ws_dir.mkdir(parents=True, exist_ok=True)
            validate_clean_workspace(ws_dir)
            workspace_dir = ws_dir.resolve()
        else:
            workspace_dir = init_workspace(ws_dir).workspace_dir

        if not is_valid_media_scope(media_scope):
            raise AgyProviderError(f"Invalid media session scope: {media_scope!r}")
        raw_sessions_root = self._data_dir / "media_sessions"
        raw_sessions_root.mkdir(parents=True, exist_ok=True)
        media_sessions_root = raw_sessions_root.resolve()
        raw_session_media = media_sessions_root / media_scope
        raw_session_media.mkdir(parents=True, exist_ok=not fresh)
        session_media_dir = raw_session_media.resolve()
        if session_media_dir != raw_session_media:
            raise AgyProviderError(f"Invalid media session scope: {media_scope!r}")

        roots = self._mcp_discovery_roots or McpDiscoveryRoots.default(workspace_dir)
        if not self._audited_global_settings:
            audit_global_settings(roots.global_settings_path)
            self._audited_global_settings = True

        discovery = discover_mcp_servers(roots)
        effective_mcp = (
            runtime_cfg.enabled_mcp_servers if enabled_mcp_servers is None else enabled_mcp_servers
        )
        effective_mcp = filter_native_mcp(effective_mcp, discovery.native_origins(), dict(sources))
        exec_workspace_dir = workspace_dir
        native_mcp = effective_mcp
        bridge_workspace = None
        if bridge_enabled_for_turn or guard:
            if guard and search_guard.has_local_hooks(workspace_dir):
                # Do not replace or silently discard the operator's local hooks.
                raise SearchUnavailable("local_hooks")
            bridge_workspace = ensure_bridge_workspace(
                workspace_dir,
                self._data_dir,
                effective_mcp,
                lease=True,
                include_bridge=bridge_enabled_for_turn,
                guard=guard,
            )
            exec_workspace_dir = bridge_workspace.workspace_dir
            if bridge_enabled_for_turn:
                effective_mcp = (*effective_mcp, "astrbot_bridge")
        elif not effective_mcp and discovery.workspace_server_ids:
            nomcp_dir = (self._data_dir / "workspace_nomcp").resolve()
            if nomcp_dir != workspace_dir:
                exec_workspace_dir = ensure_nomcp_workspace(nomcp_dir).workspace_dir

        settings_dict = build_settings_dict(
            workspace_dir=exec_workspace_dir,
            enable_url_read=enable_url_read,
            disable_slash_commands=bool(guard) or runtime_cfg.disable_slash_commands,
            enabled_mcp_servers=effective_mcp,
            discovered_mcp_ids=discovery.server_ids,
            temp_dir=self._temp_dir,
            media_cache_dir=session_media_dir,
        )
        settings_dir = self._data_dir / "settings"
        settings_path, settings_hash = write_settings_file(
            settings_dir, exec_workspace_dir, settings_dict
        )
        return _TurnSecuritySetup(
            workspace_dir=exec_workspace_dir,
            media_cache_dir=session_media_dir,
            media_sessions_root=media_sessions_root,
            media_scope=media_scope,
            settings_path=settings_path,
            settings_hash=settings_hash,
            mcp_sources_hash=discovery.sources_hash,
            bridge_workspace=bridge_workspace,
            search_guard=guard,
            deny_rules=tuple(settings_dict["permissions"]["deny"]),
            native_mcp=native_mcp,
        )

    async def _spawn_session(
        self,
        *,
        key: tuple[str, str] | None,
        agy_cmd: Sequence[str],
        setup: _TurnSecuritySetup,
        cli_model: str,
        cli_effort: str,
        agent: str,
        proxy: str,
        sandbox: bool,
        disable_slash_commands: bool,
        disable_auto_update: bool,
        config_sig: str,
        system_hash: str,
        astrbot_conversation_id: str | None,
        bridge_service: BridgeService | None,
        bridge_identity: tuple[str, str] | None,
        enabled_bridge_tools: tuple[str, ...],
        chat_scope: tuple[str, str, str] | None,
        standby: bool = False,
    ) -> SessionHandle:
        if setup.search_guard:
            # A queued request might outlive an automatic CLI update.
            verified = await asyncio.to_thread(
                search_guard.verified_executable,
                agy_cmd[0],
                disable_auto_update=disable_auto_update,
            )
            if verified != agy_cmd[0]:
                raise SearchUnavailable("executable")
        args = build_cli_args(
            agy_cmd,
            settings_path=setup.settings_path,
            cli_model=cli_model,
            cli_effort=cli_effort,
            agent=agent,
            sandbox=sandbox,
            disable_slash_commands=disable_slash_commands,
            add_dirs=(setup.media_cache_dir,),
        )
        env = build_subprocess_env(
            proxy,
            disable_auto_update=disable_auto_update,
            extra_env={
                "AGY_MEDIA_SESSION_DIR": str(setup.media_cache_dir),
                "AGY_MEDIA_SESSION_SCOPE": setup.media_scope,
            },
        )
        cwd = str(setup.workspace_dir)
        # Bridge credentials are issued only by this pool, including nested launches.
        env.pop("AGY_BRIDGE_URL", None)
        env.pop("AGY_BRIDGE_BOOTSTRAP_TOKEN", None)
        slot = None
        pending = ""
        if bridge_service is not None and standby:
            pending = bridge_service.reserve_bootstrap()
            env.update(AGY_BRIDGE_URL=bridge_service.url, AGY_BRIDGE_BOOTSTRAP_TOKEN=pending)
        elif bridge_service is not None and bridge_identity is not None:
            slot = bridge_service.allocate_process_slot(
                *bridge_identity, enabled_bridge_tools, setup.media_cache_dir, chat_scope=chat_scope
            )
            env.update(
                AGY_BRIDGE_URL=bridge_service.url, AGY_BRIDGE_BOOTSTRAP_TOKEN=slot.bootstrap_token
            )

        try:
            launch = self._process_factory or cli_exec.spawn_managed_process
            subprocess_options = (
                {}
                if self._process_factory
                else {
                    "stdin": asyncio.subprocess.PIPE,
                    "stdout": asyncio.subprocess.PIPE,
                    "stderr": asyncio.subprocess.PIPE,
                }
            )
            proc = await launch(
                *args,
                cwd=cwd,
                env=env,
                limit=_STREAM_READER_LIMIT,
                **subprocess_options,
            )
        except BaseException:
            if bridge_service and pending:
                bridge_service.discard_bootstrap(pending)
            if bridge_service is not None and slot is not None:
                await self._run_shielded(bridge_service.revoke_process_slot(slot.slot_id))
            raise

        sp = SessionHandle(
            key=key,
            proc=proc,
            config_sig=config_sig,
            system_hash=system_hash,
            astrbot_conversation_id=astrbot_conversation_id,
            last_used_at=self._clock(),
            media_cache_dir=setup.media_cache_dir,
            settings_path=setup.settings_path,
            bridge_service=bridge_service,
            bridge_slot=slot,
            pending_token=pending,
            bridge_workspace=setup.bridge_workspace,
            search_guard=setup.search_guard,
        )
        sp.stderr_task = asyncio.create_task(self._drain_stderr(sp))
        self._active_handles[id(sp)] = sp
        return sp

    def standby_allowed(self, launch, cfg):
        if (
            self._closing
            or self._terminated
            or not cfg.prewarm_enabled
            or not launch.resolved.cli_model
            or launch.provider_id in cfg.prewarm_excluded
            or self._config_store.generation != launch.generation
        ):
            return False
        runtime = self._config_store.permissions
        if runtime:
            state = runtime.store.state
            if (
                runtime.store.closed
                or state.status == "blocked"
                or state.policies.revision != launch.revision
            ):
                return False
        return True

    def schedule_startup(self, provider):
        cfg, generation = self._config_store.snapshot()
        pid = provider.get("id")
        if not cfg.prewarm_enabled or pid in cfg.prewarm_excluded or self._terminated:
            return
        for row in cfg.prewarm_startup:
            parts = row.split("|", 2)
            if len(parts) != 3 or parts[2] != pid or parts[0] not in {"group", "private"}:
                continue
            task = asyncio.create_task(
                self._startup(provider, parts[1] or None, parts[0] == "group", cfg, generation),
                context=Context(),
            )
            self._startup_tasks.add(task)
            task.add_done_callback(self._startup_tasks.discard, context=Context())

    async def _startup(self, provider, cid, group, cfg, generation):
        try:
            runtime = self._config_store.permissions
            policies = runtime.store.state.policies if runtime else PermissionSet()
            if cid and (
                not runtime
                or cid not in {row["id"] for row in runtime.host.astrbot_config_mgr.get_conf_list()}
            ):
                return
            decision = resolve_permissions(provider, cfg, policies, config_id=cid, is_group=group)
            profile = policies.select(cid)
            model = str(provider.get("model") or "").strip()
            extra = provider.get("custom_extra_body")
            resolved = resolve_cli_model_and_effort(
                model,
                default_effort=cfg.default_effort,
                custom_extra_body=extra if isinstance(extra, Mapping) else None,
                models_without_effort=self._models_without_effort,
            )
            opts = decision.options
            guard = None
            if decision.search_web:
                cmd = tuple(resolve_agy_command(cfg.executable))
            else:
                if search_guard.support(decision, model, sandbox=cfg.sandbox) != "check_on_start":
                    return
                verified = await asyncio.to_thread(
                    search_guard.verified_executable,
                    cfg.executable,
                    disable_auto_update=cfg.disable_auto_update,
                )
                if not verified:
                    return
                cmd = (verified,)
                guard = _guard_for(decision)
                opts = replace(opts, agent=guard.agent)
            names, _ = _bridge_inventory(
                decision.bridge_tools, profile, runtime.host if runtime else None
            )
            bridge = self._config_store.bridge_service if names else None
            if names and not (bridge and bridge.url):
                return
            launch = Launch(
                provider["id"],
                model,
                resolved,
                opts,
                cmd,
                guard,
                profile.sources if profile else (),
                decision.image_read,
                bridge,
                names,
                decision.revision,
                generation,
            )
            self._standby.request(self, launch, cfg, pin=True)
        except Exception as exc:
            logger.warning("[agy] 跳过无法初始化的预热组合 (%s)", type(exc).__name__)

    async def apply_warm_limits(self):
        cfg = self._config_store.get()
        await self._evict_idle_and_excess(cfg)
        if self._warm_pool:
            self._ensure_reaper_started(cfg)

    async def clear_standby(self):
        tasks = tuple(self._startup_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._standby.clear(self)

    async def start_blank(self, launch: Launch, cfg, stop):
        # No chat identifiers, prompt or active permissions are attached at startup.
        self.circuit_breaker.check()
        scope = "p_" + uuid.uuid4().hex
        setup = await asyncio.to_thread(
            self._prepare_security_setup,
            cfg,
            enable_url_read=launch.options.enable_url_read,
            enabled_mcp_servers=launch.options.enabled_mcp_servers,
            bridge_enabled_for_turn=bool(launch.bridge),
            media_scope=scope,
            fresh=True,
            sources=launch.sources,
            guard=launch.guard,
        )
        handle = None
        try:
            if stop.is_set() or not self.standby_allowed(launch, cfg):
                raise asyncio.CancelledError
            handle = await self._spawn_session(
                key=None,
                agy_cmd=launch.command,
                setup=setup,
                cli_model=launch.resolved.cli_model,
                cli_effort=launch.resolved.cli_effort,
                agent=launch.options.agent,
                proxy=launch.options.proxy,
                sandbox=cfg.sandbox,
                disable_slash_commands=bool(launch.guard) or cfg.disable_slash_commands,
                disable_auto_update=cfg.disable_auto_update,
                config_sig=launch.signature(cfg, setup),
                system_hash="",
                astrbot_conversation_id=None,
                bridge_service=launch.bridge,
                bridge_identity=None,
                enabled_bridge_tools=(),
                chat_scope=None,
                standby=True,
            )
            deadline = self._clock() + 40
            if launch.guard:
                await self._verify_guard_init(handle, setup, launch.resolved, deadline, stop)
            else:
                for _ in range(5):
                    raw = await await_io(
                        handle.proc.stdout.readline(),
                        deadline=deadline,
                        clock=self._clock,
                        is_closing=lambda: self._closing,
                        shutdown_event=self._shutdown_event,
                        abort_signal=stop,
                    )
                    if not search_guard.is_startup_notice(raw):
                        break
                event = json.loads(raw)
                init = event["init"]
                if (
                    event["event"] != "init"
                    or init["model"] != launch.resolved.cli_model
                    or Path(init["cwd"]).resolve(strict=True) != setup.workspace_dir
                ):
                    raise ValueError("CLI startup mismatch")
                handle.agy_conversation_id = str(event.get("conversation_id") or "")
            return handle, setup
        except BaseException:
            await self.discard_blank(handle, setup)
            raise

    async def discard_blank(self, handle, setup):
        if handle:
            await self._close_handle(handle, force=True)
        with contextlib.suppress(OSError):
            setup.settings_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            setup.media_cache_dir.rmdir()

    async def _claim_blank(self, launch, cfg, setup, warm_key, chat_scope, trace):
        blank = self._standby.take(self, launch, cfg, trace)
        if blank is None:
            return None
        handle, ready = blank
        try:
            if (
                ready.workspace_dir != setup.workspace_dir
                or ready.mcp_sources_hash != setup.mcp_sources_hash
                or ready.native_mcp != setup.native_mcp
                or ready.deny_rules != setup.deny_rules
                or ready.media_cache_dir != setup.media_sessions_root / ready.media_scope
                or ready.media_cache_dir.resolve(strict=True) != ready.media_cache_dir
                or any(ready.media_cache_dir.iterdir())
                or hashlib.sha256(ready.settings_path.read_bytes()).hexdigest()
                != ready.settings_hash
            ):
                raise ValueError("Standby settings changed")
            if launch.bridge:
                if not warm_key:
                    raise ValueError("Missing Bridge identity")
                handle.bridge_slot = launch.bridge.allocate_process_slot(
                    *warm_key,
                    launch.tools,
                    ready.media_cache_dir,
                    chat_scope=chat_scope,
                    pending_token=handle.pending_token,
                )
                handle.pending_token = ""
        except (OSError, ValueError):
            trace["standby"] = "invalid"
            await self._run_shielded(self.discard_blank(handle, ready))
            return None
        handle.from_standby = True
        # Only a validated transfer creates demand. The new task owns no chat data.
        trace["standby"] = "hit"
        trace["refill"] = self._standby.request(self, launch, cfg, claimed=True)
        return blank

    async def _acquire_or_spawn_handle(
        self,
        *,
        warm_key: tuple[str, str] | None,
        turn_epoch: int,
        payload: ContextSyncPayload,
        session_id: str | None,
        conversation_id: str | None,
        persist: bool,
        runtime_cfg: PluginRuntimeConfig,
        launch: Launch,
        allow_standby: bool,
        trace: dict[str, Any],
        setup: _TurnSecuritySetup,
        chat_scope: tuple[str, str, str] | None,
    ) -> tuple[SessionHandle, ContextSyncPlan, bool, bool, _TurnSecuritySetup]:
        """Return the handle, sync plan, reuse flags and actual process workspace."""
        config_sig = launch.signature(runtime_cfg, setup)
        bridge_service = launch.bridge
        if self._closing or turn_epoch != self._pool_epoch:
            raise AgyProviderError("agy 进程池正在关闭或已重置")

        existing_warm: SessionHandle | None = None
        expired_warm: SessionHandle | None = None
        if warm_key is not None:
            async with self._pool_lock:
                cand = self._warm_pool.get(warm_key)
                if cand is not None:
                    slot = cand.bridge_slot
                    if self._is_handle_expired(cand, runtime_cfg):
                        reason = "idle_timeout" if cand.alive else "process_dead"
                        expired_warm = self._pop_warm(warm_key, reason)
                    elif cand.bridge_service is not bridge_service or (
                        slot is not None
                        and (slot.tainted or slot.revoked or slot.chat_scope != chat_scope)
                    ):
                        expired_warm = self._pop_warm(warm_key, "bridge_invalid")
                    else:
                        existing_warm = cand
        warm_snapshot: WarmSessionSnapshot | None = None
        if expired_warm is not None:
            if not expired_warm.alive:
                warm_snapshot = expired_warm.to_snapshot()
            await self._close_handle(expired_warm, force=False)
        elif existing_warm is not None:
            warm_snapshot = existing_warm.to_snapshot()

        plan = plan_context_sync(
            payload,
            session_id=session_id,
            conversation_id=conversation_id,
            current_config_sig=config_sig,
            max_turns_per_session=runtime_cfg.max_turns_per_session,
            warm_session=warm_snapshot,
            persist=persist,
        )

        trace["warm_reason"] = plan.cold_reason
        if not allow_standby:
            trace["standby"] = (
                "disabled"
                if not runtime_cfg.prewarm_enabled
                else "excluded"
                if launch.provider_id in runtime_cfg.prewarm_excluded
                else "bypass"
            )
        if plan.cold_reason == "prefix_mismatch" and warm_snapshot is not None:
            previous = warm_snapshot.committed_fps
            incoming = payload.incoming_fps
            matched = 0
            for old, new in zip(previous, incoming, strict=False):
                if old != new:
                    break
                matched += 1
            trace.update(matched=matched, committed=len(previous), incoming=len(incoming))

        if plan.warm_hit and existing_warm is not None:
            trace["standby"] = "warm"
            async with self._pool_lock:
                if self._warm_pool.get(warm_key) is existing_warm:
                    self._warm_pool.move_to_end(warm_key)
            return existing_warm, plan, True, True, setup

        if existing_warm is not None and warm_key is not None:
            await self._discard_warm_session(
                warm_key, existing_warm, force=False, reason=plan.cold_reason or "unknown"
            )

        reserved_slot = False
        if warm_key is not None:
            reserved_slot = await self._evict_idle_and_excess(runtime_cfg, reserve_for_spawn=True)

        handle: SessionHandle | None = None
        pooled = False
        handed_off = False
        try:
            blank = (
                await self._claim_blank(launch, runtime_cfg, setup, warm_key, chat_scope, trace)
                if allow_standby
                else None
            )
            if blank:
                handle, setup = blank
                handle.key = warm_key if reserved_slot else None
                handle.system_hash = payload.system_hash
                handle.astrbot_conversation_id = conversation_id
            else:
                handle = await self._spawn_session(
                    key=warm_key if reserved_slot else None,
                    agy_cmd=launch.command,
                    setup=setup,
                    cli_model=launch.resolved.cli_model,
                    cli_effort=launch.resolved.cli_effort,
                    agent=launch.options.agent,
                    proxy=launch.options.proxy,
                    sandbox=runtime_cfg.sandbox,
                    disable_auto_update=runtime_cfg.disable_auto_update,
                    disable_slash_commands=bool(setup.search_guard)
                    or runtime_cfg.disable_slash_commands,
                    config_sig=config_sig,
                    system_hash=payload.system_hash,
                    astrbot_conversation_id=conversation_id,
                    bridge_service=bridge_service,
                    bridge_identity=warm_key,
                    enabled_bridge_tools=launch.tools,
                    chat_scope=chat_scope,
                )
            if self._closing or turn_epoch != self._pool_epoch:
                stale_early = handle
                handle = None
                await self._run_shielded(self._close_handle(stale_early, force=True))
                raise AgyProviderError("agy 进程池正在关闭或已重置")

            if warm_key is not None and reserved_slot:
                async with self._pool_lock:
                    self._pending_warm_spawns = max(0, self._pending_warm_spawns - 1)
                    reserved_slot = False
                    if self._closing or turn_epoch != self._pool_epoch:
                        stale = handle
                        handle = None
                    else:
                        stale = None
                        self._warm_pool[warm_key] = handle
                        self._warm_pool.move_to_end(warm_key)
                        pooled = True
                if stale is not None:
                    await self._run_shielded(self._close_handle(stale, force=True))
                    raise AgyProviderError("agy 进程池正在关闭或已重置")
                self._ensure_reaper_started(runtime_cfg)

            handed_off = True
            assert handle is not None
            return handle, plan, False, pooled, setup
        except BaseException:
            if handle is not None and not handed_off:
                await self._run_shielded(self._close_handle(handle, force=True))
            raise
        finally:
            if reserved_slot:
                self._pending_warm_spawns = max(0, self._pending_warm_spawns - 1)

    async def _prepare_permissions(
        self,
        runtime_cfg: PluginRuntimeConfig,
        provider_config: Mapping[str, Any],
        effective_model: str,
        system_prompt: str | None,
        collector: TurnTelemetryCollector,
        summary_only: bool = False,
    ) -> _TurnPermissions | None:
        """Capture once before any awaits. A blocked turn never reaches the process pool."""
        policy_runtime = self._config_store.permissions
        policies, config_id, blocked = (
            policy_runtime.capture() if policy_runtime else (PermissionSet(), None, False)
        )
        decision = resolve_permissions(
            provider_config,
            runtime_cfg,
            policies,
            config_id=config_id,
            is_group=None,
            summary_only=summary_only,
        )
        guard = None
        verified = None
        if blocked:
            collector.mark_blocked(policy_runtime.blocked_reason, policies.revision)
            return None
        profile = policies.select(config_id)
        collector.capture_policy(
            decision, profile, bound=any(cid == config_id for cid, _ in policies.bindings)
        )
        if not decision.search_web:
            support = search_guard.support(decision, effective_model, sandbox=runtime_cfg.sandbox)
            if support == "check_on_start":
                verified = await asyncio.to_thread(
                    search_guard.verified_executable,
                    runtime_cfg.executable,
                    disable_auto_update=runtime_cfg.disable_auto_update,
                )
            if verified:
                guard = _guard_for(decision)
                system_prompt = (
                    system_prompt or ""
                ) + "\n当前会话未开放原生联网搜索。请勿声称已进行搜索。"
            else:
                reason = "executable" if support == "check_on_start" else support
                collector.mark_blocked("search_" + reason, decision.revision)
                logger.warning(
                    "[agy] 禁搜请求已在发送前拦截，原因=%s，模型=%.100r，策略修订=%d。"
                    "请在 AGY CLI 的生效预览中核对模型和运行条件。",
                    reason,
                    effective_model,
                    decision.revision,
                )
                return None
        rules = dict(profile.rules) if profile else {}
        strict_durations = frozenset(k for k in ("video", "audio") if rules.get(f"max_{k}_seconds"))
        if "read_url" in decision.restricted_fields:
            system_prompt = (
                system_prompt or ""
            ) + "\n当前会话未开放原生网页读取。请勿声称已访问未读取的网页。"
        return _TurnPermissions(decision, profile, guard, verified, strict_durations, system_prompt)

    async def _verify_guard_init(
        self,
        handle: SessionHandle,
        setup: _TurnSecuritySetup,
        resolved: ResolvedCliModelEffort,
        deadline: float,
        abort_signal: asyncio.Event | None,
    ) -> None:
        """Check the exact model passed to this process, including effort overrides."""
        guard = setup.search_guard
        assert guard is not None
        init_deadline = min(deadline, self._clock() + 40)
        try:
            for _ in range(5):
                raw = await await_io(
                    handle.proc.stdout.readline(),
                    deadline=init_deadline,
                    clock=self._clock,
                    is_closing=lambda: self._closing,
                    shutdown_event=self._shutdown_event,
                    abort_signal=abort_signal,
                )
                if not search_guard.is_startup_notice(raw):
                    handle.agy_conversation_id = guard.verify_init(
                        raw, setup.workspace_dir, resolved.cli_model
                    )
                    return
            raise SearchUnavailable("init")
        except TimeoutError as exc:
            raise SearchUnavailable("init_timeout") from exc
        except (ValueError, OSError) as exc:
            raise SearchUnavailable("init") from exc

    def _remember_attachment_notices(
        self,
        payload: ContextSyncPayload,
        notice_scope: tuple[str, str],
        attachment_notice_request_id: str | None,
    ) -> ContextSyncPayload:
        """Retain only notices confirmed by this input and preserve their original spans."""
        current_notices = tuple(
            dict.fromkeys(text for msg in payload.messages for text in msg.attachment_notices)
        )
        observed_notices = tuple(
            dict.fromkeys(
                text
                for msg in payload.messages
                for part in msg.parts
                for text in part.confirmed_notices
            )
        )
        # Candidates that were not observed in this input must not
        # refresh LRU age or evict the newly confirmed current notice.
        known = self._attachment_notice_index.remember(notice_scope, observed_notices)
        owner = next((m for m in payload.messages if m.steered_source), None)
        if owner is None and payload.messages:
            owner = payload.messages[-1]
        if owner and owner.role == "user":
            self._attachment_notice_index.remember_message(
                notice_scope,
                attachment_notice_request_id or uuid.uuid4().hex,
                ((part.text, part.confirmed_spans) for part in owner.parts if part.kind == "text"),
                persistent_parts=(
                    (part.text, part.confirmed_spans)
                    for index, part in enumerate(owner.parts)
                    if part.kind == "text" and index not in owner.stripped_indices
                ),
            )
        notices = tuple(dict.fromkeys((*known, *current_notices)))
        return replace(
            payload,
            messages=tuple(replace(msg, attachment_notices=notices) for msg in payload.messages),
        )

    def record_summary_stop(self, provider_config, model, info, reason):
        logger.warning("[agy] AstrBot 摘要未发出，操作 %s，原因 %s。", info["id"], reason)
        runtime = self._config_store.get()
        if runtime.call_log_enabled:
            collector = TurnTelemetryCollector(
                runtime_cfg=runtime,
                clock=self._clock,
                provider_id=str(provider_config.get("id") or "agy_cli"),
                effective_model=model,
                session_id=None,
                conversation_id=None,
                is_stream=False,
                is_stateless=True,
                pool_recorder=self._call_log_recorder,
            )
            collector.diagnostics["summary"] = dict(info, reason=reason)
            collector.mark_exception(AgyProviderError("summary_" + reason))
            collector.terminal_error_kind = "summary_" + reason
            collector.emit_once()

    def record_skipped_caption(
        self,
        provider_id: str,
        model: str,
        reason: str,
        revision: int,
        *,
        profile: Profile | None,
        bound: bool,
        count: int,
        caption_source: str | None = None,
    ) -> None:
        runtime = self._config_store.get()
        if runtime.call_log_enabled:
            collector = TurnTelemetryCollector(
                runtime_cfg=runtime,
                clock=self._clock,
                provider_id=provider_id,
                effective_model=model,
                session_id=None,
                conversation_id=None,
                is_stream=False,
                is_stateless=True,
                caption_source=caption_source,
                pool_recorder=self._call_log_recorder,
            )
            if profile and reason == "caption_disabled":
                collector.capture_caption_block(profile, bound=bound, count=count)
            collector.mark_blocked(reason, revision)

    async def stream_turn(
        self,
        *,
        provider_id: str,
        provider_config: Mapping[str, Any],
        prompt: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
        image_urls: Sequence[str] | None = None,
        audio_urls: Sequence[str] | None = None,
        replay_rounds: ReplayRounds | None = None,
        attachment_offset: int = 0,
        attachment_sources: Sequence[tuple[str, str]] = (),
        proactive_attachments: tuple[ProactiveAttachment, ...] = (),
        attachment_notices: Sequence[str] = (),
        attachment_notice_origins: Sequence[tuple[int, str]] = (),
        attachment_notice_request_id: str | None = None,
        attachment_notice_conversation_id: str | None = None,
        contexts: Sequence[Any] | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        extra_user_content_parts: Sequence[Any] | None = None,
        request_max_retries: int | None = None,
        abort_signal: asyncio.Event | None = None,
        persist: bool = True,
        on_progress_text: Callable[[str], Awaitable[bool]] | None = None,
        is_stream: bool = False,
        bridge_context: BridgeContext | None = None,
        debounce_seconds: float = 0,
        caption_source: str | None = None,
        summary: SummaryStep | None = None,
    ) -> AsyncGenerator[LLMResponse, None]:
        """Execute one chat turn, yielding streaming chunks and a unique terminal response."""
        # A reset while the executable version is being checked invalidates this turn.
        turn_epoch = self._pool_epoch
        runtime_cfg, generation = self._config_store.snapshot()
        restricted = summary is not None and summary.restricted
        if restricted:
            if persist or session_id or not prompt or contexts or is_stream:
                raise AgyProviderError("invalid_summary_request")
            bridge_context = on_progress_text = None
            runtime_cfg = replace(
                runtime_cfg,
                prewarm_enabled=False,
                empty_reply_retry=False,
                send_pre_tool_progress=False,
                call_log_record_prompt=False,
                call_log_record_raw_contexts=False,
                call_log_record_response=False,
                call_log_record_thinking=False,
                call_log_record_tools=False,
            )
        is_stateless = (not session_id) or (persist is False)
        effective_model = (model or "").strip() or str(provider_config.get("model") or "").strip()
        attempt_state = PromptAttemptState()
        collector = TurnTelemetryCollector(
            runtime_cfg=runtime_cfg,
            clock=self._clock,
            provider_id=provider_id,
            effective_model=effective_model,
            session_id=session_id,
            conversation_id=conversation_id,
            is_stream=is_stream,
            is_stateless=is_stateless,
            caption_source=caption_source,
            pool_recorder=self._call_log_recorder,
            attempt_state=attempt_state,
        )
        active_handle: SessionHandle | None = None
        attachment_manager: TurnAttachmentManager | None = None
        if summary is not None:
            collector.diagnostics["summary"] = summary.info

        try:
            # Let the host restart on steering before acquiring a session, process or slot.
            if (
                debounce_seconds > 0
                and not is_stateless
                and _connectivity.get() is not asyncio.current_task()
            ):
                collector.begin_wait("debounce_ms")
                try:
                    await await_io(
                        asyncio.sleep(debounce_seconds),
                        deadline=float("inf"),
                        clock=self._clock,
                        is_closing=lambda: self._closing or self._terminated,
                        shutdown_event=self._shutdown_event,
                        abort_signal=abort_signal,
                    )
                except (asyncio.CancelledError, RequestAbortedError) as exc:
                    collector.initial_cold_reason = "debounced"
                    collector.mark_cancelled(exc)
                    collector.terminal_error_message = "防抖等待期间取消，未向 CLI 提交"
                    raise
                finally:
                    collector.end_wait()
                runtime_cfg, generation = self._config_store.snapshot()
            allow_standby = (
                runtime_cfg.prewarm_enabled
                and provider_id not in runtime_cfg.prewarm_excluded
                and _connectivity.get() is not asyncio.current_task()
            )
            if restricted:
                summary.check(self._config_store)
            prepared = await self._prepare_permissions(
                runtime_cfg, provider_config, effective_model, system_prompt, collector, restricted
            )
            if prepared is None:
                if _connectivity.get() is asyncio.current_task() or is_stateless:
                    raise AgyProviderError("权限限制暂时无法安全执行")
                yield LLMResponse(
                    role="assistant",
                    result_chain=MessageChain(
                        [Comp.Plain("当前会话暂时无法按权限要求提供服务，请联系管理员。")]
                    ),
                    is_chunk=False,
                )
                return
            decision = prepared.decision
            profile = prepared.profile
            guard = prepared.guard
            budget = ImageBudget(decision.max_images_per_turn if decision.image_read else 0)
            warm_key = None if is_stateless else (provider_id, str(session_id))
            if self._terminated or self._closing:
                raise AgyProviderError("agy 进程池已关闭")

            media_scope = compute_media_scope(
                session_id,
                conversation_id,
                ephemeral_token=uuid.uuid4().hex[:16] if is_stateless else None,
            )

            # 1. Pre-flight circuit breaker (stdin == 0)
            try:
                self.circuit_breaker.check()
            except AgyProviderError as exc:
                collector.mark_circuit_breaker_error(exc)
                raise

            # 2. Resolve executable, options, and context payload
            opts = replace(decision.options, agent=guard.agent) if guard else decision.options
            bridge = _prepare_bridge(
                bridge_context, None if is_stateless else session_id, runtime_cfg, opts, profile
            )
            bridge_service = bridge.service if bridge else None
            effective_bridge_tools = bridge.names if bridge else ()
            agy_cmd = (
                [prepared.executable]
                if prepared.executable
                else resolve_agy_command(runtime_cfg.executable)
            )
            custom_extra = provider_config.get("custom_extra_body")
            extra_map = custom_extra if isinstance(custom_extra, Mapping) else None

            notice_scope = (
                session_id or "",
                attachment_notice_conversation_id or conversation_id or "",
            )
            indexed_notices: tuple[str, ...] = ()
            if not is_stateless and session_id:
                indexed_notices = self._attachment_notice_index.remember(notice_scope, ())
            payload = build_sync_payload(
                prompt=prompt,
                image_urls=image_urls,
                audio_urls=audio_urls,
                attachment_offset=attachment_offset,
                attachment_sources=attachment_sources,
                proactive_attachments=proactive_attachments,
                attachment_notices=attachment_notices,
                attachment_notice_origins=attachment_notice_origins,
                attachment_notice_history=indexed_notices,
                attachment_notice_messages=(
                    self._attachment_notice_index.message_observations(notice_scope)
                    if not is_stateless and session_id
                    else None
                ),
                contexts=contexts,
                system_prompt=prepared.system_prompt,
                extra_user_content_parts=extra_user_content_parts,
            )
            if not is_stateless and session_id:
                payload = self._remember_attachment_notices(
                    payload, notice_scope, attachment_notice_request_id
                )
            collector.payload = payload

            self._in_flight_turns += 1
            self._in_flight_drained.clear()
            ephemeral_media_dir: Path | None = None
            ephemeral_settings_path: Path | None = None
            try:
                collector.begin_wait("session_ms")
                async with self._acquire_session_lock(warm_key):
                    collector.end_wait()
                    media_binding = (media_scope, decision.image_read)
                    prev = self._warm_pool.get(warm_key) if warm_key else None
                    if prev and prev.media_binding == media_binding and prev.media_cache_dir:
                        media_scope = prev.media_cache_dir.name
                    elif warm_key and decision.revision:
                        # An old directory must not become reachable again after off → on.
                        previous = (
                            prev.media_cache_dir.name if prev and prev.media_cache_dir else ""
                        )
                        prefix = media_scope + ("_img_" if decision.image_read else "_text_")
                        if previous.startswith(prefix) or (
                            decision.image_read and previous == media_scope
                        ):
                            media_scope = previous
                        else:
                            media_scope = prefix + uuid.uuid4().hex[:12]
                    if self._terminated or self._closing or turn_epoch != self._pool_epoch:
                        raise AgyProviderError("agy 进程池正在关闭或已重置")
                    try:
                        self.circuit_breaker.check()
                    except AgyProviderError as exc:
                        collector.mark_circuit_breaker_error(exc)
                        raise
                    try:
                        if is_stateless and is_valid_media_scope(media_scope):
                            ephemeral_media_dir = self._data_dir / "media_sessions" / media_scope
                        setup_task: asyncio.Task[_TurnSecuritySetup] = asyncio.create_task(
                            asyncio.to_thread(
                                self._prepare_security_setup,
                                runtime_cfg,
                                enable_url_read=opts.enable_url_read,
                                enabled_mcp_servers=opts.enabled_mcp_servers,
                                bridge_enabled_for_turn=bridge_service is not None,
                                media_scope=media_scope,
                                sources=profile.sources if profile else (),
                                guard=guard,
                            )
                        )
                        try:
                            setup = await asyncio.shield(setup_task)
                        except asyncio.CancelledError:
                            if is_stateless:
                                while not setup_task.done():
                                    try:
                                        await asyncio.shield(setup_task)
                                    except asyncio.CancelledError:
                                        continue
                                    except BaseException:
                                        break
                                if not setup_task.cancelled() and setup_task.exception() is None:
                                    cancelled_setup = setup_task.result()
                                    ephemeral_media_dir = cancelled_setup.media_cache_dir
                                    ephemeral_settings_path = cancelled_setup.settings_path
                            raise
                        collector.capture_tool_config(
                            setup.native_mcp, effective_bridge_tools, guard.tools if guard else None
                        )
                        if is_stateless:
                            ephemeral_media_dir = setup.media_cache_dir
                            ephemeral_settings_path = setup.settings_path
                        else:
                            with contextlib.suppress(OSError):
                                await asyncio.to_thread(
                                    prune_settings_files,
                                    setup.settings_path.parent,
                                    protected_paths=self._collect_protected_settings_paths(
                                        setup.settings_path
                                    ),
                                    max_files=self._settings_max_files,
                                    max_age_seconds=self._settings_max_age_seconds,
                                )
                    except AgyProviderError:
                        if warm_key is not None:
                            await self._discard_warm_session(
                                warm_key, force=True, reason="workspace_invalid"
                            )
                        raise

                    semaphore = self._get_semaphore(runtime_cfg)
                    self._active_requests += 1
                    try:
                        collector.begin_wait("queue_ms")
                        async with semaphore:
                            collector.end_wait()
                            if restricted:
                                summary.check(self._config_store)
                            if self._closing or turn_epoch != self._pool_epoch:
                                raise AgyProviderError("agy 进程池正在关闭或已重置")
                            deadline = self._clock() + opts.timeout

                            def check_turn_active() -> None:
                                if self._closing or self._shutdown_event.is_set():
                                    raise AgyProviderError("agy 进程池正在关闭或已重置")
                                if abort_signal is not None and abort_signal.is_set():
                                    raise RequestAbortedError("agy 请求已中止")
                                if self._clock() >= deadline:
                                    raise TimeoutError("等待 agy 响应超时")

                            reused = False
                            pooled = False
                            claimed = False
                            binding: ActiveTurnBinding | None = None

                            try:
                                while True:
                                    resolved = resolve_cli_model_and_effort(
                                        effective_model,
                                        default_effort=(
                                            ""
                                            if collector.effort_retried
                                            else runtime_cfg.default_effort
                                        ),
                                        custom_extra_body=extra_map,
                                        models_without_effort=self._models_without_effort,
                                    )
                                    collector.resolved = resolved
                                    launch = Launch(
                                        provider_id,
                                        effective_model,
                                        resolved,
                                        opts,
                                        tuple(agy_cmd),
                                        guard,
                                        profile.sources if profile else (),
                                        decision.image_read,
                                        bridge_service,
                                        effective_bridge_tools,
                                        decision.revision,
                                        generation,
                                    )

                                    attempt_trace = (
                                        {} if collector.effort_retried else collector.diagnostics
                                    )
                                    (
                                        active_handle,
                                        plan,
                                        reused,
                                        pooled,
                                        setup,
                                    ) = await self._acquire_or_spawn_handle(
                                        warm_key=warm_key,
                                        turn_epoch=turn_epoch,
                                        payload=payload,
                                        session_id=session_id,
                                        conversation_id=conversation_id,
                                        persist=persist,
                                        runtime_cfg=runtime_cfg,
                                        launch=launch,
                                        allow_standby=allow_standby
                                        and not collector.effort_retried,
                                        trace=attempt_trace,
                                        setup=setup,
                                        chat_scope=bridge.chat.scope if bridge else None,
                                    )
                                    claimed = active_handle.from_standby and not reused
                                    if setup.media_scope.startswith("p_"):
                                        active_handle.media_binding = media_binding
                                        if (
                                            is_stateless
                                            and ephemeral_media_dir != setup.media_cache_dir
                                        ):
                                            with contextlib.suppress(OSError):
                                                ephemeral_settings_path.unlink(missing_ok=True)
                                            with contextlib.suppress(OSError):
                                                ephemeral_media_dir.rmdir()
                                            ephemeral_media_dir = setup.media_cache_dir
                                            ephemeral_settings_path = setup.settings_path
                                    collector.bind_handle(
                                        active_handle,
                                        plan,
                                        tracker=self._session_tracker if pooled else None,
                                        standby=attempt_trace.get("standby"),
                                    )
                                    if guard and not reused and not active_handle.from_standby:
                                        await self._verify_guard_init(
                                            active_handle, setup, resolved, deadline, abort_signal
                                        )

                                    if attachment_manager is not None:
                                        await self._run_shielded(
                                            asyncio.to_thread(attachment_manager.cleanup)
                                        )
                                    attachment_manager = TurnAttachmentManager(
                                        session_media_dir=setup.media_cache_dir,
                                        config=decision.attachments,
                                        strict_durations=prepared.strict_durations,
                                        leases=self._attachment_leases,
                                        check_active=check_turn_active,
                                        allowed_root=(
                                            self._allowed_attachment_dir
                                            or get_astrbot_attachment_temp_dir()
                                        ),
                                    )
                                    media_cache = MediaCacheManager(
                                        setup.media_cache_dir,
                                        max_files=runtime_cfg.media_cache_max_files,
                                        max_bytes_mb=runtime_cfg.media_cache_max_bytes_mb,
                                        prune_root=setup.media_sessions_root,
                                        use_abs_read_path=True,
                                        attachment_leases=self._attachment_leases,
                                        protected_dirs=(attachment_manager.turn_dir,),
                                        protected_session_dirs=self._collect_protected_media_dirs(
                                            setup.media_cache_dir
                                        ),
                                        empty_dir_grace_seconds=max(
                                            float(runtime_cfg.idle_ttl_seconds), 3600.0
                                        ),
                                    )
                                    supports_image = decision.image_read
                                    # Re-rendering after an effort retry replaces the input
                                    # counts, while the permission budget itself stays shared.
                                    if collector.should_record:
                                        budget.stats = ImageStats()
                                    layout = PromptLayout(
                                        plan, replay_rounds if conversation_id else None
                                    )
                                    collector.replay = layout.report
                                    rendered_prompt = await await_io(
                                        render_prompt_for_agy(
                                            plan,
                                            media_cache,
                                            attachment_manager=attachment_manager,
                                            image_budget=budget,
                                            layout=layout,
                                            proxy=opts.proxy,
                                            max_forward_images=(
                                                MAX_FORWARD_IMAGES_PER_TURN if supports_image else 0
                                            ),
                                            allowed_original_image_dir=(
                                                get_default_astrbot_temp_dir()
                                                if supports_image
                                                else None
                                            ),
                                        ),
                                        deadline=deadline,
                                        clock=self._clock,
                                        is_closing=lambda: self._closing,
                                        shutdown_event=self._shutdown_event,
                                        abort_signal=abort_signal,
                                    )

                                    collector.image_stats = budget.stats
                                    try:
                                        await asyncio.to_thread(
                                            validate_clean_workspace, setup.workspace_dir
                                        )
                                    except AgyProviderError:
                                        collector.release_handle()
                                        await self._dispose_handle(
                                            warm_key if pooled else None,
                                            active_handle,
                                            reason="workspace_invalid",
                                        )
                                        active_handle = None
                                        raise

                                    if abort_signal is not None and abort_signal.is_set():
                                        raise RequestAbortedError("agy 请求已中止")

                                    try:
                                        frame = PromptFrame.for_layout(
                                            rendered_prompt,
                                            layout,
                                            active_handle.dropped_prefix_count,
                                            collector.should_record,
                                        )
                                    except PromptTooLarge:
                                        # No Bridge binding or write yet. A clean reused
                                        # session still has exactly its previous history.
                                        if reused and not (
                                            payload.has_attachments or media_cache.ingested_count
                                        ):
                                            collector.release_handle()
                                            active_handle = None
                                        raise
                                    drop = layout.report.dropped if not plan.warm_hit else None
                                    del layout, rendered_prompt
                                    active_handle.last_used_at = self._clock()
                                    slot = active_handle.bridge_slot
                                    binding = None
                                    if bridge_service is not None:
                                        assert slot and bridge
                                        binding = bridge.new_binding(
                                            media_cache, budget, deadline - self._clock()
                                        )
                                        if not bridge_service.bind_turn(slot.slot_id, binding):
                                            collector.release_handle()
                                            await self._dispose_handle(
                                                warm_key if pooled else None,
                                                active_handle,
                                                reason="bridge_invalid",
                                            )
                                            active_handle = None
                                            if reused:
                                                continue
                                            raise AgyProviderError(
                                                "Bridge turn authorization rejected"
                                            )
                                    collector.empty_retry_used = 0
                                    turn_has_attachments = payload.has_attachments
                                    if turn_has_attachments or media_cache.ingested_count > 0:
                                        active_handle.has_media_context = True

                                    def _turn_has_media_context(
                                        _handle: SessionHandle = active_handle,
                                        _cache: MediaCacheManager = media_cache,
                                        _has_attachments: bool = turn_has_attachments,
                                    ) -> bool:
                                        if (
                                            _has_attachments
                                            or _handle.has_media_context
                                            or _cache.ingested_count > 0
                                        ):
                                            _handle.has_media_context = True
                                            return True
                                        return False

                                    while True:
                                        collector.note_prompt(frame)
                                        async for chunk in stream_single_prompt(
                                            active_handle=active_handle,
                                            frame=frame,
                                            deadline=deadline,
                                            abort_signal=abort_signal,
                                            runtime_cfg=runtime_cfg,
                                            effort_retried=collector.effort_retried,
                                            from_global_default=resolved.from_global_default,
                                            state=attempt_state,
                                            clock=self._clock,
                                            is_closing=lambda: self._closing,
                                            shutdown_event=self._shutdown_event,
                                            circuit_breaker=self.circuit_breaker,
                                            drain_stderr_briefly=self._drain_stderr_briefly,
                                            on_progress_text=on_progress_text,
                                            should_buffer_text=_turn_has_media_context,
                                            turn_started_at=collector.turn_started_at,
                                            capture_thinking=collector.capture_thinking,
                                            capture_tools=collector.capture_tools,
                                            on_prompt_written=collector.mark_prompt_written,
                                            before_write=(lambda: summary.check(self._config_store))
                                            if restricted
                                            else None,
                                            on_checkpoint=collector.note_checkpoint,
                                            known_media_roots=(setup.media_sessions_root,),
                                        ):
                                            yield chunk

                                        if restricted:
                                            summary.check(self._config_store)
                                            if (
                                                attempt_state.tool_call_count
                                                or attempt_state.tool_error_count
                                            ):
                                                raise AgyProviderError("summary_tool_activity")
                                        if media_cache.ingested_count > 0:
                                            active_handle.has_media_context = True

                                        if attempt_state.retry_without_effort:
                                            break

                                        final_response = evaluate_turn_result(
                                            policy_active=profile is not None,
                                            deny_rules=setup.deny_rules,
                                            permission_denied=bool(
                                                (binding and binding.permission_denied)
                                                or (
                                                    profile
                                                    and (
                                                        budget.permission_denied
                                                        or attachment_manager.permission_denied
                                                    )
                                                )
                                            ),
                                            delivered=bool(binding and binding.delivered),
                                            active_handle=active_handle,
                                            attempt_state=attempt_state,
                                            incoming_fps=payload.incoming_fps,
                                            dropped_prefix_count=drop,
                                            runtime_cfg=runtime_cfg,
                                            is_stateless=is_stateless,
                                            effort_retried=collector.effort_retried,
                                            from_global_default=resolved.from_global_default,
                                            request_max_retries=request_max_retries,
                                            empty_retry_used=collector.empty_retry_used,
                                            clock=self._clock,
                                            circuit_breaker=self.circuit_breaker,
                                            on_usage=collector.add_usage,
                                            known_media_roots=(setup.media_sessions_root,),
                                        )
                                        if final_response is not None:
                                            if bridge_service and slot and binding:
                                                reusable = await bridge_service.close_turn(
                                                    slot.slot_id, binding.turn_id
                                                )
                                                if not reusable:
                                                    collector.release_handle()
                                                    await self._dispose_handle(
                                                        warm_key if pooled else None,
                                                        active_handle,
                                                        reason="bridge_invalid",
                                                        call_id=collector.call_id,
                                                    )
                                                    active_handle = None
                                            collector.mark_success(
                                                final_response,
                                                usage_already_recorded=True,
                                            )
                                            if pooled:
                                                self._ensure_reaper_started(runtime_cfg)
                                            if (
                                                allow_standby
                                                and turn_epoch == self._pool_epoch
                                                and not claimed
                                            ):
                                                collector.diagnostics["refill"] = (
                                                    self._standby.request(
                                                        self, launch, runtime_cfg, warm_hit=reused
                                                    )
                                                )
                                            collector.emit_once()
                                            pending = attempt_state.pending_chunk(
                                                final_response, setup.media_sessions_root
                                            )
                                            if pending is not None:
                                                yield pending
                                            yield final_response
                                            return
                                        if attempt_state.retry_without_effort:
                                            break

                                        collector.empty_retry_used += 1
                                        frame = PromptFrame(EMPTY_REPLY_FOLLOWUP_PROMPT)

                                    if attempt_state.retry_without_effort:
                                        if restricted:
                                            raise AgyProviderError("summary_effort_retry")
                                        if binding and binding.delivered:
                                            raise AgyProviderError(
                                                "工具已直发，取消 CLI 思考强度重试"
                                            )
                                        collector.effort_retried = True
                                        attempt_state.prior_usage = None
                                        base_model, _ = strip_model_effort_suffix(effective_model)
                                        self._models_without_effort.add(
                                            base_model or DEFAULT_MODEL_EFFORT_SENTINEL
                                        )
                                        collector.release_handle()
                                        await self._dispose_handle(
                                            warm_key if pooled else None,
                                            active_handle,
                                            reason="effort_retry",
                                            call_id=collector.call_id,
                                        )
                                        active_handle = None
                                        continue
                                    break

                            except (asyncio.CancelledError, GeneratorExit) as exc:
                                collector.mark_cancelled(exc)
                                raise
                            except Exception as exc:
                                err_msg = collector.mark_exception(
                                    exc, timeout_seconds=opts.timeout
                                )
                                terminal = attempt_state.failure_response(
                                    err_msg, delivered=bool(binding and binding.delivered)
                                )
                                if terminal is not None:
                                    collector.release_handle()
                                    await self._dispose_handle(
                                        warm_key if pooled else None,
                                        active_handle,
                                        reason=self._turn_retirement_reason(
                                            collector, active_handle
                                        ),
                                        call_id=collector.call_id
                                        if collector.attempt_written
                                        else None,
                                    )
                                    active_handle = None
                                    collector.turn_completed = True
                                    collector.emit_once()
                                    yield terminal
                                    return
                                if isinstance(exc, AgyProviderError):
                                    raise
                                raise AgyProviderError(err_msg) from exc
                            finally:
                                if active_handle is not None:
                                    collector.snapshot_handle()
                                    await self._run_shielded(
                                        self._cleanup_turn_handle(
                                            warm_key,
                                            active_handle,
                                            is_stateless=is_stateless,
                                            pooled=pooled,
                                            collector=collector,
                                            reused=reused,
                                        )
                                    )
                    finally:
                        self._active_requests = max(0, self._active_requests - 1)
            finally:
                if ephemeral_settings_path is not None:
                    with contextlib.suppress(BaseException):
                        ephemeral_settings_path.unlink(missing_ok=True)
                if ephemeral_media_dir is not None:
                    with contextlib.suppress(BaseException):
                        await self._run_shielded(
                            asyncio.to_thread(shutil.rmtree, ephemeral_media_dir, True)
                        )
                    if ephemeral_media_dir.exists():
                        with contextlib.suppress(BaseException):
                            shutil.rmtree(ephemeral_media_dir, ignore_errors=True)
                self._in_flight_turns = max(0, self._in_flight_turns - 1)
                if self._in_flight_turns == 0:
                    self._in_flight_drained.set()
        except (asyncio.CancelledError, GeneratorExit) as exc:
            collector.mark_cancelled(exc)
            raise
        except SearchUnavailable as exc:
            if collector.rendered_prompt is None:
                collector.mark_blocked("search_" + exc.reason, decision.revision)
            else:
                collector.mark_exception(exc)
            if is_stateless or attempt_state.emitted_any_chunk:
                raise
            yield LLMResponse(role="assistant", completion_text=str(exc), is_chunk=False)
        except Exception as exc:
            collector.mark_exception(exc)
            raise
        finally:
            if attachment_manager is not None:
                await self._run_shielded(asyncio.to_thread(attachment_manager.cleanup))
            collector.emit_once()

    async def run_turn(
        self,
        *,
        provider_id: str,
        provider_config: Mapping[str, Any],
        prompt: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
        image_urls: Sequence[str] | None = None,
        audio_urls: Sequence[str] | None = None,
        replay_rounds: ReplayRounds | None = None,
        attachment_offset: int = 0,
        attachment_sources: Sequence[tuple[str, str]] = (),
        proactive_attachments: tuple[ProactiveAttachment, ...] = (),
        attachment_notices: Sequence[str] = (),
        attachment_notice_origins: Sequence[tuple[int, str]] = (),
        attachment_notice_request_id: str | None = None,
        attachment_notice_conversation_id: str | None = None,
        contexts: Sequence[Any] | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        extra_user_content_parts: Sequence[Any] | None = None,
        request_max_retries: int | None = None,
        abort_signal: asyncio.Event | None = None,
        persist: bool = True,
        on_progress_text: Callable[[str], Awaitable[bool]] | None = None,
        is_stream: bool = False,
        bridge_context: BridgeContext | None = None,
        debounce_seconds: float = 0,
        caption_source: str | None = None,
        summary: SummaryStep | None = None,
    ) -> LLMResponse:
        """Execute one non-streaming turn and return the final assistant LLMResponse."""
        final_resp: LLMResponse | None = None
        async with contextlib.aclosing(
            self.stream_turn(
                provider_id=provider_id,
                provider_config=provider_config,
                prompt=prompt,
                session_id=session_id,
                conversation_id=conversation_id,
                image_urls=image_urls,
                audio_urls=audio_urls,
                replay_rounds=replay_rounds,
                attachment_offset=attachment_offset,
                attachment_sources=attachment_sources,
                proactive_attachments=proactive_attachments,
                attachment_notices=attachment_notices,
                attachment_notice_origins=attachment_notice_origins,
                attachment_notice_request_id=attachment_notice_request_id,
                attachment_notice_conversation_id=attachment_notice_conversation_id,
                contexts=contexts,
                system_prompt=system_prompt,
                model=model,
                extra_user_content_parts=extra_user_content_parts,
                request_max_retries=request_max_retries,
                abort_signal=abort_signal,
                persist=persist,
                on_progress_text=on_progress_text,
                is_stream=is_stream,
                bridge_context=bridge_context,
                debounce_seconds=debounce_seconds,
                caption_source=caption_source,
                summary=summary,
            )
        ) as stream:
            async for item in stream:
                if not item.is_chunk:
                    final_resp = item

        if final_resp is None:
            raise AgyProviderError("agy 未返回有效文本内容")
        if final_resp.role == "err":
            raise AgyProviderError(final_resp.completion_text or "agy 执行失败")
        return final_resp

    def get_status(self) -> dict[str, Any]:
        """Return sanitized runtime diagnostics for /agy status."""
        now = self._clock()
        sessions: list[dict[str, Any]] = []
        for (provider_id, sess_id), sp in self._warm_pool.items():
            tail = sess_id[-6:] if len(sess_id) > 6 else sess_id
            sessions.append(
                {
                    "provider_id": provider_id,
                    "session_tail": f"***{tail}" if len(sess_id) > 6 else tail,
                    "pid": int(getattr(sp.proc, "pid", 0) or 0),
                    "agy_cid_prefix": sp.agy_conversation_id[:8],
                    "num_turns": sp.num_turns,
                    "idle_seconds": round(max(0.0, now - sp.last_used_at), 1),
                    "alive": sp.alive,
                }
            )
        return {
            "warm_count": len(sessions),
            "standby": self._standby.counts(self),
            "warm_sessions": sessions,
            "circuit_breaker": self.circuit_breaker.status(),
            "models_without_effort": sorted(self._models_without_effort),
        }

    async def reset(self, scope: str = "all") -> dict[str, int | bool]:
        """Reset circuit breaker and/or close all warm processes."""
        norm = (scope or "all").strip().lower()
        closed_count = 0
        if norm != "cb":
            closed_count = await self.close_all()
        self.circuit_breaker.reset()
        return {"closed_sessions": closed_count, "breaker_reset": True}

    async def close_all(self, *, shutdown: bool = False) -> int:
        """Close request gate, interrupt/drain in-flight calls, and terminate all processes."""
        if shutdown:
            self._terminated = True
        self._closing = True
        self._pool_epoch += 1
        self._shutdown_event.set()

        async with self._lifecycle_lock:
            if shutdown:
                self._terminated = True
            self._closing = True
            self._shutdown_event.set()
            try:
                await self.clear_standby()
                if self._reaper_task is not None and not self._reaper_task.done():
                    self._reaper_task.cancel()
                    with contextlib.suppress(BaseException):
                        await self._reaper_task
                self._reaper_task = None

                async def _sweep_once() -> int:
                    async with self._pool_lock:
                        reason = "shutdown" if self._terminated else "reset"
                        warm_handles = [self._pop_warm(k, reason) for k in list(self._warm_pool)]
                        for key in list(self._session_locks):
                            self._prune_session_lock(key)
                    all_handles: dict[int, SessionHandle] = {id(sp): sp for sp in warm_handles}
                    for hid, sp in list(self._active_handles.items()):
                        all_handles[hid] = sp
                    for sp in all_handles.values():
                        await self._close_handle(sp, force=True)
                    return len(all_handles)

                closed_total = await _sweep_once()
                if not self._in_flight_drained.is_set():
                    with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                        await asyncio.wait_for(
                            self._in_flight_drained.wait(),
                            timeout=min(self._graceful_close_timeout, 1.0),
                        )
                closed_total += await _sweep_once()
            finally:
                if shutdown:
                    self._attachment_notice_index.clear()
                if not shutdown and not self._terminated:
                    self._shutdown_event.clear()
                    self._closing = False
            return closed_total
