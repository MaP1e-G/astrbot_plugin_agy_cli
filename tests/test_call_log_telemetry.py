from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
from pathlib import Path
from typing import Any

import pytest

from agy_provider.config import AgyProviderError, PluginRuntimeConfig, RuntimeConfigStore
from agy_provider.context_sync import (
    WarmSessionSnapshot,
    build_sync_payload,
    compute_assistant_turn_fp,
    plan_context_sync,
)
from agy_provider.protocol import StreamEventKind, parse_stream_event
from agy_provider.provider import AgyCliProvider
from agy_provider.runner import (
    AgyProcessPool,
    get_shared_call_log_recorder,
    set_shared_call_log_recorder,
)
from agy_provider.security import McpDiscoveryRoots
from agy_provider.turn_stream import PromptAttemptState, PromptFrame, stream_single_prompt
from tests.conftest import FakeAgyProcess

EXPECTED_CALL_LOG_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "created_at",
        "created_at_iso",
        "provider_id",
        "model",
        "cli_model",
        "cli_effort",
        "session_id",
        "conversation_id",
        "agy_conversation_id",
        "pid",
        "is_stream",
        "is_stateless",
        "warm_hit",
        "cold_reason",
        "num_turns",
        "status",
        "error_kind",
        "error_message",
        "latency_ms",
        "ttft_ms",
        "empty_retry_used",
        "effort_retried",
        "input_tokens",
        "cached_tokens",
        "output_tokens",
        "total_tokens",
        "context_message_count",
        "sent_message_count",
        "image_count",
        "prompt_chars",
        "response_chars",
        "tool_call_count",
        "tool_error_count",
        "prompt_preview",
        "response_preview",
        "stdin_prompt",
        "final_response",
        "progress_segments",
        "thinking_text",
        "tool_events",
        "stderr_lines",
        "raw_contexts",
        "recorded_flags",
        "capabilities",
        "diagnostics",
    }
)


def _make_roots(tmp_path: Path, ws: Path) -> McpDiscoveryRoots:
    return McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=tmp_path / "global_cfg",
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "global_settings.json",
    )


def _make_telemetry_pool(
    tmp_path: Path,
    process_factory: Any,
    *,
    runtime_overrides: dict[str, Any] | None = None,
    call_log_flags: dict[str, Any] | None = None,
    clock_fn: Any = None,
    recorder: Any = None,
) -> tuple[AgyProcessPool, Path, RuntimeConfigStore]:
    ws = tmp_path / "ws"
    data_dir = tmp_path / "plugin_data"
    flags = {
        "call_log_enabled": True,
        "call_log_record_prompt": True,
        "call_log_record_response": True,
        "call_log_record_tools": True,
        "call_log_record_thinking": True,
        "call_log_record_raw_contexts": False,
        **(call_log_flags or {}),
    }
    cfg = PluginRuntimeConfig.from_mapping(
        {
            "executable": "agy",
            "workspace_dir": str(ws),
            **flags,
            **(runtime_overrides or {}),
        }
    )
    store = RuntimeConfigStore(cfg)
    pool = AgyProcessPool(
        store,
        data_dir=data_dir,
        process_factory=process_factory,
        clock=clock_fn,
        mcp_discovery_roots=_make_roots(tmp_path, ws),
        temp_dir=tmp_path / "sys_temp",
        graceful_close_timeout=0.05,
        call_log_recorder=recorder,
    )
    return pool, ws, store


def _success_events(
    text: str,
    *,
    cid: str = "agy-conv-1",
    chunks: list[str] | None = None,
    in_tok: int = 100,
    cached_tok: int = 0,
    out_tok: int = 20,
    num_turns: int = 1,
    explicit_response: str | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [{"event": "init", "conversation_id": cid}]
    for ch in chunks or []:
        events.append({"event": "assistant", "delta": ch})
    events.append(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "conversation_id": cid,
                "response": text if explicit_response is None else explicit_response,
                "num_turns": num_turns,
                "usage": {
                    "input_tokens": in_tok,
                    "cache_read_tokens": cached_tok,
                    "output_tokens": out_tok,
                },
            },
        }
    )
    return events


async def test_cli_checkpoint_dedup_and_next_warm_turn(tmp_path, fake_process_factory):
    from agy_provider.call_log_store import CallLogStore

    def checkpoint(state, index, duration=None):
        return {
            "event": "step_update",
            "step_update": {
                "step_type": "checkpoint",
                "state": state,
                "step_index": index,
                "duration_seconds": duration,
                "text_delta": "internal only",
                "usage": {"input_tokens": 52948, "cache_read_tokens": 477460},
            },
        }

    first = _success_events("ack", chunks=["ack"], in_tok=120, cached_tok=30)
    first[1:1] = [
        checkpoint("ACTIVE", 53),
        checkpoint("DONE", 53),
        checkpoint("DONE", 53, 8.1250822),
        checkpoint("DONE", 53, 8.1250822),
        checkpoint("ERROR", 54),
        checkpoint("ACTIVE", 55),
    ]
    factory, spawned = fake_process_factory
    second = _success_events("again", in_tok=150, cached_tok=40, num_turns=2)
    records = []
    pool, _, _ = _make_telemetry_pool(
        tmp_path,
        factory(lambda *_: FakeAgyProcess(scripted_turns=[first, second])),
        call_log_flags={"call_log_record_tools": False, "call_log_record_thinking": False},
        recorder=records.append,
    )
    opts = dict(provider_id="p", provider_config={}, session_id="s")
    try:
        chunks = [r async for r in pool.stream_turn(**opts, prompt="first", is_stream=True)]
        assert chunks[-1].completion_text == "ack"
        assert all("internal only" not in (r.completion_text or "") for r in chunks)
        history = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "ack"}]
        await pool.run_turn(**opts, contexts=history, prompt="follow")
        a, b = records
        checks = a["diagnostics"]["checkpoints"]
        assert len(checks) == 2
        assert checks[0]["state"] == "DONE" and checks[0]["duration_ms"] == 8125
        assert checks[1]["state"] == "ERROR" and checks[1]["duration_ms"] is None
        assert 0 <= checks[0]["elapsed_ms"] <= a["ttft_ms"]
        assert a["status"] == "success" and a["tool_call_count"] == a["tool_error_count"] == 0
        assert "internal only" not in str(a)
        assert (a["input_tokens"], a["cached_tokens"]) == (120, 30)
        assert (b["input_tokens"], b["cached_tokens"]) == (30, 10)
        assert b["warm_hit"] and len(spawned) == 1 and "checkpoints" not in b["diagnostics"]
        store = CallLogStore(tmp_path / "check.db")
        try:
            store.append(a)
            store.append(b)
            rows = {r["id"]: r for r in store.list_calls()["items"]}
            assert rows[a["id"]]["checkpoint_count"] == 2
            assert "checkpoint_count" not in rows[b["id"]]
            assert store.get_call(a["id"])["diagnostics"]["checkpoints"] == checks
        finally:
            store.close()
    finally:
        await pool.close_all(shutdown=True)


def test_plan_context_sync_all_cold_reasons_and_priority() -> None:
    p1 = build_sync_payload(prompt="hello", system_prompt="sys-1")
    p2 = build_sync_payload(
        contexts=[
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "next"},
        ],
        system_prompt="sys-1",
    )
    committed = (p1.incoming_fps[0], compute_assistant_turn_fp("hi"))

    def _snap(**overrides: Any) -> WarmSessionSnapshot:
        base = {
            "pid": 1234,
            "agy_conversation_id": "agy-1",
            "astrbot_conversation_id": "conv-1",
            "config_sig": "sig-1",
            "system_hash": p2.system_hash,
            "committed_fps": committed,
            "num_turns": 2,
            "alive": True,
        }
        base.update(overrides)
        return WarmSessionSnapshot(**base)

    # 1. Warm hit -> cold_reason == ""
    hit = plan_context_sync(
        p2,
        session_id="sess-1",
        conversation_id="conv-1",
        current_config_sig="sig-1",
        max_turns_per_session=10,
        warm_session=_snap(),
    )
    assert hit.warm_hit is True
    assert hit.cold_reason == ""

    # 2. Priority 1: stateless (even when warm_session is None or dead)
    assert (
        plan_context_sync(
            p2,
            session_id=None,
            conversation_id="conv-1",
            current_config_sig="sig-1",
            max_turns_per_session=10,
            warm_session=_snap(alive=False),
        ).cold_reason
        == "stateless"
    )
    assert (
        plan_context_sync(
            p2,
            session_id="sess-1",
            conversation_id="conv-1",
            current_config_sig="sig-1",
            max_turns_per_session=10,
            warm_session=_snap(),
            persist=False,
        ).cold_reason
        == "stateless"
    )

    # 3. Priority 2: no_warm_session
    assert (
        plan_context_sync(
            p2,
            session_id="sess-1",
            conversation_id="conv-1",
            current_config_sig="sig-1",
            max_turns_per_session=10,
            warm_session=None,
        ).cold_reason
        == "no_warm_session"
    )

    # 4. Priority 3: process_dead (beats max_turns_reached/config_changed)
    assert (
        plan_context_sync(
            p2,
            session_id="sess-1",
            conversation_id="conv-1",
            current_config_sig="sig-1",
            max_turns_per_session=2,
            warm_session=_snap(alive=False, config_sig="old"),
        ).cold_reason
        == "process_dead"
    )

    # 5. Priority 4: max_turns_reached (beats config_changed)
    assert (
        plan_context_sync(
            p2,
            session_id="sess-1",
            conversation_id="conv-1",
            current_config_sig="sig-1",
            max_turns_per_session=2,
            warm_session=_snap(num_turns=2, config_sig="old"),
        ).cold_reason
        == "max_turns_reached"
    )

    # 6. Priority 5: config_changed (beats conversation_changed)
    assert (
        plan_context_sync(
            p2,
            session_id="sess-1",
            conversation_id="conv-2",
            current_config_sig="sig-1",
            max_turns_per_session=10,
            warm_session=_snap(config_sig="sig-old"),
        ).cold_reason
        == "config_changed"
    )

    # 7. Priority 6: conversation_changed (beats system_prompt_changed)
    assert (
        plan_context_sync(
            p2,
            session_id="sess-1",
            conversation_id="conv-2",
            current_config_sig="sig-1",
            max_turns_per_session=10,
            warm_session=_snap(system_hash="other-sys"),
        ).cold_reason
        == "conversation_changed"
    )

    # 8. Priority 7: system_prompt_changed (beats prefix_mismatch)
    assert (
        plan_context_sync(
            p2,
            session_id="sess-1",
            conversation_id="conv-1",
            current_config_sig="sig-1",
            max_turns_per_session=10,
            warm_session=_snap(system_hash="other-sys", committed_fps=("mismatch",)),
        ).cold_reason
        == "system_prompt_changed"
    )

    # 9. Priority 8: prefix_mismatch
    assert (
        plan_context_sync(
            p2,
            session_id="sess-1",
            conversation_id="conv-1",
            current_config_sig="sig-1",
            max_turns_per_session=10,
            warm_session=_snap(committed_fps=("different-fp",)),
        ).cold_reason
        == "prefix_mismatch"
    )


def test_tool_timing_counts_overlaps_once_and_ignores_incomplete_pairs():
    from agy_provider.call_log_telemetry import _tool_timing

    def ev(step, state, at):
        return dict(
            step_id=step,
            state=state,
            elapsed_ms=at,
            kind="tool_error" if state == "ERROR" else "tool_call",
        )

    events = [
        ev("a", "ACTIVE", 10),
        ev("b", "RUNNING", 20),
        ev("a", "DONE", 40),
        ev("b", "ERROR", 50),
        ev("c", "ACTIVE", 70),
        ev("d", "ACTIVE", 80),
        ev("d", "DONE", 85),
        ev("e", "DONE", 90),
    ]
    assert _tool_timing(events) == dict(first_tool_ms=10, tool_ms=45, paired_tools=3)
    assert _tool_timing([ev("a", "DONE", 10)]) == dict(first_tool_ms=10)
    assert _tool_timing([]) == {}


def test_protocol_extracts_thinking_and_tool_fields_with_truncation() -> None:
    # Step-update thinking variants
    ev_think_step = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "thought",
                "step_id": "t-1",
                "thought_delta": "analyzing ",
            },
        }
    )
    assert ev_think_step.kind == StreamEventKind.THINKING
    assert ev_think_step.thinking_text == "analyzing "
    assert ev_think_step.step_id == "t-1"

    # Top-level thinking event
    ev_think_top = parse_stream_event({"event": "reasoning", "reasoning": "step by step"})
    assert ev_think_top.kind == StreamEventKind.THINKING
    assert ev_think_top.thinking_text == "step by step"

    # Tool call with MCP server, state normalization, and long detail truncation (<= 2000)
    huge_arg = "x" * 2500
    ev_tool_call = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "mcp_tool",
                "step_index": 7,
                "tool_name": "query_meme",
                "server_name": "memewiki",
                "state": "STEP_STATE_RUNNING",
                "arguments": {"q": huge_arg},
            },
        }
    )
    assert ev_tool_call.kind == StreamEventKind.TOOL_CALL
    assert ev_tool_call.step_id == "7"
    assert ev_tool_call.tool_name == "query_meme"
    assert ev_tool_call.mcp_server == "memewiki"
    assert ev_tool_call.tool_state == "RUNNING"
    assert len(ev_tool_call.tool_detail) == 2000
    assert ev_tool_call.tool_detail.endswith("...")

    # Tool error preserves existing tool_error while populating new fields
    ev_tool_err = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "step_id": "8",
                "tool_name": "read_file",
                "mcp_server": "fs",
                "state": "TOOL_STATE_FAILED",
                "tool_info": {"error": {"message": "permission denied"}},
            },
        }
    )
    assert ev_tool_err.kind == StreamEventKind.TOOL_ERROR
    assert ev_tool_err.tool_error == "read_file: permission denied"
    assert ev_tool_err.tool_name == "read_file"
    assert ev_tool_err.mcp_server == "fs"
    assert ev_tool_err.tool_state == "FAILED"
    assert ev_tool_err.tool_detail == "permission denied"


async def test_stream_single_prompt_ttft_thinking_dedup_and_tool_cap() -> None:
    class _DummyHandle:
        def __init__(self, stdout_lines: list[dict[str, Any]]) -> None:
            from collections import deque

            from tests.conftest import _FakeStreamReader, _FakeStreamWriter

            self.alive = True
            self.num_turns = 0
            self.agy_conversation_id = ""
            self.stderr_seq = 0
            self.stderr_lines: deque[tuple[int, str]] = deque()
            reader = _FakeStreamReader()
            for obj in stdout_lines:
                reader.feed_json(obj)
            reader.feed_eof()
            writer = _FakeStreamWriter()

            class _Proc:
                stdin = writer
                stdout = reader
                returncode = None

            self.proc = _Proc()

        def stderr_delta_since(self, _seq: int) -> list[str]:
            return []

    ticks = [10.0, 10.1, 10.25, 10.5]
    tick_idx = [0]

    def _clock() -> float:
        val = ticks[min(tick_idx[0], len(ticks) - 1)]
        tick_idx[0] += 1
        return val

    events: list[dict[str, Any]] = [
        {"event": "thought", "thought": "A"},
        {"event": "thought", "thought": "AB"},
        {"event": "thought", "thought": "AB"},
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool_call",
                "step_id": "s1",
                "tool_name": "read_file",
                "state": "RUNNING",
                "arguments": {"p": "a.py"},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool_call",
                "step_id": "s1",
                "tool_name": "read_file",
                "state": "RUNNING",
                "arguments": {"p": "a.py", "extra": 1},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool_call",
                "step_id": "s1",
                "tool_name": "read_file",
                "state": "DONE",
                "output": "ok",
            },
        },
        {"event": "assistant", "delta": "Hello "},
        {"event": "assistant", "delta": "world"},
        {"event": "result", "result": {"status": "SUCCESS", "response": "Hello world"}},
    ]
    # Also test capture_tools=False vs True and 200 cap
    from agy_provider.runner import CircuitBreaker

    state = PromptAttemptState()
    cfg = PluginRuntimeConfig()
    handle = _DummyHandle(events)
    chunks = [
        c
        async for c in stream_single_prompt(
            active_handle=handle,
            frame=PromptFrame("hi"),
            deadline=999.0,
            abort_signal=None,
            runtime_cfg=cfg,
            effort_retried=False,
            from_global_default=False,
            state=state,
            clock=_clock,
            is_closing=lambda: False,
            shutdown_event=asyncio.Event(),
            circuit_breaker=CircuitBreaker(clock=_clock),
            drain_stderr_briefly=lambda _h: asyncio.sleep(0),
            turn_started_at=10.0,
            capture_thinking=True,
            capture_tools=True,
        )
    ]
    assert len(chunks) == 2
    assert "".join(state.thinking_chunks) == "AB"
    assert state.first_text_at is not None
    assert state.tool_call_count == 1
    # Same state ("RUNNING") merged in-place; state transition ("DONE") appended -> 2 entries
    assert len(state.tool_events) == 2
    assert state.tool_events[0]["state"] == "RUNNING"
    assert "extra" in state.tool_events[0]["detail"]
    assert state.tool_events[1]["state"] == "DONE"
    assert state.tool_events[1]["detail"] == "ok"

    # When capture_tools=False & capture_thinking=False, counts still increment, lists stay empty
    many_tools = [
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool_call",
                "step_id": f"id-{i}",
                "tool_name": "t",
                "state": "DONE",
            },
        }
        for i in range(210)
    ] + [
        {"event": "thought", "thought": "hidden"},
        {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}},
    ]
    state_off = PromptAttemptState()
    async for _ in stream_single_prompt(
        active_handle=_DummyHandle(many_tools),
        frame=PromptFrame("hi"),
        deadline=999.0,
        abort_signal=None,
        runtime_cfg=cfg,
        effort_retried=False,
        from_global_default=False,
        state=state_off,
        clock=lambda: 20.0,
        is_closing=lambda: False,
        shutdown_event=asyncio.Event(),
        circuit_breaker=CircuitBreaker(),
        drain_stderr_briefly=lambda _h: asyncio.sleep(0),
        turn_started_at=10.0,
        capture_thinking=False,
        capture_tools=False,
    ):
        pass
    assert state_off.tool_call_count == 210
    assert state_off.tool_events == []
    assert state_off.thinking_chunks == []

    # With capture_tools=True, tool_events is capped at 200
    state_capped = PromptAttemptState()
    async for _ in stream_single_prompt(
        active_handle=_DummyHandle(many_tools),
        frame=PromptFrame("hi"),
        deadline=999.0,
        abort_signal=None,
        runtime_cfg=cfg,
        effort_retried=False,
        from_global_default=False,
        state=state_capped,
        clock=lambda: 20.0,
        is_closing=lambda: False,
        shutdown_event=asyncio.Event(),
        circuit_breaker=CircuitBreaker(),
        drain_stderr_briefly=lambda _h: asyncio.sleep(0),
        turn_started_at=10.0,
        capture_thinking=False,
        capture_tools=True,
    ):
        pass
    assert state_capped.tool_call_count == 210
    assert len(state_capped.tool_events) == 200


async def test_telemetry_disabled_vs_shared_recorder_and_provider_stream_sync(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, _ = fake_process_factory
    records: list[dict[str, Any]] = []

    try:
        # 1. Disabled switch -> zero records even with shared recorder registered
        set_shared_call_log_recorder(records.append)
        assert get_shared_call_log_recorder() is not None

        pool_off, _, _ = _make_telemetry_pool(
            tmp_path / "off",
            make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events("ok")])),
            call_log_flags={"call_log_enabled": False},
        )
        await pool_off.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "model": "gemini-4-neon"},
            session_id="s-off",
            prompt="hello",
        )
        assert records == []
        await pool_off.close_all()

        # 2. Enabled with AgyCliProvider (uses shared recorder automatically)
        now = [100.0]

        def _clock() -> float:
            val = now[0]
            now[0] += 0.05
            return val

        def _turn_builder(_cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
            return FakeAgyProcess(
                scripted_turns=[
                    [
                        {"event": "init", "conversation_id": "agy-cid-1"},
                        {"event": "thought", "thought": "pondering"},
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_type": "mcp_tool",
                                "step_id": "1",
                                "tool_name": "search",
                                "mcp_server": "web",
                                "state": "DONE",
                                "output": "found",
                            },
                        },
                        {"event": "assistant", "delta": "Hello "},
                        {"event": "assistant", "delta": "stream"},
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "conversation_id": "agy-cid-1",
                                "response": "Hello stream",
                                "num_turns": 1,
                                "usage": {
                                    "input_tokens": 120,
                                    "cache_read_tokens": 30,
                                    "output_tokens": 10,
                                },
                            },
                        },
                    ],
                    _success_events(
                        "second reply",
                        cid="agy-cid-1",
                        in_tok=140,
                        cached_tok=50,
                        out_tok=25,
                        num_turns=2,
                    ),
                ],
                stderr_lines=["turn1 stderr notice"],
            )

        ws = tmp_path / "on" / "ws"
        cfg = PluginRuntimeConfig.from_mapping(
            {"executable": "agy", "workspace_dir": str(ws), "call_log_enabled": True}
        )
        store = RuntimeConfigStore(cfg)
        provider = AgyCliProvider(
            {
                "id": "prov-main",
                "model": "gemini-4-neon-high",
                "custom_extra_body": {"effort": "high"},
            },
            {},
            config_store=store,
            data_dir=tmp_path / "on" / "data",
            process_factory=make_factory(_turn_builder),
            mcp_discovery_roots=_make_roots(tmp_path / "on", ws),
            temp_dir=tmp_path / "on" / "tmp",
            graceful_close_timeout=0.05,
        )
        # Non-stream text_chat -> is_stream=False, cold_reason="no_warm_session"
        resp1 = await provider.text_chat(
            prompt="first question",
            session_id="sess-1",
            conversation_id="astr-c1",
        )
        assert resp1.completion_text == "Hello stream"
        assert len(records) == 1
        rec1 = records[0]
        assert set(rec1.keys()) == EXPECTED_CALL_LOG_KEYS
        assert rec1["provider_id"] == "prov-main"
        assert rec1["model"] == "gemini-4-neon-high"
        assert rec1["cli_model"] == "gemini-4-neon"
        assert rec1["cli_effort"] == "high"
        assert rec1["session_id"] == "sess-1"
        assert rec1["conversation_id"] == "astr-c1"
        assert rec1["agy_conversation_id"] == "agy-cid-1"
        assert rec1["pid"] > 0
        assert rec1["is_stream"] is False
        assert rec1["is_stateless"] is False
        assert rec1["warm_hit"] is False
        assert rec1["cold_reason"] == "no_warm_session"
        assert rec1["num_turns"] == 1
        assert rec1["status"] == "success"
        assert rec1["input_tokens"] == 120
        assert rec1["cached_tokens"] == 30
        assert rec1["output_tokens"] == 10
        assert rec1["total_tokens"] == 160
        assert rec1["ttft_ms"] is not None and rec1["ttft_ms"] >= 0
        assert rec1["latency_ms"] >= rec1["ttft_ms"]
        assert rec1["thinking_text"] == "pondering"
        assert rec1["tool_call_count"] == 1
        assert rec1["tool_error_count"] == 0
        assert rec1["tool_events"] is not None and len(rec1["tool_events"]) == 1
        diag = rec1["diagnostics"]
        assert diag["stdin_ms"] <= diag["first_tool_ms"] <= rec1["latency_ms"]
        assert diag["queue_ms"] >= 0 and diag["session_ms"] >= 0
        assert rec1["stderr_lines"] == ("turn1 stderr notice",)
        assert rec1["stdin_prompt"] == "first question"
        assert rec1["final_response"] == "Hello stream"
        assert rec1["raw_contexts"] is None

        # Stream text_chat_stream with break after final chunk -> is_stream=True, warm_hit=True,
        # status="success", and stderr_lines is empty for turn 2 (does NOT repeat turn 1 stderr!)
        async with contextlib.aclosing(
            provider.text_chat_stream(
                contexts=[
                    {"role": "user", "content": "first question"},
                    {"role": "assistant", "content": "Hello stream"},
                    {"role": "user", "content": "follow up"},
                ],
                session_id="sess-1",
                conversation_id="astr-c1",
            )
        ) as stream2:
            async for chunk in stream2:
                if not chunk.is_chunk:
                    break

        assert len(records) == 2
        rec2 = records[1]
        assert rec2["is_stream"] is True
        assert rec2["warm_hit"] is True
        assert rec2["cold_reason"] == ""
        assert rec2["status"] == "success"
        assert rec2["input_tokens"] == 20
        assert rec2["cached_tokens"] == 20
        assert rec2["output_tokens"] == 15
        assert rec2["total_tokens"] == 55
        assert rec2["num_turns"] == 2
        assert rec2["stderr_lines"] == ()
        await provider.terminate()
    finally:
        set_shared_call_log_recorder(None)


async def test_sub_toggles_and_raw_contexts_image_sanitization(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, _ = fake_process_factory
    records: list[dict[str, Any]] = []

    class _ObjRecorder:
        def record_call(self, rec: dict[str, Any]) -> None:
            records.append(rec)

    # 1. All content sub-toggles False (still keeps counts & previews empty)
    pool_min, _, _ = _make_telemetry_pool(
        tmp_path / "min",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [
                        {"event": "thought", "thought": "secret"},
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_type": "tool",
                                "step_id": "1",
                                "tool_name": "read_file",
                                "state": "FAILED",
                                "error": "nope",
                            },
                        },
                        {"event": "result", "result": {"status": "SUCCESS", "response": "done!"}},
                    ]
                ],
                stderr_lines=["err line"],
            )
        ),
        call_log_flags={
            "call_log_enabled": True,
            "call_log_record_prompt": False,
            "call_log_record_response": False,
            "call_log_record_tools": False,
            "call_log_record_thinking": False,
            "call_log_record_raw_contexts": False,
        },
        recorder=_ObjRecorder(),
    )
    await pool_min.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "m"},
        session_id="s-min",
        prompt="my secret prompt",
    )
    assert len(records) == 1
    r_min = records[0]
    assert r_min["stdin_prompt"] is None
    assert r_min["prompt_preview"] == ""
    assert r_min["final_response"] is None
    assert r_min["progress_segments"] is None
    assert r_min["response_preview"] == ""
    assert r_min["tool_events"] is None
    assert "first_tool_ms" not in r_min["diagnostics"]
    assert r_min["stderr_lines"] is None
    assert r_min["thinking_text"] is None
    assert r_min["raw_contexts"] is None
    assert r_min["tool_error_count"] == 1
    assert r_min["prompt_chars"] == len("my secret prompt")
    assert r_min["response_chars"] == len("done!")
    assert r_min["recorded_flags"] == {
        "prompt": False,
        "response": False,
        "tools": False,
        "thinking": False,
        "raw_contexts": False,
    }
    await pool_min.close_all()

    # 2. raw_contexts=True sanitizes data:/base64:// URIs without dumping MBs of base64
    records.clear()
    huge_b64 = "A" * 5000
    data_uri = f"data:image/png;base64,{huge_b64}"
    b64_uri = f"base64://{huge_b64}"
    long_prompt = "line1\nline2\t" + ("x" * 200)

    pool_raw, _, _ = _make_telemetry_pool(
        tmp_path / "raw",
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events("ok\nline2")])),
        call_log_flags={
            "call_log_enabled": True,
            "call_log_record_raw_contexts": True,
        },
        recorder=records.append,
    )
    await pool_raw.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "m"},
        session_id=None,
        system_prompt="Be helpful",
        contexts=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": long_prompt},
                    {"type": "image_url", "image_url": {"url": data_uri, "id": "img-1"}},
                    {"type": "image_url", "image_url": b64_uri},
                ],
            }
        ],
    )
    assert len(records) == 1
    r_raw = records[0]
    assert r_raw["is_stateless"] is True
    assert r_raw["cold_reason"] == "stateless"
    assert len(r_raw["prompt_preview"]) == 160
    assert "\n" not in r_raw["prompt_preview"]
    assert r_raw["response_preview"] == "ok line2"
    raw_ctx = r_raw["raw_contexts"]
    assert raw_ctx is not None
    assert raw_ctx["system_prompt"] == "Be helpful"
    parts = raw_ctx["messages"][0]["parts"]
    assert parts[1]["kind"] == "image"
    assert parts[1]["image_id"] == "img-1"
    assert "digest=" in parts[1]["image_url"]
    assert f"len={len(data_uri)}" in parts[1]["image_url"]
    assert huge_b64 not in parts[1]["image_url"]
    assert "digest=" in parts[2]["image_url"]
    assert huge_b64 not in parts[2]["image_url"]
    assert r_raw["image_count"] == 2
    await pool_raw.close_all()


@pytest.mark.parametrize("directory", ["pytest-502", "503", "quota", "403", "429"])
def test_workspace_paths_do_not_trigger_http_classification(directory):
    from agy_provider.call_log_telemetry import _classify_turn_error_kind

    message = f"Dirty workspace rejected at /tmp/{directory}/ws: unexpected top-level entries"
    assert _classify_turn_error_kind(message, []) == "workspace_error"
    assert _classify_turn_error_kind("HTTP 503 Service Unavailable", []) == "transient"


async def test_all_terminal_outcomes_and_effort_retry_and_recorder_isolation(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, _ = fake_process_factory
    records: list[dict[str, Any]] = []

    # 1. Timeout
    pool_to, _, _ = _make_telemetry_pool(
        tmp_path / "to",
        make_factory(lambda _c, _k: FakeAgyProcess()),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError):
        await pool_to.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "timeout": 0.05},
            session_id="s-to",
            prompt="hang",
        )
    assert len(records) == 1
    assert records[-1]["status"] == "timeout"
    assert records[-1]["error_kind"] == "timeout"
    assert records[-1]["ttft_ms"] is None
    await pool_to.close_all()

    # 2. Aborted via abort_signal
    records.clear()
    abort = asyncio.Event()
    abort.set()
    pool_abort, _, _ = _make_telemetry_pool(
        tmp_path / "abort",
        make_factory(lambda _c, _k: FakeAgyProcess()),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError):
        await pool_abort.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-ab",
            prompt="hi",
            abort_signal=abort,
        )
    assert len(records) == 1
    assert records[-1]["status"] == "aborted"
    assert records[-1]["error_kind"] == "aborted"
    await pool_abort.close_all()

    # 3. Aborted via mid-stream GeneratorExit (aclose)
    records.clear()
    hanging_stream = FakeAgyProcess(
        scripted_turns=[
            [
                {"event": "init", "conversation_id": "cid-gen"},
                {"event": "assistant", "delta": "partial"},
            ]
        ],
    )
    pool_gen, _, _ = _make_telemetry_pool(
        tmp_path / "gen",
        make_factory(lambda _c, _k: hanging_stream),
        recorder=records.append,
    )
    gen = pool_gen.stream_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-gen",
        prompt="hi",
        is_stream=True,
    )
    first_chunk = await gen.__anext__()
    assert first_chunk.is_chunk is True
    await gen.aclose()
    assert len(records) == 1
    assert records[-1]["status"] == "aborted"
    assert records[-1]["error_kind"] == "generator_exit"
    assert records[-1]["ttft_ms"] is not None
    await pool_gen.close_all()

    # 4. Aborted via asyncio.CancelledError
    records.clear()
    pool_cancel, _, _ = _make_telemetry_pool(
        tmp_path / "cancel",
        make_factory(lambda _c, _k: FakeAgyProcess()),
        recorder=records.append,
    )
    task = asyncio.create_task(
        pool_cancel.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-cancel",
            prompt="hi",
        )
    )
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(records) == 1
    assert records[-1]["status"] == "aborted"
    assert records[-1]["error_kind"] == "cancelled"
    await pool_cancel.close_all()

    # 5. Pre-flight circuit breaker error + dirty workspace error
    records.clear()
    pool_err, ws_err, _ = _make_telemetry_pool(
        tmp_path / "err",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [
                        {
                            "event": "result",
                            "result": {"status": "ERROR", "error": "429 rate limit exceeded"},
                        }
                    ]
                ]
            )
        ),
        recorder=records.append,
    )
    # First call trips circuit breaker (rate_limit)
    with pytest.raises(AgyProviderError):
        await pool_err.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-cb",
            prompt="trigger 429",
        )
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["error_kind"] == "rate_limit"

    # Second call hits pre-flight circuit breaker (stdin == 0)
    with pytest.raises(AgyProviderError):
        await pool_err.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-cb",
            prompt="blocked",
        )
    assert len(records) == 2
    assert records[1]["status"] == "error"
    assert records[1]["error_kind"] == "circuit_breaker"

    # Reset breaker, drop file in workspace -> workspace_error
    await pool_err.reset("cb")
    ws_err.mkdir(parents=True, exist_ok=True)
    (ws_err / "dirty.txt").write_text("bad", encoding="utf-8")
    with pytest.raises(AgyProviderError):
        await pool_err.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-ws",
            prompt="dirty check",
        )
    assert len(records) == 3
    assert records[2]["status"] == "error"
    assert records[2]["error_kind"] == "workspace_error"
    await pool_err.close_all()

    # 6. Stream mid-error after chunk emitted yields role="err" and records error once
    records.clear()
    pool_mid, _, _ = _make_telemetry_pool(
        tmp_path / "mid",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [
                        {"event": "init", "conversation_id": "cid-mid"},
                        {"event": "assistant", "delta": "partial "},
                        {
                            "event": "result",
                            "result": {"status": "ERROR", "error": "503 unavailable"},
                        },
                    ]
                ]
            )
        ),
        recorder=records.append,
    )
    items = [
        item
        async for item in pool_mid.stream_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-mid",
            prompt="hi",
            is_stream=True,
        )
    ]
    assert items[-1].role == "err"
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["error_kind"] == "transient"
    assert records[0]["ttft_ms"] is not None
    await pool_mid.close_all()

    # 7. Empty-reply exhaustion
    records.clear()
    pool_empty, _, _ = _make_telemetry_pool(
        tmp_path / "empty",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [{"event": "result", "result": {"status": "SUCCESS", "response": ""}}],
                    [{"event": "result", "result": {"status": "SUCCESS", "response": ""}}],
                ]
            )
        ),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError, match="未返回有效文本内容"):
        await pool_empty.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-empty",
            prompt="hi",
        )
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["error_kind"] == "empty_reply"
    assert records[0]["empty_retry_used"] == 1
    await pool_empty.close_all()

    # 8. effort_retried preserves cold_reason and sets effort_retried=True
    records.clear()
    spawn_idx = [0]

    def _effort_builder(_cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        spawn_idx[0] += 1
        if spawn_idx[0] == 1:
            return FakeAgyProcess(
                scripted_turns=[
                    [
                        {
                            "event": "result",
                            "result": {
                                "status": "ERROR",
                                "error": "--effort is not supported for model",
                            },
                        }
                    ]
                ]
            )
        return FakeAgyProcess(scripted_turns=[_success_events("recovered")])

    pool_eff, _, _ = _make_telemetry_pool(
        tmp_path / "eff",
        make_factory(_effort_builder),
        runtime_overrides={"default_effort": "high"},
        recorder=records.append,
    )
    res_eff = await pool_eff.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "m-plain"},
        session_id="s-eff",
        prompt="hi",
    )
    assert res_eff.completion_text == "recovered"
    assert len(records) == 1
    assert records[0]["status"] == "success"
    assert records[0]["effort_retried"] is True
    assert records[0]["warm_hit"] is False
    assert records[0]["cold_reason"] == "no_warm_session"
    assert records[0]["cli_effort"] == ""
    await pool_eff.close_all()

    # 9. Recorder raising Exception NEVER breaks chat execution
    def _exploding_recorder(_rec: dict[str, Any]) -> None:
        raise RuntimeError("disk full")

    pool_iso, _, _ = _make_telemetry_pool(
        tmp_path / "iso",
        make_factory(
            lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events("still works")])
        ),
        recorder=_exploding_recorder,
    )
    with contextlib.nullcontext():
        res_iso = await pool_iso.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "model": "m"},
            session_id="s-iso",
            prompt="hello",
        )
    assert res_iso.completion_text == "still works"
    await pool_iso.close_all()


def test_protocol_thinking_is_delta_distinguishes_delta_and_full_keys() -> None:
    for delta_key in ("thinking_delta", "thought_delta", "reasoning_delta", "delta"):
        ev_step = parse_stream_event(
            {
                "event": "step_update",
                "step_update": {"step_type": "thought", "step_id": "t1", delta_key: "part"},
            }
        )
        assert ev_step.kind == StreamEventKind.THINKING
        assert ev_step.thinking_text == "part"
        assert ev_step.thinking_is_delta is True

        ev_top = parse_stream_event({"event": "thinking", delta_key: "part"})
        assert ev_top.kind == StreamEventKind.THINKING
        assert ev_top.thinking_text == "part"
        assert ev_top.thinking_is_delta is True

    for full_key in ("thinking", "thought", "reasoning", "text", "content"):
        ev_step = parse_stream_event(
            {
                "event": "step_update",
                "step_update": {"step_type": "thought", "step_id": "t2", full_key: "full"},
            }
        )
        assert ev_step.kind == StreamEventKind.THINKING
        assert ev_step.thinking_text == "full"
        assert ev_step.thinking_is_delta is False

        ev_top = parse_stream_event({"event": "thought", full_key: "full"})
        assert ev_top.kind == StreamEventKind.THINKING
        assert ev_top.thinking_text == "full"
        assert ev_top.thinking_is_delta is False


async def test_stream_single_prompt_thinking_delta_preserves_repeats_and_tool_step_dedup() -> None:
    from collections import deque

    from agy_provider.runner import CircuitBreaker
    from tests.conftest import _FakeStreamReader, _FakeStreamWriter

    class _DummyHandle:
        def __init__(self, stdout_lines: list[dict[str, Any]]) -> None:
            self.alive = True
            self.num_turns = 0
            self.agy_conversation_id = ""
            self.stderr_seq = 0
            self.stderr_lines: deque[tuple[int, str]] = deque()
            reader = _FakeStreamReader()
            for obj in stdout_lines:
                reader.feed_json(obj)
            reader.feed_eof()
            writer = _FakeStreamWriter()

            class _Proc:
                stdin = writer
                stdout = reader
                returncode = None

            self.proc = _Proc()

        def stderr_delta_since(self, _seq: int) -> list[str]:
            return []

    events: list[dict[str, Any]] = [
        # Delta thinking chunks with consecutive identical/prefix-matching payloads
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "t1", "thought_delta": "\n"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "t1", "thought_delta": "\n"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "t1", "thought_delta": "a"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "t1", "thought_delta": "ab"},
        },
        # Cumulative non-delta thinking still deduplicates prefixes per step_id
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "t2", "thought": "X"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "t2", "thought": "XY"},
        },
        # Delta resets cumulative tracking so a following cumulative frame isn't prefix-stripped
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "t2", "thought_delta": "Z"},
        },
        # Multiple step_update frames with same step_id -> tool_call_count == 1
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool_call",
                "step_id": "call-1",
                "tool_name": "grep",
                "state": "PENDING",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool_call",
                "step_id": "call-1",
                "tool_name": "grep",
                "state": "RUNNING",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool_call",
                "step_id": "call-1",
                "tool_name": "grep",
                "state": "DONE",
                "output": "matched",
            },
        },
        # Multiple error frames with same step_id -> tool_error_count == 1
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "step_id": "err-1",
                "tool_name": "write",
                "state": "FAILED",
                "error": "denied",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "step_id": "err-1",
                "tool_name": "write",
                "state": "FAILED",
                "error": "denied",
            },
        },
        # Empty step_id increments normally without deduplication
        {
            "event": "step_update",
            "step_update": {"step_type": "tool_call", "tool_name": "ping", "state": "DONE"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "tool_call", "tool_name": "ping", "state": "DONE"},
        },
        {"event": "result", "result": {"status": "SUCCESS", "response": "done"}},
    ]

    state = PromptAttemptState()
    async for _ in stream_single_prompt(
        active_handle=_DummyHandle(events),
        frame=PromptFrame("hi"),
        deadline=999.0,
        abort_signal=None,
        runtime_cfg=PluginRuntimeConfig(),
        effort_retried=False,
        from_global_default=False,
        state=state,
        clock=lambda: 10.0,
        is_closing=lambda: False,
        shutdown_event=asyncio.Event(),
        circuit_breaker=CircuitBreaker(),
        drain_stderr_briefly=lambda _h: asyncio.sleep(0),
        turn_started_at=10.0,
        capture_thinking=True,
        capture_tools=True,
    ):
        pass

    assert "".join(state.thinking_chunks) == "\n\naabXYZ"
    assert state.tool_call_count == 3  # 1 ("call-1") + 2 (empty step_id)
    assert state.tool_error_count == 1  # 1 ("err-1")
    assert len(state.tool_events) == 6


async def test_pre_write_abort_workspace_failure_and_dead_handle_do_not_record_stdin_prompt(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory
    records: list[dict[str, Any]] = []

    # 1. Pre-set abort_signal before write -> stdin_prompt=None, prompt_chars=0, prompt_preview=""
    abort = asyncio.Event()
    abort.set()
    pool_abort, _, _ = _make_telemetry_pool(
        tmp_path / "abort_prompt",
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events("ok")])),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError):
        await pool_abort.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-abort",
            prompt="secret unsent prompt",
            abort_signal=abort,
        )
    assert len(spawned) == 1
    assert spawned[0][2].stdin_lines == []
    assert len(records) == 1
    assert records[0]["stdin_prompt"] is None
    assert records[0]["prompt_chars"] == 0
    assert records[0]["prompt_preview"] == ""
    await pool_abort.close_all()

    # 2a. Pre-spawn dirty workspace -> stdin_prompt=None, prompt_chars=0, prompt_preview=""
    records.clear()
    spawned.clear()
    pool_ws, ws_dir, _ = _make_telemetry_pool(
        tmp_path / "ws_prompt",
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events("ok")])),
        recorder=records.append,
    )
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "dirty.txt").write_text("dirty", encoding="utf-8")
    with pytest.raises(AgyProviderError):
        await pool_ws.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-ws",
            prompt="unsent dirty ws prompt",
        )
    assert len(spawned) == 0
    assert len(records) == 1
    assert records[0]["stdin_prompt"] is None
    assert records[0]["prompt_chars"] == 0
    assert records[0]["prompt_preview"] == ""
    await pool_ws.close_all()

    # 2b. Post-spawn / post-render validate_clean_workspace failure -> stdin_prompt=None
    records.clear()
    spawned.clear()
    ws_post_dir = tmp_path / "ws_post" / "ws"

    def _dirty_on_spawn(_c: list[str], _k: dict[str, Any]) -> FakeAgyProcess:
        (ws_post_dir / "dirty_after_spawn.txt").write_text("dirty", encoding="utf-8")
        return FakeAgyProcess(scripted_turns=[_success_events("ok")])

    pool_ws_post, _, _ = _make_telemetry_pool(
        tmp_path / "ws_post",
        make_factory(_dirty_on_spawn),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError):
        await pool_ws_post.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-ws-post",
            prompt="unsent post-spawn dirty ws prompt",
        )
    assert len(spawned) == 1
    assert spawned[0][2].stdin_lines == []
    assert len(records) == 1
    assert records[0]["stdin_prompt"] is None
    assert records[0]["prompt_chars"] == 0
    assert records[0]["prompt_preview"] == ""
    await pool_ws_post.close_all()

    # 3. Dead handle before write (alive is False) -> stdin_prompt=None, prompt_chars=0
    records.clear()
    spawned.clear()

    def _dead_on_spawn(_c: list[str], _k: dict[str, Any]) -> FakeAgyProcess:
        proc = FakeAgyProcess()
        proc.finish(1)
        return proc

    pool_dead, _, _ = _make_telemetry_pool(
        tmp_path / "dead_prompt",
        make_factory(_dead_on_spawn),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError):
        await pool_dead.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-dead",
            prompt="unsent dead handle prompt",
        )
    assert len(spawned) == 1
    assert spawned[0][2].stdin_lines == []
    assert len(records) == 1
    assert records[0]["stdin_prompt"] is None
    assert records[0]["prompt_chars"] == 0
    assert records[0]["prompt_preview"] == ""
    await pool_dead.close_all()

    # 4. Normal send + empty-reply retry preserves initial user prompt (not followup prompt)
    records.clear()
    pool_ok, _, _ = _make_telemetry_pool(
        tmp_path / "ok_prompt",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [{"event": "result", "result": {"status": "SUCCESS", "response": ""}}],
                    _success_events("recovered"),
                ]
            )
        ),
        recorder=records.append,
    )
    resp = await pool_ok.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-ok",
        prompt="actual user prompt",
    )
    assert resp.completion_text == "recovered"
    assert len(records) == 1
    assert records[0]["empty_retry_used"] == 1
    assert records[0]["stdin_prompt"] == "actual user prompt"
    writes = records[0]["diagnostics"]["prompt_writes"]
    assert len(writes) == 2 and all(w["written"] for w in writes)
    assert writes[0]["body_bytes"] == len("actual user prompt")
    assert records[0]["prompt_chars"] == len("actual user prompt")
    assert records[0]["prompt_preview"] == "actual user prompt"
    await pool_ok.close_all()


async def test_failed_result_records_usage_on_cold_warm_and_effort_retry(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, _ = fake_process_factory
    records: list[dict[str, Any]] = []

    # 1. Cold failed RESULT with usage -> preserves status="error" and records tokens
    pool_cold, _, _ = _make_telemetry_pool(
        tmp_path / "cold_fail",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [
                        {
                            "event": "result",
                            "result": {
                                "status": "FAILED",
                                "error": "transient backend error",
                                "usage": {"input_tokens": 12, "output_tokens": 3},
                            },
                        }
                    ]
                ]
            )
        ),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError):
        await pool_cold.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-cold",
            prompt="hello",
        )
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["input_tokens"] == 12
    assert records[0]["cached_tokens"] == 0
    assert records[0]["output_tokens"] == 3
    assert records[0]["total_tokens"] == 15
    await pool_cold.close_all()

    # 2. Warm session: Turn 1 succeeds (in=10, out=5), Turn 2 fails with cumulative (in=22, out=8)
    # -> Turn 2 records delta in=12, out=3, total=15, status="error"
    records.clear()
    pool_warm, _, _ = _make_telemetry_pool(
        tmp_path / "warm_fail",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    _success_events("turn1 ok", cid="cid-w", in_tok=10, cached_tok=0, out_tok=5),
                    [
                        {
                            "event": "result",
                            "result": {
                                "status": "FAILED",
                                "conversation_id": "cid-w",
                                "error": "503 upstream failed",
                                "usage": {"input_tokens": 22, "output_tokens": 8},
                            },
                        }
                    ],
                ]
            )
        ),
        recorder=records.append,
    )
    r1 = await pool_warm.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-warm",
        conversation_id="c1",
        prompt="turn 1",
    )
    assert r1.completion_text == "turn1 ok"
    with pytest.raises(AgyProviderError):
        await pool_warm.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-warm",
            conversation_id="c1",
            contexts=[
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "turn1 ok"},
                {"role": "user", "content": "turn 2"},
            ],
        )
    assert len(records) == 2
    assert records[0]["status"] == "success"
    assert records[0]["total_tokens"] == 15
    assert records[1]["warm_hit"] is True
    assert records[1]["status"] == "error"
    assert records[1]["input_tokens"] == 12
    assert records[1]["cached_tokens"] == 0
    assert records[1]["output_tokens"] == 3
    assert records[1]["total_tokens"] == 15
    await pool_warm.close_all()

    # 3. effort_retry: attempt 1 fails with usage (in=5, out=1), attempt 2 succeeds (in=10, out=4)
    # -> total accumulated is in=15, out=5, total=20 without double-counting
    records.clear()
    spawn_idx = [0]

    def _effort_usage_builder(_c: list[str], _k: dict[str, Any]) -> FakeAgyProcess:
        spawn_idx[0] += 1
        if spawn_idx[0] == 1:
            return FakeAgyProcess(
                scripted_turns=[
                    [
                        {
                            "event": "result",
                            "result": {
                                "status": "ERROR",
                                "error": "--effort is not supported for model",
                                "usage": {"input_tokens": 5, "output_tokens": 1},
                            },
                        }
                    ]
                ]
            )
        return FakeAgyProcess(
            scripted_turns=[_success_events("ok", in_tok=10, cached_tok=0, out_tok=4)]
        )

    pool_eff, _, _ = _make_telemetry_pool(
        tmp_path / "eff_usage",
        make_factory(_effort_usage_builder),
        runtime_overrides={"default_effort": "high"},
        recorder=records.append,
    )
    res_eff = await pool_eff.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "m-plain"},
        session_id="s-eff-u",
        prompt="hi",
    )
    assert res_eff.completion_text == "ok"
    assert len(records) == 1
    assert records[0]["status"] == "success"
    assert records[0]["effort_retried"] is True
    assert records[0]["input_tokens"] == 15
    assert records[0]["output_tokens"] == 5
    assert records[0]["total_tokens"] == 20
    await pool_eff.close_all()


async def test_raw_contexts_image_sanitization_skips_base64_decode(
    tmp_path: Path, fake_process_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agy_provider.media as media_mod

    def _forbid_decode(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("base64 decode must not run during call log sanitization")

    monkeypatch.setattr(base64, "b64decode", _forbid_decode)
    monkeypatch.setattr(media_mod, "compute_image_ref_digest", _forbid_decode)

    make_factory, _ = fake_process_factory
    records: list[dict[str, Any]] = []
    huge_b64 = "QUJDREVGRw==" * 100
    data_uri = f"data:image/png;base64,{huge_b64}"
    b64_uri = f"base64://{huge_b64}"

    pool, _, _ = _make_telemetry_pool(
        tmp_path / "raw_nodup",
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events("ok")])),
        call_log_flags={"call_log_enabled": True, "call_log_record_raw_contexts": True},
        recorder=records.append,
    )
    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id=None,
        contexts=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "check imgs"},
                    {"type": "image_url", "image_url": {"url": data_uri, "id": "i1"}},
                    {"type": "image_url", "image_url": {"url": b64_uri, "id": "i2"}},
                ],
            }
        ],
    )
    assert len(records) == 1
    parts = records[0]["raw_contexts"]["messages"][0]["parts"]
    expected_data_digest = hashlib.sha256(data_uri.encode("utf-8", errors="replace")).hexdigest()[
        :16
    ]
    expected_b64_digest = hashlib.sha256(b64_uri.encode("utf-8", errors="replace")).hexdigest()[:16]
    assert (
        parts[1]["image_url"]
        == f"data:image/png;base64,<redacted digest={expected_data_digest} len={len(data_uri)}>"
    )
    assert (
        parts[2]["image_url"]
        == f"base64://<redacted digest={expected_b64_digest} len={len(b64_uri)}>"
    )
    await pool.close_all()


async def test_tool_detail_extraction_gated_by_call_log_and_record_tools(
    tmp_path: Path, fake_process_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agy_provider.protocol as proto_mod

    orig_extract = proto_mod._extract_tool_detail
    extract_calls: list[str] = []

    def _spy_extract(step: Any, tool_info_map: Any) -> str:
        extract_calls.append(str(step.get("step_id") or ""))
        return orig_extract(step, tool_info_map)

    monkeypatch.setattr(proto_mod, "_extract_tool_detail", _spy_extract)

    # Direct parse_stream_event checks: default True vs False (and TOOL_ERROR preserves tool_error)
    tool_payload = {
        "event": "step_update",
        "step_update": {
            "step_type": "tool_call",
            "step_id": "direct-1",
            "tool_name": "read_file",
            "state": "DONE",
            "arguments": {"path": "a.py"},
            "output": "contents",
        },
    }
    ev_off = parse_stream_event(tool_payload, include_tool_detail=False)
    assert ev_off.kind == StreamEventKind.TOOL_CALL
    assert ev_off.tool_detail == ""
    assert extract_calls == []

    ev_err_off = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "step_id": "err-direct",
                "tool_name": "AskUserQuestion",
                "state": "DENIED",
                "error": "User denied permission for AskUserQuestion",
            },
        },
        include_tool_detail=False,
    )
    assert ev_err_off.kind == StreamEventKind.TOOL_ERROR
    assert "User denied permission" in ev_err_off.tool_error
    assert ev_err_off.tool_detail == ""

    ev_on = parse_stream_event(tool_payload)
    assert ev_on.tool_detail != ""
    assert extract_calls == ["direct-1"]

    # End-to-end pool checks across the 3 flag combinations
    make_factory, _ = fake_process_factory
    tool_turn = [
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool_call",
                "step_id": "t-1",
                "tool_name": "grep",
                "state": "DONE",
                "arguments": {"q": "hello"},
                "output": "huge output",
            },
        },
        {"event": "result", "result": {"status": "SUCCESS", "response": "done"}},
    ]

    # 1. call_log_enabled=False -> _extract_tool_detail NOT called
    extract_calls.clear()
    records: list[dict[str, Any]] = []
    pool_off, _, _ = _make_telemetry_pool(
        tmp_path / "gate_off",
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[tool_turn])),
        call_log_flags={"call_log_enabled": False, "call_log_record_tools": True},
        recorder=records.append,
    )
    await pool_off.run_turn(
        provider_id="p1", provider_config={"id": "p1"}, session_id="s1", prompt="hi"
    )
    assert extract_calls == []
    assert records == []
    await pool_off.close_all()

    # 2. call_log_enabled=True, call_log_record_tools=False -> NOT called, count still tracked
    extract_calls.clear()
    pool_no_tools, _, _ = _make_telemetry_pool(
        tmp_path / "gate_no_tools",
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[tool_turn])),
        call_log_flags={"call_log_enabled": True, "call_log_record_tools": False},
        recorder=records.append,
    )
    await pool_no_tools.run_turn(
        provider_id="p1", provider_config={"id": "p1"}, session_id="s2", prompt="hi"
    )
    assert extract_calls == []
    assert len(records) == 1
    assert records[0]["tool_call_count"] == 1
    assert records[0]["tool_events"] is None
    await pool_no_tools.close_all()

    # 3. call_log_enabled=True, call_log_record_tools=True -> IS called and detail recorded
    extract_calls.clear()
    records.clear()
    pool_on, _, _ = _make_telemetry_pool(
        tmp_path / "gate_on",
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[tool_turn])),
        call_log_flags={"call_log_enabled": True, "call_log_record_tools": True},
        recorder=records.append,
    )
    await pool_on.run_turn(
        provider_id="p1", provider_config={"id": "p1"}, session_id="s3", prompt="hi"
    )
    assert extract_calls == ["t-1"]
    assert len(records) == 1
    assert records[0]["tool_events"] is not None
    assert "huge output" in records[0]["tool_events"][0]["detail"]
    await pool_on.close_all()


async def test_stream_single_prompt_mixed_thinking_delta_and_full_in_same_step() -> None:
    from collections import deque

    from agy_provider.runner import CircuitBreaker
    from tests.conftest import _FakeStreamReader, _FakeStreamWriter

    class _DummyHandle:
        def __init__(self, stdout_lines: list[dict[str, Any]]) -> None:
            self.alive = True
            self.num_turns = 0
            self.agy_conversation_id = ""
            self.stderr_seq = 0
            self.stderr_lines: deque[tuple[int, str]] = deque()
            reader = _FakeStreamReader()
            for obj in stdout_lines:
                reader.feed_json(obj)
            reader.feed_eof()
            writer = _FakeStreamWriter()

            class _Proc:
                stdin = writer
                stdout = reader
                returncode = None

            self.proc = _Proc()

        def stderr_delta_since(self, _seq: int) -> list[str]:
            return []

    events: list[dict[str, Any]] = [
        # Case 1: same step delta "abc" + full "abcdef" -> "abcdef" (no "abcabcdef")
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "s1", "thought_delta": "abc"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "s1", "thought": "abcdef"},
        },
        # Case 2 & 3 & 4: step switch resets tracking, consecutive "\n"+"\n", prefix "a"+"ab",
        # followed by cumulative full snapshot on same step s2
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "s2", "thought_delta": "\n"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "s2", "thought_delta": "\n"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "s2", "thought_delta": "a"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "s2", "thought_delta": "ab"},
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "s2", "thought": "\n\naab!"},
        },
        # Step switch s2 -> s3 resets last_thinking_text so identical text isn't stripped
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "step_id": "s3", "thought": "\n\naab!"},
        },
        {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}},
    ]

    state = PromptAttemptState()
    async for _ in stream_single_prompt(
        active_handle=_DummyHandle(events),
        frame=PromptFrame("hi"),
        deadline=999.0,
        abort_signal=None,
        runtime_cfg=PluginRuntimeConfig(),
        effort_retried=False,
        from_global_default=False,
        state=state,
        clock=lambda: 10.0,
        is_closing=lambda: False,
        shutdown_event=asyncio.Event(),
        circuit_breaker=CircuitBreaker(),
        drain_stderr_briefly=lambda _h: asyncio.sleep(0),
        turn_started_at=10.0,
        capture_thinking=True,
        capture_tools=False,
    ):
        pass

    assert "".join(state.thinking_chunks) == "abcdef\n\naab!\n\naab!"


async def test_dead_warm_process_reports_process_dead_cold_reason(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory
    records: list[dict[str, Any]] = []
    now = [100.0]

    pool, _, _ = _make_telemetry_pool(
        tmp_path / "dead_warm",
        make_factory(
            lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events(f"reply-{len(spawned)}")])
        ),
        runtime_overrides={"idle_ttl_seconds": 60},
        clock_fn=lambda: now[0],
        recorder=records.append,
    )

    # 1. First session -> cold_reason == "no_warm_session"
    r1 = await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-warm-dead",
        conversation_id="c1",
        prompt="hello 1",
    )
    assert r1.completion_text == "reply-0"
    assert len(records) == 1
    assert records[0]["warm_hit"] is False
    assert records[0]["cold_reason"] == "no_warm_session"

    # Kill/exit the warm process before Turn 2
    proc1 = spawned[0][2]
    proc1.finish(1)

    # 2. Next turn on same session sees dead warm process -> cold_reason == "process_dead"
    r2 = await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-warm-dead",
        conversation_id="c1",
        contexts=[
            {"role": "user", "content": "hello 1"},
            {"role": "assistant", "content": "reply-0"},
            {"role": "user", "content": "hello 2"},
        ],
    )
    assert r2.completion_text == "reply-1"
    assert len(records) == 2
    assert records[1]["warm_hit"] is False
    assert records[1]["cold_reason"] == "process_dead"

    # 3. Alive warm process that expires due to idle TTL -> cold_reason == "no_warm_session"
    now[0] += 120.0
    r3 = await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-warm-dead",
        conversation_id="c1",
        contexts=[
            {"role": "user", "content": "hello 1"},
            {"role": "assistant", "content": "reply-0"},
            {"role": "user", "content": "hello 2"},
            {"role": "assistant", "content": "reply-1"},
            {"role": "user", "content": "hello 3"},
        ],
    )
    assert r3.completion_text == "reply-2"
    assert len(records) == 3
    assert records[2]["warm_hit"] is False
    assert records[2]["cold_reason"] == "no_warm_session"
    assert spawned[1][2].terminated is True
    await pool.close_all()


async def test_empty_reply_retry_preserves_usage_across_timeout_failure_and_success(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, _ = fake_process_factory
    records: list[dict[str, Any]] = []

    # (b) Empty reply attempt 1 (in=12, out=3) -> retry times out -> preserves attempt-1 usage
    pool_timeout, _, _ = _make_telemetry_pool(
        tmp_path / "empty_timeout",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [
                        {"event": "init", "conversation_id": "cid-to"},
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "conversation_id": "cid-to",
                                "response": "",
                                "usage": {"input_tokens": 12, "output_tokens": 3},
                            },
                        },
                    ]
                ]
            )
        ),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError):
        await pool_timeout.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "timeout": 0.05},
            session_id="s-empty-to",
            prompt="hello",
        )
    assert len(records) == 1
    assert records[0]["status"] == "timeout"
    assert records[0]["error_kind"] == "timeout"
    assert records[0]["empty_retry_used"] == 1
    assert records[0]["input_tokens"] == 12
    assert records[0]["cached_tokens"] == 0
    assert records[0]["output_tokens"] == 3
    assert records[0]["total_tokens"] == 15
    await pool_timeout.close_all()

    # (c) Empty reply attempt 1 (in=12, out=3) -> retry returns FAILED without usage
    records.clear()
    pool_fail, _, _ = _make_telemetry_pool(
        tmp_path / "empty_fail",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [
                        {"event": "init", "conversation_id": "cid-fail"},
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "conversation_id": "cid-fail",
                                "response": "",
                                "usage": {"input_tokens": 12, "output_tokens": 3},
                            },
                        },
                    ],
                    [
                        {
                            "event": "result",
                            "result": {
                                "status": "FAILED",
                                "conversation_id": "cid-fail",
                                "error": "backend failed without usage",
                            },
                        }
                    ],
                ]
            )
        ),
        recorder=records.append,
    )
    with pytest.raises(AgyProviderError):
        await pool_fail.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-empty-fail",
            prompt="hello",
        )
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert records[0]["empty_retry_used"] == 1
    assert records[0]["input_tokens"] == 12
    assert records[0]["cached_tokens"] == 0
    assert records[0]["output_tokens"] == 3
    assert records[0]["total_tokens"] == 15
    await pool_fail.close_all()

    # (d) Empty reply attempt 1 (cum in=12, out=3) -> retry succeeds (cum in=20, out=8)
    # -> telemetry and LLMResponse.usage both report (20, 0, 8) without double-counting
    records.clear()
    pool_ok, _, _ = _make_telemetry_pool(
        tmp_path / "empty_ok",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    [
                        {"event": "init", "conversation_id": "cid-ok"},
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "conversation_id": "cid-ok",
                                "response": "",
                                "usage": {"input_tokens": 12, "output_tokens": 3},
                            },
                        },
                    ],
                    _success_events("recovered", cid="cid-ok", in_tok=20, cached_tok=0, out_tok=8),
                ]
            )
        ),
        recorder=records.append,
    )
    resp_ok = await pool_ok.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-empty-ok",
        prompt="hello",
    )
    assert resp_ok.completion_text == "recovered"
    assert resp_ok.usage is not None
    assert resp_ok.usage.input_other == 20
    assert resp_ok.usage.input_cached == 0
    assert resp_ok.usage.output == 8
    assert len(records) == 1
    assert records[0]["status"] == "success"
    assert records[0]["empty_retry_used"] == 1
    assert records[0]["input_tokens"] == 20
    assert records[0]["cached_tokens"] == 0
    assert records[0]["output_tokens"] == 8
    assert records[0]["total_tokens"] == 28
    await pool_ok.close_all()

    # (e) Warm session Turn 1 (10, 5) -> Turn 2 empty reply (cum 22, 8 -> delta 12, 3)
    # -> Turn 2 retry succeeds (cum 30, 12 -> delta 8, 4) -> Turn 2 combined delta = (20, 7)
    records.clear()
    pool_warm, _, _ = _make_telemetry_pool(
        tmp_path / "empty_warm_ok",
        make_factory(
            lambda _c, _k: FakeAgyProcess(
                scripted_turns=[
                    _success_events("turn1 ok", cid="cid-w-ok", in_tok=10, cached_tok=0, out_tok=5),
                    [
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "conversation_id": "cid-w-ok",
                                "response": "",
                                "usage": {"input_tokens": 22, "output_tokens": 8},
                            },
                        }
                    ],
                    _success_events(
                        "turn2 recovered", cid="cid-w-ok", in_tok=30, cached_tok=0, out_tok=12
                    ),
                ]
            )
        ),
        recorder=records.append,
    )
    r1 = await pool_warm.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-warm-empty",
        conversation_id="c1",
        prompt="turn 1",
    )
    assert r1.completion_text == "turn1 ok"
    assert r1.usage is not None
    assert r1.usage.input_other == 10
    assert r1.usage.output == 5

    r2 = await pool_warm.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-warm-empty",
        conversation_id="c1",
        contexts=[
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "turn1 ok"},
            {"role": "user", "content": "turn 2"},
        ],
    )
    assert r2.completion_text == "turn2 recovered"
    assert r2.usage is not None
    assert r2.usage.input_other == 20
    assert r2.usage.input_cached == 0
    assert r2.usage.output == 7
    assert len(records) == 2
    assert records[0]["status"] == "success"
    assert records[0]["total_tokens"] == 15
    assert records[1]["warm_hit"] is True
    assert records[1]["status"] == "success"
    assert records[1]["empty_retry_used"] == 1
    assert records[1]["input_tokens"] == 20
    assert records[1]["cached_tokens"] == 0
    assert records[1]["output_tokens"] == 7
    assert records[1]["total_tokens"] == 27
    await pool_warm.close_all()
