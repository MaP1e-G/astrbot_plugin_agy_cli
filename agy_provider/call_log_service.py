"""Lifecycle coordinator for SQLite call log persistence and loopback web UI."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .call_log_store import CallLogRecord, CallLogStore, SessionEvent
from .call_log_web import CallLogWebServer
from .config import PluginRuntimeConfig
from .runner import get_shared_call_log_recorder, set_shared_call_log_recorder

_STOP_SENTINEL = object()
_Write = CallLogRecord | Mapping[str, Any] | SessionEvent


class _LogQueue(asyncio.Queue):
    """FIFO writes with preferential eviction of events under backpressure."""

    def discard_for_call(self) -> bool:
        # Only called by the loop thread on a full queue, with no waiting producers.
        for index, pending in enumerate(self._queue):
            if isinstance(pending, SessionEvent):
                del self._queue[index]
                self.task_done()
                return True
        self.get_nowait()
        self.task_done()
        return False


def call_log_config_dict(cfg: PluginRuntimeConfig) -> dict[str, Any]:
    """Return the 9 call_log_* configuration fields for /api/status."""
    return {
        "call_log_enabled": bool(cfg.call_log_enabled),
        "call_log_port": int(cfg.call_log_port),
        "call_log_record_prompt": bool(cfg.call_log_record_prompt),
        "call_log_record_response": bool(cfg.call_log_record_response),
        "call_log_record_tools": bool(cfg.call_log_record_tools),
        "call_log_record_thinking": bool(cfg.call_log_record_thinking),
        "call_log_record_raw_contexts": bool(cfg.call_log_record_raw_contexts),
        "call_log_max_records": int(cfg.call_log_max_records),
        "call_log_retention_days": int(cfg.call_log_retention_days),
    }


class CallLogService:
    """Coordinate CallLogStore, bounded async writer, shared recorder, and CallLogWebServer."""

    def __init__(
        self,
        *,
        queue_maxsize: int = 256,
        drain_timeout: float = 1.5,
        ui_html_path: Path | None = None,
    ) -> None:
        self._lock = asyncio.Lock()
        self._queue_maxsize = max(1, int(queue_maxsize))
        self._drain_timeout = max(0.0, float(drain_timeout))
        self._ui_html_path = ui_html_path

        self._enabled = False
        self._store: CallLogStore | None = None
        self._web: CallLogWebServer | None = None
        self._queue: _LogQueue | None = None
        self.dropped_session_events = 0
        self.session_epoch = object()
        self._writer_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread_id: int | None = None
        self._accepting = False
        self._store_error = ""
        self._web_error = ""
        self._config: PluginRuntimeConfig | None = None
        self._data_dir: Path | None = None

    @property
    def enabled(self) -> bool:
        """Return whether call logging is enabled for the active configuration."""
        return self._enabled

    @property
    def url(self) -> str:
        """Return the active loopback URL when the web server is listening, else ''."""
        if self._web is not None and self._web.running:
            return self._web.url
        return ""

    @property
    def running(self) -> bool:
        """Return True when both the call log store and web server are running."""
        return bool(
            self._enabled
            and self._store is not None
            and self._web is not None
            and self._web.running
        )

    @property
    def web_error(self) -> str:
        """Return the last web server bind/startup error, if any."""
        return self._web_error

    @property
    def store_error(self) -> str:
        """Return the last store initialization error, if any."""
        return self._store_error

    @property
    def store(self) -> CallLogStore | None:
        """Return the active CallLogStore instance, if initialized."""
        return self._store

    async def start(
        self,
        config: PluginRuntimeConfig,
        *,
        data_dir: Path,
        providers_getter: Callable[[], list[dict[str, Any]]],
        config_getter: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        """Start or reconfigure call logging and web UI according to runtime config."""
        async with self._lock:
            await self._stop_locked()
            self._config = config
            self._data_dir = Path(data_dir)

            if not config.call_log_enabled:
                return

            self._enabled = True
            self._store_error = ""
            self._web_error = ""

            db_path = self._data_dir / "logs" / "call_logs.db"
            try:
                store = await asyncio.to_thread(
                    CallLogStore,
                    db_path,
                    max_records=config.call_log_max_records,
                    retention_days=config.call_log_retention_days,
                )
            except Exception as exc:
                self._store_error = str(exc) or type(exc).__name__
                logger.warning(
                    "CallLogService failed to initialize CallLogStore at %s: %s",
                    db_path,
                    exc,
                )
                return

            self._store = store
            try:
                await asyncio.to_thread(store.prune)
            except Exception as exc:
                logger.warning(
                    "CallLogService failed to prune CallLogStore on startup at %s: %s",
                    db_path,
                    exc,
                )

            queue = _LogQueue(maxsize=self._queue_maxsize)
            self.dropped_session_events = 0
            self.session_epoch = object()
            self._queue = queue
            self._loop = asyncio.get_running_loop()
            self._loop_thread_id = threading.get_ident()
            self._accepting = True
            self._writer_task = asyncio.create_task(
                self._writer_loop(queue, store),
                name="agy-call-log-writer",
            )
            set_shared_call_log_recorder(self)

            effective_config_getter = (
                config_getter
                if config_getter is not None
                else lambda cfg=config: call_log_config_dict(cfg)
            )
            web_server = CallLogWebServer(
                store=store,
                port=config.call_log_port,
                config_getter=effective_config_getter,
                providers_getter=providers_getter,
                ui_html_path=self._ui_html_path,
            )
            self._web = web_server
            started = await web_server.start()
            if not started:
                self._web_error = web_server.last_error or "bind failed"
                logger.warning(
                    "CallLogService web server failed to bind 127.0.0.1:%d: %s",
                    config.call_log_port,
                    self._web_error,
                )
            else:
                logger.info("AGY Call Logs Viewer started: %s (db=%s)", web_server.url, db_path)

    def __call__(self, record: dict[str, Any]) -> None:
        """Keep the shared recorder callable for integrations using the original hook."""
        self.enqueue(record)

    def record_session_event(self, event: SessionEvent) -> None:
        self.enqueue(event)

    def enqueue(self, record: _Write) -> None:
        """Non-blocking hot-path hook to enqueue a call log record for background persistence."""
        try:
            if not self._accepting:
                return
            queue = self._queue
            if queue is None:
                return
            if threading.get_ident() == self._loop_thread_id:
                self._enqueue_on_loop(queue, record)
                return
            loop = self._loop
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(self._enqueue_on_loop, queue, record)
        except Exception as exc:
            logger.debug("CallLogService.enqueue ignored error: %s", exc)

    def _enqueue_on_loop(
        self,
        queue: _LogQueue,
        record: _Write,
    ) -> None:
        if not self._accepting or self._queue is not queue:
            return
        if queue.full():
            if isinstance(record, SessionEvent):
                self.dropped_session_events += 1
                return
            if queue.discard_for_call():
                self.dropped_session_events += 1
        queue.put_nowait(record)

    @staticmethod
    async def _writer_loop(queue: asyncio.Queue[Any], store: CallLogStore) -> None:
        while True:
            item = await queue.get()
            try:
                if item is _STOP_SENTINEL:
                    return
                write = (
                    store.append_session_event if isinstance(item, SessionEvent) else store.append
                )
                await asyncio.to_thread(write, item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("CallLogService failed to persist call log record: %s", exc)
            finally:
                queue.task_done()

    async def flush(self, timeout: float = 2.0) -> None:
        """Wait briefly for queued call log writes to drain to SQLite."""
        queue = self._queue
        task = self._writer_task
        if queue is None or task is None or task.done():
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(queue.join(), timeout=max(0.0, float(timeout)))

    async def stop(self) -> None:
        """Idempotently unbind recorder, drain writes, stop web server, and close store."""
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        self._accepting = False
        if get_shared_call_log_recorder() is self:
            set_shared_call_log_recorder(None)

        queue = self._queue
        task = self._writer_task
        web = self._web
        store = self._store

        self._queue = None
        self._writer_task = None
        self._web = None
        self._store = None
        self._loop = None
        self._loop_thread_id = None

        if queue is not None and task is not None and not task.done():
            drained = False
            try:
                await asyncio.wait_for(queue.join(), timeout=self._drain_timeout)
                drained = True
            except TimeoutError:
                logger.warning(
                    "CallLogService drain timed out after %.2fs; cancelling writer task",
                    self._drain_timeout,
                )
            if drained and not task.done():
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(_STOP_SENTINEL)
                with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                    await asyncio.wait_for(task, timeout=0.5)
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        elif task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        if web is not None:
            try:
                await web.stop()
            except Exception as exc:
                logger.warning("CallLogService failed to stop web server cleanly: %s", exc)

        if store is not None:
            try:
                await asyncio.to_thread(store.close)
            except Exception as exc:
                logger.warning("CallLogService failed to close CallLogStore cleanly: %s", exc)

        self._enabled = False
        self._store_error = ""
        self._web_error = ""
        self._config = None
        self._data_dir = None

    def get_status_line(self) -> str:
        """Return a concise single-line status summary for /agy status."""
        if not self._enabled:
            return "call_log: disabled"
        if self._store_error or self._store is None:
            return f"call_log: enabled (store failed: {self._store_error or 'unknown'})"
        if self._web is not None and self._web.running:
            return f"call_log: {self.url} (enabled)"
        return f"call_log: enabled (web failed: {self._web_error or 'unknown'})"
