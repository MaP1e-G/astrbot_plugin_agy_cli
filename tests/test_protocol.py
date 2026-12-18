from __future__ import annotations

import json

from astrbot.core.provider.entities import TokenUsage

from agy_provider.protocol import (
    CliErrorKind,
    StreamEventKind,
    UsageTracker,
    classify_cli_error,
    compute_usage_delta,
    detect_headless_ask_denial,
    encode_user_message,
    parse_ndjson_line,
    parse_stream_event,
    resolve_final_response_text,
)


def test_encode_user_message_and_parse_ndjson_10mib() -> None:
    encoded = encode_user_message("hello\nworld")
    assert encoded.endswith(b"\n")
    decoded = json.loads(encoded.decode("utf-8"))
    assert decoded == {"event": "user", "message": {"content": "hello\nworld"}}

    # 10 MiB+ single-line NDJSON safety
    huge_text = "x" * (10 * 1024 * 1024 + 1024)
    huge_line = json.dumps({"event": "assistant", "delta": huge_text}).encode("utf-8") + b"\n"
    parsed = parse_ndjson_line(huge_line)
    assert parsed is not None
    assert parsed["event"] == "assistant"
    assert len(parsed["delta"]) == len(huge_text)

    # Blank / non-JSON noise returns None gracefully
    assert parse_ndjson_line(b"") is None
    assert parse_ndjson_line("   \n") is None
    assert parse_ndjson_line("Fetching available models...") is None
    assert parse_ndjson_line("[1, 2, 3]") is None


def test_parse_stream_events_and_empty_success_fallback() -> None:
    init_ev = parse_stream_event(
        {"event": "init", "conversation_id": "conv-123", "init": {"model": "gemini-4-neon"}}
    )
    assert init_ev.kind == StreamEventKind.INIT
    assert init_ev.conversation_id == "conv-123"

    chunk1 = parse_stream_event({"event": "assistant", "delta": "Hello "})
    chunk2 = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {"step_type": "agent_response", "text_delta": "world!"},
        }
    )
    # Thinking step without text delta must NOT emit assistant text
    think_ev = parse_stream_event(
        {"event": "step_update", "step_update": {"step_type": "thought", "thought": "hmm"}}
    )
    think_delta_ev = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {"step_type": "thought", "delta": "internal reasoning"},
        }
    )
    planner_resp_ev = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {"step_type": "planner_response", "text_delta": "visible"},
        }
    )
    assert chunk1.kind == StreamEventKind.TEXT_DELTA
    assert chunk1.text_delta == "Hello "
    assert chunk2.kind == StreamEventKind.TEXT_DELTA
    assert chunk2.text_delta == "world!"
    assert think_ev.kind == StreamEventKind.THINKING
    assert think_delta_ev.kind == StreamEventKind.THINKING
    assert think_delta_ev.text_delta == ""
    assert planner_resp_ev.kind == StreamEventKind.TEXT_DELTA
    assert planner_resp_ev.text_delta == "visible"

    # Empty response in SUCCESS result falls back to streamed chunks
    res_ev = parse_stream_event(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "conversation_id": "conv-123",
                "response": "",
                "num_turns": 1,
                "usage": {"input_tokens": 120, "cache_read_tokens": 40, "output_tokens": 15},
            },
        }
    )
    assert res_ev.kind == StreamEventKind.RESULT
    assert res_ev.status == "SUCCESS"
    assert res_ev.conversation_id == "conv-123"
    assert res_ev.num_turns == 1
    assert resolve_final_response_text(res_ev.response, [chunk1.text_delta, chunk2.text_delta]) == (
        "Hello world!"
    )
    assert resolve_final_response_text("Explicit final", ["ignored"]) == "Explicit final"


def test_checkpoint_is_metadata_even_with_text_and_usage() -> None:
    step = {
        "step_type": "checkpoint",
        "state": "STEP_STATE_DONE",
        "step_index": 0,
        "text_delta": "private checkpoint",
        "usage": {"input_tokens": 52948},
    }
    for seconds, expected in [
        (8.1250822, 8125),
        (0, 0),
        (None, None),
        (-1, None),
        (True, None),
        ("invalid", None),
        (float("inf"), None),
        (float("nan"), None),
    ]:
        step["duration_seconds"] = seconds
        ev = parse_stream_event({"event": "step_update", "step_update": step})
        assert ev.kind == StreamEventKind.CHECKPOINT
        assert ev.status == "DONE" and ev.step_id == "0"
        assert ev.duration_ms == expected
        assert not ev.usage and not ev.text_delta and not ev.thinking_text


def test_usage_delta_cumulative_does_not_subtract_cache_read_and_handles_reset() -> None:
    tracker = UsageTracker()

    # Turn 1: input_tokens is already uncached new input (must NOT subtract cache_read_tokens)
    u1, prev1 = compute_usage_delta(
        {"input_tokens": 100, "cache_read_tokens": 80, "output_tokens": 25},
        previous=None,
    )
    assert isinstance(u1, TokenUsage)
    assert u1.input_other == 100
    assert u1.input_cached == 80
    assert u1.output == 25
    assert prev1 == (100, 80, 25)

    # Turn 2 via tracker: cumulative counters advance monotonically
    u2 = tracker.record({"input_tokens": 100, "cache_read_tokens": 80, "output_tokens": 25})
    assert (u2.input_other, u2.input_cached, u2.output) == (100, 80, 25)

    u3 = tracker.record({"input_tokens": 140, "cache_read_tokens": 200, "output_tokens": 60})
    assert (u3.input_other, u3.input_cached, u3.output) == (40, 120, 35)

    # Counter reset (cur < prev) safely uses current values
    u4 = tracker.record({"input_tokens": 30, "cache_read_tokens": 10, "output_tokens": 5})
    assert (u4.input_other, u4.input_cached, u4.output) == (30, 10, 5)


def test_dual_channel_ask_denial_vs_explicit_deny_rule() -> None:
    # Explicit configured deny rule is NOT headless Ask denial
    deny_rule_ev = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "ERROR",
                "tool_name": "read_file",
                "tool_info": {"error": {"message": "Matches user-configured deny rule: read_file"}},
            },
        }
    )
    assert deny_rule_ev.kind == StreamEventKind.TOOL_ERROR
    assert "Matches user-configured deny rule" in deny_rule_ev.tool_error
    assert detect_headless_ask_denial([deny_rule_ev.tool_error], []) is None

    # Same-pipe stdout tool_info.error.message (zero-race even before stderr arrives)
    ask_ev = parse_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "ERROR",
                "tool_name": "read_url",
                "tool_info": {
                    "error": {"message": "user denied permission for read_url(https://example.com)"}
                },
            },
        }
    )
    assert ask_ev.kind == StreamEventKind.TOOL_ERROR
    detail_stdout = detect_headless_ask_denial([ask_ev.tool_error], [])
    assert detail_stdout is not None
    assert "user denied permission for" in detail_stdout

    # Fallback stderr channel
    detail_stderr = detect_headless_ask_denial(
        [],
        ["some debug line", "Error: headless mode cannot prompt for tool permission"],
    )
    assert detail_stderr is not None
    assert "headless mode cannot prompt for" in detail_stderr


def test_classify_cli_error() -> None:
    assert (
        classify_cli_error("--effort is not supported for model gemini-pro-orchestrator")
        == CliErrorKind.EFFORT_UNSUPPORTED
    )
    assert (
        classify_cli_error("HTTP 429 RESOURCE_EXHAUSTED: quota exceeded") == CliErrorKind.RATE_LIMIT
    )
    assert classify_cli_error("403 PERMISSION_DENIED: account suspended") == CliErrorKind.FATAL_AUTH
    assert (
        classify_cli_error("turn failed", ["Authentication required. Please login."])
        == CliErrorKind.FATAL_AUTH
    )
    assert classify_cli_error("Request timed out after 180s") == CliErrorKind.TRANSIENT
    assert classify_cli_error("unexpected internal bug") == CliErrorKind.UNKNOWN


def test_sanitize_internal_media_paths_strips_links_and_bare_paths() -> None:
    from agy_provider.protocol import sanitize_internal_media_paths

    caption = (
        "这张图片 [img_e52c9cc740e54b33.png]"
        "(file:///C:/Users/Alice Smith/.astrbot/data/plugin_data/astrbot_plugin_agy_cli/"
        "media_sessions/e_22b3ffd011554bc4/img_e52c9cc740e54b33.png) 是一张游戏截图：\n"
        "    * 保留缩进与 [角色图]"
        "(file:///C:/Users/Alice Smith/media_sessions/s_abcdef12/img_12345678.jpg)\n"
        "    * 裸路径 `C:/Users/Alice Smith/media_sessions/e_deadbeef/img_11112222.png` 已脱敏\n"
        "    * 正常外链 [原图](https://cdn.example.org/media_sessions/"
        "s_public/img_12345678.png) 不受影响"
    )
    cleaned = sanitize_internal_media_paths(caption)
    assert "media_sessions/e_" not in cleaned
    assert "media_sessions/s_abcdef12" not in cleaned
    assert "Alice Smith" not in cleaned
    assert "img_e52c9cc740e54b33.png" not in cleaned
    assert "[图片]" not in cleaned
    assert "这张图片 是一张游戏截图：" in cleaned
    assert "    * 保留缩进与 角色图" in cleaned
    assert "    * 裸路径 已脱敏" in cleaned
    assert "[原图](https://cdn.example.org/media_sessions/s_public/img_12345678.png)" in cleaned

    # Bare path followed directly by Chinese punctuation/prose and username containing spaces
    cjk_prose = (
        "图在 C:/Users/Alice Smith/.astrbot/media_sessions/e_22b3ffd011554bc4/"
        "img_e52c9cc740e54b33.png，结论是两条曲线相交。"
    )
    assert sanitize_internal_media_paths(cjk_prose) == "图在，结论是两条曲线相交。"

    # Mentioning .media_cache without removable paths must never touch unrelated whitespace
    sql_note = "缓存目录 .media_cache 中不包含 SQL：SELECT 'a  b'"
    assert sanitize_internal_media_paths(sql_note) == sql_note


def test_sanitize_internal_media_paths_preserves_preceding_slash_commands_and_outer_brackets() -> (
    None
):
    from agy_provider.protocol import sanitize_internal_media_paths

    # P2 regression: earlier slash command before Windows bare path must never be swallowed
    cmd_win = (
        "请用 /agy status 检查附件 "
        "C:/Users/Alice Smith/.astrbot/data/plugin_data/astrbot_plugin_agy_cli/"
        "media_sessions/e_22b3ffd011554bc4/img_e52c9cc740e54b33.png，然后重试。"
    )
    assert sanitize_internal_media_paths(cmd_win) == "请用 /agy status 检查附件，然后重试。"

    # POSIX bare path preceded by slash command and containing spaces
    cmd_posix = (
        "请用 /agy status 检查附件 "
        "/Users/Alice Smith/.astrbot/media_sessions/e_22b3ffd011554bc4/"
        "img_e52c9cc740e54b33.png，然后重试。"
    )
    assert sanitize_internal_media_paths(cmd_posix) == "请用 /agy status 检查附件，然后重试。"

    # Backtick-wrapped path preceded by backtick-wrapped slash command
    cmd_backtick = (
        "请用 `/agy status` 检查附件 "
        "`C:/Users/Alice Smith/media_sessions/e_22b3ffd011554bc4/img_e52c9cc740e54b33.png`，"
        "然后重试。"
    )
    assert sanitize_internal_media_paths(cmd_backtick) == "请用 `/agy status` 检查附件，然后重试。"

    # Bare HTTP(S) URL containing media_sessions must stay intact (including CJK-adjacent)
    bare_https = "参考 https://cdn.example.org/media_sessions/s_public/img_12345678.png 即可"
    assert sanitize_internal_media_paths(bare_https) == bare_https
    cjk_adjacent_https = "原图见https://cdn.example.org/media_sessions/s_public/img_12345678.png"
    assert sanitize_internal_media_paths(cjk_adjacent_https) == cjk_adjacent_https
    cjk_adjacent_http = (
        "原图见http://cdn.example.org/media_sessions/s_public/img_12345678.png，供参考"
    )
    assert sanitize_internal_media_paths(cjk_adjacent_http) == cjk_adjacent_http

    # P3 regression: nested [Image: ... [img_...](file:///...) ...] preserves outer brackets
    nested_link = (
        "[Image: 这张图片 [img_e52c9cc740e54b33.png]"
        "(file:///C:/Users/Alice Smith/media_sessions/e_22b3ffd011554bc4/"
        "img_e52c9cc740e54b33.png) 是一张截图]"
    )
    assert sanitize_internal_media_paths(nested_link) == "[Image: 这张图片 是一张截图]"

    nested_img_md = (
        "[Image: 这张图片 ![img_e52c9cc740e54b33.png]"
        "(file:///C:/Users/Alice Smith/media_sessions/e_22b3ffd011554bc4/"
        "img_e52c9cc740e54b33.png) 是一张截图]"
    )
    assert sanitize_internal_media_paths(nested_img_md) == "[Image: 这张图片 是一张截图]"
