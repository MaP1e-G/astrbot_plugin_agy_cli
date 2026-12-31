"""Production recovery through the real pool. Host projection is tested separately."""

import asyncio
import time
from types import SimpleNamespace as NS

import pytest

from agy_provider import search_guard, summary_source
from agy_provider.config import AgyProviderError
from agy_provider.summary_plan import Stop, prepare
from tests.test_call_log_permissions import enable
from tests.test_permission_search import setup
from tests.test_permission_turn import update


def source(*texts):
    rounds = tuple(
        ({"role": "user", "content": t}, {"role": "assistant", "content": "ok"}) for t in texts
    )
    src = summary_source.Source((), rounds, {"role": "user", "content": "final-summary"}, False)
    return src, [m for r in rounds for m in r] + [src.instruction]


async def test_summary_plans():
    for notice in (
        "[File Attachment: path /tmp/private.pdf]",
        "[Image]！",
        "[Tool result]\ncontent",
    ):
        src, rows = source(notice, notice)
        for answer in rows[1:4:2]:
            answer["content"] = "a" * 95000
        with pytest.raises(Stop, match="no_substantive_history"):
            await prepare(src, rows, "C2")
    plan = await prepare(*source("x" * 170000, "y" * 150000), "C2")
    assert len(plan.chunks) == 2
    assert "final-summary" not in plan.frame(0, plan.chunks[0])
    assert "final-summary" in plan.frame(1, plan.chunks[1], "part1")
    with pytest.raises(Stop, match="round_or_chunk_limit"):
        await prepare(*source(*(["x" * 130000] * 3)), "C2")
    links = (" https://a.qpic.cn/test?rkey=" + "x" * 220) * 160
    plan = await prepare(*source("a" * 80000 + links, "b" * 75000), "C2")
    assert len(plan.chunks) == 1 and "rkey=" not in plan.chunks[0]
    assert await prepare(*source("tiny"), "C2") is None


@pytest.mark.parametrize(
    "scenario", ["normal", "success", "policy", "last_write", "unavailable", "abort", "oversize"]
)
async def test_summary_recovery(tmp_path, fake_process_factory, monkeypatch, scenario):
    factory, spawned = fake_process_factory
    p, store = setup(tmp_path, factory, monkeypatch)
    update(store, {})
    runtime = p._config_store
    original = runtime.permissions
    records = []
    enable(p, records.append)
    src, rows = source("x" * 100000, "y" * 100000)
    if scenario == "normal":
        src, rows = source("short")
    if scenario == "oversize":
        src, rows = source("x" * 200000, "y" * 12000)
    op = NS(
        active=True,
        provider=p,
        abort=asyncio.Event(),
        owner=asyncio.current_task(),
        deadline=time.monotonic() + 180,
        started=False,
        stamp="scope",
    )
    monkeypatch.setattr(summary_source, "identify", lambda *_: src)
    token = summary_source.current.set(op)
    try:
        if scenario == "last_write":
            verify = search_guard.SearchGuard.verify_files

            def change(self, folder):
                verify(self, folder)
                update(store, {"search_web": False})

            monkeypatch.setattr(search_guard.SearchGuard, "verify_files", change)
        if scenario == "policy":
            run = p.pool.run_turn

            async def change_after(**kw):
                result = await run(**kw)
                update(store, {"search_web": False})
                return result

            monkeypatch.setattr(p.pool, "run_turn", change_after)
        if scenario == "unavailable":
            monkeypatch.setattr(search_guard, "verified_executable", lambda *a, **kw: None)

        async def call():
            return await p.text_chat(contexts=rows, request_max_retries=1)

        if scenario == "abort":
            async with p.pool._semaphore:
                # Hold all remaining slots until the request is cancelled.
                for _ in range(p.pool._semaphore_limit - 1):
                    await p.pool._semaphore.acquire()
                try:
                    asyncio.get_running_loop().call_later(0.1, op.abort.set)
                    with pytest.raises(asyncio.CancelledError):
                        async with asyncio.timeout(3):
                            await call()
                finally:
                    for _ in range(p.pool._semaphore_limit - 1):
                        p.pool._semaphore.release()
            assert not spawned
            return
        if scenario in ("success", "normal"):
            result = await call()
            assert result.completion_text == ("ok" if scenario == "success" else "inherited")
        else:
            with pytest.raises(AgyProviderError):
                await call()
        assert runtime.permissions is original
        if scenario == "normal":
            assert len(records) == 1 and records[0]["diagnostics"]["summary"]["part"] == 0
            assert "--agent" not in spawned[0][0]
            return
        with pytest.raises(AgyProviderError, match="summary_already_attempted"):
            await call()
        assert sum(len(proc.stdin_lines) for _, _, proc in spawned) == {
            "success": 2,
            "policy": 1,
        }.get(scenario, 0)
        assert all("--agent" in cmd for cmd, _, _ in spawned)
        assert not p.pool._warm_pool
        assert records and all(
            not r.get("raw_contexts") and not r.get("stdin_prompt") and not r.get("final_response")
            for r in records
        )
        if scenario == "success":
            assert result.usage.input_other == 200 and result.usage.output == 40
            assert [r["diagnostics"]["summary"]["part"] for r in records] == [1, 2]
        if scenario == "unavailable":
            assert records[0]["error_kind"] == "search_executable"
            assert records[0]["diagnostics"] == {"summary": {"blocked": True}}
    finally:
        summary_source.current.reset(token)
        await p.terminate()
