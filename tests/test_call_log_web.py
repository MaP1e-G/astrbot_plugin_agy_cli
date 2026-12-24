from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from agy_provider.call_log_web import LOOPBACK_HOST, CallLogWebServer

_UI_HTML_PATH = Path(__file__).resolve().parent.parent / "agy_provider" / "call_log_ui.html"


class FakeCallLogStore:
    """In-memory fake matching SPEC §3.3 CallLogStore public query signatures."""

    def __init__(self, records: list[dict[str, Any]] | None = None) -> None:
        self.records: list[dict[str, Any]] = list(records or [])
        self.last_summary_window: str | None = None
        self.last_list_kwargs: dict[str, Any] | None = None
        self.raise_on_summary: Exception | None = None

    def list_calls(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        provider_id: str | None = None,
        model: str | None = None,
        warm_hit: bool | None = None,
        prewarmed: bool = False,
        session_id: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        self.last_list_kwargs = {
            "limit": limit,
            "offset": offset,
            "status": status,
            "provider_id": provider_id,
            "model": model,
            "warm_hit": warm_hit,
            "prewarmed": prewarmed,
            "session_id": session_id,
            "q": q,
        }
        filtered = list(self.records)
        if prewarmed:
            filtered = [r for r in filtered if r.get("cold_reason") == "prewarmed"]
        if status is not None:
            filtered = [r for r in filtered if r.get("status") == status]
        if provider_id is not None:
            filtered = [r for r in filtered if r.get("provider_id") == provider_id]
        if model is not None:
            filtered = [r for r in filtered if r.get("model") == model]
        if warm_hit is not None:
            filtered = [r for r in filtered if bool(r.get("warm_hit")) is warm_hit]
        if session_id is not None:
            filtered = [r for r in filtered if r.get("session_id") == session_id]
        if q is not None:
            needle = q.lower()
            filtered = [
                r
                for r in filtered
                if needle in str(r.get("prompt_preview", "")).lower()
                or needle in str(r.get("error_message", "")).lower()
                or needle in str(r.get("id", "")).lower()
            ]

        total = len(filtered)
        page = filtered[offset : offset + limit]
        summary_items = [
            {
                k: v
                for k, v in item.items()
                if k
                not in {
                    "stdin_prompt",
                    "final_response",
                    "thinking_text",
                    "tool_events",
                    "stderr_lines",
                    "raw_contexts",
                }
            }
            for item in page
        ]
        return {
            "items": summary_items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "latest_seq": total,
            "filters": {
                "models": sorted({str(r.get("model", "")) for r in self.records if r.get("model")}),
                "providers": sorted(
                    {str(r.get("provider_id", "")) for r in self.records if r.get("provider_id")}
                ),
            },
        }

    def get_call(self, call_id: str) -> dict[str, Any] | None:
        for item in self.records:
            if item.get("id") == call_id:
                return dict(item)
        return None

    def get_summary(self, *, window: str = "24h", now: float | None = None) -> dict[str, Any]:
        del now
        if self.raise_on_summary is not None:
            raise self.raise_on_summary
        self.last_summary_window = window
        total = len(self.records)
        success_count = sum(1 for r in self.records if r.get("status") == "success")
        warm_count = sum(1 for r in self.records if r.get("warm_hit"))
        return {
            "window": window,
            "total_calls": total,
            "all_time_calls": total,
            "success_count": success_count,
            "error_count": sum(1 for r in self.records if r.get("status") == "error"),
            "timeout_count": sum(1 for r in self.records if r.get("status") == "timeout"),
            "aborted_count": sum(1 for r in self.records if r.get("status") == "aborted"),
            "warm_hit_count": warm_count,
            "cold_start_count": total - warm_count,
            "warm_hit_rate": round(warm_count / total, 4) if total else 0.0,
            "total_input_tokens": sum(int(r.get("input_tokens", 0)) for r in self.records),
            "total_cached_tokens": sum(int(r.get("cached_tokens", 0)) for r in self.records),
            "total_output_tokens": sum(int(r.get("output_tokens", 0)) for r in self.records),
            "total_tokens": sum(int(r.get("total_tokens", 0)) for r in self.records),
            "avg_latency_ms": 120,
            "avg_ttft_ms": 45,
            "latest_seq": total,
        }


def _sample_records() -> list[dict[str, Any]]:
    return [
        {
            "seq": 2,
            "id": "call-002",
            "created_at": 1700000200.0,
            "created_at_iso": "2026-12-07T06:10:00Z",
            "provider_id": "agy_cli",
            "model": "gemini-2.5-pro",
            "cli_model": "gemini-2.5-pro",
            "cli_effort": "high",
            "session_id": "sess-aaa",
            "conversation_id": "conv-1",
            "agy_conversation_id": "agy-cid-222",
            "pid": 1234,
            "is_stream": True,
            "is_stateless": False,
            "warm_hit": True,
            "cold_reason": "",
            "num_turns": 2,
            "status": "success",
            "error_kind": "",
            "error_message": "",
            "latency_ms": 450,
            "ttft_ms": 110,
            "empty_retry_used": 0,
            "effort_retried": False,
            "input_tokens": 200,
            "cached_tokens": 50,
            "output_tokens": 80,
            "total_tokens": 330,
            "context_message_count": 3,
            "sent_message_count": 1,
            "image_count": 0,
            "prompt_chars": 12,
            "response_chars": 24,
            "tool_call_count": 1,
            "tool_error_count": 0,
            "prompt_preview": "hello warm world",
            "response_preview": "hi there",
            "stdin_prompt": "hello warm world",
            "final_response": "hi there",
            "progress_segments": ["Checking tool..."],
            "thinking_text": "Thinking step",
            "tool_events": [
                {
                    "step_id": "s1",
                    "kind": "TOOL_CALL",
                    "tool_name": "read_file",
                    "mcp_server": "",
                    "state": "done",
                    "detail": "ok",
                    "elapsed_ms": 25,
                }
            ],
            "stderr_lines": [],
            "raw_contexts": None,
            "recorded_flags": {
                "prompt": True,
                "response": True,
                "tools": True,
                "thinking": True,
                "raw_contexts": False,
            },
        },
        {
            "seq": 1,
            "id": "call-001",
            "created_at": 1700000100.0,
            "created_at_iso": "2026-12-07T06:05:00Z",
            "provider_id": "agy_backup",
            "model": "claude-sonnet-4",
            "cli_model": "claude-sonnet-4",
            "cli_effort": "",
            "session_id": "sess-bbb",
            "conversation_id": "conv-2",
            "agy_conversation_id": "agy-cid-111",
            "pid": 5678,
            "is_stream": False,
            "is_stateless": True,
            "warm_hit": False,
            "cold_reason": "stateless",
            "num_turns": 1,
            "status": "error",
            "error_kind": "cli_error",
            "error_message": "boom <script>alert(1)</script>",
            "latency_ms": 980,
            "ttft_ms": None,
            "empty_retry_used": 1,
            "effort_retried": False,
            "input_tokens": 100,
            "cached_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 100,
            "context_message_count": 1,
            "sent_message_count": 1,
            "image_count": 0,
            "prompt_chars": 10,
            "response_chars": 0,
            "tool_call_count": 0,
            "tool_error_count": 1,
            "prompt_preview": "fail case",
            "response_preview": "",
            "stdin_prompt": None,
            "final_response": None,
            "progress_segments": None,
            "thinking_text": None,
            "tool_events": None,
            "stderr_lines": ["stderr failure line"],
            "raw_contexts": None,
            "recorded_flags": {
                "prompt": False,
                "response": False,
                "tools": False,
                "thinking": False,
                "raw_contexts": False,
            },
        },
    ]


def _default_config() -> dict[str, Any]:
    return {
        "call_log_enabled": True,
        "call_log_port": 18765,
        "call_log_record_prompt": True,
        "call_log_record_response": True,
        "call_log_record_tools": True,
        "call_log_record_thinking": True,
        "call_log_record_raw_contexts": False,
        "call_log_max_records": 2000,
        "call_log_retention_days": 14,
    }


def _default_providers() -> list[dict[str, Any]]:
    return [
        {
            "id": "agy_cli",
            "model": "gemini-2.5-pro",
            "pool": {
                "warm_count": 1,
                "warm_sessions": [
                    {
                        "provider_id": "agy_cli",
                        "session_tail": "***aaa",
                        "pid": 1234,
                        "agy_cid_prefix": "agy-cid-",
                        "num_turns": 2,
                        "idle_seconds": 3.5,
                        "alive": True,
                    }
                ],
                "circuit_breaker": {
                    "open": False,
                    "remaining_seconds": 0.0,
                    "reason": "",
                    "kind": None,
                },
            },
        }
    ]


_HTML_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)
_API_CSP = "default-src 'none'"


def _assert_security_headers(resp: aiohttp.ClientResponse, *, is_html: bool = False) -> None:
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("Referrer-Policy") == "no-referrer"
    assert resp.headers.get("Cache-Control") == "no-store"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    expected_csp = _HTML_CSP if is_html else _API_CSP
    assert resp.headers.get("Content-Security-Policy") == expected_csp
    assert "Access-Control-Allow-Origin" not in resp.headers


@pytest.fixture
async def running_web_server():
    store = FakeCallLogStore(_sample_records())
    server = CallLogWebServer(
        store=store,
        port=0,
        config_getter=_default_config,
        providers_getter=_default_providers,
    )
    started = await server.start()
    assert started is True
    try:
        yield server, store
    finally:
        await server.stop()


async def test_index_serves_self_contained_html_and_headers(running_web_server) -> None:
    server, _store = running_web_server
    assert server.running is True
    assert server.actual_port > 0
    assert server.url == f"http://{LOOPBACK_HOST}:{server.actual_port}/"
    assert server.started_at_iso.endswith("Z")
    assert server.last_error == ""

    async with aiohttp.ClientSession() as session:
        async with session.get(server.url) as resp:
            assert resp.status == 200
            assert resp.content_type == "text/html"
            assert resp.charset == "utf-8"
            _assert_security_headers(resp, is_html=True)
            body = await resp.text()
            assert "AGY Call Logs" in body
            assert "https://" not in body
            assert "http://" not in body.replace("http://www.w3.org/2000/svg", "")
            assert ".innerHTML" not in body
            assert "insertAdjacentHTML" not in body
            assert "document.write" not in body

        async with session.head(server.url) as head_resp:
            assert head_resp.status == 200
            _assert_security_headers(head_resp, is_html=True)
            assert await head_resp.read() == b""


async def test_health_and_status_endpoints(running_web_server) -> None:
    server, store = running_web_server

    async with aiohttp.ClientSession() as session:
        async with session.get(f"{server.url}api/health") as resp:
            assert resp.status == 200
            _assert_security_headers(resp)
            data = await resp.json()
            assert data == {
                "ok": True,
                "host": "127.0.0.1",
                "port": server.actual_port,
                "started_at": server.started_at_iso,
            }

        async with session.get(f"{server.url}api/status?window=7d") as resp:
            assert resp.status == 200
            _assert_security_headers(resp)
            data = await resp.json()
            assert data["ok"] is True
            assert data["url"] == server.url
            assert data["started_at"] == server.started_at_iso
            assert data["config"]["call_log_port"] == 18765
            assert data["summary"]["window"] == "7d"
            assert data["summary"]["total_calls"] == 2
            assert data["providers"][0]["id"] == "agy_cli"
            assert store.last_summary_window == "7d"

        async with session.get(f"{server.url}api/status?window=invalid") as resp:
            assert resp.status == 200
            data = await resp.json()
            assert data["summary"]["window"] == "24h"
            assert store.last_summary_window == "24h"


async def test_list_calls_filters_clamping_and_pagination(running_web_server) -> None:
    server, store = running_web_server

    async with aiohttp.ClientSession() as session:
        # Pagination and limit/offset clamping
        async with session.get(f"{server.url}api/calls?limit=999&offset=-5") as resp:
            assert resp.status == 200
            _assert_security_headers(resp)
            data = await resp.json()
            assert data["limit"] == 200
            assert data["offset"] == 0
            assert data["total"] == 2
            assert len(data["items"]) == 2
            assert store.last_list_kwargs is not None
            assert store.last_list_kwargs["limit"] == 200
            assert store.last_list_kwargs["offset"] == 0

        async with session.get(f"{server.url}api/calls?limit=0&offset=abc") as resp:
            assert resp.status == 200
            data = await resp.json()
            assert data["limit"] == 1
            assert data["offset"] == 0

        async with session.get(f"{server.url}api/calls?limit=1&offset=1") as resp:
            assert resp.status == 200
            data = await resp.json()
            assert data["total"] == 2
            assert len(data["items"]) == 1
            assert data["items"][0]["id"] == "call-001"

        # Warm/cold variants
        for raw_warm, expected in [
            ("1", True),
            ("true", True),
            ("warm", True),
            ("0", False),
            ("false", False),
            ("cold", False),
            ("unknown", None),
        ]:
            async with session.get(f"{server.url}api/calls?warm_hit={raw_warm}") as resp:
                assert resp.status == 200
                assert store.last_list_kwargs is not None
                assert store.last_list_kwargs["warm_hit"] is expected

        async with session.get(f"{server.url}api/calls?warm_hit=prewarmed") as resp:
            assert resp.status == 200
            assert store.last_list_kwargs["prewarmed"] is True

        # Combined filters
        async with session.get(
            f"{server.url}api/calls?status=success&provider_id=agy_cli&model=gemini-2.5-pro&session_id=sess-aaa&q=warm"
        ) as resp:
            assert resp.status == 200
            data = await resp.json()
            assert data["total"] == 1
            assert data["items"][0]["id"] == "call-002"


async def test_get_call_detail_200_and_404(running_web_server) -> None:
    server, _store = running_web_server

    async with aiohttp.ClientSession() as session:
        async with session.get(f"{server.url}api/calls/call-002") as resp:
            assert resp.status == 200
            _assert_security_headers(resp)
            data = await resp.json()
            assert data["item"]["id"] == "call-002"
            assert data["item"]["stdin_prompt"] == "hello warm world"
            assert data["item"]["tool_events"][0]["tool_name"] == "read_file"

        async with session.get(f"{server.url}api/calls/missing-id") as resp:
            assert resp.status == 404
            _assert_security_headers(resp)
            data = await resp.json()
            assert data == {"error": "not_found"}


async def test_disallowed_methods_return_405(running_web_server) -> None:
    server, _store = running_web_server

    async with aiohttp.ClientSession() as session:
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            async with session.request(method, f"{server.url}api/calls") as resp:
                assert resp.status == 405
                _assert_security_headers(resp)
                data = await resp.json()
                assert data == {"error": "method_not_allowed"}


async def test_host_header_rebinding_protection(running_web_server) -> None:
    server, _store = running_web_server

    async with aiohttp.ClientSession() as session:
        for bad_host in (
            "evil.com",
            f"evil.com:{server.actual_port}",
            "127.0.0.1.evil.com",
            "192.168.1.10",
            f"127.0.0.1:{server.actual_port + 1}",
        ):
            async with session.get(
                f"{server.url}api/health",
                headers={"Host": bad_host},
            ) as resp:
                assert resp.status == 403
                _assert_security_headers(resp)
                data = await resp.json()
                assert data == {"error": "forbidden_host"}

        for good_host in (
            f"127.0.0.1:{server.actual_port}",
            f"localhost:{server.actual_port}",
            f"LOCALHOST:{server.actual_port}",
            "127.0.0.1",
            "localhost",
        ):
            async with session.get(
                f"{server.url}api/health",
                headers={"Host": good_host},
            ) as resp:
                assert resp.status == 200
                _assert_security_headers(resp)


async def test_unexpected_handler_exception_returns_500_without_trace(
    running_web_server,
) -> None:
    server, store = running_web_server
    store.raise_on_summary = RuntimeError("sensitive internal traceback detail")

    async with aiohttp.ClientSession() as session:
        async with session.get(f"{server.url}api/status") as resp:
            assert resp.status == 500
            _assert_security_headers(resp)
            body_text = await resp.text()
            assert "sensitive internal traceback detail" not in body_text
            assert "Traceback" not in body_text
            assert await resp.json() == {"error": "internal_error"}


async def test_port_conflict_returns_false_and_stop_releases_port() -> None:
    store = FakeCallLogStore([])
    first = CallLogWebServer(
        store=store,
        port=0,
        config_getter=_default_config,
        providers_getter=_default_providers,
    )
    assert await first.start() is True
    bound_port = first.actual_port
    assert bound_port > 0

    second = CallLogWebServer(
        store=store,
        port=bound_port,
        config_getter=_default_config,
        providers_getter=_default_providers,
    )
    try:
        ok = await second.start()
        assert ok is False
        assert second.running is False
        assert second.actual_port == 0
        assert second.url == ""
        assert second.last_error != ""
    finally:
        await second.stop()

    # Stop first server cleanly and verify idempotent stop + port reuse
    await first.stop()
    await first.stop()
    assert first.running is False
    assert first.actual_port == 0
    assert first.url == ""

    # Yield once so Windows socket cleanup settles
    await asyncio.sleep(0.05)

    restarted = CallLogWebServer(
        store=store,
        port=bound_port,
        config_getter=_default_config,
        providers_getter=_default_providers,
    )
    try:
        assert await restarted.start() is True
        assert restarted.actual_port == bound_port
    finally:
        await restarted.stop()


def test_invalid_port_raises_value_error_and_ui_path_exists() -> None:
    assert _UI_HTML_PATH.is_file()
    store = FakeCallLogStore([])
    with pytest.raises(ValueError):
        CallLogWebServer(
            store=store,
            port=-1,
            config_getter=_default_config,
            providers_getter=_default_providers,
        )
    with pytest.raises(ValueError):
        CallLogWebServer(
            store=store,
            port=70000,
            config_getter=_default_config,
            providers_getter=_default_providers,
        )


async def test_missing_ui_file_and_unknown_route_return_404(tmp_path: Path) -> None:
    store = FakeCallLogStore([])
    server = CallLogWebServer(
        store=store,
        port=0,
        config_getter=_default_config,
        providers_getter=_default_providers,
        ui_html_path=tmp_path / "missing.html",
    )
    assert await server.start() is True
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(server.url) as resp:
                assert resp.status == 404
                _assert_security_headers(resp)
                assert await resp.json() == {"error": "ui_not_found"}

            async with session.get(f"{server.url}api/does-not-exist") as resp:
                assert resp.status == 404
                _assert_security_headers(resp)
                assert await resp.json() == {"error": "not_found"}
    finally:
        await server.stop()


async def test_content_security_policy_headers(running_web_server) -> None:
    server, _store = running_web_server

    async with aiohttp.ClientSession() as session:
        async with session.get(server.url) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Security-Policy") == _HTML_CSP

        for path in ("api/health", "api/status", "api/calls", "api/calls/call-002"):
            async with session.get(f"{server.url}{path}") as resp:
                assert resp.status == 200
                assert resp.headers.get("Content-Security-Policy") == _API_CSP

        async with session.get(f"{server.url}api/health", headers={"Host": "evil.com"}) as resp:
            assert resp.status == 403
            assert resp.headers.get("Content-Security-Policy") == _API_CSP

        async with session.get(f"{server.url}api/calls/missing-id") as resp:
            assert resp.status == 404
            assert resp.headers.get("Content-Security-Policy") == _API_CSP

        async with session.post(f"{server.url}api/calls") as resp:
            assert resp.status == 405
            assert resp.headers.get("Content-Security-Policy") == _API_CSP


def _extract_ui_scripts() -> list[str]:
    html = _UI_HTML_PATH.read_text(encoding="utf-8")
    return re.findall(r"<script>(.*?)</script>", html, flags=re.S)


def test_ui_inline_scripts_syntax_and_dom_ids(tmp_path: Path) -> None:
    html = _UI_HTML_PATH.read_text(encoding="utf-8")
    scripts = _extract_ui_scripts()
    assert len(scripts) == 2

    ids_in_html = set(re.findall(r'id="([^"]+)"', html))
    ids_in_js = set(re.findall(r'getElementById\("([^"]+)"\)', scripts[1]))
    assert ids_in_js
    assert not (ids_in_js - ids_in_html)

    node = shutil.which("node")
    if node is None:
        pytest.skip("node executable not available")

    for idx, script in enumerate(scripts):
        js_path = tmp_path / f"ui_script_{idx}.js"
        js_path.write_text(script, encoding="utf-8")
        proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_ui_auto_refresh_skips_slow_inflight_and_user_refresh_wins() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node executable not available")

    scripts = _extract_ui_scripts()
    main_script = scripts[1]
    html = _UI_HTML_PATH.read_text(encoding="utf-8")
    dom_ids = sorted(set(re.findall(r'getElementById\("([^"]+)"\)', main_script)))
    assert dom_ids
    assert "refresh-btn" in dom_ids
    assert "filter-status" in dom_ids
    assert "m-total-calls" in dom_ids
    assert "calls-tbody" in dom_ids
    assert "data-window" in html

    harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");

const mainScript = process.env.UI_MAIN_SCRIPT;
const domIds = JSON.parse(process.env.UI_DOM_IDS);

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.listeners = {};
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.options = [];
    this._textContent = "";
    this._classes = new Set();
    const self = this;
    this.classList = {
      add(...cls) { for (const c of cls) if (c) self._classes.add(c); },
      remove(...cls) { for (const c of cls) self._classes.delete(c); },
      contains(c) { return self._classes.has(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (self._classes.has(c)) { self._classes.delete(c); return false; }
          self._classes.add(c); return true;
        }
        if (force) self._classes.add(c); else self._classes.delete(c);
        return Boolean(force);
      },
    };
  }
  get className() { return Array.from(this._classes).join(" "); }
  set className(val) {
    this._classes = new Set(String(val || "").split(/\s+/).filter(Boolean));
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ""); }
  appendChild(child) {
    this.children.push(child);
    if (this.tagName === "SELECT" && child.tagName === "OPTION") {
      this.options.push(child);
    }
    return child;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) this.children.splice(idx, 1);
    if (this.tagName === "SELECT") {
      const oIdx = this.options.indexOf(child);
      if (oIdx >= 0) this.options.splice(oIdx, 1);
    }
    return child;
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "value") this.value = String(v);
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatch(type, ev = {}) {
    for (const fn of this.listeners[type] || []) {
      fn({ target: this, preventDefault() {}, stopPropagation() {}, ...ev });
    }
  }
}

const elements = new Map();
for (const id of domIds) {
  elements.set(id, new FakeNode(id.startsWith("filter-") ? "select" : "div"));
}
elements.get("refresh-select").value = "3000";

const windowBtns = ["1h", "24h", "7d"].map((win, idx) => {
  const btn = new FakeNode("button");
  btn.dataset.window = win;
  if (idx === 1) btn.classList.add("active");
  return btn;
});

const docListeners = {};
const fakeDocument = {
  hidden: false,
  documentElement: new FakeNode("html"),
  body: new FakeNode("body"),
  getElementById(id) { return elements.get(id) || null; },
  querySelectorAll(sel) { return sel === "[data-window]" ? windowBtns : []; },
  createElement(tag) { return new FakeNode(tag); },
  createElementNS(_ns, tag) { return new FakeNode(tag); },
  createTextNode(txt) {
    const n = new FakeNode("#text");
    n.textContent = txt;
    return n;
  },
  addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
  dispatch(type, ev = {}) {
    for (const fn of docListeners[type] || []) fn(ev);
  },
};

let nextTimerId = 1;
const intervals = new Map();
const timeouts = new Map();

function fakeSetInterval(fn, ms) {
  const id = nextTimerId++;
  intervals.set(id, { fn, ms });
  return id;
}
function fakeClearInterval(id) { intervals.delete(id); }
function fakeSetTimeout(fn, ms) {
  const id = nextTimerId++;
  timeouts.set(id, { fn, ms });
  return id;
}
function fakeClearTimeout(id) { timeouts.delete(id); }

const fetchLog = [];

function fakeFetch(url, opts = {}) {
  const signal = opts.signal;
  const entry = { url, signal, aborted: false, settled: false };
  fetchLog.push(entry);
  if (signal) {
    signal.addEventListener("abort", () => {
      entry.aborted = true;
    });
  }
  return new Promise((resolve, reject) => {
    entry.resolveJson = (data) => {
      if (entry.settled) return;
      entry.settled = true;
      resolve({
        ok: true,
        status: 200,
        async json() { return data; },
      });
    };
    entry.rejectWith = (err) => {
      if (entry.settled) return;
      entry.settled = true;
      reject(err);
    };
    if (signal) {
      signal.addEventListener("abort", () => {
        const err = new Error("Aborted");
        err.name = "AbortError";
        entry.rejectWith(err);
      });
    }
  });
}

function makeStatusPayload(totalCalls) {
  return {
    started_at: "2026-12-07T00:00:00Z",
    summary: { total_calls: totalCalls, all_time_calls: totalCalls, success_count: totalCalls },
    providers: [],
  };
}

function makeCallsPayload(id) {
  return {
    items: [{
      id,
      created_at_iso: "2026-12-07T06:00:00Z",
      status: "success",
      provider_id: "agy_cli",
      model: "gemini-2.5-pro",
      warm_hit: true,
      latency_ms: 100,
      total_tokens: 50,
      prompt_preview: id,
    }],
    total: 1,
    limit: 50,
    offset: 0,
    filters: { models: ["gemini-2.5-pro"], providers: ["agy_cli"] },
  };
}

const flushMicrotasks = async () => {
  for (let i = 0; i < 8; i++) await Promise.resolve();
};

(async () => {
  const context = {
    document: fakeDocument,
    Node: FakeNode,
    localStorage: { getItem() { return "dark"; }, setItem() {} },
    navigator: {},
    fetch: fakeFetch,
    AbortController,
    URLSearchParams,
    setInterval: fakeSetInterval,
    clearInterval: fakeClearInterval,
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    Date,
    Math,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Set,
    Map,
    Promise,
    Error,
    encodeURIComponent,
    console,
  };
  vm.createContext(context);
  vm.runInContext(mainScript, context);

  // 1. Boot started initial fetch batch (status + calls = 2 requests)
  assert.equal(fetchLog.length, 2, "boot starts 2 fetches");
  assert.equal(intervals.size, 1, "polling interval registered");
  const pollTimer = Array.from(intervals.values())[0];
  assert.equal(pollTimer.ms, 3000);

  // Simulate 3s auto-refresh tick + visibilitychange while 4s initial query is still in flight
  pollTimer.fn();
  fakeDocument.dispatch("visibilitychange");
  assert.equal(fetchLog.length, 2, "auto-refresh ticks must skip while refresh is in flight");
  assert.equal(fetchLog[0].aborted, false, "slow status query must not be aborted");
  assert.equal(fetchLog[1].aborted, false, "slow calls query must not be aborted");

  // Resolve slow 4s query
  fetchLog[0].resolveJson(makeStatusPayload(11));
  fetchLog[1].resolveJson(makeCallsPayload("call-slow"));
  await flushMicrotasks();
  assert.equal(elements.get("m-total-calls").textContent, "11");
  assert.equal(elements.get("calls-tbody").children.length, 1);

  // Next 6s auto-refresh tick now runs since refreshInFlight cleared
  const activePoll = Array.from(intervals.values())[0];
  activePoll.fn();
  assert.equal(fetchLog.length, 4, "next auto-refresh tick runs after slow query finishes");

  // 2. While batch 2 (auto) is in flight, user clicks manual refresh -> aborts batch 2
  const refreshBtn = elements.get("refresh-btn");
  refreshBtn.dispatch("click");
  assert.equal(fetchLog[2].aborted, true, "manual refresh aborts prior status fetch");
  assert.equal(fetchLog[3].aborted, true, "manual refresh aborts prior calls fetch");
  assert.equal(fetchLog.length, 6);
  assert.equal(refreshBtn.classList.contains("spinning"), true);

  // Let aborted batch 2 finish settling first; spinning & refreshInFlight must remain active
  await flushMicrotasks();
  assert.equal(refreshBtn.classList.contains("spinning"), true);
  activePoll.fn();
  assert.equal(fetchLog.length, 6, "auto-refresh skipped while manual refresh is still in flight");

  // Resolve manual refresh batch 3
  fetchLog[4].resolveJson(makeStatusPayload(22));
  fetchLog[5].resolveJson(makeCallsPayload("call-manual"));
  await flushMicrotasks();
  assert.equal(refreshBtn.classList.contains("spinning"), false);
  assert.equal(elements.get("m-total-calls").textContent, "22");

  // 3. User clicks manual refresh, then quickly changes filter before it finishes:
  //    filter refresh aborts manual refresh, and spinning still clears when filter finishes.
  refreshBtn.dispatch("click");
  assert.equal(fetchLog.length, 8);
  assert.equal(refreshBtn.classList.contains("spinning"), true);

  const filterStatus = elements.get("filter-status");
  filterStatus.value = "error";
  filterStatus.dispatch("change");
  assert.equal(fetchLog[6].aborted, true, "filter change aborts prior manual status fetch");
  assert.equal(fetchLog[7].aborted, true, "filter change aborts prior manual calls fetch");
  assert.equal(fetchLog.length, 10);
  await flushMicrotasks();
  assert.equal(
    refreshBtn.classList.contains("spinning"),
    true,
    "spinning stays on until latest filter refresh completes"
  );

  // Resolve filter refresh
  fetchLog[8].resolveJson(makeStatusPayload(33));
  fetchLog[9].resolveJson(makeCallsPayload("call-filtered"));
  await flushMicrotasks();
  assert.equal(
    refreshBtn.classList.contains("spinning"),
    false,
    "spinning cleared when latest refresh finishes"
  );
  assert.equal(elements.get("m-total-calls").textContent, "33");

  // 4. Out-of-order protection when an older response resolved fetch before abort:
  //    stale batch must neither overwrite newer UI state nor clear spinning.
  activePoll.fn();
  assert.equal(fetchLog.length, 12);
  filterStatus.value = "success";
  filterStatus.dispatch("change");
  assert.equal(fetchLog.length, 14);
  const f1Status = fetchLog[12];
  const f1Calls = fetchLog[13];
  f1Status.resolveJson(makeStatusPayload(44));
  f1Calls.resolveJson(makeCallsPayload("call-f1-stale"));
  // Before microtasks drain .json(), user immediately triggers manual refresh
  refreshBtn.dispatch("click");
  assert.equal(fetchLog.length, 16);
  await flushMicrotasks();
  // Stale f1 must NOT overwrite 33 -> 44 and must NOT clear spinning on refreshBtn
  assert.equal(elements.get("m-total-calls").textContent, "33");
  assert.equal(refreshBtn.classList.contains("spinning"), true);

  fetchLog[14].resolveJson(makeStatusPayload(55));
  fetchLog[15].resolveJson(makeCallsPayload("call-final"));
  await flushMicrotasks();
  assert.equal(elements.get("m-total-calls").textContent, "55");
  assert.equal(refreshBtn.classList.contains("spinning"), false);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    proc = subprocess.run(
        [node, "-e", harness],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "UI_MAIN_SCRIPT": main_script,
            "UI_DOM_IDS": json.dumps(dom_ids),
        },
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


class _UiHtmlExtractor(HTMLParser):
    """Extract elements with id / data-i18n* / data-window / option tags for Node vm tests."""

    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[dict[str, Any]] = []
        self._stack: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        parent_select_id = ""
        for ancestor in reversed(self._stack):
            if ancestor["tag"] == "select" and ancestor["id"]:
                parent_select_id = ancestor["id"]
                break

        record = {
            "tag": tag.lower(),
            "id": attr_map.get("id", ""),
            "attrs": attr_map,
            "parent_select_id": parent_select_id,
            "text": "",
        }
        is_interesting = bool(
            record["id"]
            or tag.lower() == "option"
            or any(k.startswith("data-i18n") or k == "data-window" for k in attr_map)
        )
        if is_interesting:
            self.nodes.append(record)
        self._stack.append(record)

    def handle_data(self, data: str) -> None:
        if self._stack:
            self._stack[-1]["text"] += data

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx]["tag"] == tag_l:
                del self._stack[idx:]
                break


def test_ui_i18n_dictionary_parity_and_language_toggle() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node executable not available")

    html = _UI_HTML_PATH.read_text(encoding="utf-8")
    scripts = _extract_ui_scripts()
    assert len(scripts) == 2
    head_script, main_script = scripts

    parser = _UiHtmlExtractor()
    parser.feed(html)
    parser.close()

    html_i18n_keys: set[str] = set()
    for node_info in parser.nodes:
        for attr_name, attr_val in node_info["attrs"].items():
            if attr_name.startswith("data-i18n") and attr_val:
                html_i18n_keys.add(attr_val)
    assert html_i18n_keys

    harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");

const headScript = process.env.UI_HEAD_SCRIPT;
const mainScript = process.env.UI_MAIN_SCRIPT;
const htmlNodes = JSON.parse(process.env.UI_HTML_NODES);
const htmlI18nKeys = JSON.parse(process.env.UI_HTML_I18N_KEYS);

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.listeners = {};
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.options = [];
    this.style = {};
    this._textContent = "";
    this._classes = new Set();
    const self = this;
    this.classList = {
      add(...cls) { for (const c of cls) if (c) self._classes.add(c); },
      remove(...cls) { for (const c of cls) self._classes.delete(c); },
      contains(c) { return self._classes.has(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (self._classes.has(c)) { self._classes.delete(c); return false; }
          self._classes.add(c); return true;
        }
        if (force) self._classes.add(c); else self._classes.delete(c);
        return Boolean(force);
      },
    };
  }
  get className() { return Array.from(this._classes).join(" "); }
  set className(val) {
    this._classes = new Set(String(val || "").split(/\s+/).filter(Boolean));
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ""); }
  appendChild(child) {
    this.children.push(child);
    if (this.tagName === "SELECT" && child.tagName === "OPTION") {
      this.options.push(child);
    }
    return child;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) this.children.splice(idx, 1);
    if (this.tagName === "SELECT") {
      const oIdx = this.options.indexOf(child);
      if (oIdx >= 0) this.options.splice(oIdx, 1);
    }
    return child;
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "value") this.value = String(v);
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatch(type, ev = {}) {
    for (const fn of this.listeners[type] || []) {
      fn({ target: this, preventDefault() {}, stopPropagation() {}, ...ev });
    }
  }
  querySelectorAll(sel) {
    const out = [];
    const attrMatch = sel.match(/^\[([^\]]+)\]$/);
    const walk = (node) => {
      for (const ch of node.children) {
        if (attrMatch) {
          if (ch.getAttribute(attrMatch[1]) !== null) out.push(ch);
        } else if (ch.tagName.toLowerCase() === sel.toLowerCase()) {
          out.push(ch);
        }
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}

function collectAllText(node) {
  const parts = [];
  if (node._textContent) parts.push(node._textContent);
  for (const ch of node.children) {
    parts.push(collectAllText(ch));
  }
  return parts.filter(Boolean).join(" | ");
}

function createEnv({ navigatorLanguage = "en-US", initialStorage = {} } = {}) {
  const storage = { ...initialStorage };
  const byId = new Map();
  const allStaticNodes = [];
  const docRoot = new FakeNode("html");
  const body = new FakeNode("body");

  for (const spec of htmlNodes) {
    const node = new FakeNode(spec.tag);
    for (const [k, v] of Object.entries(spec.attrs)) {
      if (k === "class") {
        node.className = v;
      } else {
        node.setAttribute(k, v);
      }
      if (k.startsWith("data-")) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        node.dataset[camel] = v;
      }
    }
    if (spec.text && spec.text.trim()) {
      node.textContent = spec.text.trim();
    }
    if (spec.id) {
      byId.set(spec.id, node);
    }
    if (spec.tag === "option" && spec.parent_select_id && byId.has(spec.parent_select_id)) {
      const selectEl = byId.get(spec.parent_select_id);
      selectEl.appendChild(node);
      if (Object.prototype.hasOwnProperty.call(spec.attrs, "selected")) {
        selectEl.value = node.value;
      }
    }
    allStaticNodes.push(node);
  }

  const docListeners = {};
  const fakeDocument = {
    hidden: false,
    title: "",
    documentElement: docRoot,
    body,
    getElementById(id) { return byId.get(id) || null; },
    querySelectorAll(sel) {
      const attrMatch = sel.match(/^\[([^\]]+)\]$/);
      if (attrMatch) {
        return allStaticNodes.filter((n) => n.getAttribute(attrMatch[1]) !== null);
      }
      return [];
    },
    createElement(tag) { return new FakeNode(tag); },
    createElementNS(_ns, tag) { return new FakeNode(tag); },
    createTextNode(txt) {
      const n = new FakeNode("#text");
      n.textContent = txt;
      return n;
    },
    addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
    dispatch(type, ev = {}) { for (const fn of docListeners[type] || []) fn(ev); },
  };

  const fetchLog = [];
  function fakeFetch(url, opts = {}) {
    const entry = { url, signal: opts.signal, settled: false };
    fetchLog.push(entry);
    return new Promise((resolve) => {
      entry.resolveJson = (data) => {
        if (entry.settled) return;
        entry.settled = true;
        resolve({ ok: true, status: 200, async json() { return data; } });
      };
    });
  }

  const context = {
    document: fakeDocument,
    Node: FakeNode,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    navigator: { language: navigatorLanguage },
    fetch: fakeFetch,
    AbortController,
    URLSearchParams,
    setInterval() { return 1; },
    clearInterval() {},
    setTimeout() { return 1; },
    clearTimeout() {},
    Date,
    Math,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Set,
    Map,
    Promise,
    Error,
    JSON,
    encodeURIComponent,
    console,
  };
  vm.createContext(context);
  vm.runInContext(headScript, context);
  vm.runInContext(mainScript, context);
  return { context, doc: fakeDocument, byId, storage, fetchLog, allStaticNodes };
}

const flushMicrotasks = async () => {
  for (let i = 0; i < 10; i++) await Promise.resolve();
};

(async () => {
  // 1. Dictionary parity & HTML data-i18n coverage
  const zhBoot = createEnv({ navigatorLanguage: "zh-CN" });
  const I18N = zhBoot.context.__AGY_CALL_LOG_I18N__;
  assert.ok(I18N && I18N.zh && I18N.en, "I18N.zh and I18N.en must exist");
  const zhKeys = Object.keys(I18N.zh).sort();
  const enKeys = Object.keys(I18N.en).sort();
  assert.deepEqual(zhKeys, enKeys, "I18N.zh and I18N.en must have identical key sets");
  for (const key of zhKeys) {
    assert.equal(typeof I18N.zh[key], "string");
    assert.equal(typeof I18N.en[key], "string");
    assert.ok(I18N.zh[key].trim().length > 0, `zh key ${key} must be non-empty`);
    assert.ok(I18N.en[key].trim().length > 0, `en key ${key} must be non-empty`);
  }
  for (const htmlKey of htmlI18nKeys) {
    assert.ok(
      Object.prototype.hasOwnProperty.call(I18N.zh, htmlKey),
      `missing zh key for ${htmlKey}`
    );
    assert.ok(
      Object.prototype.hasOwnProperty.call(I18N.en, htmlKey),
      `missing en key for ${htmlKey}`
    );
  }

  // 2. Boot with navigator.language = "zh-CN" -> Chinese UI
  assert.equal(zhBoot.doc.documentElement.lang, "zh-CN");
  assert.equal(zhBoot.doc.documentElement.getAttribute("data-lang"), "zh");
  assert.equal(zhBoot.doc.title, I18N.zh.page_title);
  assert.equal(zhBoot.byId.get("lang-btn").textContent, "EN");
  assert.equal(zhBoot.byId.get("filter-reset").textContent, "重置");
  assert.equal(
    zhBoot.byId.get("filter-q").getAttribute("placeholder"),
    I18N.zh.filter_q_placeholder
  );
  assert.equal(zhBoot.byId.get("filter-status").options[0].textContent, "全部状态");
  assert.equal(zhBoot.byId.get("live-label").textContent, "实时");

  // 3. Saved localStorage overrides navigator.language
  const overrideBoot = createEnv({
    navigatorLanguage: "en-US",
    initialStorage: { agy_call_log_lang: "zh" },
  });
  assert.equal(overrideBoot.doc.documentElement.lang, "zh-CN");
  assert.equal(overrideBoot.byId.get("lang-btn").textContent, "EN");

  // 4. Boot with navigator.language = "en-US" -> English UI + live toggle without extra fetch
  const enBoot = createEnv({ navigatorLanguage: "en-US" });
  assert.equal(enBoot.doc.documentElement.lang, "en");
  assert.equal(enBoot.doc.documentElement.getAttribute("data-lang"), "en");
  assert.equal(enBoot.doc.title, I18N.en.page_title);
  assert.equal(enBoot.byId.get("lang-btn").textContent, "中文");
  assert.equal(enBoot.byId.get("filter-reset").textContent, "Reset");
  assert.equal(enBoot.byId.get("live-label").textContent, "Live");

  assert.equal(enBoot.fetchLog.length, 2);
  enBoot.fetchLog[0].resolveJson({
    started_at: "2026-12-08T00:00:00Z",
    summary: {
      total_calls: 3,
      blocked_count: 1,
      all_time_calls: 10,
      success_count: 1,
      error_count: 1,
      timeout_count: 0,
      aborted_count: 0,
      warm_hit_count: 1,
      cold_start_count: 1,
      total_input_tokens: 300,
      total_cached_tokens: 50,
      total_output_tokens: 80,
      total_tokens: 430,
      avg_latency_ms: 500,
      avg_ttft_ms: 110,
      latest_seq: 10,
    },
    providers: [
      {
        id: "agy_cli",
        model: "gemini-2.5-pro",
        pool: {
          warm_count: 1,
          warm_sessions: [
            {
              session_tail: "***aaa",
              pid: 1234,
              agy_cid_prefix: "agy-cid-",
              num_turns: 2,
              idle_seconds: 3.5,
              alive: true,
            },
          ],
          circuit_breaker: {
            open: true,
            remaining_seconds: 12.3,
            reason: "rate_limited",
          },
        },
      },
    ],
  });
  enBoot.fetchLog[1].resolveJson({
    items: [
      {
        id: "call-001",
        created_at: Date.now() / 1000 - 30,
        created_at_iso: "2026-12-08T01:00:00Z",
        provider_id: "agy_cli",
        model: "gemini-2.5-pro",
        status: "error",
        warm_hit: false,
        cold_reason: "prefix_mismatch",
        checkpoint_count: 1,
        caption_source: "group",
        is_stream: true,
        is_stateless: true,
        input_tokens: 100,
        cached_tokens: 10,
        output_tokens: 20,
        total_tokens: 130,
        latency_ms: 420,
        ttft_ms: 120,
        tool_call_count: 2,
        tool_error_count: 1,
        error_message: "boom",
      },
      {
        id: "blocked-1", status: "blocked", error_kind: "search_init",
        error_message: "search_init · revision=42", model: "demo",
        created_at: Date.now()/1000,
      },
    ],
    total: 1,
    limit: 50,
    offset: 0,
    filters: { models: ["gemini-2.5-pro"], providers: ["agy_cli"] },
  });
  await flushMicrotasks();

  // Open detail drawer for row 0
  const firstRow = enBoot.byId.get("calls-tbody").children[0];
  const blockedRow = enBoot.byId.get("calls-tbody").children[1];
  assert.ok(collectAllText(blockedRow).includes("Blocked"));
  assert.ok(!collectAllText(blockedRow).includes("Cold"));
  assert.equal(enBoot.byId.get("m-success-rate").textContent, "50.0%");
  assert.equal(enBoot.byId.get("m-warm-rate").textContent, "50.0%");
  assert.ok(firstRow, "table row should be rendered");
  firstRow.dispatch("click");
  assert.equal(enBoot.fetchLog.length, 3);
  enBoot.fetchLog[2].resolveJson({
    item: {
      id: "call-001",
      created_at_iso: "2026-12-08T01:00:00Z",
      provider_id: "agy_cli",
      model: "gemini-2.5-pro",
      cli_model: "gemini-2.5-pro",
      cli_effort: "high",
      session_id: "sess-1",
      conversation_id: "conv-1",
      agy_conversation_id: "agy-1",
      pid: 1234,
      num_turns: 1,
      warm_hit: false,
      cold_reason: "prefix_mismatch",
      is_stream: true,
      is_stateless: true,
      empty_retry_used: 0,
      effort_retried: false,
      context_message_count: 2,
      sent_message_count: 1,
      image_count: 0,
      latency_ms: 420,
      diagnostics: {
        caption_source: "group", event_ref: "ab12345678ef", event_age_ms: 525, wake_detected: false,
        checkpoints: [{state: "DONE", elapsed_ms: 83, duration_ms: 65}],
        prompt_writes: [
          {body_bytes: 150000, wire_bytes: 150050, action: "warn", written: true},
          {body_bytes: 180001, wire_bytes: null, action: "body_limit", written: false},
          {body_bytes: 149000, wire_bytes: 149999, action: "allow", written: true,
           trimmed: true, trim_reason: "soft_target", original_body_bytes: 180308,
           omitted_rounds: 26, messages: {omitted: 65}, images: {loaded_omitted: 3},
           sections: {system_bytes: 10000, history_bytes: 137000, current_bytes: 2000}},
          {body_bytes: 610, wire_bytes: 680, action: "allow", written: true,
           trimmed: true, original_body_bytes: 94072, original_wire_bytes: 188190,
           omitted_rounds: 1, messages: {omitted: 4}}
        ],
        warm_reason: "prefix_mismatch", matched: 1, committed: 4, incoming: 2,
        standby: "starting", source: "claim", starting_ms: 245, refill: "pending",
        session_ms: 2, queue_ms: 4, stdin_ms: 25, first_tool_ms: 80,
        tool_ms: 31, paired_tools: 2
      },
      capabilities: {
        profile: "<b>Friends</b>", revision: 8, source: "binding",
        image_read: false, read_url: false, search_web: false, guard: "verified",
        agent_tools: [], bridge_tools: ["lookup"], mcp_servers: [],
        images: {received: 2, allowed: 0, blocked: 2, failed: 0,
                 history: 1, current: 1, forward: 0, bridge: 0}
      },
      ttft_ms: 120,
      input_tokens: 100,
      cached_tokens: 10,
      output_tokens: 20,
      total_tokens: 130,
      prompt_chars: 5,
      response_chars: 0,
      stdin_prompt: "hello",
      final_response: null,
      progress_segments: ["checking..."],
      thinking_text: null,
      tool_call_count: 2,
      tool_error_count: 1,
      tool_events: [],
      stderr_lines: ["err line"],
      status: "error",
      error_kind: "cli_error",
      error_message: "boom",
      recorded_flags: {
        prompt: true,
        response: true,
        tools: true,
        thinking: false,
        raw_contexts: false,
      },
    },
  });
  await flushMicrotasks();

  assert.ok(enBoot.byId.get("m-total-sub").textContent.includes("All-time:"));
  assert.ok(enBoot.byId.get("pool-summary-note").textContent.includes("1 provider(s)"));
  assert.ok(collectAllText(enBoot.byId.get("calls-tbody")).includes("prefix_mismatch"));
  assert.ok(enBoot.byId.get("pagination-info").textContent.includes("Showing"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("Metadata"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("Starting for 245ms"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("Body near limit"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("26 rounds"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("65 messages"));
  const drawerText = collectAllText(enBoot.byId.get("drawer-body"));
  assert.ok(drawerText.replaceAll(",", "").includes("188190 B"));
  assert.ok(collectAllText(enBoot.byId.get("calls-tbody")).includes("agy checkpoint"));
  assert.ok(collectAllText(firstRow).includes("Group caption"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("ab12345678ef"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("525ms"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("First checkpoint result"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("DONE / 65ms"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("0 B / 0 B"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("31ms · 2 matched"));
  assert.ok(
    collectAllText(enBoot.byId.get("drawer-body")).includes("Not recorded (disabled in config)")
  );

  const fetchCountBeforeToggle = enBoot.fetchLog.length;

  // Toggle EN -> ZH via #lang-btn click: ZERO extra fetch() calls!
  enBoot.byId.get("lang-btn").dispatch("click");
  assert.equal(enBoot.fetchLog.length, fetchCountBeforeToggle, "toggling language must not fetch");
  assert.equal(enBoot.storage.agy_call_log_lang, "zh");
  assert.equal(enBoot.doc.documentElement.lang, "zh-CN");
  assert.equal(enBoot.doc.documentElement.getAttribute("data-lang"), "zh");
  assert.equal(enBoot.doc.title, I18N.zh.page_title);
  assert.equal(enBoot.byId.get("lang-btn").textContent, "EN");
  assert.equal(enBoot.byId.get("filter-model").options[0].textContent, "全部模型");
  assert.equal(enBoot.byId.get("filter-provider").options[0].textContent, "全部服务商");
  assert.equal(enBoot.byId.get("live-label").textContent, "实时");
  assert.ok(enBoot.byId.get("server-info").textContent.includes("启动于"));
  assert.ok(enBoot.byId.get("m-total-sub").textContent.includes("历史累计:"));
  assert.ok(enBoot.byId.get("pool-summary-note").textContent.includes("个服务商"));
  assert.ok(collectAllText(enBoot.byId.get("pool-grid")).includes("熔断"));
  assert.ok(collectAllText(enBoot.byId.get("calls-tbody")).includes("冷启动"));
  assert.ok(collectAllText(enBoot.byId.get("calls-tbody")).includes("上下文前缀不匹配"));
  assert.ok(collectAllText(enBoot.byId.get("calls-tbody")).includes("权限拦截"));
  assert.ok(collectAllText(enBoot.byId.get("calls-tbody")).includes("启动校验"));
  assert.ok(collectAllText(enBoot.byId.get("calls-tbody")).includes("42"));
  assert.ok(enBoot.byId.get("pagination-info").textContent.includes("显示第"));
  assert.ok(enBoot.byId.get("page-indicator").textContent.includes("第 1 / 1 页"));
  const drawerZhText = collectAllText(enBoot.byId.get("drawer-body"));
  assert.ok(drawerZhText.includes("元数据"));
  assert.ok(drawerZhText.includes("进程与耗时"));
  assert.ok(drawerZhText.includes("群聊图说"));
  assert.ok(drawerZhText.includes("消息关联码"));
  assert.ok(drawerZhText.includes("未标记"));
  assert.ok(collectAllText(enBoot.byId.get("calls-tbody")).includes("群聊图说"));
  assert.ok(drawerZhText.includes("首次压缩结果"));
  assert.ok(drawerZhText.includes("agy 压缩 #1"));
  assert.ok(drawerZhText.includes("正文超限，已拦截"));
  assert.ok(drawerZhText.includes("未编码"));
  assert.ok(drawerZhText.includes("已预热 245ms，尚未就绪"));
  assert.ok(drawerZhText.includes("前缀一致 1 条"));
  assert.ok(drawerZhText.includes("首次工具事件"));
  assert.ok(drawerZhText.includes("领取后补位"));
  assert.ok(drawerZhText.includes("权限与能力"));
  assert.ok(drawerZhText.includes("<b>Friends</b>"));
  assert.ok(drawerZhText.includes("lookup"));
  assert.ok(drawerZhText.includes("图片处理统计"));
  assert.ok(drawerZhText.includes("收到 2 张"));
  assert.ok(drawerZhText.includes("放行 0 张"));
  assert.ok(drawerZhText.includes("拦截 2 张"));
  assert.ok(drawerZhText.includes("加载失败 0 张"));
  assert.ok(drawerZhText.includes("历史 1 张"));
  assert.ok(drawerZhText.includes("启动校验通过"));
  assert.ok(drawerZhText.includes("发送 Prompt"));
  assert.ok(drawerZhText.includes("工具与 MCP 调用轨迹"));
  assert.ok(drawerZhText.includes("冷启动 (上下文前缀不匹配)"));
  assert.ok(drawerZhText.includes("未开启该项记录"));

  // Toggle ZH -> EN via #lang-btn click: still ZERO extra fetch() calls!
  enBoot.byId.get("lang-btn").dispatch("click");
  assert.equal(
    enBoot.fetchLog.length,
    fetchCountBeforeToggle,
    "toggling back to EN must not fetch"
  );
  assert.equal(enBoot.storage.agy_call_log_lang, "en");
  assert.equal(enBoot.doc.documentElement.lang, "en");
  assert.equal(enBoot.byId.get("lang-btn").textContent, "中文");
  assert.equal(enBoot.byId.get("filter-model").options[0].textContent, "All Models");
  assert.equal(enBoot.byId.get("filter-provider").options[0].textContent, "All Providers");
  assert.ok(enBoot.byId.get("m-total-sub").textContent.includes("All-time:"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("Metadata"));
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("Image processing"));
  enBoot.byId.get("calls-tbody").children[1].dispatch("click");
  enBoot.fetchLog.at(-1).resolveJson({item: {
    id: "blocked-1", status: "blocked", error_kind: "search_init",
    error_message: "search_init · revision=42", model: "demo"
  }});
  await flushMicrotasks();
  const blockedDetail = collectAllText(enBoot.byId.get("drawer-body"));
  assert.ok(blockedDetail.includes("No chat content was sent"));
  assert.ok(blockedDetail.includes("revision=42"));
  assert.ok(blockedDetail.includes("No capability snapshot"));
  assert.ok(!blockedDetail.includes("Cold Start"));
  enBoot.byId.get("lang-btn").dispatch("click");
  assert.ok(collectAllText(enBoot.byId.get("drawer-body")).includes("未发送聊天内容"));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    proc = subprocess.run(
        [node, "-e", harness],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "UI_HEAD_SCRIPT": head_script,
            "UI_MAIN_SCRIPT": main_script,
            "UI_HTML_NODES": json.dumps(parser.nodes),
            "UI_HTML_I18N_KEYS": json.dumps(sorted(html_i18n_keys)),
        },
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
