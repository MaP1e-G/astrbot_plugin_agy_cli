"""Localhost-only read-only HTTP server for viewing AGY CLI call logs."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import web
from astrbot.api import logger

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
ALLOWED_METHODS = frozenset({"GET", "HEAD"})
ALLOWED_WINDOWS = frozenset({"24h", "7d", "all"})
_DEFAULT_UI_PATH = Path(__file__).resolve().with_name("call_log_ui.html")
_HTML_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)
_API_CSP = "default-src 'none'"


def _strip_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _parse_int_param(raw: str | None, *, default: int, minimum: int, maximum: int | None) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    if parsed < minimum:
        return minimum
    if maximum is not None and parsed > maximum:
        return maximum
    return parsed


def _parse_warm_hit(raw: str | None) -> bool | None:
    if raw is None:
        return None
    norm = raw.strip().lower()
    if norm in {"1", "true", "warm"}:
        return True
    if norm in {"0", "false", "cold"}:
        return False
    return None


class CallLogWebServer:
    """Loopback-only read-only HTTP server exposing call logs and runtime status."""

    def __init__(
        self,
        *,
        store: Any,
        port: int = DEFAULT_PORT,
        config_getter: Callable[[], Mapping[str, Any]],
        providers_getter: Callable[[], list[dict[str, Any]]],
        ui_html_path: Path | None = None,
    ) -> None:
        """Initialize the server bound strictly to 127.0.0.1."""
        port_int = int(port)
        if port_int < 0 or port_int > 65535:
            raise ValueError(f"Invalid port {port!r}: expected 0..65535")

        self._store = store
        self._port = port_int
        self._config_getter = config_getter
        self._providers_getter = providers_getter
        self._ui_html_path = Path(ui_html_path) if ui_html_path is not None else _DEFAULT_UI_PATH

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._running = False
        self._actual_port = 0
        self._last_error = ""
        self._started_at_iso = ""
        self._lifecycle_lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        """Return whether the HTTP server is actively listening."""
        return self._running

    @property
    def actual_port(self) -> int:
        """Return the bound TCP port while running, or 0 when stopped."""
        return self._actual_port

    @property
    def url(self) -> str:
        """Return the loopback base URL while running, or an empty string."""
        if not self._running or self._actual_port <= 0:
            return ""
        return f"http://{LOOPBACK_HOST}:{self._actual_port}/"

    @property
    def last_error(self) -> str:
        """Return the most recent bind/startup error message, if any."""
        return self._last_error

    @property
    def started_at_iso(self) -> str:
        """Return the UTC ISO-8601 start timestamp while running."""
        return self._started_at_iso

    async def start(self) -> bool:
        """Start listening on 127.0.0.1 without raising on port bind conflicts."""
        async with self._lifecycle_lock:
            if self._running:
                return True

            app = self._build_app()
            runner = web.AppRunner(app, access_log=None)
            try:
                await runner.setup()
                site = web.TCPSite(runner, LOOPBACK_HOST, self._port)
                await site.start()
            except OSError as exc:
                self._last_error = str(exc)
                logger.warning(
                    "CallLogWebServer failed to bind %s:%d: %s",
                    LOOPBACK_HOST,
                    self._port,
                    exc,
                )
                await self._safe_cleanup_runner(runner)
                self._reset_runtime_state()
                return False
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("CallLogWebServer unexpected startup error: %s", exc)
                await self._safe_cleanup_runner(runner)
                self._reset_runtime_state()
                return False

            self._runner = runner
            self._site = site
            self._actual_port = self._resolve_bound_port(site)
            self._running = True
            self._last_error = ""
            self._started_at_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return True

    async def stop(self) -> None:
        """Idempotently stop the HTTP server and release the listening socket."""
        async with self._lifecycle_lock:
            runner = self._runner
            self._reset_runtime_state()
            if runner is not None:
                await self._safe_cleanup_runner(runner)

    def _reset_runtime_state(self) -> None:
        self._runner = None
        self._site = None
        self._running = False
        self._actual_port = 0
        self._started_at_iso = ""

    def _resolve_bound_port(self, site: web.TCPSite) -> int:
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None)
        if sockets:
            sockname = sockets[0].getsockname()
            if isinstance(sockname, tuple) and len(sockname) >= 2:
                return int(sockname[1])
        return self._port

    @staticmethod
    async def _safe_cleanup_runner(runner: web.AppRunner) -> None:
        try:
            await runner.cleanup()
        except Exception as exc:  # pragma: no cover
            logger.warning("CallLogWebServer cleanup error: %s", exc)

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._security_middleware])
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/api/health", self._handle_health)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_get("/api/sessions", self._handle_list_sessions)
        app.router.add_get("/api/sessions/{session_ref}/events", self._handle_session_events)
        app.router.add_get("/api/calls", self._handle_list_calls)
        app.router.add_get("/api/calls/{call_id}", self._handle_get_call)
        return app

    def _is_allowed_host(self, raw_host: str) -> bool:
        host_norm = raw_host.strip().lower()
        allowed = {
            "127.0.0.1",
            "localhost",
            f"127.0.0.1:{self._actual_port}",
            f"localhost:{self._actual_port}",
        }
        return host_norm in allowed

    @staticmethod
    def _apply_security_headers(response: web.StreamResponse) -> web.StreamResponse:
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        content_type = (response.content_type or "").split(";", 1)[0].strip().lower()
        response.headers["Content-Security-Policy"] = (
            _HTML_CSP if content_type == "text/html" else _API_CSP
        )
        response.headers.pop("Access-Control-Allow-Origin", None)
        return response

    @web.middleware
    async def _security_middleware(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Any],
    ) -> web.StreamResponse:
        try:
            host_values = request.headers.getall("Host", [])
            if len(host_values) != 1 or not self._is_allowed_host(host_values[0]):
                return self._apply_security_headers(
                    web.json_response({"error": "forbidden_host"}, status=403)
                )

            if request.method.upper() not in ALLOWED_METHODS:
                return self._apply_security_headers(
                    web.json_response({"error": "method_not_allowed"}, status=405)
                )

            response = await handler(request)
            return self._apply_security_headers(response)
        except web.HTTPException as exc:
            if exc.status == 404:
                return self._apply_security_headers(
                    web.json_response({"error": "not_found"}, status=404)
                )
            if exc.status == 405:
                return self._apply_security_headers(
                    web.json_response({"error": "method_not_allowed"}, status=405)
                )
            return self._apply_security_headers(
                web.json_response(
                    {"error": "http_error", "status": exc.status},
                    status=exc.status,
                )
            )
        except Exception as exc:
            logger.warning("CallLogWebServer request error: %s", exc)
            return self._apply_security_headers(
                web.json_response({"error": "internal_error"}, status=500)
            )

    async def _handle_index(self, _request: web.Request) -> web.StreamResponse:
        try:
            html = await asyncio.to_thread(self._ui_html_path.read_text, encoding="utf-8")
        except FileNotFoundError:
            return web.json_response({"error": "ui_not_found"}, status=404)
        return web.Response(
            text=html,
            status=200,
            content_type="text/html",
            charset="utf-8",
        )

    async def _handle_health(self, _request: web.Request) -> web.StreamResponse:
        return web.json_response(
            {
                "ok": True,
                "host": LOOPBACK_HOST,
                "port": self._actual_port,
                "started_at": self._started_at_iso,
            }
        )

    async def _handle_status(self, request: web.Request) -> web.StreamResponse:
        raw_window = (request.query.get("window") or "24h").strip().lower()
        window = raw_window if raw_window in ALLOWED_WINDOWS else "24h"
        summary = await asyncio.to_thread(self._store.get_summary, window=window)
        config_data = dict(self._config_getter())
        providers_data = list(self._providers_getter())
        return web.json_response(
            {
                "ok": True,
                "url": self.url,
                "started_at": self._started_at_iso,
                "config": config_data,
                "summary": summary,
                "providers": providers_data,
            }
        )

    async def _handle_list_sessions(self, request: web.Request) -> web.StreamResponse:
        query = request.query
        payload = await asyncio.to_thread(
            self._store.list_sessions,
            provider_id=_strip_or_none(query.get("provider_id")),
            q=_strip_or_none(query.get("q")),
            limit=_parse_int_param(query.get("limit"), default=50, minimum=1, maximum=200),
            offset=_parse_int_param(query.get("offset"), default=0, minimum=0, maximum=2**63 - 1),
        )
        return web.json_response(payload)

    async def _handle_session_events(self, request: web.Request) -> web.StreamResponse:
        ref = request.match_info["session_ref"]
        if not re.fullmatch("[0-9a-f]{32}", ref):
            return web.json_response({"error": "not_found"}, status=404)
        query = request.query
        cursor = {}
        for key in ("before_seq", "at_seq"):
            if key in query:
                value = query[key]
                if (
                    cursor
                    or len(query.getall(key)) != 1
                    or not re.fullmatch("[0-9]{1,19}", value)
                    or not 0 < int(value) < 2**63
                ):
                    return web.json_response({"error": "invalid_cursor"}, status=400)
                cursor[key] = int(value)
        payload = await asyncio.to_thread(
            self._store.session_events,
            ref,
            limit=_parse_int_param(query.get("limit"), default=50, minimum=1, maximum=200),
            **cursor,
        )
        if payload is None:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response(payload)

    async def _handle_list_calls(self, request: web.Request) -> web.StreamResponse:
        query = request.query
        limit = _parse_int_param(query.get("limit"), default=50, minimum=1, maximum=200)
        offset = _parse_int_param(query.get("offset"), default=0, minimum=0, maximum=None)
        status = _strip_or_none(query.get("status"))
        provider_id = _strip_or_none(query.get("provider_id"))
        model = _strip_or_none(query.get("model"))
        warm_hit = _parse_warm_hit(query.get("warm_hit"))
        session_id = _strip_or_none(query.get("session_id"))
        q = _strip_or_none(query.get("q"))

        payload = await asyncio.to_thread(
            self._store.list_calls,
            limit=limit,
            offset=offset,
            status=status,
            provider_id=provider_id,
            model=model,
            warm_hit=warm_hit,
            prewarmed=query.get("warm_hit") == "prewarmed",
            session_id=session_id,
            q=q,
        )
        return web.json_response(payload)

    async def _handle_get_call(self, request: web.Request) -> web.StreamResponse:
        call_id = request.match_info["call_id"]
        detail = await asyncio.to_thread(self._store.get_call, call_id)
        if detail is None:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response({"item": detail})
