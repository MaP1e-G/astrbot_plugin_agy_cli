"""Verify admission telemetry across the provider, SQLite and read-only viewer."""

import json
from dataclasses import replace
from pathlib import Path

import aiohttp
import pytest

from agy_provider import search_guard
from agy_provider.call_log_service import CallLogService
from agy_provider.call_log_store import CallLogStore
from agy_provider.config import AgyProviderError
from agy_provider.permission_store import PermissionStore
from tests.test_call_log_integration import _find_free_port
from tests.test_call_log_telemetry import EXPECTED_CALL_LOG_KEYS
from tests.test_permission_search import setup
from tests.test_permission_turn import update


def enable(provider, recorder, **kwargs):
    runtime = provider._config_store
    runtime.update(
        replace(runtime.get(), call_log_enabled=True, call_log_record_raw_contexts=True, **kwargs)
    )
    provider.pool._call_log_recorder = recorder


@pytest.mark.parametrize(
    "reason",
    [
        "policy_closed",
        "policy_damaged",
        "search_platform",
        "search_missing_model",
        "search_sandbox",
        "search_page_access",
        "search_executable",
        "search_local_hooks",
        "search_init",
        "search_init_timeout",
        "search_files",
    ],
)
async def test_blocked_stream_records_once_without_content(
    tmp_path, fake_process_factory, monkeypatch, reason
):
    factory, spawned = fake_process_factory
    model = "" if reason == "search_missing_model" else "gemini-4-neon-low"
    provider, policies = setup(
        tmp_path,
        factory,
        monkeypatch,
        case="model" if reason == "search_init" else "ok",
        model=model,
    )
    records = []
    enable(provider, records.append, sandbox=reason == "search_sandbox")
    if reason == "policy_closed":
        policies.close()
    elif reason == "policy_damaged":
        policies.path.write_bytes(b"bad")
        policies.backup(1).unlink()
        runtime = provider._config_store
        runtime.permissions = replace(runtime.permissions, store=PermissionStore(tmp_path / "data"))
    elif reason == "search_platform":
        monkeypatch.setattr(search_guard, "WINDOWS", False)
        monkeypatch.setattr(search_guard, "LINUX", False)
    elif reason == "search_page_access":
        update(policies, {"search_web": False})
    elif reason == "search_executable":
        monkeypatch.setattr(search_guard, "verified_executable", lambda _, **kw: None)
    elif reason == "search_local_hooks":
        hooks = tmp_path / "ws" / ".agents" / "hooks.json"
        hooks.parent.mkdir(parents=True, exist_ok=True)
        hooks.write_bytes(b"{}")
    elif reason == "search_init_timeout":
        from agy_provider import runner

        async def expire(readline, **kwargs):
            readline.close()
            raise TimeoutError("PRIVATE-timeout")

        monkeypatch.setattr(runner, "await_io", expire)
    elif reason == "search_files":

        def broken(*args):
            raise search_guard.SearchUnavailable("files") from OSError("PRIVATE-path")

        monkeypatch.setattr(search_guard.SearchGuard, "verify_files", broken)

    stream = provider.text_chat_stream(
        prompt="PRIVATE-message",
        session_id="PRIVATE-session",
        conversation_id="PRIVATE-cid",
        system_prompt="PRIVATE-instructions",
        contexts=[{"role": "user", "content": "PRIVATE-history"}],
    )
    try:
        reply = await anext(stream)
        assert "权限" in reply.completion_text and "revision" not in reply.completion_text
        assert len(records) == 1
        await stream.aclose()
        (record,) = records
        assert set(record) == EXPECTED_CALL_LOG_KEYS
        assert record["status"] == "blocked" and record["error_kind"] == reason
        assert record["capabilities"]["revision"] == policies.state.policies.revision
        if reason.startswith("search_"):
            assert record["capabilities"]["guard"] == "failed"
        assert f"revision={policies.state.policies.revision}" in record["error_message"]
        assert record["model"] == model and record["is_stream"]
        assert not record["sent_message_count"] and not record["total_tokens"]
        assert record["raw_contexts"] is None and record["stderr_lines"] is None
        assert "PRIVATE" not in json.dumps(record)
        assert not any(proc.stdin_lines for _, _, proc in spawned)
    finally:
        await stream.aclose()
        await provider.terminate()


async def test_blocked_stateless_disabled_and_recorder_failure(
    tmp_path, fake_process_factory, monkeypatch
):
    factory, spawned = fake_process_factory
    provider, policies = setup(tmp_path, factory, monkeypatch)
    records = []
    provider.pool._call_log_recorder = records.append
    policies.close()
    try:
        with pytest.raises(AgyProviderError):
            await provider.test()
        assert not records
        enable(provider, records.append)
        with pytest.raises(AgyProviderError):
            await provider.test()
        (record,) = records
        assert record["is_stateless"] and record["status"] == "blocked"

        def fail(_):
            raise RuntimeError("offline")

        enable(provider, fail)
        result = await provider.text_chat(session_id="s", prompt="hello")
        assert "权限" in result.completion_text and not spawned
    finally:
        await provider.terminate()


async def test_blocked_calls_are_queryable_on_loopback(tmp_path, fake_process_factory, monkeypatch):
    factory, _ = fake_process_factory
    provider, policies = setup(tmp_path, factory, monkeypatch)
    enable(provider, None, call_log_port=_find_free_port())
    service = CallLogService()
    try:
        await service.start(provider._config_store.get(), data_dir=tmp_path, providers_getter=list)
        update(policies, {"search_web": False})
        await provider.text_chat(session_id="PRIVATE-session", prompt="PRIVATE-prompt")
        await service.flush()
        async with aiohttp.ClientSession() as client:

            async def get(route):
                async with client.get(service.url + "api/" + route) as response:
                    assert response.status == 200
                    return await response.json()

            summary = (await get("status"))["summary"]
            assert summary["total_calls"] == summary["blocked_count"] == 1
            assert summary["error_count"] == summary["cold_start_count"] == 0
            (row,) = (await get("calls?status=blocked&q=search_page_access"))["items"]
            detail = (await get("calls/" + row["id"]))["item"]
            assert "PRIVATE" not in json.dumps(detail)
            assert detail["capabilities"]["guard"] == "failed"
            assert "capabilities" not in row
            assert (await get("calls?warm_hit=cold"))["total"] == 0
    finally:
        await provider.terminate()
        await service.stop()


def test_blocked_calls_do_not_bias_existing_metrics(tmp_path):
    store = CallLogStore(tmp_path / "log.db")
    try:
        store.append({"warm_hit": True, "latency_ms": 200, "status": "success"})
        store.append({"status": "blocked", "latency_ms": 1})
        store.append({"status": "aborted", "latency_ms": 2500, "cold_reason": "debounced"})
        data = store.get_summary()
        assert data["total_calls"] == 3
        assert data["debounced_count"] == 1
        assert data["warm_hit_rate"] == 1 and data["avg_latency_ms"] == 200
        assert data["blocked_count"] == 1 and data["cold_start_count"] == 0
    finally:
        store.close()


async def test_guard_recheck_logs_only_current_turn_metadata(
    tmp_path, fake_process_factory, monkeypatch
):
    factory, spawned = fake_process_factory
    provider, _ = setup(tmp_path, factory, monkeypatch)
    records = []
    enable(provider, records.append)
    try:
        first = await provider.text_chat(prompt="hello", session_id="s")
        assert first.completion_text == "ok"
        hook = Path(spawned[0][1]["cwd"]) / ".agents" / "hooks.json"
        hook.chmod(0o600)
        hook.write_bytes(b"{}")
        history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "ok"}]
        await provider.text_chat(prompt="PRIVATE-message", session_id="s", contexts=history)
        assert [r["status"] for r in records] == ["success", "blocked"]
        assert records[1]["error_kind"] == "search_files"
        assert records[0]["raw_contexts"] and records[1]["raw_contexts"] is None
        assert len(spawned) == 1 and len(spawned[0][2].stdin_lines) == 1
        assert not provider.pool._warm_pool
    finally:
        await provider.terminate()


async def test_effort_retry_counts_input_once(tmp_path, fake_process_factory, monkeypatch):
    from agy_provider.media import MediaCacheManager
    from agy_provider.permissions import template_rules

    factory, spawned = fake_process_factory
    provider, policies = setup(tmp_path, factory, monkeypatch, model="demo", case="effort_retry")
    records = []
    enable(provider, records.append, default_effort="low")
    update(policies, {**template_rules("image"), "max_images_per_turn": 1})

    async def fail(*args, **kwargs):
        return None

    monkeypatch.setattr(MediaCacheManager, "ingest", fail)
    try:
        await provider.text_chat(prompt="hello", session_id="s", image_urls=["a", "b"])
        assert len(spawned) == 2
        (row,) = records
        assert row["effort_retried"]
        images = row["capabilities"]["images"]
        assert (
            images["received"] == 2
            and images["allowed"] == images["blocked"] == images["failed"] == 1
        )
    finally:
        await provider.terminate()


async def test_capabilities_follow_request_not_later_policy(
    tmp_path, fake_process_factory, monkeypatch
):
    import asyncio

    from agy_provider.permissions import template_rules

    factory, spawned = fake_process_factory
    provider, policies = setup(tmp_path, factory, monkeypatch)
    records = []
    enable(provider, records.append)
    old = [
        {"role": "user", "content": [{"type": "image_url", "image_url": "PRIVATE-old"}]},
        {"role": "assistant", "content": "old reply"},
    ]
    try:
        task = asyncio.create_task(
            provider.text_chat(
                session_id="s", prompt="look", contexts=old, image_urls=["PRIVATE-new"]
            )
        )
        async with asyncio.timeout(5):
            while not spawned:
                await asyncio.sleep(0.01)
        update(policies, template_rules("image"))
        await task
        await provider.text_chat(session_id="s", prompt="start")
        history = [{"role": "user", "content": "start"}, {"role": "assistant", "content": "ok"}]
        await provider.text_chat(session_id="s", prompt="next", contexts=history)
        first, second, third = [r["capabilities"] for r in records]
        assert first["profile"] == "Community" and first["source"] == "fallback"
        assert first["revision"] == 1 and second["revision"] == 2
        assert not first["image_read"] and not first["read_url"] and not first["search_web"]
        assert first["guard"] == "verified" and first["agent_tools"] == []
        assert second["guard"] == "verified" and second["agent_tools"] == ["read_file"]
        assert third["guard"] == "reused" and third["image_read"]
        assert first["images"] == {
            "received": 2,
            "allowed": 0,
            "blocked": 2,
            "failed": 0,
            "current": 1,
            "history": 1,
            "forward": 0,
            "bridge": 0,
        }
        assert "PRIVATE" not in json.dumps(first)
        store = CallLogStore(tmp_path / "caps.db")
        try:
            store.append(records[0])
            store.append({"id": "old", "image_count": 3})
            assert "capabilities" not in json.dumps(store.list_calls())
            assert store.get_call("old")["capabilities"] is None
            assert store.get_call("old")["diagnostics"] is None
            assert "diagnostics" not in json.dumps(store.list_calls())
            assert store.get_call(records[0]["id"])["diagnostics"] == records[0]["diagnostics"]
            assert store.get_call(records[0]["id"])["capabilities"] == first
        finally:
            store.close()
    finally:
        await provider.terminate()


@pytest.mark.parametrize("record_tools", [True, False])
async def test_forward_images_and_failed_loads(
    tmp_path, fake_process_factory, monkeypatch, record_tools
):
    from agy_provider.media import MediaCacheManager

    config = tmp_path / "ws/.agents/mcp_config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"mcpServers":{"one":{"command":"mock"},"two":{"command":"mock"}}}')

    factory, _ = fake_process_factory
    provider, policies = setup(tmp_path, factory, monkeypatch)
    update(policies, {"max_images_per_turn": 2})
    records = []
    enable(provider, records.append, call_log_record_tools=record_tools)

    async def unavailable(*args, **kwargs):
        return None

    monkeypatch.setattr(MediaCacheManager, "ingest", unavailable)
    text = "[附件1] 类型:图片 URL:https://qpic.cn/download?fileid=one&rkey=PRIVATE"
    try:
        await provider.text_chat(session_id="s", prompt=text + "\n" + text, image_urls=["a", "b"])
        cap = records[0]["capabilities"]
        assert cap["guard"] == "inherit" and cap["agent_tools"] is None
        assert cap["mcp_servers"] == (["one", "two"] if record_tools else None)
        assert cap["bridge_tools"] == ([] if record_tools else None)
        assert cap["images"] == {
            "received": 3,
            "allowed": 2,
            "blocked": 1,
            "failed": 2,
            "current": 2,
            "history": 0,
            "forward": 1,
            "bridge": 0,
        }
        assert "PRIVATE" not in json.dumps(cap)
        update(policies, {"enable_image_read": False})
        await provider.text_chat(session_id="other", prompt=text + "\n" + text)
        counts = records[-1]["capabilities"]["images"]
        assert counts["received"] == counts["forward"] == counts["blocked"] == 1
    finally:
        await provider.terminate()
