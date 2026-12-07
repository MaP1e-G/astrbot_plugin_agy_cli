from __future__ import annotations

import asyncio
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
            "session_id": session_id,
            "q": q,
        }
        filtered = list(self.records)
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
