from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from agy_provider.config import AgyProviderError, PluginRuntimeConfig, RuntimeConfigStore
from agy_provider.runner import (
    AgyProcessPool,
    build_cli_args,
    build_subprocess_env,
    resolve_agy_command,
)
from agy_provider.security import McpDiscoveryRoots
from agy_provider.turn_stream import RequestAbortedError
from tests.conftest import FakeAgyProcess


def _make_roots(tmp_path: Path, ws: Path) -> McpDiscoveryRoots:
    return McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=tmp_path / "global_cfg",
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "global_settings.json",
    )


def _make_pool(
    tmp_path: Path,
    process_factory: Any,
    *,
    runtime_overrides: dict[str, Any] | None = None,
    clock_fn: Any = None,
) -> tuple[AgyProcessPool, Path]:
    ws = tmp_path / "ws"
    data_dir = tmp_path / "plugin_data"
    cfg = PluginRuntimeConfig.from_mapping(
        {
            "executable": "agy",
            "workspace_dir": str(ws),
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
    )
    return pool, ws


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


def test_encoded_limit_includes_json_escapes_and_newline():
    from agy_provider.protocol import encode_user_message
    from agy_provider.turn_stream import PromptFrame, PromptTooLarge

    # A short body can expand dramatically after JSON escaping.
    remaining = 184000 - len(encode_user_message(""))
    body = "\n" * (remaining // 2) + "x" * (remaining % 2)
    assert len(PromptFrame(body).wire) == 184000
    with pytest.raises(PromptTooLarge) as failure:
        PromptFrame(body + "x")
    assert failure.value.wire_bytes == 184001


@pytest.mark.parametrize(
    ("prompt", "action"),
    [
        ("a" * 149999, "allow"),
        ("群" * 50000, "warn"),
        ("群" * 60000, "warn"),
        ("群" * 60000 + "a", "body_limit"),
        ('"' * 93000, "wire_limit"),
    ],
    ids=["small", "warn", "at-limit", "over-limit", "escaped"],
)
async def test_prompt_limits(tmp_path, fake_process_factory, prompt, action):
    from agy_provider.call_log_store import CallLogStore
    from agy_provider.protocol import encode_user_message

    factory, spawned = fake_process_factory
    pool, _ = _make_pool(
        tmp_path,
        factory(lambda *_: FakeAgyProcess(scripted_turns=[_success_events("ok")])),
        runtime_overrides={
            "call_log_enabled": True,
            "call_log_record_prompt": False,
            "call_log_record_raw_contexts": True,
        },
    )
    records = []
    pool._call_log_recorder = records.append
    try:
        opts = dict(provider_id="p", provider_config={}, prompt=prompt, session_id=None)
        blocked = action.endswith("_limit")
        if blocked:
            with pytest.raises(AgyProviderError, match="超限"):
                await pool.run_turn(**opts)
            assert not spawned[0][2].stdin_lines
            assert records[0]["error_kind"] == "prompt_too_large"
            assert records[0]["status"] == "error" and records[0]["sent_message_count"] == 0
            assert records[0]["raw_contexts"] is None
            assert "stdin_ms" not in records[0]["diagnostics"]
        else:
            assert (await pool.run_turn(**opts)).completion_text == "ok"
            assert len(spawned[0][2].stdin_lines) == 1
        assert records[0]["stdin_prompt"] is None
        (check,) = records[0]["diagnostics"]["prompt_writes"]
        assert check["action"] == action
        assert check["body_bytes"] == len(prompt.encode())
        assert check["written"] == (not blocked)
        if action != "body_limit":
            assert check["wire_bytes"] == len(encode_user_message(prompt))
        store = CallLogStore(tmp_path / "limits.db")
        try:
            store.append(records[0])
            row = store.list_calls()["items"][0]
            assert row.get("prompt_warning", False) == (action == "warn")
            assert store.get_call(row["id"])["diagnostics"]["prompt_writes"] == [check]
        finally:
            store.close()
    finally:
        await pool.close_all(shutdown=True)


async def test_oversized_warm_input_keeps_prior_history(tmp_path, fake_process_factory):
    factory, spawned = fake_process_factory
    pool, _ = _make_pool(
        tmp_path,
        factory(
            lambda *_: FakeAgyProcess(
                scripted_turns=[_success_events("ok"), _success_events("done")]
            )
        ),
    )
    opts = dict(provider_id="p", provider_config={}, session_id="s")
    try:
        await pool.run_turn(**opts, prompt="start")
        history = [{"role": "user", "content": "start"}, {"role": "assistant", "content": "ok"}]
        handle = pool._warm_pool[("p", "s")]
        before = handle.committed_fps
        with pytest.raises(AgyProviderError, match="超限"):
            async for _ in pool.stream_turn(**opts, contexts=history, prompt="群" * 61000):
                pytest.fail("oversized input produced a reply")
        assert handle.committed_fps == before
        assert not handle.closed and len(spawned[0][2].stdin_lines) == 1
        result = await pool.run_turn(**opts, contexts=history, prompt="continue")
        assert result.completion_text == "done" and len(spawned) == 1
        assert len(spawned[0][2].stdin_lines) == 2
    finally:
        await pool.close_all(shutdown=True)


async def test_cancel_during_debounce_preserves_warm_process(tmp_path, fake_process_factory):
    factory, spawned = fake_process_factory
    pool, _ = _make_pool(
        tmp_path,
        factory(
            lambda *_: FakeAgyProcess(
                scripted_turns=[_success_events("a"), _success_events("b", num_turns=2)]
            )
        ),
        runtime_overrides={"call_log_enabled": True},
    )
    records = []
    pool._call_log_recorder = records.append
    opts = dict(provider_id="p", provider_config={}, session_id="s")
    try:
        await pool.run_turn(**opts, prompt="start")
        pending = asyncio.create_task(pool.run_turn(**opts, prompt="cancel", debounce_seconds=4))
        await asyncio.sleep(0.03)
        assert not pending.done() and pool._active_requests == 0
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert records[-1]["error_kind"] == "cancelled"

        abort = asyncio.Event()
        asyncio.get_running_loop().call_soon(abort.set)
        with pytest.raises(RequestAbortedError):
            await pool.run_turn(**opts, prompt="abort", debounce_seconds=4, abort_signal=abort)
        assert records[-1]["error_kind"] == "aborted"
        assert records[-1]["cold_reason"] == "debounced"
        assert records[-1]["status"] == "aborted" and not records[-1]["pid"]
        assert "debounce_ms" in records[-1]["diagnostics"]
        assert pool.get_status()["warm_count"] == 1
        await pool.run_turn(
            **opts,
            prompt="continue",
            debounce_seconds=0.01,
            contexts=[{"role": "user", "content": "start"}, {"role": "assistant", "content": "a"}],
        )
        assert records[-1]["warm_hit"] and len(spawned) == 1
        assert len(spawned[0][2].stdin_lines) == 2
    finally:
        await pool.close_all(shutdown=True)


@pytest.mark.parametrize("evict_other", [False, True], ids=["prefix-mismatch", "capacity"])
async def test_cancel_while_replacing_warm_process(tmp_path, fake_process_factory, evict_other):
    factory, spawned = fake_process_factory
    closing = asyncio.Event()

    class SlowExit(FakeAgyProcess):
        async def wait(self):
            closing.set()
            return await super().wait()

    pool, _ = _make_pool(
        tmp_path,
        factory(lambda *_: SlowExit(scripted_turns=[_success_events("ok")])),
        runtime_overrides={"max_warm_processes": 1, "call_log_enabled": True},
    )
    records = []
    pool._call_log_recorder = records.append
    opts = dict(provider_id="p", provider_config={}, session_id="s")
    try:
        await pool.run_turn(**opts, prompt="start")
        if evict_other:
            opts["session_id"] = "other"
        pending = asyncio.create_task(pool.run_turn(**opts, prompt="superseded"))
        await asyncio.wait_for(closing.wait(), timeout=2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert len(spawned) == 1 and spawned[0][2].returncode is not None
        assert pool._pending_warm_spawns == 0
        assert records[-1]["status"] == "aborted"
        assert "stdin_ms" not in records[-1]["diagnostics"]
        await pool.run_turn(**opts, prompt="latest")
        assert len(spawned) == 2 and pool.get_status()["warm_count"] == 1
    finally:
        await pool.close_all(shutdown=True)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux user installation")
def test_linux_auto_discovery_prefers_path_then_executable_user_install(tmp_path, monkeypatch):
    home = tmp_path / "home with spaces"
    user_cli = home / ".local" / "bin" / "agy"
    user_cli.parent.mkdir(parents=True)
    path_cli = tmp_path / "agy"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path))
    user_cli.mkdir()
    with pytest.raises(AgyProviderError):
        resolve_agy_command()
    user_cli.rmdir()
    user_cli.touch(mode=0o600)
    with pytest.raises(AgyProviderError):
        resolve_agy_command()
    user_cli.chmod(0o700)
    assert resolve_agy_command() == [str(user_cli)]
    path_cli.touch(mode=0o700)
    assert resolve_agy_command() == [str(path_cli)]
    assert resolve_agy_command("/opt/custom/agy") == ["/opt/custom/agy"]


def test_resolve_agy_command_and_env_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")
    assert resolve_agy_command(str(fake_exe)) == [str(fake_exe)]

    cmd_file = tmp_path / "agy.cmd"
    cmd_file.write_text("", encoding="utf-8")
    assert resolve_agy_command(str(cmd_file))[:2] in (["cmd.exe", "/c"], [str(cmd_file)])

    monkeypatch.setattr("agy_provider.cli_exec.shutil.which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "missing_localappdata"))
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(AgyProviderError):
        resolve_agy_command("auto")

    env = build_subprocess_env("http://127.0.0.1:7890")
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["PYTHONUTF8"] == "1"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env["https_proxy"] == "http://127.0.0.1:7890"
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1"

    args = build_cli_args(
        ["agy"],
        settings_path=tmp_path / "s.json",
        cli_model="",
        cli_effort="low",
        agent="helper",
        sandbox=True,
        disable_slash_commands=True,
    )
    assert "--model" not in args
    assert "--effort" in args and args[args.index("--effort") + 1] == "low"
    assert "--agent" in args and args[args.index("--agent") + 1] == "helper"
    assert "--sandbox" in args
    assert "--disable-slash-commands" in args
    assert "--dangerously-skip-permissions" not in args


async def test_warm_reuse_incremental_stdin_model_switch_and_proxy_rebuild(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    def builder(_cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        turn_idx = len(spawned)
        return FakeAgyProcess(
            pid=1000 + turn_idx,
            scripted_turns=[
                _success_events(
                    "reply-1", cid=f"cid-{turn_idx}", in_tok=100, out_tok=10, num_turns=1
                ),
                _success_events(
                    "reply-2",
                    cid=f"cid-{turn_idx}",
                    in_tok=130,
                    cached_tok=80,
                    out_tok=25,
                    num_turns=2,
                ),
            ],
        )

    pool, _ = _make_pool(tmp_path, make_factory(builder))
    provider_cfg = {"id": "p1", "model": "model-A", "proxy": "http://127.0.0.1:7890"}

    # Turn 1
    r1 = await pool.run_turn(
        provider_id="p1",
        provider_config=provider_cfg,
        session_id="sess-1",
        conversation_id="astr-c1",
        prompt="hello 1",
    )
    assert r1.completion_text == "reply-1"
    assert len(spawned) == 1
    assert spawned[0][1]["env"]["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert spawned[0][0][spawned[0][0].index("--model") + 1] == "model-A"

    # Turn 2: warm hit -> same PID, incremental stdin ONLY, delta TokenUsage
    r2 = await pool.run_turn(
        provider_id="p1",
        provider_config=provider_cfg,
        session_id="sess-1",
        conversation_id="astr-c1",
        contexts=[
            {"role": "user", "content": "hello 1"},
            {"role": "assistant", "content": "reply-1"},
            {"role": "user", "content": "hello 2"},
        ],
    )
    assert r2.completion_text == "reply-2"
    assert len(spawned) == 1
    proc1 = spawned[0][2]
    assert len(proc1.stdin_lines) == 2
    sent_turn2 = json.loads(proc1.stdin_lines[1])["message"]["content"]
    assert "hello 2" in sent_turn2
    assert "hello 1" not in sent_turn2
    assert r2.usage is not None
    assert (r2.usage.input_other, r2.usage.input_cached, r2.usage.output) == (30, 80, 15)
    assert r1.context_token_usage == r2.context_token_usage == 0

    # Turn 3: dynamic model switch A -> B triggers rebuild with --model model-B & full history
    r3 = await pool.run_turn(
        provider_id="p1",
        provider_config=provider_cfg,
        session_id="sess-1",
        conversation_id="astr-c1",
        model="model-B",
        contexts=[
            {"role": "user", "content": "hello 1"},
            {"role": "assistant", "content": "reply-1"},
            {"role": "user", "content": "hello 2"},
            {"role": "assistant", "content": "reply-2"},
            {"role": "user", "content": "hello 3"},
        ],
    )
    assert r3.completion_text == "reply-3" or r3.completion_text == "reply-1"
    assert len(spawned) == 2
    assert proc1.terminated or proc1.killed
    assert spawned[1][0][spawned[1][0].index("--model") + 1] == "model-B"
    sent_turn3 = json.loads(spawned[1][2].stdin_lines[0])["message"]["content"]
    assert "hello 1" in sent_turn3 and "hello 3" in sent_turn3

    # Turn 4: proxy change triggers rebuild with updated env
    provider_cfg2 = {"id": "p1", "model": "model-B", "proxy": "http://127.0.0.1:7891"}
    await pool.run_turn(
        provider_id="p1",
        provider_config=provider_cfg2,
        session_id="sess-1",
        conversation_id="astr-c1",
        contexts=[
            {"role": "user", "content": "hello 1"},
            {"role": "assistant", "content": "reply-1"},
            {"role": "user", "content": "hello 4"},
        ],
    )
    assert len(spawned) == 3
    assert spawned[2][1]["env"]["HTTP_PROXY"] == "http://127.0.0.1:7891"
    await pool.close_all()


async def test_effort_suffix_and_unsupported_model_fallback_retry(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    def builder(cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        if "--effort" in cmd and "gemini-pro-orchestrator" in cmd:
            return FakeAgyProcess(
                scripted_turns=[
                    [
                        {
                            "event": "result",
                            "result": {
                                "status": "ERROR",
                                "error": (
                                    "--effort is not supported for model gemini-pro-orchestrator"
                                ),
                            },
                        }
                    ]
                ]
            )
        return FakeAgyProcess(scripted_turns=[_success_events("ok")])

    pool, _ = _make_pool(
        tmp_path,
        make_factory(builder),
        runtime_overrides={"default_effort": "medium"},
    )

    # 1. Suffixed slug + global default_effort -> omit --effort
    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "gemini-4-neon-high"},
        session_id=None,
        prompt="hi",
    )
    assert "--effort" not in spawned[0][0]

    # 2. Request-level custom_extra_body.effort -> strip suffix and pass --effort low
    await pool.run_turn(
        provider_id="p1",
        provider_config={
            "id": "p1",
            "model": "gemini-4-neon-high",
            "custom_extra_body": {"effort": "low"},
        },
        session_id=None,
        prompt="hi",
    )
    assert spawned[1][0][spawned[1][0].index("--model") + 1] == "gemini-4-neon"
    assert spawned[1][0][spawned[1][0].index("--effort") + 1] == "low"

    # 3. Empty model + custom_extra_body.effort -> --effort low WITHOUT --model ""
    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "", "custom_extra_body": {"effort": "low"}},
        session_id=None,
        prompt="hi",
    )
    assert "--model" not in spawned[2][0]
    assert spawned[2][0][spawned[2][0].index("--effort") + 1] == "low"

    # 4. Plain model unsupported for --effort -> retries once without --effort and caches model
    resp = await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "gemini-pro-orchestrator"},
        session_id="s-effort",
        prompt="hi",
    )
    assert resp.completion_text == "ok"
    assert "--effort" in spawned[3][0]
    assert "--effort" not in spawned[4][0]

    # Subsequent call uses cached _models_without_effort immediately (single spawn)
    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "gemini-pro-orchestrator"},
        session_id=None,
        prompt="hi again",
    )
    assert len(spawned) == 6
    assert "--effort" not in spawned[5][0]
    await pool.close_all()


async def test_stateless_caption_calls_do_not_pollute_or_evict_warm_pool(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    def builder(_cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        return FakeAgyProcess(
            scripted_turns=[
                _success_events("warm-or-caption"),
                _success_events("warm-turn-2", num_turns=2),
            ]
        )

    pool, _ = _make_pool(
        tmp_path,
        make_factory(builder),
        runtime_overrides={"max_warm_processes": 1},
    )

    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "m"},
        session_id="group-1",
        prompt="hi",
    )
    warm_pid = pool.get_status()["warm_sessions"][0]["pid"]

    # Repeated stateless image-caption style calls (random session_id + persist=False)
    for _ in range(3):
        await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "model": "m"},
            session_id=uuid.uuid4().hex,
            prompt="caption",
            persist=False,
        )

    assert len(pool.get_status()["warm_sessions"]) == 1
    assert pool.get_status()["warm_sessions"][0]["pid"] == warm_pid

    # Warm session still reuses same PID
    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "m"},
        session_id="group-1",
        contexts=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "warm-or-caption"},
            {"role": "user", "content": "next"},
        ],
    )
    assert len(spawned) == 4  # 1 warm + 3 stateless (closed) + 0 new spawn on turn 2
    assert len(spawned[0][2].stdin_lines) == 2
    assert all(p[2].terminated or p[2].killed for p in spawned[1:])
    await pool.close_all()


async def test_dirty_workspace_between_turns_aborts_before_stdin_and_closes_warm(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory
    pool, ws = _make_pool(
        tmp_path,
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events("ok")])),
    )

    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": "m"},
        session_id="s-dirty",
        prompt="turn 1",
    )
    warm_proc = spawned[0][2]
    assert len(warm_proc.stdin_lines) == 1

    # Drop unexpected file into workspace root between turns
    (ws / "leaked_file.txt").write_text("oops", encoding="utf-8")

    with pytest.raises(AgyProviderError, match="leaked_file.txt"):
        await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "model": "m"},
            session_id="s-dirty",
            contexts=[
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "turn 2"},
            ],
        )

    # Zero stdin writes on turn 2, old warm process terminated & removed
    assert len(warm_proc.stdin_lines) == 1
    assert warm_proc.terminated or warm_proc.killed
    assert pool.get_status()["warm_count"] == 0


@pytest.mark.parametrize(
    ("overrides", "elapsed", "reuse"),
    [
        ({}, 7199, True),
        ({}, 7200, False),
        ({"prewarm_idle_ttl_seconds": 0}, 7201, False),
        ({"idle_ttl_seconds": 0, "prewarm_idle_ttl_seconds": 1}, 86400, True),
    ],
)
async def test_warm_session_idle_limit_and_capacity(
    tmp_path, fake_process_factory, overrides, elapsed, reuse
):
    now = [100.0]
    make_factory, spawned = fake_process_factory
    pool, _ = _make_pool(
        tmp_path,
        make_factory(lambda *_: FakeAgyProcess(scripted_turns=[_success_events("ok")] * 2)),
        runtime_overrides={"max_warm_processes": 1, **overrides},
        clock_fn=lambda: now[0],
    )
    provider = {"provider_id": "p", "provider_config": {"id": "p"}}
    try:
        await pool.run_turn(**provider, session_id="a", prompt="one")
        now[0] += elapsed
        history = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "ok"}]
        await pool.run_turn(**provider, session_id="a", prompt="two", contexts=history)
        assert len(spawned) == (1 if reuse else 2)
        previous = spawned[-1][2]
        await pool.run_turn(**provider, session_id="b", prompt="three")
        assert previous.terminated or previous.killed
        assert pool.get_status()["warm_count"] == 1
    finally:
        await pool.close_all()


async def test_lru_ttl_timeout_and_abort_signal_cleanup(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    now = [100.0]
    make_factory, spawned = fake_process_factory

    def builder(_cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        return FakeAgyProcess(scripted_turns=[_success_events("ok")])

    pool, _ = _make_pool(
        tmp_path,
        make_factory(builder),
        runtime_overrides={"max_warm_processes": 2, "idle_ttl_seconds": 50},
        clock_fn=lambda: now[0],
    )

    await pool.run_turn(provider_id="p1", provider_config={"id": "p1"}, session_id="s1", prompt="1")
    now[0] = 110.0
    await pool.run_turn(provider_id="p1", provider_config={"id": "p1"}, session_id="s2", prompt="2")
    now[0] = 120.0
    # s3 evicts LRU s1
    await pool.run_turn(provider_id="p1", provider_config={"id": "p1"}, session_id="s3", prompt="3")
    assert spawned[0][2].terminated or spawned[0][2].killed
    assert pool.get_status()["warm_count"] == 2

    # Advance past TTL -> s2 and s3 evicted
    now[0] = 200.0
    await pool.run_turn(provider_id="p1", provider_config={"id": "p1"}, session_id="s4", prompt="4")
    assert spawned[1][2].terminated or spawned[1][2].killed
    assert spawned[2][2].terminated or spawned[2][2].killed

    # Timeout & abort_signal kill hanging process
    hanging = FakeAgyProcess()
    pool_hang, _ = _make_pool(tmp_path / "hang", make_factory(lambda _c, _k: hanging))
    abort = asyncio.Event()
    abort.set()
    with pytest.raises(AgyProviderError):
        await pool_hang.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-abort",
            prompt="hi",
            abort_signal=abort,
        )
    assert hanging.terminated or hanging.killed

    hanging2 = FakeAgyProcess()
    pool_to, _ = _make_pool(tmp_path / "to", make_factory(lambda _c, _k: hanging2))
    with pytest.raises(AgyProviderError):
        await pool_to.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "timeout": 0.05},
            session_id="s-to",
            prompt="hi",
        )
    assert hanging2.terminated or hanging2.killed
    await pool.close_all()


async def test_stream_aclose_mid_turn_kills_process_and_discards_uncommitted_session(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    def on_stdin(proc: FakeAgyProcess, _line: str) -> None:
        proc.emit_stdout_event({"event": "init", "conversation_id": "cid-stream"})
        proc.emit_stdout_event({"event": "assistant", "delta": "first chunk"})
        # Never emits result -> hangs until consumer cancels / aclose()

    pool, _ = _make_pool(
        tmp_path,
        make_factory(lambda _c, _k: FakeAgyProcess(on_stdin_line=on_stdin)),
    )

    stream = pool.stream_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-close",
        prompt="hello",
    )
    first = await anext(stream)
    assert first.is_chunk is True
    assert first.completion_text == "first chunk"

    await stream.aclose()
    assert spawned[0][2].terminated or spawned[0][2].killed
    assert pool.get_status()["warm_count"] == 0


async def test_stream_post_chunk_failure_yields_err_and_empty_success_uses_chunks(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    # Case A: streamed chunks + empty SUCCESS response -> single terminal using accumulated text
    proc_a = FakeAgyProcess(
        scripted_turns=[
            _success_events(
                "",
                chunks=["Part A ", "Part B"],
                explicit_response="",
            )
        ]
    )
    pool_a, _ = _make_pool(tmp_path / "a", make_factory(lambda _c, _k: proc_a))
    items_a = [
        item
        async for item in pool_a.stream_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="sa",
            prompt="hi",
        )
    ]
    assert [x.is_chunk for x in items_a] == [True, True, False]
    assert items_a[-1].role == "assistant"
    assert items_a[-1].completion_text == "Part A Part B"
    assert len(proc_a.stdin_lines) == 1
    await pool_a.close_all()

    # Case B: post-chunk failure yields unique is_chunk=False role="err" and kills process
    def on_stdin_fail(proc: FakeAgyProcess, _line: str) -> None:
        proc.emit_stdout_event({"event": "assistant", "delta": "partial"})
        proc.emit_stdout_event({"event": "result", "result": {"status": "ERROR", "error": "boom"}})

    proc_b = FakeAgyProcess(on_stdin_line=on_stdin_fail)
    pool_b, _ = _make_pool(tmp_path / "b", make_factory(lambda _c, _k: proc_b))
    items_b = [
        item
        async for item in pool_b.stream_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="sb",
            prompt="hi",
        )
    ]
    assert len(items_b) == 2
    assert items_b[0].is_chunk is True
    assert items_b[1].is_chunk is False
    assert items_b[1].role == "err"
    assert "boom" in items_b[1].completion_text
    assert proc_b.terminated or proc_b.killed
    assert pool_b.get_status()["warm_count"] == 0

    # Case C: pre-chunk failure raises AgyProviderError directly
    proc_c = FakeAgyProcess(
        scripted_turns=[[{"event": "result", "result": {"status": "ERROR", "error": "pre-fail"}}]]
    )
    pool_c, _ = _make_pool(tmp_path / "c", make_factory(lambda _c, _k: proc_c))
    with pytest.raises(AgyProviderError, match="pre-fail"):
        async for _ in pool_c.stream_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="sc",
            prompt="hi",
        ):
            pass


async def test_ask_denial_dual_channel_skips_empty_retry_and_enforces_empty_budgets(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    # 1. Dual-channel Ask denial on stdout ONLY (stderr has not arrived yet) -> stdin == 1, no retry
    proc_ask = FakeAgyProcess(
        scripted_turns=[
            [
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "state": "ERROR",
                        "tool_name": "read_url",
                        "tool_info": {
                            "error": {
                                "message": "user denied permission for read_url(https://x.com)"
                            }
                        },
                    },
                },
                {"event": "result", "result": {"status": "SUCCESS", "response": ""}},
            ]
        ]
    )
    pool_ask, _ = _make_pool(tmp_path / "ask", make_factory(lambda _c, _k: proc_ask))
    with pytest.raises(AgyProviderError, match="user denied permission for"):
        await pool_ask.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-ask",
            prompt="fetch url",
        )
    assert len(proc_ask.stdin_lines) == 1
    assert proc_ask.terminated or proc_ask.killed

    # 2. True empty reply on warm session with empty_reply_retry=True -> stdin == 2
    proc_empty_warm = FakeAgyProcess(
        scripted_turns=[
            _success_events("", explicit_response=""),
            _success_events("", explicit_response=""),
        ]
    )
    pool_ew, _ = _make_pool(tmp_path / "ew", make_factory(lambda _c, _k: proc_empty_warm))
    with pytest.raises(AgyProviderError, match="未返回有效文本"):
        await pool_ew.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-ew",
            prompt="hi",
        )
    assert len(proc_empty_warm.stdin_lines) == 2
    assert proc_empty_warm.terminated or proc_empty_warm.killed

    # 3. Warm session retry succeeds on 2nd stdin
    proc_retry_ok = FakeAgyProcess(
        scripted_turns=[
            _success_events("", explicit_response=""),
            _success_events("recovered reply"),
        ]
    )
    pool_rok, _ = _make_pool(tmp_path / "rok", make_factory(lambda _c, _k: proc_retry_ok))
    r_ok = await pool_rok.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-rok",
        prompt="hi",
    )
    assert r_ok.completion_text == "recovered reply"
    assert len(proc_retry_ok.stdin_lines) == 2
    await pool_rok.close_all()

    # 4. request_max_retries=1 or empty_reply_retry=False or stateless -> stdin == 1
    proc_r1 = FakeAgyProcess(scripted_turns=[_success_events("", explicit_response="")])
    pool_r1, _ = _make_pool(tmp_path / "r1", make_factory(lambda _c, _k: proc_r1))
    with pytest.raises(AgyProviderError):
        await pool_r1.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-r1",
            prompt="hi",
            request_max_retries=1,
        )
    assert len(proc_r1.stdin_lines) == 1

    proc_noretry = FakeAgyProcess(scripted_turns=[_success_events("", explicit_response="")])
    pool_nr, _ = _make_pool(
        tmp_path / "nr",
        make_factory(lambda _c, _k: proc_noretry),
        runtime_overrides={"empty_reply_retry": False},
    )
    with pytest.raises(AgyProviderError):
        await pool_nr.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-nr",
            prompt="hi",
        )
    assert len(proc_noretry.stdin_lines) == 1

    proc_stateless = FakeAgyProcess(scripted_turns=[_success_events("", explicit_response="")])
    pool_sl, _ = _make_pool(tmp_path / "sl", make_factory(lambda _c, _k: proc_stateless))
    with pytest.raises(AgyProviderError):
        await pool_sl.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id=None,
            prompt="hi",
        )
    assert len(proc_stateless.stdin_lines) == 1


async def test_circuit_breaker_trips_fails_fast_with_zero_stdin_and_recovers(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    now = [1000.0]
    make_factory, spawned = fake_process_factory

    def builder(_cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        if len(spawned) == 0:
            return FakeAgyProcess(
                scripted_turns=[
                    [
                        {
                            "event": "result",
                            "result": {"status": "ERROR", "error": "429 quota exceeded"},
                        }
                    ]
                ]
            )
        return FakeAgyProcess(scripted_turns=[_success_events("back online")])

    pool, _ = _make_pool(
        tmp_path,
        make_factory(builder),
        runtime_overrides={"rate_limit_cooldown_seconds": 60},
        clock_fn=lambda: now[0],
    )

    with pytest.raises(AgyProviderError, match="429"):
        await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s1",
            prompt="hi",
        )
    assert len(spawned) == 1

    # While open, fails fast WITHOUT spawning (stdin == 0)
    with pytest.raises(AgyProviderError, match="熔断"):
        await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s1",
            prompt="hi",
        )
    assert len(spawned) == 1

    # Advance clock past cooldown -> recovers
    now[0] = 1061.0
    res = await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s1",
        prompt="hi",
    )
    assert res.completion_text == "back online"
    assert len(spawned) == 2

    # Admin reset("cb") clears breaker immediately, reset("all") closes warm processes too
    from agy_provider.protocol import CliErrorKind

    pool.circuit_breaker.trip(
        CliErrorKind.FATAL_AUTH,
        "403 suspended",
        rate_limit_cooldown_seconds=60,
        fatal_error_pause_seconds=600,
    )
    assert pool.get_status()["circuit_breaker"]["open"] is True
    await pool.reset("cb")
    assert pool.get_status()["circuit_breaker"]["open"] is False
    assert pool.get_status()["warm_count"] == 1
    await pool.reset("all")
    assert pool.get_status()["warm_count"] == 0


async def test_same_session_concurrency_serializes_without_killing_inflight(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    def builder(_cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        def on_stdin(proc: FakeAgyProcess, line: str) -> None:
            turn_num = len(proc.stdin_lines)
            if turn_num == 1:

                async def _delayed() -> None:
                    await asyncio.sleep(0.08)
                    for ev in _success_events("reply-1", cid="cid-conc", num_turns=1):
                        proc.emit_stdout_event(ev)

                asyncio.create_task(_delayed())
            else:
                for ev in _success_events("reply-2", cid="cid-conc", num_turns=2):
                    proc.emit_stdout_event(ev)

        return FakeAgyProcess(pid=2222, on_stdin_line=on_stdin)

    pool, _ = _make_pool(tmp_path, make_factory(builder))

    t1 = asyncio.create_task(
        pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "model": "m"},
            session_id="same-sess",
            prompt="q1",
        )
    )
    await asyncio.sleep(0.01)  # Ensure t1 is in-flight before t2 arrives
    t2 = asyncio.create_task(
        pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "model": "m"},
            session_id="same-sess",
            contexts=[
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "reply-1"},
                {"role": "user", "content": "q2"},
            ],
        )
    )

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.completion_text == "reply-1"
    assert r2.completion_text == "reply-2"
    assert len(spawned) == 1
    assert len(spawned[0][2].stdin_lines) == 2
    await pool.close_all()


async def test_task_cancel_mid_stream_and_progressive_text_full_and_empty_model_effort_retry(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    # 1. Task.cancel() mid-stream shields teardown and discards warm session
    def on_stdin_hang(proc: FakeAgyProcess, _line: str) -> None:
        proc.emit_stdout_event({"event": "init", "conversation_id": "cid-cancel"})
        proc.emit_stdout_event({"event": "assistant", "delta": "chunk-1"})

    pool_cancel, _ = _make_pool(
        tmp_path / "cancel",
        make_factory(lambda _c, _k: FakeAgyProcess(on_stdin_line=on_stdin_hang)),
    )

    got_chunk = asyncio.Event()

    async def consume() -> None:
        async for item in pool_cancel.stream_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-cancel",
            prompt="hi",
        ):
            if item.is_chunk:
                got_chunk.set()

    consumer_task = asyncio.create_task(consume())
    await got_chunk.wait()
    consumer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer_task

    assert spawned[0][2].terminated or spawned[0][2].killed
    assert pool_cancel.get_status()["warm_count"] == 0

    # 2. Progressive TEXT_FULL snapshots emit incremental slices only
    proc_full = FakeAgyProcess(
        scripted_turns=[
            [
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text": "Hel"},
                },
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text": "Hello world!"},
                },
                {
                    "event": "result",
                    "result": {"status": "SUCCESS", "response": ""},
                },
            ]
        ]
    )
    pool_full, _ = _make_pool(tmp_path / "full", make_factory(lambda _c, _k: proc_full))
    items = [
        item
        async for item in pool_full.stream_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-full",
            prompt="hi",
        )
    ]
    assert [x.completion_text for x in items if x.is_chunk] == ["Hel", "lo world!"]
    assert items[-1].is_chunk is False
    assert items[-1].completion_text == "Hello world!"
    await pool_full.close_all()

    # 3. Empty model + global default_effort retries once WITHOUT --effort (no infinite loop)
    spawned_empty_before = len(spawned)

    def builder_empty_effort(cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        if "--effort" in cmd:
            return FakeAgyProcess(
                scripted_turns=[
                    [
                        {
                            "event": "result",
                            "result": {
                                "status": "ERROR",
                                "error": "--effort is not supported for model default",
                            },
                        }
                    ]
                ]
            )
        return FakeAgyProcess(scripted_turns=[_success_events("empty-model-ok")])

    pool_empty, _ = _make_pool(
        tmp_path / "empty_effort",
        make_factory(builder_empty_effort),
        runtime_overrides={"default_effort": "medium"},
    )
    res_empty = await pool_empty.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": ""},
        session_id="s-empty",
        prompt="hi",
    )
    assert res_empty.completion_text == "empty-model-ok"
    new_spawns = spawned[spawned_empty_before:]
    assert len(new_spawns) == 2
    assert "--effort" in new_spawns[0][0]
    assert "--effort" not in new_spawns[1][0]

    # Second session with empty model uses cached sentinel -> only 1 spawn, no --effort!
    spawned_before_second = len(spawned)
    res_empty_2 = await pool_empty.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "model": ""},
        session_id="s-empty-2",
        prompt="hi again",
    )
    assert res_empty_2.completion_text == "empty-model-ok"
    assert len(spawned) - spawned_before_second == 1
    assert "--effort" not in spawned[-1][0]
    await pool_empty.close_all()


async def test_stderr_only_fast_exit_broken_pipe_and_session_lock_pruning(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    class _FastExitStderrProc:
        """Simulates real agy.exe: delayed stderr, empty stdout, and BrokenPipeError on drain."""

        def __init__(self, *, broken_pipe: bool) -> None:
            self.pid = 77001
            self.returncode: int | None = None
            self._broken_pipe = broken_pipe
            self.terminated = False
            self.killed = False
            self.stdout = self._EmptyStdout()
            self.stderr = self._DelayedStderr()
            self.stdin = self._PipeStdin(self)

        class _EmptyStdout:
            async def readline(self) -> bytes:
                return b""

        class _DelayedStderr:
            def __init__(self) -> None:
                self._sent = False

            async def readline(self) -> bytes:
                if self._sent:
                    return b""
                self._sent = True
                await asyncio.sleep(0.03)
                return b"Error: --effort is not supported for model default-m\n"

        class _PipeStdin:
            def __init__(self, owner: Any) -> None:
                self._owner = owner
                self.closed = False

            def is_closing(self) -> bool:
                return self.closed

            def write(self, _data: bytes) -> None:
                pass

            async def drain(self) -> None:
                if self._owner._broken_pipe:
                    self._owner.returncode = 2
                    raise BrokenPipeError("broken pipe on large prompt")

            def close(self) -> None:
                self.closed = True

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 2

        def kill(self) -> None:
            self.killed = True
            self.returncode = 2

        async def wait(self) -> int:
            self.returncode = 2
            return 2

    # 1. EOF-only and BrokenPipeError cold-start exits drain stderr & fall back without --effort
    for idx, broken_pipe in enumerate((False, True)):

        def _builder(cmd: list[str], _kwargs: dict[str, Any], bp: bool = broken_pipe) -> Any:
            if "--effort" in cmd:
                return _FastExitStderrProc(broken_pipe=bp)
            return FakeAgyProcess(scripted_turns=[_success_events(f"recovered-{bp}")])

        pool, _ = _make_pool(
            tmp_path / f"fast_exit_{idx}",
            make_factory(_builder),
            runtime_overrides={"default_effort": "high"},
        )
        res = await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "model": f"model-no-effort-{idx}"},
            session_id=f"s-fast-{idx}",
            prompt="hello " * 100,
        )
        assert res.completion_text == f"recovered-{broken_pipe}"
        await pool.close_all()

    # 2. Failed session must prune _session_locks (zero permanent lock leak)
    fail_proc = FakeAgyProcess(
        scripted_turns=[[{"event": "result", "result": {"status": "ERROR", "error": "boom"}}]]
    )
    pool_leak, _ = _make_pool(tmp_path / "lock_leak", make_factory(lambda _c, _k: fail_proc))
    with pytest.raises(AgyProviderError, match="boom"):
        await pool_leak.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-ephemeral-fail",
            prompt="hi",
        )
    assert ("p1", "s-ephemeral-fail") not in pool_leak._warm_pool
    assert ("p1", "s-ephemeral-fail") not in pool_leak._session_locks
    assert ("p1", "s-ephemeral-fail") not in pool_leak._session_lock_refs
    await pool_leak.close_all()


async def test_discard_warm_session_closes_orphaned_expected_handle_and_multistep_text_full(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, _ = fake_process_factory

    # 1. _discard_warm_session still closes expected handle even if _warm_pool was already cleared
    orphan_proc = FakeAgyProcess(scripted_turns=[_success_events("ok")])
    pool_orphan, _ = _make_pool(tmp_path / "orphan", make_factory(lambda _c, _k: orphan_proc))
    await pool_orphan.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-orphan",
        prompt="hi",
    )
    handle = pool_orphan._warm_pool.pop(("p1", "s-orphan"))
    assert not orphan_proc.terminated and not orphan_proc.killed
    await pool_orphan._discard_warm_session(("p1", "s-orphan"), expected=handle, force=True)
    assert handle.closed is True
    assert orphan_proc.terminated or orphan_proc.killed
    assert handle.stderr_task is None or handle.stderr_task.done()

    # 2. Multi-step TEXT_FULL separated by a tool step must NOT swallow step 3 chunks
    proc_multi = FakeAgyProcess(
        scripted_turns=[
            [
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "step_type": "response",
                        "text": "Let me check ",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "step_type": "response",
                        "text": "Let me check that.",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 2,
                        "step_type": "mcp_tool",
                        "tool_name": "query_meme",
                        "state": "DONE",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "step_type": "response",
                        "text": "Found ",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "step_type": "response",
                        "text": "Found it!",
                    },
                },
                {"event": "result", "result": {"status": "SUCCESS", "response": ""}},
            ]
        ]
    )
    pool_multi, _ = _make_pool(tmp_path / "multi_step", make_factory(lambda _c, _k: proc_multi))
    items = [
        item
        async for item in pool_multi.stream_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-multi",
            prompt="check meme",
        )
    ]
    chunks = [x.completion_text for x in items if x.is_chunk]
    assert chunks == ["Let me check ", "that.", "Found ", "it!"]
    assert items[-1].is_chunk is False
    assert items[-1].completion_text == "Let me check that.Found it!"
    await pool_multi.close_all()


async def test_per_session_media_isolation_in_settings_add_dir_and_env(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory
    pool, _ = _make_pool(
        tmp_path / "media_iso",
        make_factory(lambda _c, _k: FakeAgyProcess(scripted_turns=[_success_events("ok")])),
    )

    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="group_1",
        conversation_id="conv_a",
        prompt="hi from group 1",
    )
    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="private_2",
        conversation_id="conv_b",
        prompt="hi from private 2",
    )
    assert len(spawned) == 2

    cmd_a, kwargs_a, _ = spawned[0]
    cmd_b, kwargs_b, _ = spawned[1]
    dir_a = Path(cmd_a[cmd_a.index("--add-dir") + 1]).resolve()
    dir_b = Path(cmd_b[cmd_b.index("--add-dir") + 1]).resolve()
    assert dir_a != dir_b
    assert Path(kwargs_a["env"]["AGY_MEDIA_SESSION_DIR"]).resolve() == dir_a
    assert Path(kwargs_b["env"]["AGY_MEDIA_SESSION_DIR"]).resolve() == dir_b

    settings_a = json.loads(Path(cmd_a[cmd_a.index("--settings") + 1]).read_text(encoding="utf-8"))
    settings_b = json.loads(Path(cmd_b[cmd_b.index("--settings") + 1]).read_text(encoding="utf-8"))
    assert f"read_file({dir_a.as_posix()})" in settings_a["permissions"]["allow"]
    assert f"read_file({dir_b.as_posix()})" not in settings_a["permissions"]["allow"]
    assert f"read_file({dir_b.as_posix()})" in settings_b["permissions"]["allow"]
    assert f"read_file({dir_a.as_posix()})" not in settings_b["permissions"]["allow"]
    # Shared workspace .media_cache is explicitly denied
    ws_media = (Path(kwargs_a["cwd"]) / ".media_cache").resolve().as_posix()
    assert f"read_file({ws_media})" in settings_a["permissions"]["deny"]

    # Stateless turn creates ephemeral dir and removes it on completion
    await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="temp_s",
        prompt="stateless",
        persist=False,
    )
    cmd_s, _, _ = spawned[2]
    ephemeral_dir = Path(cmd_s[cmd_s.index("--add-dir") + 1])
    assert ephemeral_dir.name.startswith("e_")
    assert not ephemeral_dir.exists()
    await pool.close_all()


async def test_shutdown_drains_inflight_spawn_queued_and_stateless_with_zero_leaks(
    tmp_path: Path,
) -> None:
    spawn_entered = asyncio.Event()
    release_spawn = asyncio.Event()
    stateless_entered = asyncio.Event()
    created_procs: list[FakeAgyProcess] = []

    async def gated_factory(*cmd: str, **kwargs: Any) -> FakeAgyProcess:
        add_dir = Path(cmd[cmd.index("--add-dir") + 1])
        if add_dir.name.startswith("e_"):
            proc = FakeAgyProcess(on_stdin_line=lambda _p, _l: None)
            created_procs.append(proc)
            stateless_entered.set()
            return proc
        spawn_entered.set()
        await release_spawn.wait()
        proc = FakeAgyProcess(scripted_turns=[_success_events("late spawn")])
        created_procs.append(proc)
        return proc

    pool, _ = _make_pool(
        tmp_path / "shutdown_drain",
        gated_factory,
        runtime_overrides={"max_concurrent_requests": 4},
    )

    t_spawning = asyncio.create_task(
        pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-slow-spawn",
            prompt="spawn",
        )
    )
    await asyncio.wait_for(spawn_entered.wait(), timeout=2.0)

    t_queued = asyncio.create_task(
        pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-slow-spawn",
            prompt="queued behind spawn",
        )
    )
    t_stateless = asyncio.create_task(
        pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id=None,
            prompt="stateless inflight",
            persist=False,
        )
    )
    await asyncio.wait_for(stateless_entered.wait(), timeout=2.0)

    # Terminate pool BEFORE releasing the stalled spawn
    await pool.close_all(shutdown=True)
    release_spawn.set()

    for task in (t_spawning, t_queued, t_stateless):
        with pytest.raises(AgyProviderError):
            await asyncio.wait_for(task, timeout=2.0)

    # Zero warm handles, zero active handles, and every spawned process terminated/killed
    assert len(pool._warm_pool) == 0
    assert len(pool._active_handles) == 0
    assert len(created_procs) == 2
    assert all(p.terminated or p.killed for p in created_procs)

    # New turns rejected immediately after shutdown
    with pytest.raises(AgyProviderError, match="已关闭"):
        await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-after",
            prompt="nope",
        )


async def test_stdin_drain_respects_timeout_and_releases_slots(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, _ = fake_process_factory

    class _HangingStdinProc:
        def __init__(self) -> None:
            self.pid = 88001
            self.returncode: int | None = None
            self.terminated = False
            self.killed = False
            self.stdin = self._HangStdin()
            self.stdout = self._IdlePipe()
            self.stderr = self._IdlePipe()

        class _HangStdin:
            closed = False

            def is_closing(self) -> bool:
                return self.closed

            def write(self, _data: bytes) -> None:
                pass

            async def drain(self) -> None:
                await asyncio.Event().wait()  # hangs forever

            def close(self) -> None:
                self.closed = True

        class _IdlePipe:
            async def readline(self) -> bytes:
                await asyncio.sleep(10)
                return b""

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            self.returncode = self.returncode if self.returncode is not None else -9
            return self.returncode

    call_idx = 0

    def _builder(_cmd: list[str], _kwargs: dict[str, Any]) -> Any:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return _HangingStdinProc()
        return FakeAgyProcess(scripted_turns=[_success_events("slot-recovered")])

    pool, _ = _make_pool(
        tmp_path / "stdin_hang",
        make_factory(_builder),
        runtime_overrides={"max_concurrent_requests": 1},
    )

    t0 = asyncio.get_running_loop().time()
    with pytest.raises(AgyProviderError, match="超时"):
        await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "timeout": 0.04},
            session_id="s-hang",
            prompt="big write",
        )
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 0.5

    # Both session lock and concurrency slot were released -> next turn succeeds immediately
    ok = await asyncio.wait_for(
        pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1", "timeout": 2.0},
            session_id="s-hang",
            prompt="follow up",
        ),
        timeout=1.0,
    )
    assert ok.completion_text == "slot-recovered"
    await pool.close_all()


async def test_concurrent_cold_starts_respect_max_warm_processes_and_ttl_reaps_same_and_idle(
    tmp_path: Path,
) -> None:
    # 1. Concurrent cold starts with max_warm_processes=1 never exceed pool capacity
    barrier_count = 0
    both_spawning = asyncio.Event()
    procs_cap: list[FakeAgyProcess] = []

    async def barrier_factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        nonlocal barrier_count
        barrier_count += 1
        my_id = barrier_count
        if barrier_count >= 2:
            both_spawning.set()
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(both_spawning.wait(), timeout=0.5)
        proc = FakeAgyProcess(scripted_turns=[_success_events(f"cap-{my_id}")])
        procs_cap.append(proc)
        return proc

    pool_cap, _ = _make_pool(
        tmp_path / "cap",
        barrier_factory,
        runtime_overrides={"max_warm_processes": 1, "max_concurrent_requests": 2},
    )
    r1, r2 = await asyncio.gather(
        pool_cap.run_turn(
            provider_id="p1", provider_config={"id": "p1"}, session_id="sA", prompt="a"
        ),
        pool_cap.run_turn(
            provider_id="p1", provider_config={"id": "p1"}, session_id="sB", prompt="b"
        ),
    )
    assert {r1.completion_text, r2.completion_text} == {"cap-1", "cap-2"}
    assert len(pool_cap._warm_pool) == 1
    assert sum(1 for p in procs_cap if p.terminated or p.killed) == 1
    await pool_cap.close_all()

    # 2. Idle TTL expires SAME session on reuse AND background reaper reaps with no new requests
    now = [100.0]
    ttl_procs: list[FakeAgyProcess] = []

    async def ttl_factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        proc = FakeAgyProcess(
            scripted_turns=[_success_events("t1"), _success_events("t2")],
            pid=91000 + len(ttl_procs),
        )
        ttl_procs.append(proc)
        return proc

    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping(
            {
                "executable": "agy",
                "workspace_dir": str(tmp_path / "ttl_ws"),
                "idle_ttl_seconds": 10,
                "max_warm_processes": 4,
            }
        )
    )
    pool_ttl = AgyProcessPool(
        store,
        data_dir=tmp_path / "ttl_data",
        process_factory=ttl_factory,
        clock=lambda: now[0],
        temp_dir=tmp_path / "ttl_temp",
        graceful_close_timeout=0.05,
        idle_reap_poll_max_seconds=0.03,
    )

    await pool_ttl.run_turn(
        provider_id="p1", provider_config={"id": "p1"}, session_id="s-same", prompt="hi1"
    )
    assert len(ttl_procs) == 1
    first_pid = pool_ttl._warm_pool[("p1", "s-same")].proc.pid

    # Advance 1000s (> 10s TTL) and continue SAME session -> must cold-rebuild with new PID
    now[0] += 1000.0
    await pool_ttl.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-same",
        contexts=[
            {"role": "user", "content": "hi1"},
            {"role": "assistant", "content": "t1"},
        ],
        prompt="hi2",
    )
    assert len(ttl_procs) == 2
    assert ttl_procs[0].stdin.closed or ttl_procs[0].terminated or ttl_procs[0].killed
    assert pool_ttl._warm_pool[("p1", "s-same")].proc.pid != first_pid

    # Advance 20s with ZERO new requests -> background reaper automatically closes idle process
    now[0] += 20.0
    for _ in range(40):
        if len(pool_ttl._warm_pool) == 0:
            break
        await asyncio.sleep(0.02)
    assert len(pool_ttl._warm_pool) == 0
    assert ttl_procs[1].stdin.closed or ttl_procs[1].terminated or ttl_procs[1].killed
    await pool_ttl.close_all(shutdown=True)


async def test_reset_overlapping_terminate_keeps_pool_permanently_closed(
    tmp_path: Path,
) -> None:
    """Concurrent /agy reset all + terminate() must never reopen a terminated pool."""
    reset_in_sweep = asyncio.Event()
    release_reset_sweep = asyncio.Event()
    procs: list[FakeAgyProcess] = []

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        proc = FakeAgyProcess(scripted_turns=[_success_events("ok")])
        procs.append(proc)
        return proc

    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping(
            {"executable": "agy", "workspace_dir": str(tmp_path / "ws")}
        )
    )
    pool = AgyProcessPool(
        store,
        data_dir=tmp_path / "data",
        process_factory=factory,
        temp_dir=tmp_path / "temp",
        graceful_close_timeout=0.05,
    )

    await pool.run_turn(provider_id="p1", provider_config={"id": "p1"}, session_id="s1", prompt="a")
    assert len(pool._warm_pool) == 1

    orig_close_handle = pool._close_handle
    first_close = True

    async def paused_close_handle(sp: Any, *, force: bool = False) -> None:
        nonlocal first_close
        if first_close:
            first_close = False
            reset_in_sweep.set()
            await release_reset_sweep.wait()
        await orig_close_handle(sp, force=force)

    pool._close_handle = paused_close_handle  # type: ignore[method-assign]

    reset_task = asyncio.create_task(pool.reset("all"))
    await asyncio.wait_for(reset_in_sweep.wait(), timeout=1.0)

    terminate_task = asyncio.create_task(pool.close_all(shutdown=True))
    await asyncio.sleep(0.02)
    release_reset_sweep.set()

    await asyncio.gather(reset_task, terminate_task)

    assert pool._terminated is True
    assert pool._closing is True
    assert len(pool._warm_pool) == 0

    with pytest.raises(AgyProviderError, match="已关闭"):
        await pool.run_turn(
            provider_id="p1", provider_config={"id": "p1"}, session_id="s2", prompt="after"
        )
    assert len(pool._warm_pool) == 0
    assert len(procs) == 1

    # Even a subsequent reset() after terminate() must keep the pool closed.
    await pool.reset("all")
    with pytest.raises(AgyProviderError, match="已关闭"):
        await pool.run_turn(
            provider_id="p1", provider_config={"id": "p1"}, session_id="s3", prompt="after2"
        )
    assert len(pool._warm_pool) == 0


async def test_stateless_calls_cleanup_ephemeral_settings_and_media_on_success_error_and_cancel(
    tmp_path: Path,
) -> None:
    """Stateless calls must delete their ephemeral settings JSON and media dir across all exits."""
    turn_started = asyncio.Event()
    mode = ["ok"]

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        if mode[0] == "ok":
            return FakeAgyProcess(scripted_turns=[_success_events("caption-ok")])
        if mode[0] == "error":
            return FakeAgyProcess(
                scripted_turns=[
                    [{"event": "result", "result": {"status": "ERROR", "error": "boom"}}]
                ]
            )

        def on_stdin(_proc: FakeAgyProcess, _line: str) -> None:
            turn_started.set()

        return FakeAgyProcess(on_stdin_line=on_stdin)

    pool, _ = _make_pool(tmp_path, factory)
    settings_dir = pool._data_dir / "settings"
    media_sessions_dir = pool._data_dir / "media_sessions"

    # 1. Three consecutive text-only stateless calls leave zero settings JSON files
    for idx in range(3):
        resp = await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id=None if idx < 2 else "cap-session",
            persist=False,
            prompt=f"stateless-{idx}",
        )
        assert resp.completion_text == "caption-ok"
    assert list(settings_dir.glob("*.json")) == []
    assert list(media_sessions_dir.glob("e_*")) == []

    # 2. Failed stateless call cleans up ephemeral settings JSON and media dir
    mode[0] = "error"
    with pytest.raises(AgyProviderError, match="boom"):
        await pool.run_turn(
            provider_id="p1", provider_config={"id": "p1"}, session_id=None, prompt="fail"
        )
    assert list(settings_dir.glob("*.json")) == []
    assert list(media_sessions_dir.glob("e_*")) == []

    # 3. Cancelled stateless call cleans up ephemeral settings JSON and media dir
    mode[0] = "hang"
    cancel_task = asyncio.create_task(
        pool.run_turn(
            provider_id="p1", provider_config={"id": "p1"}, session_id=None, prompt="cancel-me"
        )
    )
    await asyncio.wait_for(turn_started.wait(), timeout=1.0)
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task
    assert list(settings_dir.glob("*.json")) == []
    assert list(media_sessions_dir.glob("e_*")) == []

    # 3b. Cancelled while _prepare_security_setup worker thread is in-flight still cleans up
    import threading

    setup_entered = threading.Event()
    release_setup = threading.Event()
    orig_prepare = pool._prepare_security_setup

    def blocking_prepare(
        runtime_cfg: PluginRuntimeConfig,
        *,
        enable_url_read: bool,
        media_scope: str,
        **extra_kwargs: Any,
    ):
        setup_entered.set()
        release_setup.wait(timeout=2.0)
        return orig_prepare(
            runtime_cfg,
            enable_url_read=enable_url_read,
            media_scope=media_scope,
            **extra_kwargs,
        )

    pool._prepare_security_setup = blocking_prepare  # type: ignore[method-assign]
    try:
        setup_cancel_task = asyncio.create_task(
            pool.run_turn(
                provider_id="p1",
                provider_config={"id": "p1"},
                session_id=None,
                prompt="cancel-in-setup",
            )
        )
        for _ in range(100):
            if setup_entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert setup_entered.is_set()
        setup_cancel_task.cancel()
        await asyncio.sleep(0.02)
        release_setup.set()
        with pytest.raises(asyncio.CancelledError):
            await setup_cancel_task
    finally:
        release_setup.set()
        pool._prepare_security_setup = orig_prepare  # type: ignore[method-assign]
    assert list(settings_dir.glob("*.json")) == []
    assert list(media_sessions_dir.glob("e_*")) == []

    # 4. Persistent session still retains its deterministic settings file while warm
    mode[0] = "ok"
    await pool.run_turn(
        provider_id="p1", provider_config={"id": "p1"}, session_id="persist-1", prompt="hi"
    )
    assert len(list(settings_dir.glob("*.json"))) == 1
    await pool.close_all(shutdown=True)


async def test_cancel_between_spawn_and_pool_lock_closes_handle_and_releases_pending_slot(
    tmp_path: Path,
) -> None:
    """Cancelling after _spawn_session while waiting on _pool_lock must not leak proc or slot."""
    spawn_done = asyncio.Event()
    spawned_procs: list[FakeAgyProcess] = []

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        proc = FakeAgyProcess(scripted_turns=[_success_events("never-used")])
        spawned_procs.append(proc)
        spawn_done.set()
        return proc

    pool, _ = _make_pool(
        tmp_path,
        factory,
        runtime_overrides={"max_warm_processes": 1},
    )

    # First reserve happens inside _acquire_or_spawn_handle; hold _pool_lock right after spawn
    orig_spawn = pool._spawn_session
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    holder_task: asyncio.Task[None] | None = None

    async def _hold_pool_lock() -> None:
        async with pool._pool_lock:
            lock_held.set()
            await release_lock.wait()

    async def intercepted_spawn(**kwargs: Any) -> Any:
        nonlocal holder_task
        sp = await orig_spawn(**kwargs)
        holder_task = asyncio.create_task(_hold_pool_lock())
        await lock_held.wait()
        return sp

    pool._spawn_session = intercepted_spawn  # type: ignore[method-assign]

    turn_task = asyncio.create_task(
        pool.run_turn(
            provider_id="p1", provider_config={"id": "p1"}, session_id="s-leak", prompt="hi"
        )
    )
    await asyncio.wait_for(spawn_done.wait(), timeout=1.0)
    await asyncio.wait_for(lock_held.wait(), timeout=1.0)
    await asyncio.sleep(0.02)

    turn_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn_task

    release_lock.set()
    if holder_task is not None:
        await holder_task

    assert len(spawned_procs) == 1
    assert spawned_procs[0].terminated or spawned_procs[0].killed
    assert pool._pending_warm_spawns == 0
    assert pool._active_handles == {}
    assert len(pool._warm_pool) == 0
    await pool.close_all(shutdown=True)


async def test_warm_session_settings_files_are_pruned_while_active_sessions_preserved(
    tmp_path: Path,
) -> None:
    """Warm session settings_*.json count stays bounded while active warm handles stay intact."""

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        return FakeAgyProcess(scripted_turns=[_success_events("ok")])

    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping(
            {
                "executable": "agy",
                "workspace_dir": str(tmp_path / "ws"),
                "max_warm_processes": 1,
            }
        )
    )
    pool = AgyProcessPool(
        store,
        data_dir=tmp_path / "data",
        process_factory=factory,
        temp_dir=tmp_path / "temp",
        graceful_close_timeout=0.05,
        settings_max_files=2,
        settings_max_age_seconds=3600.0,
    )

    for idx in range(4):
        await pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id=f"sess-{idx}",
            prompt=f"msg-{idx}",
        )

    settings_dir = pool._data_dir / "settings"
    remaining = list(settings_dir.glob("settings_*.json"))
    assert len(remaining) <= 2
    active_handle = pool._warm_pool[("p1", "sess-3")]
    assert active_handle.settings_path is not None
    assert active_handle.settings_path.is_file()
    await pool.close_all(shutdown=True)


async def test_pre_tool_progress_pushes_immediately_dedups_final_and_keeps_warm_hit(
    tmp_path: Path,
) -> None:
    """Pre-tool text is pushed immediately on TOOL_CALL, stripped from final, and warm-cached."""
    pushed: list[str] = []
    progress_pushed = asyncio.Event()
    release_tool_result = asyncio.Event()
    procs: list[FakeAgyProcess] = []

    async def on_progress(text: str) -> bool:
        pushed.append(text)
        progress_pushed.set()
        return True

    def on_stdin(proc: FakeAgyProcess, line: str) -> None:
        if "turn1" in line:
            proc.stdout.feed_json({"event": "init", "conversation_id": "cid-prog"})
            proc.stdout.feed_json(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "step_type": "planner_response",
                        "response": "我先查询示例词条。",
                    },
                }
            )
            proc.stdout.feed_json(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 2,
                        "step_type": "mcp_tool",
                        "tool_name": "query_meme",
                        "state": "RUNNING",
                    },
                }
            )

            async def _finish_after_tool() -> None:
                await release_tool_result.wait()
                proc.stdout.feed_json(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_index": 3,
                            "step_type": "planner_response",
                            "response": "查询完成，示例词条有一条匹配结果。",
                        },
                    }
                )
                proc.stdout.feed_json(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "conversation_id": "cid-prog",
                            "response": "我先查询示例词条。\n查询完成，示例词条有一条匹配结果。",
                            "num_turns": 1,
                        },
                    }
                )

            asyncio.get_running_loop().create_task(_finish_after_tool())
        else:
            proc.stdout.feed_json(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "conversation_id": "cid-prog",
                        "response": "turn2-warm-ok",
                        "num_turns": 2,
                    },
                }
            )

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        proc = FakeAgyProcess(on_stdin_line=on_stdin, pid=95000 + len(procs))
        procs.append(proc)
        return proc

    pool, _ = _make_pool(tmp_path, factory)

    turn1_task = asyncio.create_task(
        pool.run_turn(
            provider_id="p1",
            provider_config={"id": "p1"},
            session_id="s-prog",
            prompt="turn1",
            on_progress_text=on_progress,
        )
    )
    # Must push pre-tool text BEFORE tool result is released!
    await asyncio.wait_for(progress_pushed.wait(), timeout=1.0)
    assert pushed == ["我先查询示例词条。"]
    assert not turn1_task.done()

    release_tool_result.set()
    resp1 = await turn1_task
    assert resp1.completion_text == "查询完成，示例词条有一条匹配结果。"

    # Turn 2 with AstrBot history containing resp1.completion_text MUST hit the same warm PID!
    resp2 = await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-prog",
        contexts=[
            {"role": "user", "content": "turn1"},
            {"role": "assistant", "content": resp1.completion_text},
        ],
        prompt="turn2",
    )
    assert resp2.completion_text == "turn2-warm-ok"
    assert len(procs) == 1

    # When on_progress_text fails (returns False), full text is preserved in final response
    async def fail_progress(_text: str) -> bool:
        return False

    progress_pushed.clear()
    release_tool_result.set()
    resp_fallback = await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-fallback",
        prompt="turn1",
        on_progress_text=fail_progress,
    )
    assert "我先查询示例词条。" in (resp_fallback.completion_text or "")
    assert "查询完成，示例词条有一条匹配结果。" in (resp_fallback.completion_text or "")

    # Unsent/short step ("好") must NOT glue onto the next step across a tool call
    multi_pushed: list[str] = []

    async def min_len_progress(text: str) -> bool:
        if len(text.strip()) < 2:
            return False
        multi_pushed.append(text.strip())
        return True

    def on_stdin_multi(proc: FakeAgyProcess, _line: str) -> None:
        proc.stdout.feed_json(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "planner_response",
                    "response": "好",
                },
            }
        )
        proc.stdout.feed_json(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool_call",
                    "tool_name": "read_file",
                    "state": "RUNNING",
                },
            }
        )
        proc.stdout.feed_json(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 3,
                    "step_type": "planner_response",
                    "response": "我再去搜一下。",
                },
            }
        )
        proc.stdout.feed_json(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 4,
                    "step_type": "tool_call",
                    "tool_name": "query_meme",
                    "state": "RUNNING",
                },
            }
        )
        proc.stdout.feed_json(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "好\n我再去搜一下。\n最终答案在此。",
                    "num_turns": 1,
                },
            }
        )

    async def multi_factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        return FakeAgyProcess(on_stdin_line=on_stdin_multi)

    pool_multi, _ = _make_pool(tmp_path / "multi", multi_factory)
    resp_multi = await pool_multi.run_turn(
        provider_id="p1",
        provider_config={"id": "p1"},
        session_id="s-multi",
        prompt="go",
        on_progress_text=min_len_progress,
    )
    assert multi_pushed == ["我再去搜一下。"]
    assert "我再去搜一下。" not in (resp_multi.completion_text or "")
    assert "最终答案在此。" in (resp_multi.completion_text or "")
    await pool_multi.close_all(shutdown=True)
    await pool.close_all(shutdown=True)


async def test_pre_tool_progress_send_timeout_preserves_final_answer(tmp_path: Path) -> None:
    """A stalled on_progress_text callback must time out early without losing the final reply."""

    def on_stdin(proc: FakeAgyProcess, _line: str) -> None:
        proc.stdout.feed_json({"event": "init", "init": {"conversation_id": "cid-slow-prog"}})
        proc.stdout.feed_json(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "planner_response",
                    "response": "我先去帮你查一下。",
                },
            }
        )
        proc.stdout.feed_json(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool_call",
                    "tool_name": "read_url_content",
                    "state": "RUNNING",
                },
            }
        )
        proc.stdout.feed_json(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "我先去帮你查一下。\n查到了，最终答案是 42。",
                    "num_turns": 1,
                },
            }
        )

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        return FakeAgyProcess(on_stdin_line=on_stdin)

    pool, _ = _make_pool(tmp_path, factory)
    started_send = asyncio.Event()
    send_cancelled = False

    async def slow_progress(_text: str) -> bool:
        nonlocal send_cancelled
        started_send.set()
        try:
            await asyncio.sleep(5.0)
            return True
        except asyncio.CancelledError:
            send_cancelled = True
            raise

    resp = await pool.run_turn(
        provider_id="p1",
        provider_config={"id": "p1", "timeout": 0.5},
        session_id="s-slow-prog",
        prompt="go",
        on_progress_text=slow_progress,
    )
    assert started_send.is_set()
    assert send_cancelled is True
    # Since send timed out unconfirmed, final reply stays intact and is not lost or stripped
    assert resp.completion_text == "我先去帮你查一下。\n查到了，最终答案是 42。"
    await pool.close_all(shutdown=True)


async def test_kill_process_tree_passes_no_window_flags_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """taskkill on Windows must pass CREATE_NO_WINDOW and hidden STARTUPINFO."""
    import os
    import subprocess

    from agy_provider import cli_exec

    if os.name != "nt":
        pytest.skip("Windows-only console suppression check")

    captured: list[tuple[Any, dict[str, Any]]] = []

    def fake_run(cmd: Any, **kwargs: Any) -> Any:
        captured.append((cmd, kwargs))
        return None

    class _DummyProc:
        pid = 999999
        returncode: int | None = None

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return -9

    monkeypatch.setattr(cli_exec.subprocess, "run", fake_run)
    await cli_exec.kill_process_tree(_DummyProc(), use_taskkill=True)

    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[:4] == ["taskkill", "/T", "/F", "/PID"]
    assert kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW
    si = kwargs.get("startupinfo")
    assert si is not None
    assert si.dwFlags & subprocess.STARTF_USESHOWWINDOW
    assert si.wShowWindow == subprocess.SW_HIDE


async def test_per_model_enabled_mcp_servers_override_and_nomcp_fast_workspace(
    tmp_path: Path,
) -> None:
    """Per-model enabled_mcp_servers overrides global MCP rules and skips workspace MCPs for []."""
    ws = tmp_path / "ws"
    from agy_provider.security import init_workspace

    init_workspace(ws)
    (ws / ".agents" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "memewiki": {"command": "pythonw", "args": ["memewiki_server.py"]},
                    "google_lens": {"command": "pythonw", "args": ["google_lens_server.py"]},
                }
            }
        ),
        encoding="utf-8",
    )

    spawned: list[tuple[tuple[str, ...], dict[str, Any], dict[str, Any]]] = []

    async def factory(*cmd: str, **kwargs: Any) -> FakeAgyProcess:
        settings_idx = cmd.index("--settings") + 1
        settings_data = json.loads(Path(cmd[settings_idx]).read_text(encoding="utf-8"))
        spawned.append((cmd, kwargs, settings_data))
        return FakeAgyProcess(scripted_turns=[_success_events("ok")])

    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=tmp_path / "global_cfg",
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "global_settings.json",
    )
    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping(
            {
                "executable": "agy",
                "workspace_dir": str(ws),
                "enabled_mcp_servers": ["memewiki"],
            }
        )
    )
    pool = AgyProcessPool(
        store,
        data_dir=tmp_path / "data",
        process_factory=factory,
        mcp_discovery_roots=roots,
        temp_dir=tmp_path / "temp",
    )

    # 1. Default provider inherits global ["memewiki"] and runs in primary workspace
    await pool.run_turn(
        provider_id="chat_main",
        provider_config={"id": "chat_main", "model": "gemini-4-hydrogen-high"},
        session_id="s-mcp",
        prompt="hello",
    )
    _, kwargs_main, settings_main = spawned[-1]
    assert Path(kwargs_main["cwd"]).resolve() == ws.resolve()
    assert "mcp(memewiki/*)" in settings_main["permissions"]["allow"]
    assert "mcp(google_lens/*)" in settings_main["permissions"]["deny"]

    # 2. Stateless caption provider sets enabled_mcp_servers=[] -> denies mcp(*) + workspace_nomcp
    await pool.run_turn(
        provider_id="caption_fast",
        provider_config={
            "id": "caption_fast",
            "model": "gemini-3.8-flash",
            "custom_extra_body": {"enabled_mcp_servers": []},
        },
        session_id=None,
        persist=False,
        prompt="describe image",
    )
    _, kwargs_cap, settings_cap = spawned[-1]
    nomcp_cwd = Path(kwargs_cap["cwd"]).resolve()
    assert nomcp_cwd == (tmp_path / "data" / "workspace_nomcp").resolve()
    assert json.loads((nomcp_cwd / ".agents" / "mcp_config.json").read_text(encoding="utf-8")) == {
        "mcpServers": {}
    }
    assert "mcp(*)" in settings_cap["permissions"]["deny"]
    assert not any(r.startswith("mcp(") for r in settings_cap["permissions"]["allow"])

    # 3. Overriding to ["google_lens"] switches allowlist & invalidates warm session on same key
    await pool.run_turn(
        provider_id="chat_main",
        provider_config={
            "id": "chat_main",
            "model": "gemini-4-hydrogen-high",
            "custom_extra_body": {"enabled_mcp_servers": ["google_lens"]},
        },
        session_id="s-mcp",
        prompt="check lens",
    )
    assert len(spawned) == 3
    _, kwargs_lens, settings_lens = spawned[-1]
    assert Path(kwargs_lens["cwd"]).resolve() == ws.resolve()
    assert "mcp(google_lens/*)" in settings_lens["permissions"]["allow"]
    assert "mcp(memewiki/*)" in settings_lens["permissions"]["deny"]

    # 4. Dirty primary workspace must STILL be rejected even when model sets enabled_mcp_servers=[]
    (ws / "stray.txt").write_text("dirty", encoding="utf-8")
    with pytest.raises(AgyProviderError, match=r"stray\.txt"):
        await pool.run_turn(
            provider_id="caption_fast",
            provider_config={
                "id": "caption_fast",
                "model": "gemini-3.8-flash",
                "custom_extra_body": {"enabled_mcp_servers": []},
            },
            session_id=None,
            persist=False,
            prompt="describe image again",
        )

    await pool.close_all(shutdown=True)


@pytest.mark.parametrize("group", [False, True])
async def test_bridge_unbound_call_taints_warm_slot_and_rotates_credentials(
    tmp_path, fake_process_factory, group
):
    from types import SimpleNamespace

    from aiohttp import ClientSession

    from agy_provider.bridge_context import BridgeContext
    from agy_provider.bridge_service import BridgeService

    make_factory, spawned = fake_process_factory
    service = BridgeService(None, lambda *_: [])
    assert await service.start()
    event = SimpleNamespace(
        is_private_chat=lambda: not group,
        get_sender_id=lambda: "alice",
        get_platform_id=lambda: "qq",
        get_message_type=lambda: "GroupMessage",
        unified_msg_origin="qq:GroupMessage:42",
    )
    bridge = BridgeContext(
        event, object(), frozenset({"s"}), False, {}, True, object(), service=service
    )

    def build(cmd, kwargs):
        return FakeAgyProcess(scripted_turns=[_success_events("one"), _success_events("two")])

    pool, _ = _make_pool(
        tmp_path,
        make_factory(build),
        runtime_overrides={
            "bridge_enabled": True,
            "bridge_allow_group_chat": group,
            "enabled_bridge_tools": [] if group else ["lookup"],
            "enabled_group_bridge_tools": ["lookup"] if group else [],
        },
    )
    args = dict(provider_id="p", provider_config={}, session_id="s", bridge_context=bridge)
    try:
        stream = pool.stream_turn(prompt="ask", **args)
        final = await anext(stream)
        assert not final.is_chunk
        (slot,) = service._slots.values()
        assert slot.active_turn is None
        assert slot.chat_scope == (
            ("qq", "group", event.unified_msg_origin) if group else ("qq", "private", "alice")
        )
        assert spawned[0][1]["env"]["AGY_BRIDGE_BOOTSTRAP_TOKEN"]
        assert Path(spawned[0][1]["cwd"]).name.startswith("wb_")
        await stream.aclose()
        history = [{"role": "user", "content": "ask"}, {"role": "assistant", "content": "one"}]
        assert (
            await pool.run_turn(contexts=history, prompt="next", **args)
        ).completion_text == "two"
        assert len(spawned) == 1
        async with ClientSession(base_url=service.url) as client:

            async def handshake(bootstrap):
                async with client.post(
                    "/bridge/handshake", json={"bootstrap_token": bootstrap}
                ) as response:
                    assert response.status == 200
                    return (await response.json())["process_token"]

            token = await handshake(spawned[0][1]["env"]["AGY_BRIDGE_BOOTSTRAP_TOKEN"])
            headers = {"Authorization": "Bearer " + token}
            for method in ("tools/list", "ping"):
                async with client.post(
                    "/bridge/mcp",
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 2, "method": method},
                ) as response:
                    assert "result" in await response.json()
                assert not slot.tainted
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "lookup"},
            }
            async with client.post("/bridge/mcp", headers=headers, json=request) as response:
                assert response.status == 200
                assert (await response.json())["result"]["isError"]
            assert slot.tainted
            if group:
                from dataclasses import replace

                bob = SimpleNamespace(**{**vars(event), "get_sender_id": lambda: "bob"})
                args["bridge_context"] = replace(bridge, event=bob, run_context=object())
            history += [
                {"role": "user", "content": "next"},
                {"role": "assistant", "content": "two"},
            ]
            assert (
                await pool.run_turn(contexts=history, prompt="third", **args)
            ).completion_text == "one"
            assert len(spawned) == 2 and slot.revoked
            assert spawned[0][2].pid != spawned[1][2].pid
            assert await handshake(spawned[1][1]["env"]["AGY_BRIDGE_BOOTSTRAP_TOKEN"]) != token
            async with client.post("/bridge/mcp", headers=headers, json=request) as response:
                assert response.status == 401
        await pool.run_turn(prompt="check", persist=False, **args)
        assert "AGY_BRIDGE_BOOTSTRAP_TOKEN" not in spawned[-1][1]["env"]
    finally:
        await pool.close_all(shutdown=True)
        assert not service._slots
        await service.stop()


@pytest.mark.parametrize("interrupt", ["in_flight", "notification", "tool_timeout", "stream_close"])
async def test_group_interrupted_turn_retires_process_before_next_speaker(
    tmp_path, fake_process_factory, interrupt
):
    from types import SimpleNamespace

    from aiohttp import ClientSession

    from agy_provider.bridge_context import BridgeContext
    from agy_provider.bridge_service import BridgeService

    started = asyncio.Event()

    async def execute(*_):
        if interrupt == "tool_timeout":
            raise TimeoutError
        started.set()
        await asyncio.Event().wait()

    service = BridgeService(execute, lambda *_: [])
    assert await service.start()
    factory, spawned = fake_process_factory
    pool, _ = _make_pool(
        tmp_path,
        factory(lambda *_: FakeAgyProcess(scripted_turns=[_success_events("ok", chunks=["ok"])])),
        runtime_overrides={
            "bridge_enabled": True,
            "bridge_allow_group_chat": True,
            "enabled_group_bridge_tools": ["read"],
        },
    )

    def turn(who):
        event = SimpleNamespace(
            is_private_chat=lambda: False,
            get_message_type=lambda: "GroupMessage",
            unified_msg_origin="qq:GroupMessage:42",
            get_platform_id=lambda: "qq",
            get_sender_id=lambda: who,
        )
        binding = BridgeContext(
            event,
            None,
            frozenset({"s"}),
            False,
            {"read": object()},
            True,
            SimpleNamespace(context=SimpleNamespace(event=event)),
            service=service,
        )
        return pool.stream_turn(
            provider_id="p",
            provider_config={},
            session_id="s",
            prompt="ask",
            bridge_context=binding,
            is_stream=True,
        )

    try:
        async with ClientSession(base_url=service.url) as client:

            async def handshake(env):
                async with client.post(
                    "/bridge/handshake", json={"bootstrap_token": env["AGY_BRIDGE_BOOTSTRAP_TOKEN"]}
                ) as response:
                    assert response.status == 200
                    return (await response.json())["process_token"]

            async with contextlib.aclosing(turn("A")) as first:
                assert (await anext(first)).is_chunk
                _, launch, proc = spawned[0]
                token = await handshake(launch["env"])
                headers = {"Authorization": "Bearer " + token}
                request = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "read"},
                }
                if interrupt == "notification":
                    cancel = {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": 1},
                    }
                    async with client.post("/bridge/mcp", headers=headers, json=cancel) as response:
                        assert response.status == 204
                if interrupt in {"in_flight", "tool_timeout"}:
                    pending = asyncio.create_task(
                        client.post("/bridge/mcp", headers=headers, json=request)
                    )
                    if interrupt == "in_flight":
                        await asyncio.wait_for(started.wait(), 2)
                    else:
                        assert (await (await pending).json())["result"]["isError"]
                if interrupt != "stream_close":
                    assert not (await anext(first)).is_chunk
                if interrupt == "in_flight":
                    assert (await (await pending).json())["result"]["isError"]
            assert proc.returncode is not None
            async with client.post("/bridge/mcp", headers=headers, json=request) as response:
                assert response.status == 401
            async with contextlib.aclosing(turn("B")) as second:
                assert (await anext(second)).is_chunk
                _, next_launch, next_proc = spawned[1]
                assert next_proc.pid != proc.pid
                assert await handshake(next_launch["env"]) != token
                assert not (await anext(second)).is_chunk
    finally:
        await pool.close_all(shutdown=True)
        await service.stop()


async def test_disabled_bridge_prunes_old_snapshots_at_next_cold_start(
    tmp_path, fake_process_factory
):
    make_factory, _ = fake_process_factory
    pool, workspace_dir = _make_pool(
        tmp_path, make_factory(lambda *_: FakeAgyProcess(scripted_turns=[_success_events("ok")]))
    )
    from agy_provider.security import ensure_bridge_workspace, init_workspace

    workspace = init_workspace(workspace_dir)
    data = tmp_path / "plugin_data"
    old = ensure_bridge_workspace(workspace_dir, data, []).workspace_dir
    workspace.mcp_config_path.write_text('{"mcpServers":{"echo":{"command":"echo"}}}')
    recent = ensure_bridge_workspace(workspace_dir, data, ["echo"]).workspace_dir
    os.utime(old, (1, 1))
    try:
        await pool.run_turn(provider_id="p", provider_config={}, session_id="chat", prompt="hello")
        assert not old.exists()
        assert recent.is_dir()
    finally:
        await pool.close_all(shutdown=True)


async def test_concurrent_bridge_cold_starts_use_model_specific_mcp_snapshots(tmp_path):
    from types import SimpleNamespace

    from agy_provider.bridge_context import BridgeContext
    from agy_provider.bridge_service import BridgeService
    from agy_provider.security import init_workspace

    spawns = []
    both_started = asyncio.Event()

    async def factory(*cmd, cwd, **kwargs):
        proc = FakeAgyProcess(scripted_turns=[_success_events("ok")])
        spawns.append((Path(cwd), Path(cmd[cmd.index("--settings") + 1]), proc))
        if len(spawns) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 3)
        return proc

    pool, source = _make_pool(
        tmp_path,
        factory,
        runtime_overrides={
            "bridge_enabled": True,
            "enabled_bridge_tools": ["lookup"],
        },
    )
    workspace = init_workspace(source)
    native = {"google_lens": {"command": "lens"}, "memewiki": {"command": "dictionary"}}
    workspace.mcp_config_path.write_text(json.dumps({"mcpServers": native}), encoding="utf8")
    plugin = workspace.agents_dir / "plugins" / "demo"
    plugin.mkdir(parents=True)
    (plugin / "mcp_config.json").write_text(
        '{"mcpServers":{"reader":{"command":"read"}}}', encoding="utf8"
    )
    service = BridgeService(None, None)
    assert await service.start()

    async def run(sid, allowed):
        event = SimpleNamespace(
            is_private_chat=lambda: True, get_sender_id=lambda: sid, get_platform_id=lambda: "qq"
        )
        context = BridgeContext(
            event, object(), frozenset({sid}), False, {}, True, object(), service=service
        )
        return await pool.run_turn(
            provider_id=sid,
            session_id=sid,
            prompt="hello",
            bridge_context=context,
            provider_config={"custom_extra_body": {"enabled_mcp_servers": allowed}},
        )

    try:
        replies = await asyncio.gather(
            run("one", ["google_lens", "demo_reader"]), run("two", ["memewiki"])
        )
        assert [reply.completion_text for reply in replies] == ["ok", "ok"]
        assert len({proc.pid for _, _, proc in spawns}) == len({cwd for cwd, _, _ in spawns}) == 2
        seen = set()
        for cwd, settings, _ in spawns:
            entries = json.loads((cwd / ".agents/mcp_config.json").read_bytes())["mcpServers"]
            assert "astrbot_bridge" in entries
            (server,) = entries.keys() - {"astrbot_bridge"}
            seen.add(server)
            assert entries[server] == native[server]
            plugin_config = cwd / ".agents/plugins/demo/mcp_config.json"
            assert plugin_config.exists() == (server == "google_lens")
            if plugin_config.exists():
                assert json.loads(plugin_config.read_bytes())["mcpServers"] == {
                    "reader": {"command": "read"}
                }
            allowed = json.loads(settings.read_bytes())["permissions"]["allow"]
            assert f"mcp({server}/*)" in allowed and "mcp(astrbot_bridge/*)" in allowed
            assert ("mcp(demo_reader/*)" in allowed) == plugin_config.exists()
        assert seen == set(native)
        assert json.loads(workspace.mcp_config_path.read_bytes())["mcpServers"] == native
    finally:
        await pool.close_all(shutdown=True)
        await service.stop()
