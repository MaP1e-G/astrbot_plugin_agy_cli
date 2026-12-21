"""Runtime proof of warm-use and retirement events with no live CLI or host."""

import asyncio
from dataclasses import replace

import aiohttp
import pytest

from agy_provider.call_log_service import CallLogService
from agy_provider.config import AgyProviderError, PluginRuntimeConfig
from tests.conftest import FakeAgyProcess
from tests.test_call_log_telemetry import _make_telemetry_pool, _success_events
from tests.test_permission_search import setup
from tests.test_prewarm import chat, make, ready, until

KEY = "private-session-123456"
OPTS = {"provider_id": "p", "provider_config": {"id": "p"}, "session_id": KEY}
HISTORY = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "ok"}]


@pytest.fixture
async def service(tmp_path):
    svc = CallLogService()
    cfg = PluginRuntimeConfig(call_log_enabled=True, call_log_port=0)
    await svc.start(cfg, data_dir=tmp_path / "logs", providers_getter=list)
    try:
        yield svc
    finally:
        await svc.stop()


def make_pool(tmp_path, fake_process_factory, **options):
    factory, _ = fake_process_factory
    return _make_telemetry_pool(
        tmp_path,
        factory(lambda *_: FakeAgyProcess(scripted_turns=[_success_events("ok")] * 4)),
        **options,
    )


async def timeline(svc, tail="123456"):
    await svc.flush()
    sessions = svc.store.list_sessions(q=tail)["items"]
    assert len(sessions) == 1
    return svc.store.session_events(sessions[0]["session_ref"])["items"]


async def test_idle_without_next_call_then_reuse_standby(tmp_path, fake_process_factory, service):
    factory, _ = fake_process_factory
    p, config = make(tmp_path, factory, idle_ttl_seconds=7200, call_log_enabled=True)
    p.pool._idle_reap_poll_max_seconds = 0.02
    try:
        await p.initialize()
        await chat(p, KEY, prompt="one")
        await ready(config)
        await chat(p, KEY, prompt="two", contexts=HISTORY)
        last = p.pool._warm_pool["p", KEY].last_used_at
        p.pool._clock = lambda: last + 7200
        await until(lambda: not p.pool._warm_pool)
        events = await timeline(service)
        assert [e["kind"] for e in events] == ["retired", "warm_hit", "cold_start"]
        assert events[0]["reason"] == "idle_timeout"
        assert events[0]["idle_seconds"] == 7200 and events[0]["call"] is None
        assert service.store.list_calls()["total"] == 2

        await chat(p, KEY, prompt="three")
        await service.flush()
        async with aiohttp.ClientSession(base_url=service.url.rstrip("/")) as client:
            index = await (await client.get("/api/sessions")).json()
            assert KEY not in str(index)
            ref = index["items"][0]["session_ref"]
            response = await (await client.get(f"/api/sessions/{ref}/events")).json()
            use, retired, warm, cold = response["items"]
            assert use["kind"] == "prewarmed" and use["standby"] == "hit"
            assert use["warm_reason"] == "no_warm_session"
            assert use["generation"] != warm["generation"] == cold["generation"]
            assert retired["generation"] == warm["generation"]
            detail = await (await client.get("/api/calls/" + use["call"]["id"])).json()
            assert detail["item"]["session_trace"] == {
                "session_ref": ref,
                "event_seq": use["seq"],
                "previous_retirement": {k: retired[k] for k in ("seq", "created_at", "reason")},
            }
            assert service.store.list_calls()["total"] == 3
            assert all("session_trace" not in c for c in service.store.list_calls()["items"])
    finally:
        await p.terminate()


async def test_cancel_after_write_and_claim_replacement(tmp_path, fake_process_factory, service):
    factory, _ = fake_process_factory
    p, config = make(tmp_path, factory, prewarm_startup=["group||p"], call_log_enabled=True)
    try:
        await p.initialize()
        first, _ = await ready(config)
        first.proc._scripted_turns.clear()
        task = asyncio.create_task(chat(p, KEY, prompt="one"))
        await until(lambda: first.proc.stdin_lines)
        await ready(config)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await chat(p, KEY, prompt="again")
        await p.pool._discard_warm_session(("p", KEY), expected=first)
        new, retired, old = await timeline(service)
        assert old["call"]["status"] == "aborted" and retired["call"] == old["call"]
        assert retired["reason"] == "cancelled_after_write"
        assert new["kind"] == "prewarmed" and new["generation"] != retired["generation"]
        trace = service.store.get_call(new["call"]["id"])["session_trace"]
        assert trace["previous_retirement"]["reason"] == "cancelled_after_write"
        assert (
            service.store.get_call(old["call"]["id"])["session_trace"]["previous_retirement"]
            is None
        )
    finally:
        await p.terminate()


async def test_prewrite_cancel_and_debounce(tmp_path, fake_process_factory, service):
    pool, _, _ = make_pool(tmp_path, fake_process_factory)
    try:
        await pool.run_turn(**OPTS, prompt="one")
        pending = asyncio.create_task(pool.run_turn(**OPTS, prompt="no", debounce_seconds=4))
        await asyncio.sleep(0.02)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert [e["kind"] for e in await timeline(service)] == ["cold_start"]
        stop = asyncio.Event()
        stop.set()
        with pytest.raises(AgyProviderError):
            await pool.run_turn(**OPTS, prompt="two", contexts=HISTORY, abort_signal=stop)
        retired, first = await timeline(service)
        assert retired["reason"] == "cancelled_before_write"
        assert retired["generation"] == first["generation"]
    finally:
        await pool.close_all()


@pytest.mark.parametrize(
    "reason", ["capacity", "process_dead", "prefix_mismatch", "reset", "shutdown"]
)
async def test_removal_paths(tmp_path, fake_process_factory, service, reason):
    pool, _, _ = make_pool(
        tmp_path, fake_process_factory, runtime_overrides={"max_warm_processes": 1}
    )
    try:
        await pool.run_turn(**OPTS, prompt="one")
        await pool.reset("cb")
        if reason == "capacity":
            await pool.run_turn(**{**OPTS, "session_id": "other"}, prompt="two")
        elif reason == "process_dead":
            pool._warm_pool["p", KEY].proc.finish(1)
            await pool.run_turn(**OPTS, prompt="two", contexts=HISTORY)
        elif reason == "prefix_mismatch":
            await pool.run_turn(
                **OPTS, prompt="two", contexts=[{"role": "user", "content": "edit"}]
            )
        else:
            await pool.close_all(shutdown=reason == "shutdown")
        events = await timeline(service)
        assert [e["reason"] for e in events if e["kind"] == "retired"] == [reason]
    finally:
        await pool.close_all()


async def test_disabled_stateless_short_id_and_failure(
    tmp_path, fake_process_factory, service, monkeypatch
):
    pool, _, config = make_pool(tmp_path, fake_process_factory)
    try:
        await pool.run_turn(**OPTS, prompt="caption", persist=False)
        config.update(replace(config.get(), call_log_enabled=False))
        await pool.run_turn(**OPTS, prompt="disabled")
        await pool.close_all()
        await service.flush()
        assert service.store.list_sessions()["total"] == 0
        config.update(replace(config.get(), call_log_enabled=True))
        await pool.run_turn(**{**OPTS, "session_id": "abc"}, prompt="small")
        await service.flush()
        assert service.store.list_sessions()["items"][0]["session_tail"] == "***"

        def fail(_event):
            raise ValueError("failed event hook")

        monkeypatch.setattr(service, "record_session_event", fail)
        assert (await pool.run_turn(**OPTS, prompt="one")).completion_text == "ok"
        await pool.reset()
    finally:
        await pool.close_all()


async def test_retry_uses_first_process_and_empty_followup_is_not_an_extra_use(
    tmp_path, fake_process_factory, service
):
    factory, _ = fake_process_factory
    unsupported = {"status": "ERROR", "error": "--effort is not supported for model"}
    processes = iter(
        [
            FakeAgyProcess(scripted_turns=[[{"event": "result", "result": unsupported}]]),
            FakeAgyProcess(scripted_turns=[_success_events(""), _success_events("done")]),
        ]
    )
    pool, _, _ = _make_telemetry_pool(
        tmp_path,
        factory(lambda *_: next(processes)),
        runtime_overrides={"default_effort": "high"},
    )
    try:
        result = await pool.run_turn(**OPTS, prompt="one", model="gemini-pro-orchestrator")
        assert result.completion_text == "done"
        new, retired, initial = await timeline(service)
        assert retired["reason"] == "effort_retry"
        assert new["generation"] != initial["generation"] == retired["generation"]
        assert new["call"] == initial["call"] == retired["call"]
        detail = service.store.get_call(new["call"]["id"])
        assert detail["session_trace"]["event_seq"] == initial["seq"]
        assert detail["empty_retry_used"] == 1
    finally:
        await pool.close_all()


async def test_restart_keeps_history_without_reusing_previous_epoch(
    tmp_path, fake_process_factory, service
):
    pool, _, _ = make_pool(tmp_path, fake_process_factory)
    try:
        await pool.run_turn(**OPTS, prompt="one")
        await pool.reset()
        cfg = PluginRuntimeConfig(call_log_enabled=True, call_log_port=0)
        await service.start(cfg, data_dir=tmp_path / "logs", providers_getter=list)
        await pool.run_turn(**OPTS, prompt="two")
        new, retired, _ = await timeline(service)
        assert retired["reason"] == "reset"
        trace = service.store.get_call(new["call"]["id"])["session_trace"]
        assert trace["previous_retirement"] is None
    finally:
        await pool.close_all()


async def test_stream_error_and_timeout(tmp_path, fake_process_factory, service):
    factory, _ = fake_process_factory
    processes = iter(
        [
            FakeAgyProcess(
                scripted_turns=[
                    [
                        {"event": "assistant", "delta": "partial"},
                        {
                            "event": "result",
                            "result": {"status": "ERROR", "error": "503 unavailable"},
                        },
                    ]
                ]
            ),
            FakeAgyProcess(),
        ]
    )
    pool, _, _ = _make_telemetry_pool(tmp_path, factory(lambda *_: next(processes)))
    try:
        chunks = [item async for item in pool.stream_turn(**OPTS, prompt="one", is_stream=True)]
        assert chunks[-1].role == "err"
        with pytest.raises(AgyProviderError):
            await pool.run_turn(
                **{**OPTS, "provider_config": {"id": "p", "timeout": 0.05}}, prompt="two"
            )
        events = await timeline(service)
        assert [e["reason"] for e in events if e["kind"] == "retired"] == ["timeout", "turn_error"]
    finally:
        await pool.close_all()


@pytest.mark.parametrize(
    "reason,changes",
    [
        # None and "" share a media scope but are distinct in plan_context_sync.
        ("conversation_changed", {"conversation_id": ""}),
        # A new media scope changes the settings hash, which takes precedence.
        ("config_changed", {"conversation_id": "different"}),
        ("system_prompt_changed", {"system_prompt": "changed"}),
        ("config_changed", {"model": "other"}),
        ("max_turns_reached", {}),
        ("bridge_invalid", {}),
        ("workspace_invalid", {}),
    ],
)
async def test_rebuild_reason_matches_actual_decision(
    tmp_path, fake_process_factory, service, reason, changes
):
    pool, workspace, _ = make_pool(
        tmp_path,
        fake_process_factory,
        runtime_overrides={"max_turns_per_session": 1 if reason == "max_turns_reached" else 80},
    )
    try:
        await pool.run_turn(**OPTS, prompt="one")
        if reason == "bridge_invalid":
            pool._warm_pool["p", KEY].bridge_service = object()
        if reason == "workspace_invalid":
            (workspace / "unexpected.txt").write_text("test", encoding="utf-8")
            with pytest.raises(AgyProviderError):
                await pool.run_turn(**OPTS, prompt="two", contexts=HISTORY)
            retired, initial = await timeline(service)
        else:
            await pool.run_turn(**OPTS, prompt="two", contexts=HISTORY, **changes)
            current, retired, initial = await timeline(service)
            assert current["generation"] != retired["generation"]
            detail = service.store.get_call(current["call"]["id"])
            assert detail["session_trace"]["previous_retirement"]["reason"] == reason
        assert retired["reason"] == reason
        assert retired["generation"] == initial["generation"]
    finally:
        await pool.close_all()


async def test_guard_failure_before_write_leaves_no_session(
    tmp_path, fake_process_factory, service, monkeypatch
):
    factory, _ = fake_process_factory
    provider, _ = setup(tmp_path, factory, monkeypatch, case="model")
    runtime = provider._config_store
    runtime.update(replace(runtime.get(), call_log_enabled=True))
    try:
        await provider.text_chat(session_id=KEY, prompt="blocked")
        await service.flush()
        assert service.store.list_calls()["items"][0]["status"] == "blocked"
        assert service.store.list_sessions()["total"] == 0
    finally:
        await provider.terminate()


async def test_unpooled_overflow_does_not_create_session(tmp_path, fake_process_factory, service):
    pool, _, _ = make_pool(
        tmp_path, fake_process_factory, runtime_overrides={"max_warm_processes": 1}
    )
    try:
        await pool.run_turn(**OPTS, prompt="one")
        async with pool._acquire_session_lock(("p", KEY)):
            await pool.run_turn(**{**OPTS, "session_id": "overflow"}, prompt="two")
        assert len(await timeline(service)) == 1
        assert service.store.list_sessions()["total"] == 1
        assert service.store.list_calls()["total"] == 2
    finally:
        await pool.close_all()
