"""Optional Chromium integration. Run pytest tests/observatory_smoke.py with Node Playwright."""

import asyncio
import os
import time
from pathlib import Path

from agy_provider.call_log_service import CallLogService
from agy_provider.call_log_store import SessionEvent
from agy_provider.config import PluginRuntimeConfig
from tests.test_prewarm import chat, make, ready, until
from tests.test_session_lifecycle import HISTORY, KEY


async def test_observatory_browser(tmp_path, fake_process_factory):
    factory, _ = fake_process_factory
    provider, config = make(tmp_path, factory, idle_ttl_seconds=7200, call_log_enabled=True)
    service = CallLogService()
    pool = provider.pool
    pool._idle_reap_poll_max_seconds = 0.02
    try:
        await provider.initialize()
        # Warm the conversation before enabling the recorder, for the exact S1 window.
        await chat(provider, KEY, prompt="one")
        await ready(config)
        await service.start(
            PluginRuntimeConfig(call_log_enabled=True, call_log_port=0),
            data_dir=tmp_path,
            providers_getter=lambda: [provider.get_status()],
        )
        await chat(provider, KEY, prompt="two", contexts=HISTORY)
        last = pool._warm_pool["p", KEY].last_used_at
        pool._clock = lambda: last + 7200
        await until(lambda: not pool._warm_pool)
        await service.flush()
        store = service.store
        ref = store.list_sessions()["items"][0]["session_ref"]
        assert store.session_events(ref)["items"][0]["reason"] == "idle_timeout"
        assert store.list_calls()["total"] == 1
        await chat(provider, KEY, prompt="three")
        await service.flush()
        calls = store.list_calls()
        assert calls["total"] == 2
        summary = store.get_summary()
        assert summary["total_calls"] == summary["success_count"] == 2
        assert summary["warm_hit_count"] == summary["prewarm_count"] == 1
        assert summary["cold_start_count"] == 0
        assert summary["total_tokens"] == sum(row["total_tokens"] for row in calls["items"])
        events = store.session_events(ref)["items"]
        assert [e["kind"] for e in events] == ["prewarmed", "retired", "warm_hit"]
        assert sum(e["call"] is not None for e in events) == 2

        # Extra index pages and a long timeline, without extra calls or user data.
        for n in range(1, 52):
            for turn in range(1, 66 if n == 51 else 2):
                store.append_session_event(
                    SessionEvent(
                        created_at=time.time(),
                        provider_id="history",
                        session_ref=f"{n:032x}",
                        session_tail=f"***{n:06d}",
                        generation="a" * 32,
                        pool_epoch_ref="b" * 32,
                        session_order=turn,
                        kind="warm_hit",
                        turns=turn,
                        standby="warm",
                    )
                )
        assert store.get_summary() == summary
        shots = Path(os.getenv("AGY_SMOKE_OUTPUT", tmp_path / "screenshots"))
        shots.mkdir(parents=True, exist_ok=True)
        script = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec("node", str(script), service.url, str(shots))
        try:
            assert await asyncio.wait_for(proc.wait(), 75) == 0
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    finally:
        await provider.terminate()
        await service.stop()
