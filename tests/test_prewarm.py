import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agy_provider.bridge_context import BridgeContext
from agy_provider.bridge_service import BridgeService
from agy_provider.config import AgyProviderError
from agy_provider.permissions import template_rules
from tests.conftest import FakeAgyProcess
from tests.test_permission_search import setup
from tests.test_permission_turn import update
from tests.test_provider import _make_provider
from tests.test_runner import _success_events


def launch(cmd, kwargs):
    proc = FakeAgyProcess(scripted_turns=[_success_events("ok")[1:]] * 4)
    init = {"model": cmd[cmd.index("--model") + 1], "cwd": kwargs["cwd"]}
    proc.emit_stdout_event({"event": "init", "conversation_id": "test", "init": init})
    return proc


def make(tmp_path, factory, **config):
    return _make_provider(
        tmp_path,
        {"id": "p", "model": "demo"},
        process_factory=factory(launch),
        runtime_overrides={"prewarm_enabled": True, **config},
    )


async def until(condition):
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(0.01)


async def ready(store, n=1):
    await until(lambda: sum(bool(e.ready) for e in store.standby.entries.values()) == n)
    return next(iter(store.standby.entries.values())).ready


async def chat(provider, session, **kwargs):
    return await provider.pool.run_turn(
        provider_id=provider.provider_config["id"],
        provider_config=provider.provider_config,
        session_id=session,
        **kwargs,
    )


@pytest.mark.parametrize("cancel", ["task", "signal", "reset", "reload"])
async def test_cancelled_claim_replenishes_except_reset(tmp_path, fake_process_factory, cancel):
    factory, spawned = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_startup=["group||p"], call_log_enabled=True)
    records = []
    p.pool._call_log_recorder = records.append
    p.pool._idle_reap_poll_max_seconds = 0.02
    try:
        await p.initialize()
        blank, _ = await ready(store)
        blank.proc._scripted_turns.clear()
        stop = asyncio.Event()
        task = asyncio.create_task(chat(p, "a", prompt="hello", abort_signal=stop))
        await until(lambda: blank.proc.stdin_lines)
        assert blank.from_standby
        replacement, _ = await ready(store)
        assert not task.done() and len(spawned) == 2 and not replacement.proc.stdin_lines
        if cancel == "reload":
            store.update(replace(store.get(), prewarm_enabled=False))
            task.cancel()
        elif cancel == "task":
            task.cancel()
        elif cancel == "signal":
            stop.set()
        else:
            await p.pool.reset()
        (result,) = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        assert isinstance(result, BaseException)
        assert not blank.alive and not p.pool._warm_pool
        trace = records[0]["diagnostics"]
        assert trace["standby"] == "hit" and trace["refill"] == "scheduled"
        assert trace["source"] == "startup"
        if cancel in {"reset", "reload"}:
            await until(lambda: not store.standby._jobs)
            assert not store.standby.entries and len(spawned) == 2 and not replacement.alive
        else:
            assert (await ready(store))[0] is replacement
            assert replacement is not blank and not replacement.proc.stdin_lines
            assert len(spawned) == 2 and len(store.standby.entries) == 1
            await chat(p, "a", prompt="again")
            assert p.pool._warm_pool["p", "a"] is replacement
            assert records[1]["diagnostics"]["source"] == "claim"
            assert records[1]["diagnostics"]["warm_reason"] == "no_warm_session"
    finally:
        await p.terminate()


async def test_oversized_replay_never_writes_or_commits(tmp_path, fake_process_factory):
    factory, _ = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_startup=["group||p"], call_log_enabled=True)
    records = []
    p.pool._call_log_recorder = records.append
    try:
        await p.initialize()
        blank, _ = await ready(store)
        history = [{"role": "user", "content": "旧" * 59999}]
        with pytest.raises(AgyProviderError, match="超限"):
            await chat(p, "a", contexts=history, prompt="now")
        assert not blank.proc.stdin_lines and not blank.committed_fps
        assert not blank.alive and not p.pool._warm_pool
        assert records[0]["cold_reason"] == "prewarmed"
        assert records[0]["diagnostics"]["prompt_writes"][0]["body_bytes"] > 180000
        replacement, _ = await ready(store)
        assert replacement is not blank and not replacement.proc.stdin_lines
        assert (await chat(p, "a", prompt="short")).completion_text == "ok"
    finally:
        await p.terminate()


async def test_expired_replacement_not_refilled_on_completion(tmp_path, fake_process_factory):
    factory, spawned = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_startup=["group||p"], prewarm_idle_ttl_seconds=1)
    p.pool._idle_reap_poll_max_seconds = 0.02
    try:
        await p.initialize()
        first, _ = await ready(store)
        first.proc._scripted_turns.clear()
        task = asyncio.create_task(chat(p, "a", prompt="hello"))
        await until(lambda: first.proc.stdin_lines)
        replacement, _ = await ready(store)
        now = p.pool._clock()
        p.pool._clock = lambda: now + 2
        await until(lambda: not store.standby._jobs)
        assert not replacement.alive
        for event in _success_events("ok")[1:]:
            first.proc.emit_stdout_event(event)
        await task
        assert not store.standby.entries and len(spawned) == 2
    finally:
        await p.terminate()


async def test_trace_starting_does_not_block_and_prefix_mismatch_is_preserved(
    tmp_path, fake_process_factory, monkeypatch
):
    factory, _ = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_startup=["group||p"], call_log_enabled=True)
    records = []
    p.pool._call_log_recorder = records.append
    gate = asyncio.Event()
    original = p.pool.start_blank

    async def delay(*args):
        await gate.wait()
        return await original(*args)

    monkeypatch.setattr(p.pool, "start_blank", delay)
    try:
        await p.initialize()
        await until(lambda: store.standby.entries)
        await asyncio.wait_for(chat(p, "a", prompt="old"), 3)
        trace = records[0]["diagnostics"]
        assert trace["standby"] == "starting" and trace["starting_ms"] >= 0
        assert trace["refill"] == "pending"
        gate.set()
        await ready(store)
        await chat(p, "a", prompt="changed")
        trace = records[1]["diagnostics"]
        assert (
            records[1]["cold_reason"] == "prewarmed" and trace["warm_reason"] == "prefix_mismatch"
        )
        assert trace["committed"] == 2 and trace["matched"] == 0 and trace["incoming"] == 1
        assert trace["startup_ms"] >= 0 and trace["idle_ms"] >= 0
    finally:
        gate.set()
        await p.terminate()


async def test_startup_transfer_and_reuse(tmp_path, fake_process_factory):
    factory, spawned = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_startup=["group||p", "private||p"])
    try:
        await p.initialize()
        first, setup = await ready(store)
        assert len(spawned) == 1 and not first.proc.stdin_lines
        assert not list(setup.media_cache_dir.iterdir())
        await chat(p, "a", prompt="first")
        second, other = await ready(store)
        assert p.pool._warm_pool["p", "a"] is first and first.from_standby
        assert other.media_cache_dir != setup.media_cache_dir
        await chat(
            p,
            "a",
            contexts=[
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "second"},
            ],
        )
        assert len(first.proc.stdin_lines) == 2 and not second.proc.stdin_lines
        await chat(p, "b", prompt="third")
        assert p.pool._warm_pool["p", "b"] is second
        assert "first" not in second.proc.stdin_lines[0]
        await ready(store)
        await p.pool.reset()
        assert not store.standby.entries and not p.pool._warm_pool
    finally:
        await p.terminate()
    assert all(proc.returncode is not None for _, _, proc in spawned)


async def test_global_capacity_pins_and_exclusions(tmp_path, fake_process_factory):
    factory, spawned = fake_process_factory
    p, store = make(
        tmp_path,
        factory,
        prewarm_startup=["group||p"],
        prewarm_capacity=2,
        prewarm_excluded=["excluded"],
    )
    providers = [p]
    try:
        await p.initialize()
        pinned, _ = await ready(store)
        for pid in ["a", "b", "excluded"]:
            child = type(p)(
                {"id": pid, "model": "demo"},
                {},
                config_store=store,
                data_dir=tmp_path / "plugin_data",
                process_factory=factory(launch),
            )
            providers.append(child)
            await chat(child, "s", prompt="hello")
            await ready(store, 2)
        assert {e.launch.provider_id for e in store.standby.entries.values()} == {"p", "b"}
        assert pinned.alive
        assert pinned.media_cache_dir in child.pool._collect_protected_media_dirs()
        assert pinned.settings_path in child.pool._collect_protected_settings_paths()
        assert len(spawned) == 6
        assert all(child.pool.get_status()["warm_count"] == 1 for child in providers[1:])
    finally:
        for child in providers:
            await child.terminate()


async def test_stateless_claim_is_single_use(tmp_path, fake_process_factory):
    factory, _ = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_startup=["group||p"])
    try:
        await p.initialize()
        blank, setup = await ready(store)
        await chat(p, None, prompt="caption")
        assert blank.from_standby and not blank.alive
        assert not setup.media_cache_dir.exists() and not setup.settings_path.exists()
        assert not p.pool._warm_pool
        next_blank, _ = await ready(store)
        assert not next_blank.proc.stdin_lines
    finally:
        await p.terminate()


async def test_parallel_stateless_burst_queues_only_beyond_provider_limit(
    tmp_path, fake_process_factory
):
    factory, spawned = fake_process_factory
    records = []

    def pending(cmd, kwargs):
        proc = launch(cmd, kwargs)
        proc._scripted_turns.clear()
        return proc

    p, store = _make_provider(
        tmp_path,
        {"id": "p", "model": "demo"},
        process_factory=factory(pending),
        runtime_overrides={
            "max_concurrent_requests": 3,
            "prewarm_enabled": True,
            "prewarm_startup": ["group||p"],
            "call_log_enabled": True,
        },
    )
    p.pool._call_log_recorder = records.append

    def running():
        return [proc for _, _, proc in spawned if proc.returncode is None and proc.stdin_lines]

    def finish(proc):
        for event in _success_events("caption")[1:]:
            proc.emit_stdout_event(event)

    tasks = []
    try:
        await p.initialize()
        first, _ = await ready(store)
        tasks = [asyncio.create_task(chat(p, None, prompt=f"caption {n}")) for n in range(4)]
        await until(lambda: len(running()) == 3 and p.pool._active_requests == 4)
        batch = running()
        assert first.proc in batch and len({x.pid for x in batch}) == 3
        await ready(store)
        assert len(running()) == 3 and not p.pool._warm_pool
        finish(batch[0])
        await until(lambda: any(proc not in batch for proc in running()))
        assert len(running()) == 3
        for proc in running():
            finish(proc)
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        await ready(store)
        assert len(records) == 4 and len({r["pid"] for r in records}) == 4
        assert all(r["is_stateless"] for r in records)
        assert max(r["diagnostics"]["queue_ms"] for r in records) > 0
        assert len(store.standby.entries) == 1 and not p.pool._warm_pool
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await p.terminate()


async def test_concurrent_chats_do_not_share_a_blank(tmp_path, fake_process_factory):
    factory, _ = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_startup=["group||p"])
    try:
        await p.initialize()
        blank, _ = await ready(store)
        await asyncio.gather(chat(p, "a", prompt="first"), chat(p, "b", prompt="second"))
        a, b = p.pool._warm_pool["p", "a"], p.pool._warm_pool["p", "b"]
        assert a is not b and (a is blank or b is blank)
        assert a.media_cache_dir != b.media_cache_dir
        assert len(a.proc.stdin_lines) == len(b.proc.stdin_lines) == 1
        await ready(store)
        assert len(store.standby.entries) == 1
    finally:
        await p.terminate()


async def test_expiry_does_not_replenish(tmp_path, fake_process_factory):
    factory, spawned = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_idle_ttl_seconds=1)
    p.pool._idle_reap_poll_max_seconds = 0.02
    try:
        await p.initialize()
        assert not spawned
        await chat(p, "a", prompt="hi")
        blank, setup = await ready(store)
        now = p.pool._clock()
        p.pool._clock = lambda: now + 2
        await until(lambda: not store.standby._jobs)
        assert len(spawned) == 2 and not blank.alive and not setup.media_cache_dir.exists()
        assert p.pool.get_status()["warm_count"] == 1
        await chat(p, "b", prompt="hi")
        await ready(store)
        assert len(spawned) == 4
    finally:
        await p.terminate()


async def test_tainted_blank_falls_back(tmp_path, fake_process_factory):
    factory, _ = fake_process_factory
    p, store = make(tmp_path, factory, prewarm_startup=["group||p"])
    try:
        await p.initialize()
        blank, setup = await ready(store)
        setup.settings_path.write_text("{}", encoding="utf8")
        await chat(p, "a", prompt="abc")
        assert not blank.alive and not blank.proc.stdin_lines
        assert not p.pool._warm_pool["p", "a"].from_standby
    finally:
        await p.terminate()


async def test_guarded_standby_cannot_cross_revision(tmp_path, fake_process_factory, monkeypatch):
    factory, _ = fake_process_factory
    p, policies = setup(tmp_path, factory, monkeypatch)
    store = p._config_store
    store.update(replace(store.get(), prewarm_enabled=True, prewarm_startup=("group||test",)))
    try:
        await p.initialize()
        blank, _ = await ready(store)
        await chat(p, "a", prompt="one")
        assert blank.from_standby and blank.proc.stdin_lines
        replacement, _ = await ready(store)
        update(policies, template_rules("image"))
        await chat(p, "b", prompt="two")
        assert not replacement.proc.stdin_lines
        assert not p.pool._warm_pool["test", "b"].from_standby
    finally:
        await p.terminate()


@pytest.mark.parametrize("early", [False, True])
async def test_bridge_has_no_authority_until_claim(tmp_path, fake_process_factory, early):
    factory, _ = fake_process_factory
    p, store = make(
        tmp_path,
        factory,
        prewarm_startup=["private||p"],
        bridge_enabled=True,
        enabled_bridge_tools=["tool"],
    )
    service = BridgeService(None, lambda *_: [])
    await service.start(1, 0)
    store.bridge_service = service
    try:
        await p.initialize()
        blank, _ = await ready(store)
        token = blank.pending_token
        assert token in service._pending and not service._slots
        if early:

            async def read():
                return ('{"bootstrap_token":"' + token + '"}').encode()

            response = await service._handshake(SimpleNamespace(read=read))
            assert response.status == 401
        event = SimpleNamespace(
            is_private_chat=lambda: True,
            get_sender_id=lambda: "alice",
            get_platform_id=lambda: "qq",
        )
        ctx = BridgeContext(
            event, object(), frozenset({"s"}), False, {}, True, object(), service=service
        )
        await chat(p, "s", prompt="hi", bridge_context=ctx)
        actual = p.pool._warm_pool["p", "s"]
        assert actual.from_standby is not early
        assert actual.bridge_slot.session_id == "s"
        assert token not in service._pending
    finally:
        await p.terminate()
        await service.stop()
    assert not service._pending and not service._slots


@pytest.mark.parametrize(
    "bound,origin,expected",
    [
        (False, None, True),
        (True, None, False),
        (True, "", False),
        (True, "changed", False),
        (True, "original", True),
    ],
)
async def test_startup_filters_bridge_catalog_like_live_request(
    tmp_path, fake_process_factory, monkeypatch, bound, origin, expected
):
    from agy_provider import bridge_tools
    from agy_provider.permission_source import PermissionRuntime
    from agy_provider.permission_store import PermissionStore
    from tests.test_permissions import document, parse

    factory, _ = fake_process_factory
    p, store = make(
        tmp_path,
        factory,
        prewarm_capacity=1,
        prewarm_startup=["private||p"],
        bridge_enabled=True,
        enabled_bridge_tools=["gone"],
    )
    manager = object()
    host = SimpleNamespace(get_llm_tool_manager=lambda: manager)
    policies = PermissionStore(tmp_path / "policy")
    store.permissions = PermissionRuntime(policies, host)
    if bound:
        data = document({"bridge_tools": ["gone"]})
        data.update(revision=0, fallback_id="bound")
        data["profiles"][0]["sources"] = {"bridge_tools:gone": "original"}
        policies.save(parse(data))

    def catalog(m):
        assert m is manager
        return {} if origin is None else {"gone": origin}

    monkeypatch.setattr(bridge_tools, "permission_origins", catalog)
    monkeypatch.setattr(bridge_tools, "tool_source", lambda tool: "original")
    service = BridgeService(None, lambda *_: [])
    await service.start(1, 0)
    store.bridge_service = service
    try:
        await p.initialize()
        await ready(store)
        (entry,) = store.standby.entries.values()
        assert entry.pinned and bool(entry.launch.bridge) == expected
        assert entry.launch.tools == (("gone",) if expected else ())
        assert not service._slots
        event = SimpleNamespace(
            is_private_chat=lambda: True,
            get_sender_id=lambda: "alice",
            get_platform_id=lambda: "qq",
        )
        tools = {"gone": object()} if origin else {}
        ctx = BridgeContext(
            event, host, frozenset({"s"}), False, tools, True, object(), service=service
        )
        await chat(p, "s", prompt="hi", bridge_context=ctx)
        assert p.pool._warm_pool["p", "s"].from_standby
    finally:
        await p.terminate()
        await service.stop()


@pytest.mark.parametrize("reverse,limits", [(False, True), (True, False)])
async def test_refresh_waits_for_other_providers_pins(
    tmp_path, fake_process_factory, reverse, limits
):
    from agy_provider.process_settings import refresh

    factory, _ = fake_process_factory
    a, store = make(tmp_path, factory, prewarm_capacity=1, prewarm_startup=["group||b"])
    b = type(a)(
        {"id": "b", "model": "demo"},
        {},
        config_store=store,
        data_dir=tmp_path / "plugin_data",
        process_factory=factory(launch),
    )
    try:
        await a.initialize()
        await b.initialize()
        await ready(store)
        pending = asyncio.create_task(asyncio.sleep(30))
        b.pool._startup_tasks.add(pending)
        store.update(replace(store.get(), prewarm_startup=("group||p",)))
        await refresh([b, a] if reverse else [a, b], limits=limits)
        assert pending.cancelled()
        await ready(store)
        (entry,) = store.standby.entries.values()
        assert entry.owner is a.pool and entry.pinned
    finally:
        await a.terminate()
        await b.terminate()
