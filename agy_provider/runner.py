"""Process pool, stream-json turn orchestration, and failure semantics for agy CLI."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from astrbot.api import logger
from astrbot.core.provider.entities import LLMResponse

from .cli_exec import (
    CircuitBreaker,
    build_cli_args,
    build_subprocess_env,
    kill_process_tree,
    resolve_agy_command,
    windows_no_window_kwargs,
)
from .config import (
    DEFAULT_MODEL_EFFORT_SENTINEL,
    AgyProviderError,
    EffectiveProviderOptions,
    PluginRuntimeConfig,
    ResolvedCliModelEffort,
    RuntimeConfigStore,
    clamp_modalities,
    compute_config_sig,
    resolve_cli_model_and_effort,
    resolve_effective_provider_options,
    strip_model_effort_suffix,
)
from .context_sync import (
    MAX_FORWARD_IMAGES_PER_TURN,
    ContextSyncPayload,
    ContextSyncPlan,
    WarmSessionSnapshot,
    build_sync_payload,
    get_default_astrbot_temp_dir,
    plan_context_sync,
    render_prompt_for_agy,
)
from .media import MediaCacheManager, compute_image_ref_digest
from .protocol import CliErrorKind, UsageTracker, classify_cli_error
from .security import (
    McpDiscoveryRoots,
    audit_global_settings,
    build_settings_dict,
    compute_media_scope,
    discover_mcp_servers,
    ensure_nomcp_workspace,
    init_workspace,
    is_valid_media_scope,
    prune_settings_files,
    validate_clean_workspace,
    write_settings_file,
)
from .turn_stream import (
    EMPTY_REPLY_FOLLOWUP_PROMPT,
    PromptAttemptState,
    RequestAbortedError,
    evaluate_turn_result,
    stream_single_prompt,
)

__all__ = [
    "AgyProcessPool",
    "CallLogRecorder",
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


class CallLogRecorderProtocol(Protocol):
    """Optional object interface accepted alongside plain callables for call log recording."""

    def record_call(self, record: dict[str, Any]) -> Any: ...


CallLogRecorder = Callable[[dict[str, Any]], Any] | CallLogRecorderProtocol

_SHARED_CALL_LOG_RECORDER_LOCK = threading.Lock()
_SHARED_CALL_LOG_RECORDER: CallLogRecorder | None = None


def set_shared_call_log_recorder(recorder: CallLogRecorder | None) -> None:
    """Register or clear the process-wide shared call log recorder."""
    global _SHARED_CALL_LOG_RECORDER
    with _SHARED_CALL_LOG_RECORDER_LOCK:
        _SHARED_CALL_LOG_RECORDER = recorder


def get_shared_call_log_recorder() -> CallLogRecorder | None:
    """Return the currently registered process-wide shared call log recorder, if any."""
    with _SHARED_CALL_LOG_RECORDER_LOCK:
        return _SHARED_CALL_LOG_RECORDER


def _make_preview(text: str | None, max_len: int = 160) -> str:
    if not text:
        return ""
    single_line = " ".join(text.split())
    if len(single_line) <= max_len:
        return single_line
    return single_line[: max_len - 3] + "..."


def _sanitize_image_url_for_log(image_url: str) -> str:
    stripped = (image_url or "").strip()
    if not stripped:
        return ""
    low = stripped.lower()
    if low.startswith("data:"):
        header = stripped.split(",", 1)[0]
        digest = compute_image_ref_digest(stripped)[:16]
        return f"{header},<redacted digest={digest} len={len(stripped)}>"
    if low.startswith("base64://"):
        digest = compute_image_ref_digest(stripped)[:16]
        return f"base64://<redacted digest={digest} len={len(stripped)}>"
    return stripped[:200]


def _build_raw_contexts_snapshot(payload: ContextSyncPayload) -> dict[str, Any]:
    messages_out: list[dict[str, Any]] = []
    for msg in payload.messages:
        parts_out: list[dict[str, Any]] = []
        for part in msg.parts:
            if part.kind == "image":
                parts_out.append(
                    {
                        "kind": "image",
                        "image_id": part.image_id,
                        "image_url": _sanitize_image_url_for_log(part.image_url),
                    }
                )
            elif part.kind in ("text", "think"):
                item: dict[str, Any] = {"kind": part.kind, "text": part.text}
                if part.no_save:
                    item["no_save"] = True
                parts_out.append(item)
            else:
                parts_out.append({"kind": part.kind})
        messages_out.append({"role": msg.role, "parts": parts_out})
    return {
        "system_prompt": payload.system_text,
        "messages": messages_out,
    }


def _classify_turn_error_kind(
    err_msg: str,
    stderr_lines: Sequence[str],
    *,
    is_circuit_breaker: bool = False,
) -> str:
    if is_circuit_breaker:
        return "circuit_breaker"
    if "headless 模式下被拒绝" in err_msg:
        return "ask_denial"
    if "未返回有效文本内容" in err_msg:
        return "empty_reply"
    classified = classify_cli_error(err_msg, stderr_lines)
    if classified != CliErrorKind.UNKNOWN:
        return classified.value
    if "工作区" in err_msg or "workspace" in err_msg.lower():
        return "workspace_error"
    return CliErrorKind.UNKNOWN.value


def _invoke_call_log_recorder(recorder: CallLogRecorder, record: dict[str, Any]) -> None:
    try:
        record_fn = getattr(recorder, "record_call", None)
        if callable(record_fn):
            record_fn(record)
        else:
            recorder(record)  # type: ignore[operator]
    except Exception as exc:
        logger.warning("Failed to record agy call log: %s", exc)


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
    committed_fps: tuple[str, ...] = ()
    num_turns: int = 0
    usage_tracker: UsageTracker = field(default_factory=UsageTracker)
    stderr_lines: deque[tuple[int, str]] = field(default_factory=lambda: deque(maxlen=50))
    stderr_seq: int = 0
    stderr_task: asyncio.Task[None] | None = None
    media_cache_dir: Path | None = None
    settings_path: Path | None = None
    closed: bool = False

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
        self._graceful_close_timeout = max(0.01, float(graceful_close_timeout))
        self._idle_reap_poll_max_seconds = max(0.01, float(idle_reap_poll_max_seconds))
        self._settings_max_files = max(1, int(settings_max_files))
        self._settings_max_age_seconds = max(0.0, float(settings_max_age_seconds))
        self._call_log_recorder = call_log_recorder

        self.circuit_breaker = CircuitBreaker(clock=self._clock)
        self._warm_pool: OrderedDict[tuple[str, str], SessionHandle] = OrderedDict()
        self._active_handles: dict[int, SessionHandle] = {}
        self._pending_warm_spawns: int = 0
        self._session_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._session_lock_refs: dict[tuple[str, str], int] = {}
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
                with contextlib.suppress(BaseException):
                    await sp.stderr_task
            return
        sp.closed = True

        stdin = getattr(sp.proc, "stdin", None)
        if stdin is not None and not getattr(stdin, "closed", False):
            is_closing = getattr(stdin, "is_closing", None)
            if not (callable(is_closing) and is_closing()):
                with contextlib.suppress(Exception):
                    stdin.close()

        if not force:
            try:
                await asyncio.wait_for(sp.proc.wait(), timeout=self._graceful_close_timeout)
            except BaseException:
                with contextlib.suppress(ProcessLookupError, OSError):
                    sp.proc.terminate()
                try:
                    await asyncio.wait_for(sp.proc.wait(), timeout=self._graceful_close_timeout)
                except BaseException:
                    await self._kill_process_tree(sp.proc)
        else:
            with contextlib.suppress(ProcessLookupError, OSError):
                sp.proc.terminate()
            await self._kill_process_tree(sp.proc)

        if sp.stderr_task is not None:
            sp.stderr_task.cancel()
            with contextlib.suppress(BaseException):
                await sp.stderr_task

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

    async def _discard_warm_session(
        self,
        key: tuple[str, str],
        expected: SessionHandle | None = None,
        *,
        force: bool = True,
    ) -> None:
        target: SessionHandle | None = None
        async with self._pool_lock:
            current = self._warm_pool.get(key)
            if current is not None and (expected is None or current is expected):
                target = self._warm_pool.pop(key)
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
    ) -> None:
        if handle is None:
            return
        if warm_key is not None:
            await self._discard_warm_session(warm_key, handle, force=force)
        else:
            await self._close_handle(handle, force=force)

    def _is_handle_expired(self, sp: SessionHandle, ttl: int) -> bool:
        return (ttl > 0 and (self._clock() - sp.last_used_at) > ttl) or not sp.alive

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
        ttl = runtime_cfg.idle_ttl_seconds
        reserved = False
        async with self._pool_lock:
            if ttl > 0:
                expired_keys = [
                    k
                    for k, sp in self._warm_pool.items()
                    if not self._is_session_locked(k) and self._is_handle_expired(sp, ttl)
                ]
                for k in expired_keys:
                    to_close.append(self._warm_pool.pop(k))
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
                to_close.append(self._warm_pool.pop(evict_key))
                self._prune_session_lock(evict_key)

            if reserve_for_spawn and (len(self._warm_pool) + self._pending_warm_spawns) < limit:
                self._pending_warm_spawns += 1
                reserved = True

        for sp in to_close:
            await self._close_handle(sp, force=False)
        if to_close:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(
                    prune_settings_files,
                    self._data_dir / "settings",
                    protected_paths=self._collect_protected_settings_paths(),
                    max_files=self._settings_max_files,
                    max_age_seconds=self._settings_max_age_seconds,
                )
        return reserved

    def _collect_protected_media_dirs(self, extra: Path | None = None) -> tuple[Path, ...]:
        dirs: list[Path] = []
        if extra is not None:
            dirs.append(extra)
        for sp in self._warm_pool.values():
            if sp.media_cache_dir is not None:
                dirs.append(sp.media_cache_dir)
        for sp in self._active_handles.values():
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
        for sp in self._active_handles.values():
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
        turn_completed: bool,
        reused: bool,
    ) -> None:
        if not (is_stateless or not pooled or not turn_completed or self._closing):
            return
        await self._dispose_handle(
            warm_key if pooled else None,
            active_handle,
            force=not turn_completed or self._closing,
        )
        if reused and not turn_completed:
            logger.debug("Discarded interrupted warm session for %s", warm_key)

    def _prepare_security_setup(
        self,
        runtime_cfg: PluginRuntimeConfig,
        *,
        enable_url_read: bool,
        enabled_mcp_servers: tuple[str, ...] | None = None,
        media_scope: str,
    ) -> _TurnSecuritySetup:
        ws_dir = self._resolve_workspace_dir(runtime_cfg)
        ws_paths = init_workspace(ws_dir)

        if not is_valid_media_scope(media_scope):
            raise AgyProviderError(f"Invalid media session scope: {media_scope!r}")
        raw_sessions_root = self._data_dir / "media_sessions"
        raw_sessions_root.mkdir(parents=True, exist_ok=True)
        media_sessions_root = raw_sessions_root.resolve()
        raw_session_media = media_sessions_root / media_scope
        raw_session_media.mkdir(parents=True, exist_ok=True)
        session_media_dir = raw_session_media.resolve()
        if not session_media_dir.is_relative_to(media_sessions_root):
            raise AgyProviderError(f"Invalid media session scope: {media_scope!r}")

        roots = self._mcp_discovery_roots or McpDiscoveryRoots.default(ws_paths.workspace_dir)
        if not self._audited_global_settings:
            audit_global_settings(roots.global_settings_path)
            self._audited_global_settings = True

        discovery = discover_mcp_servers(roots)
        effective_mcp = (
            runtime_cfg.enabled_mcp_servers if enabled_mcp_servers is None else enabled_mcp_servers
        )
        exec_workspace_dir = ws_paths.workspace_dir
        if not effective_mcp and discovery.workspace_server_ids:
            nomcp_dir = (self._data_dir / "workspace_nomcp").resolve()
            if nomcp_dir != ws_paths.workspace_dir:
                exec_workspace_dir = ensure_nomcp_workspace(nomcp_dir).workspace_dir

        settings_dict = build_settings_dict(
            workspace_dir=exec_workspace_dir,
            enable_url_read=enable_url_read,
            disable_slash_commands=runtime_cfg.disable_slash_commands,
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
        config_sig: str,
        system_hash: str,
        astrbot_conversation_id: str | None,
    ) -> SessionHandle:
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
            extra_env={
                "AGY_MEDIA_SESSION_DIR": str(setup.media_cache_dir),
                "AGY_MEDIA_SESSION_SCOPE": setup.media_scope,
            },
        )
        cwd = str(setup.workspace_dir)

        if self._process_factory is not None:
            proc = await self._process_factory(
                *args,
                cwd=cwd,
                env=env,
                limit=_STREAM_READER_LIMIT,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                limit=_STREAM_READER_LIMIT,
                **windows_no_window_kwargs(),
            )

        sp = SessionHandle(
            key=key,
            proc=proc,
            config_sig=config_sig,
            system_hash=system_hash,
            astrbot_conversation_id=astrbot_conversation_id,
            last_used_at=self._clock(),
            media_cache_dir=setup.media_cache_dir,
            settings_path=setup.settings_path,
        )
        sp.stderr_task = asyncio.create_task(self._drain_stderr(sp))
        self._active_handles[id(sp)] = sp
        return sp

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
        opts: EffectiveProviderOptions,
        agy_cmd: Sequence[str],
        setup: _TurnSecuritySetup,
        resolved: ResolvedCliModelEffort,
        config_sig: str,
    ) -> tuple[SessionHandle, ContextSyncPlan, bool, bool]:
        """Return (handle, plan, reused, pooled)."""
        if self._closing or turn_epoch != self._pool_epoch:
            raise AgyProviderError("agy 进程池正在关闭或已重置")

        existing_warm: SessionHandle | None = None
        expired_warm: SessionHandle | None = None
        if warm_key is not None:
            async with self._pool_lock:
                cand = self._warm_pool.get(warm_key)
                if cand is not None:
                    if self._is_handle_expired(cand, runtime_cfg.idle_ttl_seconds):
                        expired_warm = self._warm_pool.pop(warm_key)
                    else:
                        existing_warm = cand
        if expired_warm is not None:
            await self._close_handle(expired_warm, force=False)

        plan = plan_context_sync(
            payload,
            session_id=session_id,
            conversation_id=conversation_id,
            current_config_sig=config_sig,
            max_turns_per_session=runtime_cfg.max_turns_per_session,
            warm_session=existing_warm.to_snapshot() if existing_warm else None,
            persist=persist,
        )

        if plan.warm_hit and existing_warm is not None:
            async with self._pool_lock:
                if self._warm_pool.get(warm_key) is existing_warm:
                    self._warm_pool.move_to_end(warm_key)
            return existing_warm, plan, True, True

        if existing_warm is not None and warm_key is not None:
            await self._discard_warm_session(warm_key, existing_warm, force=False)

        reserved_slot = False
        if warm_key is not None:
            reserved_slot = await self._evict_idle_and_excess(runtime_cfg, reserve_for_spawn=True)

        handle: SessionHandle | None = None
        pooled = False
        handed_off = False
        try:
            handle = await self._spawn_session(
                key=warm_key if reserved_slot else None,
                agy_cmd=agy_cmd,
                setup=setup,
                cli_model=resolved.cli_model,
                cli_effort=resolved.cli_effort,
                agent=opts.agent,
                proxy=opts.proxy,
                sandbox=runtime_cfg.sandbox,
                disable_slash_commands=runtime_cfg.disable_slash_commands,
                config_sig=config_sig,
                system_hash=payload.system_hash,
                astrbot_conversation_id=conversation_id,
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
            return handle, plan, False, pooled
        except BaseException:
            if handle is not None and not handed_off:
                await self._run_shielded(self._close_handle(handle, force=True))
            raise
        finally:
            if reserved_slot:
                self._pending_warm_spawns = max(0, self._pending_warm_spawns - 1)

    async def stream_turn(
        self,
        *,
        provider_id: str,
        provider_config: Mapping[str, Any],
        prompt: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
        image_urls: Sequence[str] | None = None,
        contexts: Sequence[Any] | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        extra_user_content_parts: Sequence[Any] | None = None,
        request_max_retries: int | None = None,
        abort_signal: asyncio.Event | None = None,
        persist: bool = True,
        on_progress_text: Callable[[str], Awaitable[bool]] | None = None,
        is_stream: bool = False,
    ) -> AsyncGenerator[LLMResponse, None]:
        """Execute one chat turn, yielding streaming chunks and a unique terminal response."""
        runtime_cfg = self._config_store.get()
        turn_started_at = self._clock()
        created_at = time.time()
        is_stateless = (not session_id) or (persist is False)
        warm_key = None if is_stateless else (provider_id, str(session_id))
        turn_epoch = self._pool_epoch
        effective_model = (model or "").strip() or str(provider_config.get("model") or "").strip()

        recorder = (
            self._call_log_recorder
            if self._call_log_recorder is not None
            else get_shared_call_log_recorder()
        )
        call_log_enabled = bool(getattr(runtime_cfg, "call_log_enabled", False))
        should_record = call_log_enabled and recorder is not None
        record_prompt = bool(getattr(runtime_cfg, "call_log_record_prompt", True))
        record_response = bool(getattr(runtime_cfg, "call_log_record_response", True))
        record_tools = bool(getattr(runtime_cfg, "call_log_record_tools", True))
        record_thinking = bool(getattr(runtime_cfg, "call_log_record_thinking", True))
        record_raw_contexts = bool(getattr(runtime_cfg, "call_log_record_raw_contexts", False))

        payload: ContextSyncPayload | None = None
        resolved: ResolvedCliModelEffort | None = None
        plan: ContextSyncPlan | None = None
        initial_warm_hit: bool | None = None
        initial_cold_reason: str | None = None
        rendered_prompt: str | None = None
        active_handle: SessionHandle | None = None
        turn_stderr_start_seq = 0
        captured_pid = 0
        captured_agy_cid = ""
        captured_num_turns = 0
        captured_stderr_lines: list[str] = []
        stderr_for_classify: list[str] = []
        effort_retried = False
        empty_retry_used = 0
        attempt_state = PromptAttemptState()
        turn_completed = False
        status_finalized = False
        terminal_status = "error"
        terminal_error_kind = ""
        terminal_error_message = ""
        terminal_final_text: str | None = None
        terminal_usage: Any = None
        record_emitted = False

        def _snapshot_handle_telemetry() -> None:
            nonlocal captured_pid, captured_agy_cid, captured_num_turns
            nonlocal captured_stderr_lines, stderr_for_classify
            if active_handle is None:
                return
            pid_val = int(getattr(active_handle.proc, "pid", 0) or 0)
            if pid_val:
                captured_pid = pid_val
            if active_handle.agy_conversation_id:
                captured_agy_cid = active_handle.agy_conversation_id
            captured_num_turns = active_handle.num_turns
            delta_lines = active_handle.stderr_delta_since(turn_stderr_start_seq)
            stderr_for_classify = delta_lines
            if should_record and record_tools:
                captured_stderr_lines = delta_lines

        def _emit_call_log_record() -> None:
            assert recorder is not None
            try:
                _snapshot_handle_telemetry()
                latency_ms = max(0, int(round((self._clock() - turn_started_at) * 1000)))
                ttft_ms = (
                    max(0, int(round((attempt_state.first_text_at - turn_started_at) * 1000)))
                    if attempt_state.first_text_at is not None
                    else None
                )
                in_tokens = int(getattr(terminal_usage, "input_other", 0) or 0)
                cached_tokens = int(getattr(terminal_usage, "input_cached", 0) or 0)
                out_tokens = int(getattr(terminal_usage, "output", 0) or 0)
                total_tokens = in_tokens + cached_tokens + out_tokens

                if payload is not None:
                    context_msg_count = len(payload.messages)
                    sent_msgs = plan.messages_to_send if plan is not None else payload.messages
                    sent_msg_count = len(plan.messages_to_send) if plan is not None else 0
                    img_count = sum(
                        1 for msg in sent_msgs for part in msg.parts if part.kind == "image"
                    )
                else:
                    context_msg_count = 0
                    sent_msg_count = 0
                    img_count = 0

                prompt_chars = len(rendered_prompt) if rendered_prompt is not None else 0
                resp_chars = len(terminal_final_text) if terminal_final_text is not None else 0
                created_at_iso = (
                    datetime.fromtimestamp(created_at, tz=UTC).isoformat().replace("+00:00", "Z")
                )

                record: dict[str, Any] = {
                    "id": uuid.uuid4().hex,
                    "created_at": created_at,
                    "created_at_iso": created_at_iso,
                    "provider_id": str(provider_id or ""),
                    "model": effective_model,
                    "cli_model": resolved.cli_model if resolved is not None else "",
                    "cli_effort": resolved.cli_effort if resolved is not None else "",
                    "session_id": str(session_id or ""),
                    "conversation_id": str(conversation_id or ""),
                    "agy_conversation_id": captured_agy_cid,
                    "pid": captured_pid,
                    "is_stream": bool(is_stream),
                    "is_stateless": bool(is_stateless),
                    "warm_hit": bool(initial_warm_hit) if initial_warm_hit is not None else False,
                    "cold_reason": (initial_cold_reason if initial_cold_reason is not None else ""),
                    "num_turns": captured_num_turns,
                    "status": terminal_status,
                    "error_kind": terminal_error_kind,
                    "error_message": terminal_error_message,
                    "latency_ms": latency_ms,
                    "ttft_ms": ttft_ms,
                    "empty_retry_used": int(empty_retry_used),
                    "effort_retried": bool(effort_retried),
                    "input_tokens": in_tokens,
                    "cached_tokens": cached_tokens,
                    "output_tokens": out_tokens,
                    "total_tokens": total_tokens,
                    "context_message_count": context_msg_count,
                    "sent_message_count": sent_msg_count,
                    "image_count": img_count,
                    "prompt_chars": prompt_chars,
                    "response_chars": resp_chars,
                    "tool_call_count": attempt_state.tool_call_count,
                    "tool_error_count": attempt_state.tool_error_count,
                    "prompt_preview": (
                        _make_preview(rendered_prompt)
                        if (record_prompt and rendered_prompt)
                        else ""
                    ),
                    "response_preview": (
                        _make_preview(terminal_final_text)
                        if (record_response and terminal_final_text)
                        else ""
                    ),
                    "stdin_prompt": (
                        rendered_prompt if (record_prompt and rendered_prompt is not None) else None
                    ),
                    "final_response": (
                        terminal_final_text
                        if (record_response and terminal_final_text is not None)
                        else None
                    ),
                    "progress_segments": (
                        tuple(attempt_state.sent_progress_segments) if record_response else None
                    ),
                    "thinking_text": (
                        "".join(attempt_state.thinking_chunks) if record_thinking else None
                    ),
                    "tool_events": tuple(attempt_state.tool_events) if record_tools else None,
                    "stderr_lines": tuple(captured_stderr_lines) if record_tools else None,
                    "raw_contexts": (
                        _build_raw_contexts_snapshot(payload)
                        if (record_raw_contexts and payload is not None)
                        else None
                    ),
                    "recorded_flags": {
                        "prompt": record_prompt,
                        "response": record_response,
                        "tools": record_tools,
                        "thinking": record_thinking,
                        "raw_contexts": record_raw_contexts,
                    },
                }
                _invoke_call_log_recorder(recorder, record)
            except Exception as exc:
                logger.warning("Failed to build agy call log record: %s", exc)

        try:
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
                status_finalized = True
                terminal_status = "error"
                terminal_error_kind = "circuit_breaker"
                terminal_error_message = str(exc) or type(exc).__name__
                raise

            # 2. Resolve executable, options, and context payload
            opts = resolve_effective_provider_options(provider_config, runtime_cfg)
            agy_cmd = resolve_agy_command(runtime_cfg.executable)
            custom_extra = provider_config.get("custom_extra_body")
            extra_map = custom_extra if isinstance(custom_extra, Mapping) else None

            payload = build_sync_payload(
                prompt=prompt,
                image_urls=image_urls,
                contexts=contexts,
                system_prompt=system_prompt,
                extra_user_content_parts=extra_user_content_parts,
            )

            self._in_flight_turns += 1
            self._in_flight_drained.clear()
            ephemeral_media_dir: Path | None = None
            ephemeral_settings_path: Path | None = None
            try:
                async with self._acquire_session_lock(warm_key):
                    if self._terminated or self._closing or turn_epoch != self._pool_epoch:
                        raise AgyProviderError("agy 进程池正在关闭或已重置")
                    try:
                        self.circuit_breaker.check()
                    except AgyProviderError as exc:
                        status_finalized = True
                        terminal_status = "error"
                        terminal_error_kind = "circuit_breaker"
                        terminal_error_message = str(exc) or type(exc).__name__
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
                                media_scope=media_scope,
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
                            await self._discard_warm_session(warm_key, force=True)
                        raise

                    semaphore = self._get_semaphore(runtime_cfg)
                    self._active_requests += 1
                    try:
                        async with semaphore:
                            if self._closing or turn_epoch != self._pool_epoch:
                                raise AgyProviderError("agy 进程池正在关闭或已重置")
                            reused = False
                            pooled = False

                            try:
                                while True:
                                    resolved = resolve_cli_model_and_effort(
                                        effective_model,
                                        default_effort=(
                                            "" if effort_retried else runtime_cfg.default_effort
                                        ),
                                        custom_extra_body=extra_map,
                                        models_without_effort=self._models_without_effort,
                                    )
                                    config_sig = compute_config_sig(
                                        effective_model=effective_model,
                                        cli_model=resolved.cli_model,
                                        cli_effort=resolved.cli_effort,
                                        proxy=opts.proxy,
                                        agent=opts.agent,
                                        sandbox=runtime_cfg.sandbox,
                                        disable_slash_commands=runtime_cfg.disable_slash_commands,
                                        settings_hash=setup.settings_hash,
                                        mcp_sources_hash=setup.mcp_sources_hash,
                                    )

                                    (
                                        active_handle,
                                        plan,
                                        reused,
                                        pooled,
                                    ) = await self._acquire_or_spawn_handle(
                                        warm_key=warm_key,
                                        turn_epoch=turn_epoch,
                                        payload=payload,
                                        session_id=session_id,
                                        conversation_id=conversation_id,
                                        persist=persist,
                                        runtime_cfg=runtime_cfg,
                                        opts=opts,
                                        agy_cmd=agy_cmd,
                                        setup=setup,
                                        resolved=resolved,
                                        config_sig=config_sig,
                                    )
                                    turn_stderr_start_seq = active_handle.stderr_seq
                                    if initial_warm_hit is None:
                                        initial_warm_hit = plan.warm_hit
                                        initial_cold_reason = plan.cold_reason
                                    _snapshot_handle_telemetry()

                                    media_cache = MediaCacheManager(
                                        setup.media_cache_dir,
                                        max_files=runtime_cfg.media_cache_max_files,
                                        max_bytes_mb=runtime_cfg.media_cache_max_bytes_mb,
                                        prune_root=setup.media_sessions_root,
                                        use_abs_read_path=True,
                                        protected_dirs=self._collect_protected_media_dirs(
                                            setup.media_cache_dir
                                        ),
                                        empty_dir_grace_seconds=max(
                                            float(runtime_cfg.idle_ttl_seconds), 3600.0
                                        ),
                                    )
                                    supports_image = "image" in clamp_modalities(
                                        provider_config.get("modalities")
                                    )
                                    rendered_prompt = await render_prompt_for_agy(
                                        plan,
                                        media_cache,
                                        proxy=opts.proxy,
                                        max_forward_images=(
                                            MAX_FORWARD_IMAGES_PER_TURN if supports_image else 0
                                        ),
                                        allowed_original_image_dir=(
                                            get_default_astrbot_temp_dir()
                                            if supports_image
                                            else None
                                        ),
                                    )

                                    try:
                                        await asyncio.to_thread(
                                            validate_clean_workspace, setup.workspace_dir
                                        )
                                    except AgyProviderError:
                                        _snapshot_handle_telemetry()
                                        await self._dispose_handle(
                                            warm_key if pooled else None, active_handle, force=True
                                        )
                                        active_handle = None
                                        raise

                                    if abort_signal is not None and abort_signal.is_set():
                                        raise RequestAbortedError("agy 请求已中止")

                                    active_handle.last_used_at = self._clock()
                                    deadline = self._clock() + opts.timeout
                                    empty_retry_used = 0
                                    current_prompt = rendered_prompt

                                    while True:
                                        async for chunk in stream_single_prompt(
                                            active_handle=active_handle,
                                            prompt_text=current_prompt,
                                            deadline=deadline,
                                            abort_signal=abort_signal,
                                            runtime_cfg=runtime_cfg,
                                            effort_retried=effort_retried,
                                            from_global_default=resolved.from_global_default,
                                            state=attempt_state,
                                            clock=self._clock,
                                            is_closing=lambda: self._closing,
                                            shutdown_event=self._shutdown_event,
                                            circuit_breaker=self.circuit_breaker,
                                            drain_stderr_briefly=self._drain_stderr_briefly,
                                            on_progress_text=on_progress_text,
                                            turn_started_at=turn_started_at,
                                            capture_thinking=should_record and record_thinking,
                                            capture_tools=should_record and record_tools,
                                        ):
                                            yield chunk

                                        if attempt_state.retry_without_effort:
                                            break

                                        final_response = evaluate_turn_result(
                                            active_handle=active_handle,
                                            attempt_state=attempt_state,
                                            incoming_fps=payload.incoming_fps,
                                            runtime_cfg=runtime_cfg,
                                            is_stateless=is_stateless,
                                            effort_retried=effort_retried,
                                            from_global_default=resolved.from_global_default,
                                            request_max_retries=request_max_retries,
                                            empty_retry_used=empty_retry_used,
                                            clock=self._clock,
                                            circuit_breaker=self.circuit_breaker,
                                        )
                                        if final_response is not None:
                                            turn_completed = True
                                            status_finalized = True
                                            terminal_status = "success"
                                            terminal_error_kind = ""
                                            terminal_error_message = ""
                                            terminal_final_text = final_response.completion_text
                                            terminal_usage = final_response.usage
                                            _snapshot_handle_telemetry()
                                            if pooled:
                                                self._ensure_reaper_started(runtime_cfg)
                                            if should_record and not record_emitted:
                                                record_emitted = True
                                                _emit_call_log_record()
                                            yield final_response
                                            return
                                        if attempt_state.retry_without_effort:
                                            break

                                        empty_retry_used += 1
                                        current_prompt = EMPTY_REPLY_FOLLOWUP_PROMPT

                                    if attempt_state.retry_without_effort:
                                        effort_retried = True
                                        base_model, _ = strip_model_effort_suffix(effective_model)
                                        self._models_without_effort.add(
                                            base_model or DEFAULT_MODEL_EFFORT_SENTINEL
                                        )
                                        _snapshot_handle_telemetry()
                                        await self._dispose_handle(
                                            warm_key if pooled else None, active_handle, force=True
                                        )
                                        active_handle = None
                                        continue
                                    break

                            except (asyncio.CancelledError, GeneratorExit) as exc:
                                _snapshot_handle_telemetry()
                                if not turn_completed and not status_finalized:
                                    status_finalized = True
                                    terminal_status = "aborted"
                                    terminal_error_kind = (
                                        "cancelled"
                                        if isinstance(exc, asyncio.CancelledError)
                                        else "generator_exit"
                                    )
                                    terminal_error_message = str(exc) or (
                                        "请求已取消"
                                        if isinstance(exc, asyncio.CancelledError)
                                        else "流式输出已中止"
                                    )
                                raise
                            except Exception as exc:
                                err_msg = str(exc) or type(exc).__name__
                                if isinstance(exc, TimeoutError):
                                    err_msg = f"等待 agy 响应超时 ({opts.timeout:.0f}s)"
                                _snapshot_handle_telemetry()
                                if not status_finalized:
                                    status_finalized = True
                                    if isinstance(exc, TimeoutError):
                                        terminal_status = "timeout"
                                        terminal_error_kind = "timeout"
                                    elif isinstance(exc, RequestAbortedError):
                                        terminal_status = "aborted"
                                        terminal_error_kind = "aborted"
                                    else:
                                        terminal_status = "error"
                                        terminal_error_kind = _classify_turn_error_kind(
                                            err_msg, stderr_for_classify
                                        )
                                    terminal_error_message = err_msg
                                if attempt_state.emitted_any_chunk:
                                    await self._dispose_handle(
                                        warm_key if pooled else None, active_handle, force=True
                                    )
                                    active_handle = None
                                    turn_completed = True
                                    if should_record and not record_emitted:
                                        record_emitted = True
                                        _emit_call_log_record()
                                    yield LLMResponse(
                                        role="err",
                                        completion_text=err_msg,
                                        is_chunk=False,
                                    )
                                    return
                                if isinstance(exc, AgyProviderError):
                                    raise
                                raise AgyProviderError(err_msg) from exc
                            finally:
                                if active_handle is not None:
                                    _snapshot_handle_telemetry()
                                    await self._run_shielded(
                                        self._cleanup_turn_handle(
                                            warm_key,
                                            active_handle,
                                            is_stateless=is_stateless,
                                            pooled=pooled,
                                            turn_completed=turn_completed,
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
            if not turn_completed and not status_finalized:
                status_finalized = True
                terminal_status = "aborted"
                terminal_error_kind = (
                    "cancelled" if isinstance(exc, asyncio.CancelledError) else "generator_exit"
                )
                terminal_error_message = str(exc) or (
                    "请求已取消" if isinstance(exc, asyncio.CancelledError) else "流式输出已中止"
                )
            raise
        except Exception as exc:
            if not status_finalized:
                status_finalized = True
                err_msg = str(exc) or type(exc).__name__
                if isinstance(exc, TimeoutError):
                    terminal_status = "timeout"
                    terminal_error_kind = "timeout"
                elif isinstance(exc, RequestAbortedError):
                    terminal_status = "aborted"
                    terminal_error_kind = "aborted"
                else:
                    terminal_status = "error"
                    terminal_error_kind = _classify_turn_error_kind(err_msg, stderr_for_classify)
                terminal_error_message = err_msg
            raise
        finally:
            if should_record and not record_emitted:
                record_emitted = True
                _emit_call_log_record()

    async def run_turn(
        self,
        *,
        provider_id: str,
        provider_config: Mapping[str, Any],
        prompt: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
        image_urls: Sequence[str] | None = None,
        contexts: Sequence[Any] | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        extra_user_content_parts: Sequence[Any] | None = None,
        request_max_retries: int | None = None,
        abort_signal: asyncio.Event | None = None,
        persist: bool = True,
        on_progress_text: Callable[[str], Awaitable[bool]] | None = None,
        is_stream: bool = False,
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
                contexts=contexts,
                system_prompt=system_prompt,
                model=model,
                extra_user_content_parts=extra_user_content_parts,
                request_max_retries=request_max_retries,
                abort_signal=abort_signal,
                persist=persist,
                on_progress_text=on_progress_text,
                is_stream=is_stream,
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
                if self._reaper_task is not None and not self._reaper_task.done():
                    self._reaper_task.cancel()
                    with contextlib.suppress(BaseException):
                        await self._reaper_task
                self._reaper_task = None

                async def _sweep_once() -> int:
                    async with self._pool_lock:
                        warm_handles = list(self._warm_pool.values())
                        self._warm_pool.clear()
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
                if not shutdown and not self._terminated:
                    self._shutdown_event.clear()
                    self._closing = False
            return closed_total
