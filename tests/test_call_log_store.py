from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from agy_provider.call_log_store import (
    CallLogRecord,
    CallLogStore,
    safe_json_dumps,
    safe_json_loads,
)


def _make_record(
    call_id: str,
    *,
    created_at: float = 1_700_000_000.0,
    created_at_iso: str = "2023-11-14T22:13:20Z",
    provider_id: str = "agy_cli",
    model: str = "gemini-4-neon",
    session_id: str = "sess_1",
    conversation_id: str = "conv_1",
    agy_conversation_id: str = "cid_1",
    warm_hit: bool = False,
    cold_reason: str = "no_warm_session",
    status: str = "success",
    error_kind: str = "",
    error_message: str = "",
    latency_ms: int = 1200,
    ttft_ms: int | None = 300,
    input_tokens: int = 100,
    cached_tokens: int = 20,
    output_tokens: int = 50,
    total_tokens: int = 150,
    prompt_preview: str = "hello prompt",
    response_preview: str = "hello response",
) -> CallLogRecord:
    return CallLogRecord(
        id=call_id,
        created_at=created_at,
        created_at_iso=created_at_iso,
        provider_id=provider_id,
        model=model,
        cli_model=model,
        cli_effort="high",
        session_id=session_id,
        conversation_id=conversation_id,
        agy_conversation_id=agy_conversation_id,
        pid=4321,
        is_stream=ttft_ms is not None,
        is_stateless=False,
        warm_hit=warm_hit,
        cold_reason="" if warm_hit else cold_reason,
        num_turns=2 if warm_hit else 1,
        status=status,
        error_kind=error_kind,
        error_message=error_message,
        latency_ms=latency_ms,
        ttft_ms=ttft_ms,
        empty_retry_used=0,
        effort_retried=False,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        context_message_count=3,
        sent_message_count=1,
        image_count=0,
        prompt_chars=len(prompt_preview),
        response_chars=len(response_preview),
        tool_call_count=1,
        tool_error_count=0,
        prompt_preview=prompt_preview,
        response_preview=response_preview,
        stdin_prompt="FULL STDIN PROMPT",
        final_response="FULL FINAL RESPONSE",
        progress_segments=("Let me check...",),
        thinking_text="Step by step reasoning",
        tool_events=({"step_id": "s1", "kind": "tool_call", "tool_name": "read_url"},),
        stderr_lines=("stderr line 1",),
        raw_contexts={"system_prompt": "sys", "messages": [{"role": "user", "parts": ["hi"]}]},
        recorded_flags={
            "prompt": True,
            "response": True,
            "tools": True,
            "thinking": True,
            "raw_contexts": True,
        },
    )


def test_store_init_creates_parent_dir_and_sets_wal_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "logs" / "call_logs.db"
    assert not db_path.exists()

    store = CallLogStore(db_path)
    try:
        assert db_path.exists()
        with sqlite3.connect(str(db_path)) as check_conn:
            mode = check_conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(mode).lower() == "wal"
    finally:
        store.close()


def test_call_log_record_from_mapping_defaults_and_coercion() -> None:
    rec = CallLogRecord.from_mapping(
        {
            "provider_id": "p1",
            "model": "gemini-4-neon",
            "pid": "99",
            "is_stream": "true",
            "warm_hit": 1,
            "ttft_ms": "123",
            "progress_segments": ["a", "b"],
            "tool_events": [{"step_id": "1", "tool_name": "search"}],
            "stderr_lines": ["err1"],
            "raw_contexts": {"system_prompt": "sys", "messages": []},
            "recorded_flags": {"prompt": 1, "raw_contexts": 0},
        }
    )
    assert rec.id
    assert rec.created_at > 0
    assert rec.created_at_iso.endswith("Z")
    assert rec.pid == 99
    assert rec.is_stream is True
    assert rec.warm_hit is True
    assert rec.ttft_ms == 123
    assert rec.progress_segments == ("a", "b")
    assert rec.tool_events == ({"step_id": "1", "tool_name": "search"},)
    assert rec.stderr_lines == ("err1",)
    assert rec.raw_contexts == {"system_prompt": "sys", "messages": []}
    assert rec.recorded_flags == {"prompt": True, "raw_contexts": False}


def test_summary_diagnostic_is_detail_only(tmp_path: Path) -> None:
    store = CallLogStore(tmp_path / "calls.db")
    try:
        for key, data in (
            ("step", {"id": "operation", "part": 1, "parts": 2}),
            ("blocked", {"blocked": True}),
            ("legacy", None),
        ):
            store.append({"id": key, "diagnostics": {"summary": data}})
            assert store.get_call(key)["diagnostics"]["summary"] == data
        items = {r["id"]: r for r in store.list_calls()["items"]}
        assert items["step"]["summary_step"] == "1/2"
        assert "operation" not in str(items["step"])
        assert items["blocked"]["summary_step"] == ""
        assert "summary_step" not in items["legacy"]
    finally:
        store.close()


def test_caption_source_summary_keeps_event_data_in_detail(tmp_path: Path) -> None:
    store = CallLogStore(tmp_path / "calls.db")
    try:
        store.append({"id": "legacy"})
        store.append({"id": "bad-json"})
        with closing(sqlite3.connect(store.db_path, autocommit=True)) as conn:
            conn.execute("UPDATE call_logs SET recorded_flags_json = '{' WHERE id = 'bad-json'")
        for label in ("group", "request", "quote", "other"):
            data = {"caption_source": label, "event_ref": "123456abcdef", "event_age_ms": 80}
            store.append({"id": label, "diagnostics": data})
            assert store.get_call(label)["diagnostics"] == data
        items = {r["id"]: r for r in store.list_calls()["items"]}
        for key in ("group", "request", "quote"):
            assert items[key]["caption_source"] == key
            assert "event_ref" not in str(items[key])
        assert "caption_source" not in items["legacy"]
        assert "caption_source" not in items["other"]
        assert store.list_calls(q="123456ABCDEF")["total"] == 4
        assert store.list_calls(q="123456abcde")["total"] == 0
        assert store.list_calls(q="event_age_ms")["total"] == 0
        assert store.list_calls(q="123456abcdef", status="blocked")["total"] == 0
        assert store.list_calls(q="bad-json")["total"] == 1
    finally:
        store.close()


def test_append_and_get_call_round_trip(tmp_path: Path) -> None:
    store = CallLogStore(tmp_path / "logs" / "call_logs.db")
    try:
        rec = _make_record("call-1")
        seq = store.append(rec)
        assert seq == 1

        # Mapping input also works via CallLogRecord.from_mapping
        seq2 = store.append(
            {
                "id": "call-2",
                "created_at": 1_700_000_010.0,
                "created_at_iso": "2023-11-14T22:13:30Z",
                "status": "error",
                "error_kind": "timeout",
                "error_message": "timed out",
                "stdin_prompt": None,
                "final_response": None,
                "progress_segments": None,
                "thinking_text": None,
                "tool_events": None,
                "stderr_lines": None,
                "raw_contexts": None,
                "recorded_flags": {"prompt": False, "response": False},
            }
        )
        assert seq2 == 2

        detail1 = store.get_call("call-1")
        assert detail1 is not None
        assert detail1["seq"] == 1
        assert detail1["id"] == "call-1"
        assert detail1["is_stream"] is True
        assert detail1["warm_hit"] is False
        assert detail1["cold_reason"] == "no_warm_session"
        assert detail1["stdin_prompt"] == "FULL STDIN PROMPT"
        assert detail1["final_response"] == "FULL FINAL RESPONSE"
        assert detail1["progress_segments"] == ["Let me check..."]
        assert detail1["thinking_text"] == "Step by step reasoning"
        assert detail1["tool_events"] == [
            {"step_id": "s1", "kind": "tool_call", "tool_name": "read_url"}
        ]
        assert detail1["stderr_lines"] == ["stderr line 1"]
        assert detail1["raw_contexts"] == {
            "system_prompt": "sys",
            "messages": [{"role": "user", "parts": ["hi"]}],
        }
        assert detail1["recorded_flags"]["prompt"] is True

        detail2 = store.get_call("call-2")
        assert detail2 is not None
        assert detail2["stdin_prompt"] is None
        assert detail2["final_response"] is None
        assert detail2["progress_segments"] is None
        assert detail2["thinking_text"] is None
        assert detail2["tool_events"] is None
        assert detail2["stderr_lines"] is None
        assert detail2["raw_contexts"] is None
        assert detail2["recorded_flags"] == {"prompt": False, "response": False}

        assert store.get_call("nonexistent") is None
        assert store.get_call("") is None
    finally:
        store.close()


def test_list_calls_excludes_heavy_columns_and_supports_filters_and_escaped_search(
    tmp_path: Path,
) -> None:
    store = CallLogStore(tmp_path / "logs" / "call_logs.db")
    try:
        store.append(
            _make_record(
                "c1",
                created_at=100.0,
                provider_id="prov_a",
                model="gemini-4-neon",
                session_id="s_alpha",
                conversation_id="astrbot_conv_101",
                agy_conversation_id="agy_111",
                warm_hit=False,
                status="success",
                prompt_preview="100% pass rate",
                response_preview="all good",
            )
        )
        store.append(
            _make_record(
                "c2",
                created_at=200.0,
                provider_id="prov_b",
                model="claude-sonnet",
                session_id="s_beta",
                conversation_id="astrbot_conv_202",
                agy_conversation_id="agy_222",
                warm_hit=True,
                status="error",
                error_message="rate_limit_exceeded on foo_bar",
                prompt_preview="normal prompt",
                response_preview="",
            )
        )
        store.append(
            _make_record(
                "c3",
                created_at=300.0,
                provider_id="prov_a",
                model="gemini-4-neon",
                session_id="s_alpha",
                conversation_id="astrbot_conv_303",
                agy_conversation_id="agy_333",
                warm_hit=True,
                status="success",
                prompt_preview="path C:\\temp\\log",
                response_preview="done",
            )
        )

        res = store.list_calls(limit=2, offset=0)
        assert res["total"] == 3
        assert res["latest_seq"] == 3
        assert [item["id"] for item in res["items"]] == ["c3", "c2"]
        assert res["filters"] == {
            "models": ["claude-sonnet", "gemini-4-neon"],
            "providers": ["prov_a", "prov_b"],
        }

        heavy_keys = {
            "stdin_prompt",
            "final_response",
            "progress_segments",
            "progress_segments_json",
            "thinking_text",
            "tool_events",
            "tool_events_json",
            "stderr_lines",
            "stderr_lines_json",
            "raw_contexts",
            "raw_contexts_json",
        }
        for item in res["items"]:
            assert not (set(item.keys()) & heavy_keys)

        # Pagination offset
        page2 = store.list_calls(limit=2, offset=2)
        assert [item["id"] for item in page2["items"]] == ["c1"]
        assert page2["total"] == 3

        # Structured filters
        assert [i["id"] for i in store.list_calls(status="error")["items"]] == ["c2"]
        assert [i["id"] for i in store.list_calls(provider_id="prov_a")["items"]] == ["c3", "c1"]
        assert [i["id"] for i in store.list_calls(model="claude-sonnet")["items"]] == ["c2"]
        assert [i["id"] for i in store.list_calls(warm_hit=False)["items"]] == ["c1"]
        assert [i["id"] for i in store.list_calls(warm_hit=True)["items"]] == ["c3", "c2"]
        assert [i["id"] for i in store.list_calls(session_id="s_beta")["items"]] == ["c2"]

        # Case-insensitive keyword search across columns + wildcard escaping
        assert [i["id"] for i in store.list_calls(q="AGY_222")["items"]] == ["c2"]
        assert [i["id"] for i in store.list_calls(q="ASTRBOT_CONV_202")["items"]] == ["c2"]
        assert [i["id"] for i in store.list_calls(q="C3")["items"]] == ["c3"]
        assert [i["id"] for i in store.list_calls(q="100%")["items"]] == ["c1"]
        assert [i["id"] for i in store.list_calls(q="foo_bar")["items"]] == ["c2"]
        assert [i["id"] for i in store.list_calls(q="c:\\temp")["items"]] == ["c3"]
        # Pure wildcard literal must not act as match-all wildcard
        assert store.list_calls(q="___")["total"] == 0

        # Dedicated UUID-like Call ID and AstrBot conversation_id search
        store.append(
            _make_record(
                "call-9f3a-deadbeef",
                created_at=400.0,
                conversation_id="astrbot-session-uuid-7890",
            )
        )
        assert [i["id"] for i in store.list_calls(q="9F3A-DEADBEEF")["items"]] == [
            "call-9f3a-deadbeef"
        ]
        assert [i["id"] for i in store.list_calls(q="session-uuid-7890")["items"]] == [
            "call-9f3a-deadbeef"
        ]
    finally:
        store.close()


def test_prune_auto_trigger_and_update_retention(tmp_path: Path) -> None:
    store = CallLogStore(
        tmp_path / "logs" / "call_logs.db",
        max_records=3,
        retention_days=0,
        prune_every=2,
    )
    try:
        base_now = time.time()
        for idx in range(1, 6):
            store.append(_make_record(f"r{idx}", created_at=base_now + idx))
        # On 4th write auto-prune ran (kept 3), 5th write added 1 more -> 4 rows before manual prune
        assert store.list_calls()["total"] == 4
        deleted = store.prune(now=base_now + 10)
        assert deleted == 1
        assert [i["id"] for i in store.list_calls()["items"]] == ["r5", "r4", "r3"]

        # Update retention to expire rows older than 2 days
        store.update_retention(max_records=10, retention_days=2)
        store.append(_make_record("old", created_at=base_now - 3 * 86400))
        store.append(_make_record("fresh", created_at=base_now + 100))
        # 2nd write above triggers auto-prune (since retention_days=2), or verify manual prune
        assert store.get_call("old") is None
        assert store.get_call("fresh") is not None

        # Explicit manual prune with custom `now` deletes records older than 2 days from `now`
        store.append(_make_record("mid", created_at=base_now + 50))
        deleted_age = store.prune(now=base_now + 2 * 86400 + 60)
        assert deleted_age >= 1
        assert store.get_call("mid") is None
    finally:
        store.close()


def test_prewarm_is_separate_from_cold_and_warm(tmp_path):
    store = CallLogStore(tmp_path / "calls.db")
    try:
        store.append(_make_record("one", cold_reason="prewarmed"))
        store.append(_make_record("two", warm_hit=True, cold_reason=""))
        store.append(_make_record("three"))
        summary = store.get_summary(window="24h", now=1_700_000_001)
        assert (
            summary["cold_start_count"]
            == summary["warm_hit_count"]
            == summary["prewarm_count"]
            == 1
        )
        assert [i["id"] for i in store.list_calls(prewarmed=True)["items"]] == ["one"]
        assert [i["id"] for i in store.list_calls(warm_hit=False)["items"]] == ["three"]
    finally:
        store.close()


def test_get_summary_windows_and_empty_db(tmp_path: Path) -> None:
    store = CallLogStore(tmp_path / "logs" / "call_logs.db")
    try:
        empty = store.get_summary(window="24h", now=1_700_000_000.0)
        assert empty["window"] == "24h"
        assert empty["total_calls"] == 0
        assert empty["all_time_calls"] == 0
        assert empty["warm_hit_rate"] == 0.0
        assert empty["avg_latency_ms"] == 0.0
        assert empty["avg_ttft_ms"] is None
        assert empty["latest_seq"] == 0

        now = 1_700_000_000.0
        # Within 24h (warm success)
        store.append(
            _make_record(
                "s1",
                created_at=now - 3600,
                warm_hit=True,
                status="success",
                latency_ms=1000,
                ttft_ms=200,
                input_tokens=100,
                cached_tokens=40,
                output_tokens=50,
                total_tokens=150,
            )
        )
        # Within 24h (cold error, no ttft)
        store.append(
            _make_record(
                "s2",
                created_at=now - 7200,
                warm_hit=False,
                status="error",
                latency_ms=2000,
                ttft_ms=None,
                input_tokens=200,
                cached_tokens=0,
                output_tokens=0,
                total_tokens=200,
            )
        )
        # Within 7d but outside 24h (timeout)
        store.append(
            _make_record(
                "s3",
                created_at=now - 3 * 86400,
                warm_hit=False,
                status="timeout",
                latency_ms=5000,
                ttft_ms=400,
                input_tokens=50,
                cached_tokens=0,
                output_tokens=10,
                total_tokens=60,
            )
        )
        # Outside 7d (aborted)
        store.append(
            _make_record(
                "s4",
                created_at=now - 10 * 86400,
                warm_hit=False,
                status="aborted",
                latency_ms=500,
                ttft_ms=None,
                input_tokens=10,
                cached_tokens=0,
                output_tokens=0,
                total_tokens=10,
            )
        )

        sum_24h = store.get_summary(window="24h", now=now)
        assert sum_24h["window"] == "24h"
        assert sum_24h["total_calls"] == 2
        assert sum_24h["all_time_calls"] == 4
        assert sum_24h["success_count"] == 1
        assert sum_24h["error_count"] == 1
        assert sum_24h["timeout_count"] == 0
        assert sum_24h["aborted_count"] == 0
        assert sum_24h["warm_hit_count"] == 1
        assert sum_24h["cold_start_count"] == 1
        assert sum_24h["warm_hit_rate"] == 0.5
        assert sum_24h["total_input_tokens"] == 300
        assert sum_24h["total_cached_tokens"] == 40
        assert sum_24h["total_output_tokens"] == 50
        assert sum_24h["total_tokens"] == 350
        assert sum_24h["avg_latency_ms"] == 1500.0
        assert sum_24h["avg_ttft_ms"] == 200.0
        assert sum_24h["latest_seq"] == 4

        sum_7d = store.get_summary(window="7d", now=now)
        assert sum_7d["total_calls"] == 3
        assert sum_7d["timeout_count"] == 1
        assert sum_7d["avg_ttft_ms"] == 300.0

        sum_all = store.get_summary(window="all", now=now)
        assert sum_all["total_calls"] == 4
        assert sum_all["aborted_count"] == 1
        assert sum_all["total_tokens"] == 420

        # Invalid window safely falls back to 24h
        sum_invalid = store.get_summary(window="bad_window", now=now)
        assert sum_invalid["window"] == "24h"
        assert sum_invalid["total_calls"] == 2
    finally:
        store.close()


def test_safe_json_and_surrogate_resilience(tmp_path: Path) -> None:
    dumped_list = safe_json_dumps(["a" * 100, "b" * 100, "c" * 100], max_bytes=260)
    assert dumped_list is not None
    parsed_list = json.loads(dumped_list)
    assert isinstance(parsed_list, list)
    assert len(parsed_list) < 3

    dumped_ctx = safe_json_dumps(
        {"system_prompt": "sys" * 100, "messages": [{"role": "user", "text": "x" * 500}]},
        max_bytes=200,
    )
    assert dumped_ctx is not None
    parsed_ctx = json.loads(dumped_ctx)
    assert parsed_ctx["truncated"] is True
    assert parsed_ctx["message_count"] == 1

    assert safe_json_loads("{bad json", default=[]) == []
    assert safe_json_loads(None, default=None) is None

    store = CallLogStore(tmp_path / "logs" / "call_logs.db")
    try:
        store.append(
            {
                "id": "surrogate-1",
                "stdin_prompt": "bad\ud800surrogate",
                "final_response": "ok\udfffend",
                "stderr_lines": ["line\ud801"],
            }
        )
        detail = store.get_call("surrogate-1")
        assert detail is not None
        assert detail["stdin_prompt"] == "bad?surrogate"
        assert detail["final_response"] == "ok?end"
        assert detail["stderr_lines"] == ["line?"]
    finally:
        store.close()


def test_thread_safety_and_idempotent_close(tmp_path: Path) -> None:
    db_path = tmp_path / "logs" / "call_logs.db"
    store = CallLogStore(db_path, max_records=200, prune_every=25)
    errors: list[Exception] = []

    base_now = time.time()

    def worker(tid: int) -> None:
        try:
            for i in range(15):
                store.append(_make_record(f"t{tid}-{i}", created_at=base_now + i))
                store.list_calls(limit=10)
                store.get_summary(window="all")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(idx,)) for idx in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert store.list_calls()["total"] == 60

    store.close()
    assert store.closed is True
    # Idempotent second close
    store.close()

    with pytest.raises(RuntimeError, match="closed"):
        store.append(_make_record("after-close"))
    with pytest.raises(RuntimeError, match="closed"):
        store.list_calls()
    with pytest.raises(RuntimeError, match="closed"):
        store.get_call("t0-0")
    with pytest.raises(RuntimeError, match="closed"):
        store.get_summary()
    with pytest.raises(RuntimeError, match="closed"):
        store.prune()

    # On Windows, WAL handles must be fully released so db file can be removed cleanly
    db_path.unlink()
    assert not db_path.exists()


def test_safe_json_dumps_large_list_truncation_is_exact_and_valid_utf8() -> None:
    items = [{"idx": i, "text": f"条目-{i:04d}-" + ("x" * 24)} for i in range(3000)]
    max_bytes = 16 * 1024

    dumped = safe_json_dumps(items, max_bytes=max_bytes)
    assert dumped is not None
    encoded = dumped.encode("utf-8")
    assert len(encoded) <= max_bytes

    parsed = json.loads(dumped)
    assert isinstance(parsed, list)
    assert 0 < len(parsed) < len(items)
    assert parsed == items[: len(parsed)]

    # Tight accounting: adding the next element would exceed max_bytes
    with_next = json.dumps(
        items[: len(parsed) + 1], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    assert len(with_next) > max_bytes

    # Tuple input with multi-byte UTF-8 and small max_bytes
    tuple_dumped = safe_json_dumps(("你好世界", "第二项", "第三项"), max_bytes=25)
    assert tuple_dumped is not None
    assert len(tuple_dumped.encode("utf-8")) <= 25
    assert json.loads(tuple_dumped) == ["你好世界"]

    # Smallest valid array bound and surrogate safety inside oversized list
    assert safe_json_dumps(["too_long_item"], max_bytes=2) == "[]"
    surrogate_dumped = safe_json_dumps(["ok\ud800", "x" * 100], max_bytes=50)
    assert surrogate_dumped is not None
    assert len(surrogate_dumped.encode("utf-8")) <= 50
    assert json.loads(surrogate_dumped) == ["ok?"]
