from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

import pytest

from agy_provider.config import AgyProviderError, PluginRuntimeConfig, RuntimeConfigStore
from agy_provider.provider import AgyCliProvider
from agy_provider.security import McpDiscoveryRoots
from tests.conftest import FakeAgyProcess


def _make_provider(
    tmp_path: Path,
    provider_config: dict[str, Any],
    *,
    provider_settings: dict[str, Any] | None = None,
    process_factory: Any = None,
    models_runner: Any = None,
    runtime_overrides: dict[str, Any] | None = None,
) -> tuple[AgyCliProvider, RuntimeConfigStore]:
    ws = tmp_path / "ws"
    data_dir = tmp_path / "plugin_data"
    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping(
            {
                "executable": "agy",
                "workspace_dir": str(ws),
                **(runtime_overrides or {}),
            }
        )
    )
    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=tmp_path / "global_cfg",
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "global_settings.json",
    )
    provider = AgyCliProvider(
        provider_config,
        provider_settings if provider_settings is not None else {},
        config_store=store,
        data_dir=data_dir,
        process_factory=process_factory,
        models_runner=models_runner,
        mcp_discovery_roots=roots,
        temp_dir=tmp_path / "sys_temp",
    )
    return provider, store


async def test_provider_init_abstract_contract_and_no_live_source_mutation(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory
    live_source = {
        "id": "agy_cli",
        "type": "agy_cli_chat_completion",
        "model": "unknown-slug-v1",
        "modalities": ["text", "image", "audio", "tool_use"],
        "custom_extra_body": {"effort": "low"},
    }
    snapshot = copy.deepcopy(live_source)

    provider, _ = _make_provider(
        tmp_path,
        live_source,
        provider_settings={},
        process_factory=make_factory(),
    )
    await provider.initialize()

    # Must not spawn subprocesses on __init__ or initialize()
    assert len(spawned) == 0
    # Must explicitly call set_model()
    assert provider.get_model() == "unknown-slug-v1"
    # Clamped on instance WITHOUT mutating caller's live dict
    assert provider.provider_config["modalities"] == ["text", "image"]
    assert live_source == snapshot

    # get_current_key / set_key abstract contract
    assert provider.get_current_key() == ""
    provider.set_key("placeholder")
    assert provider.get_current_key() == "placeholder"

    # Explicit ["text"] modalities must be respected
    text_only_cfg = {
        "id": "agy_text",
        "type": "agy_cli_chat_completion",
        "model": "",
        "modalities": ["text"],
    }
    p_text_only, _ = _make_provider(tmp_path / "t2", text_only_cfg, provider_settings={})
    assert p_text_only.get_model() == ""
    assert p_text_only.provider_config["modalities"] == ["text"]


async def test_removed_agent_never_reaches_cli(tmp_path, fake_process_factory, caplog):
    make_factory, spawned = fake_process_factory

    def builder(*_):
        return FakeAgyProcess(
            scripted_turns=[
                [{"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}]
            ]
        )

    source = {
        "id": "p1",
        "model": "m1",
        "custom_extra_body": {"agent": "private-agent", "effort": "low"},
    }
    original = copy.deepcopy(source)
    provider, _ = _make_provider(
        tmp_path,
        source,
        process_factory=make_factory(builder),
        runtime_overrides={"cli_runtime": {"agent": "private-global"}},
    )
    try:
        await provider.test()
        await provider.test()
        assert len(spawned) == 2
        for args, _, _ in spawned:
            assert "--agent" not in args
            assert args[args.index("--effort") + 1] == "low"
        assert provider.provider_config["custom_extra_body"] == {"effort": "low"}
        assert source == original
        assert caplog.text.count("custom_extra_body.agent") == 1
        assert "private-agent" not in caplog.text and "private-global" not in caplog.text
    finally:
        await provider.terminate()


async def test_get_models_parses_tsv_stdout_only_and_handles_failures(tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict[str, str], float]] = []

    async def fake_models_ok(
        cmd: list[str], env: dict[str, str], timeout: float
    ) -> tuple[int, str, str]:
        calls.append((cmd, env, timeout))
        stdout = (
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "gemini-4-neon-high\tGemini 4 Neon (High) dup\n"
            "gemini-pro-orchestrator\tGemini Pro Orchestrator\n"
            "non-tsv-footer-notice\n"
        )
        stderr = "Fetching available models...\n"
        return 0, stdout, stderr

    p, _ = _make_provider(
        tmp_path,
        {"id": "p1", "model": "fallback-slug", "proxy": "http://127.0.0.1:7890"},
        models_runner=fake_models_ok,
    )
    models = await p.get_models()
    assert models == ["gemini-4-neon-high", "gemini-pro-orchestrator"]
    assert calls[0][0][-1] == "models"
    assert calls[0][1]["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert calls[0][2] == 25.0

    # Non-zero exit with plain error text must NOT pollute models; falls back to current model
    async def fake_models_err(
        _cmd: list[str], _env: dict[str, str], _timeout: float
    ) -> tuple[int, str, str]:
        return 1, "Error:\tshould be ignored on nonzero exit\nnot logged in", "Auth required"

    p_err, _ = _make_provider(
        tmp_path / "err",
        {"id": "p2", "model": "fallback-slug"},
        models_runner=fake_models_err,
    )
    assert await p_err.get_models() == ["fallback-slug"]

    # Empty model fallback returns []
    p_empty, _ = _make_provider(
        tmp_path / "empty",
        {"id": "p3", "model": ""},
        models_runner=fake_models_err,
    )
    assert await p_empty.get_models() == []


async def test_provider_test_raises_on_breaker_error_or_empty_and_terminate_closes_pool(
    tmp_path: Path, fake_process_factory: Any
) -> None:
    make_factory, spawned = fake_process_factory

    def builder(_cmd: list[str], _kwargs: dict[str, Any]) -> FakeAgyProcess:
        idx = len(spawned)
        if idx == 0:
            # First call: warm chat turn
            return FakeAgyProcess(
                scripted_turns=[
                    [
                        {"event": "init", "conversation_id": "warm-1"},
                        {"event": "result", "result": {"status": "SUCCESS", "response": "hello"}},
                    ]
                ]
            )
        if idx == 1:
            # Second call: test() returns PONG
            return FakeAgyProcess(
                scripted_turns=[
                    [{"event": "result", "result": {"status": "SUCCESS", "response": "PONG"}}]
                ]
            )
        # Third call: empty response on test()
        return FakeAgyProcess(
            scripted_turns=[[{"event": "result", "result": {"status": "SUCCESS", "response": ""}}]]
        )

    provider, _ = _make_provider(
        tmp_path,
        {"id": "p1", "model": "m1"},
        process_factory=make_factory(builder),
    )

    # Create a warm session first
    r1 = await provider.text_chat(prompt="hi", session_id="s-warm")
    assert r1.completion_text == "hello"
    assert provider.get_status()["pool"]["warm_count"] == 1

    # test() succeeds and does NOT pollute warm pool
    await provider.test(timeout=10.0)
    assert provider.get_status()["pool"]["warm_count"] == 1
    assert len(spawned[1][2].stdin_lines) == 1

    # Empty reply causes test() to raise AgyProviderError
    with pytest.raises(AgyProviderError):
        await provider.test(timeout=10.0)

    # Open circuit breaker causes test() to fail fast with zero new spawns
    from agy_provider.protocol import CliErrorKind

    provider.pool.circuit_breaker.trip(
        CliErrorKind.RATE_LIMIT,
        "429 rate limit",
        rate_limit_cooldown_seconds=60,
        fatal_error_pause_seconds=600,
    )
    spawns_before = len(spawned)
    with pytest.raises(AgyProviderError, match="熔断"):
        await provider.test(timeout=10.0)
    assert len(spawned) == spawns_before

    # terminate() closes all warm processes
    await provider.terminate()
    assert provider.get_status()["pool"]["warm_count"] == 0
    assert spawned[0][2].terminated or spawned[0][2].killed


class _DummyOtherVendorProvider:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.provider_config = cfg

    async def terminate(self) -> None:
        return None


class _FakeProviderManager:
    def __init__(self, configs: list[dict[str, Any]], default_id: str = "") -> None:
        self.providers_config = configs
        self.provider_sources_config: list[dict[str, Any]] = []
        self.provider_settings: dict[str, Any] = {}
        self.default_chat_provider_id = default_id
        self.provider_insts: list[Any] = []
        self.inst_map: dict[str, Any] = {}
        self.curr_provider_inst: Any = None
        self._mcp_init_task: Any = None
        self.construct_counts: dict[str, int] = {}

    def get_merged_provider_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(cfg)

    async def initialize_all(self) -> None:
        for cfg in self.providers_config:
            if not cfg.get("enable", True):
                continue
            await self.reload(cfg)
        if self.default_chat_provider_id in self.inst_map:
            self.curr_provider_inst = self.inst_map[self.default_chat_provider_id]
        elif self.provider_insts:
            self.curr_provider_inst = self.provider_insts[0]
        self._mcp_init_task = "done"

    async def terminate_provider(self, pid: str) -> None:
        inst = self.inst_map.pop(pid, None)
        if inst is None:
            return
        if inst in self.provider_insts:
            self.provider_insts.remove(inst)
        if self.curr_provider_inst is inst:
            self.curr_provider_inst = None
        if hasattr(inst, "terminate"):
            await inst.terminate()

    async def reload(self, cfg: dict[str, Any]) -> None:
        from astrbot.core.provider.register import provider_cls_map

        pid = cfg["id"]
        await self.terminate_provider(pid)
        if cfg.get("enable", True):
            ptype = cfg["type"]
            if ptype == "openai_chat_completion":
                inst: Any = _DummyOtherVendorProvider(copy.deepcopy(cfg))
            else:
                meta = provider_cls_map[ptype]
                inst = meta.cls_type(cfg, self.provider_settings)
                await inst.initialize()
            self.construct_counts[pid] = self.construct_counts.get(pid, 0) + 1
            self.provider_insts.append(inst)
            self.inst_map[pid] = inst
        if self.curr_provider_inst is None and self.provider_insts:
            self.curr_provider_inst = self.provider_insts[0]


@pytest.fixture
def purge_plugin_modules():
    """Keep the hot reload local to this test, including when initialization fails."""
    import sys

    def snapshot():
        return {
            name: module
            for name, module in sys.modules.copy().items()
            if name in ("main", "agy_provider") or name.startswith("agy_provider.")
        }

    def purge():
        for name in snapshot():
            sys.modules.pop(name, None)

    original = snapshot()
    try:
        yield purge
    finally:
        purge()
        sys.modules.update(original)


async def test_plugin_cold_start_multi_model_hot_reload_and_disable_enable(
    tmp_path: Path, purge_plugin_modules
) -> None:
    import importlib

    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.star import Context
    from astrbot.core.provider.register import provider_cls_map

    import main as main_mod
    from agy_provider.provider import RUNTIME_CONFIG_STORE

    # Star subclass must NOT define __del__ (otherwise AstrBot skips terminate())
    assert "__del__" not in main_mod.Main.__dict__

    # /agy status and /agy reset must each bind ADMIN permission (group itself has none)
    assert not getattr(main_mod.Main.agy, "_agy_test_permissions", ())
    assert filter.PermissionType.ADMIN in getattr(
        main_mod.Main.agy_status, "_agy_test_permissions", ()
    )
    assert filter.PermissionType.ADMIN in getattr(
        main_mod.Main.agy_reset, "_agy_test_permissions", ()
    )

    configs = [
        {"id": "openai/gpt-4o", "type": "openai_chat_completion", "enable": True},
        {"id": "agy_1", "type": "agy_cli_chat_completion", "enable": True, "model": "m1"},
        {"id": "agy_2", "type": "agy_cli_chat_completion", "enable": True, "model": "m2"},
    ]
    pm = _FakeProviderManager(configs, default_id="agy_2")
    ctx = Context()
    ctx.provider_manager = pm  # type: ignore[attr-defined]

    # 1. Cold start: Star.initialize() runs BEFORE ProviderManager.initialize_all()
    star = main_mod.Main(ctx, {"workspace_dir": str(tmp_path / "ws"), "enabled_mcp_servers": []})
    await star.initialize()
    assert "agy_cli_chat_completion" in provider_cls_map
    assert len(pm.inst_map) == 0  # did NOT prematurely reload before pm.initialize()

    await pm.initialize_all()
    assert pm.construct_counts == {"openai/gpt-4o": 1, "agy_1": 1, "agy_2": 1}
    assert pm.inst_map["agy_2"] is pm.curr_provider_inst
    assert pm.provider_insts[pm.provider_insts.index(pm.inst_map["agy_2"])] is pm.inst_map["agy_2"]

    # 2. Hot reload across _purge_modules(): preserve 2nd agy model as curr_provider_inst
    old_agy1 = pm.inst_map["agy_1"]
    old_agy2 = pm.inst_map["agy_2"]
    await star.terminate()
    assert "agy_cli_chat_completion" not in provider_cls_map
    assert "agy_1" not in pm.inst_map and "agy_2" not in pm.inst_map

    purge_plugin_modules()

    reloaded_main = importlib.import_module("main")
    new_star = reloaded_main.Main(
        ctx,
        {"workspace_dir": str(tmp_path / "ws"), "enabled_mcp_servers": ["google_lens"]},
    )
    await new_star.initialize()

    assert pm.inst_map["agy_1"] is not old_agy1
    assert pm.inst_map["agy_2"] is not old_agy2
    # Must restore agy_2, NOT openai/gpt-4o (provider_insts[0]) or agy_1!
    assert pm.curr_provider_inst is pm.inst_map["agy_2"]

    # Check reloaded RUNTIME_CONFIG_STORE reflects updated enabled_mcp_servers
    from agy_provider.provider import RUNTIME_CONFIG_STORE as RELOADED_STORE

    assert RELOADED_STORE.get().enabled_mcp_servers == ("google_lens",)

    # 3. Disable -> user switches to openai/gpt-4o -> Re-enable (without re-import)
    await new_star.terminate()
    assert "agy_cli_chat_completion" not in provider_cls_map
    pm.curr_provider_inst = pm.inst_map["openai/gpt-4o"]

    await new_star.initialize()
    assert "agy_cli_chat_completion" in provider_cls_map
    assert "agy_1" in pm.inst_map and "agy_2" in pm.inst_map
    # Must NEVER overwrite user's non-managed default openai/gpt-4o
    assert pm.curr_provider_inst is pm.inst_map["openai/gpt-4o"]

    # 4. /agy status and /agy reset admin commands
    ev = AstrMessageEvent(is_admin_flag=True)
    status_msgs = [m async for m in new_star.agy_status(ev)]
    status_text = status_msgs[0].get_plain_text()
    assert "agy_1" in status_text and "agy_2" in status_text
    assert "google_lens" in status_text

    reset_msgs = [m async for m in new_star.agy_reset(ev, "cb")]
    assert "熔断器" in reset_msgs[0].get_plain_text()
    reset_all_msgs = [m async for m in new_star.agy_reset(ev, "all")]
    assert "暖进程" in reset_all_msgs[0].get_plain_text()

    await new_star.terminate()
    assert RUNTIME_CONFIG_STORE is not RELOADED_STORE


async def test_main_terminate_isolates_provider_errors_and_unregisters_adapter(
    tmp_path: Path,
) -> None:
    import types

    from astrbot.core.provider.register import provider_cls_map

    import main as main_mod

    pm = _FakeProviderManager([])
    ctx = types.SimpleNamespace(provider_manager=pm)
    star = main_mod.Main(ctx, {"workspace_dir": str(tmp_path / "ws")})  # type: ignore[arg-type]
    await star.initialize()
    assert "agy_cli_chat_completion" in provider_cls_map

    p1 = AgyCliProvider({"id": "agy_a", "type": "agy_cli_chat_completion"}, {}, data_dir=tmp_path)
    p2 = AgyCliProvider({"id": "agy_b", "type": "agy_cli_chat_completion"}, {}, data_dir=tmp_path)
    pm.inst_map["agy_a"] = p1
    pm.inst_map["agy_b"] = p2

    terminated_ids: list[str] = []

    async def flaky_terminate(pid: str) -> None:
        terminated_ids.append(pid)
        if pid == "agy_a":
            raise RuntimeError("simulated terminate error")
        pm.inst_map.pop(pid, None)

    pm.terminate_provider = flaky_terminate  # type: ignore[method-assign]
    await star.terminate()

    assert terminated_ids == ["agy_a", "agy_b"]
    assert "agy_b" not in pm.inst_map
    assert "agy_cli_chat_completion" not in provider_cls_map


async def test_provider_binds_active_event_for_pre_tool_progress_and_skips_stateless(
    tmp_path: Path,
) -> None:
    from agy_provider.config import PluginRuntimeConfig as FreshRuntimeConfig
    from agy_provider.config import RuntimeConfigStore as FreshConfigStore
    from agy_provider.provider import AgyCliProvider as FreshAgyCliProvider
    from agy_provider.provider import bind_active_llm_event, clear_active_llm_event

    class _FakeMsgObj:
        def __init__(self, msg_id: str) -> None:
            self.message_id = msg_id

    class _FakeEvent:
        def __init__(self, umo: str, sess_id: str, msg_id: str) -> None:
            self.unified_msg_origin = umo
            self.session_id = sess_id
            self.message_obj = _FakeMsgObj(msg_id)
            self.sent_chains: list[Any] = []
            self.sent_messages: list[str] = []

        def get_platform_name(self) -> str:
            return "qq_official"

        async def send(self, chain: Any) -> None:
            self.sent_chains.append(chain)
            self.sent_messages.append(chain.get_plain_text())

    def _on_stdin(proc: FakeAgyProcess, _line: str) -> None:
        proc.stdout.feed_json(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "planner_response",
                    "response": "我先查查看。",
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
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "我先查查看。\n查到了，结果是42。",
                    "num_turns": 1,
                },
            }
        )

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        return FakeAgyProcess(on_stdin_line=_on_stdin)

    store = FreshConfigStore(
        FreshRuntimeConfig.from_mapping(
            {
                "executable": "agy",
                "workspace_dir": str(tmp_path / "ws"),
                "send_pre_tool_progress": True,
                "max_concurrent_requests": 3,
            }
        )
    )
    provider = FreshAgyCliProvider(
        {"id": "agy_p", "type": "agy_cli_chat_completion", "model": "m1"},
        {},
        config_store=store,
        data_dir=tmp_path / "data",
        process_factory=factory,
        temp_dir=tmp_path / "temp",
    )

    ev = _FakeEvent("agy-cli:FriendMessage:u1", "u1", "ROBOT1.0_MSG_123")
    clear_active_llm_event()
    bind_active_llm_event((ev.unified_msg_origin, ev.session_id), ev, reply_with_quote=True)

    # 1. Stateless call (persist=False) must NOT consume the chat session's event
    stateless_resp = await provider.text_chat(
        prompt="caption", session_id=ev.unified_msg_origin, persist=False
    )
    assert ev.sent_messages == []
    assert "我先查查看。" in (stateless_resp.completion_text or "")

    # 2. Stateful chat call consumes event, pushes quoted progress, and returns deduped final
    chat_resp = await provider.text_chat(prompt="go", session_id=ev.unified_msg_origin)
    assert ev.sent_messages == ["我先查查看。"]
    assert len(ev.sent_chains) == 1
    assert getattr(ev.sent_chains[0].chain[0], "id", None) == "ROBOT1.0_MSG_123"
    assert chat_resp.completion_text == "查到了，结果是42。"

    # 2b. reply_with_quote=False (host default) omits Reply component
    ev.sent_messages.clear()
    ev.sent_chains.clear()
    bind_active_llm_event((ev.unified_msg_origin,), ev, reply_with_quote=False)
    chat_resp_no_quote = await provider.text_chat(prompt="go-nq", session_id=ev.unified_msg_origin)
    assert ev.sent_messages == ["我先查查看。"]
    assert len(ev.sent_chains) == 1
    assert len(ev.sent_chains[0].chain) == 1
    assert chat_resp_no_quote.completion_text == "查到了，结果是42。"

    # 2c. Same-group concurrent tasks are isolated by ContextVar (zero cross-quote)
    ev_a = _FakeEvent("agy-cli:GroupMessage:G1", "G1", "MSG_A_101")
    ev_b = _FakeEvent("agy-cli:GroupMessage:G1", "G1", "MSG_B_102")
    both_bound = asyncio.Event()
    bound_cnt = 0

    async def _run_group_user(user_ev: _FakeEvent, prompt: str) -> Any:
        nonlocal bound_cnt
        bind_active_llm_event(
            (user_ev.unified_msg_origin, user_ev.session_id), user_ev, reply_with_quote=True
        )
        bound_cnt += 1
        if bound_cnt == 2:
            both_bound.set()
        await asyncio.wait_for(both_bound.wait(), timeout=1.0)
        return await provider.text_chat(prompt=prompt, session_id=user_ev.unified_msg_origin)

    r_a, r_b = await asyncio.gather(
        _run_group_user(ev_a, "from A"),
        _run_group_user(ev_b, "from B"),
    )
    assert r_a.completion_text == "查到了，结果是42。"
    assert r_b.completion_text == "查到了，结果是42。"
    assert getattr(ev_a.sent_chains[0].chain[0], "id", None) == "MSG_A_101"
    assert getattr(ev_b.sent_chains[0].chain[0], "id", None) == "MSG_B_102"

    # 2d. text_chat_stream() preserves native streaming chunks and never pushes via event.send
    ev_stream = _FakeEvent("agy-cli:FriendMessage:u_stream", "u_stream", "MSG_STREAM")
    bind_active_llm_event((ev_stream.unified_msg_origin,), ev_stream, reply_with_quote=True)
    stream_items = [
        item
        async for item in provider.text_chat_stream(
            prompt="stream-go", session_id=ev_stream.unified_msg_origin
        )
    ]
    assert ev_stream.sent_messages == []
    assert any(item.is_chunk for item in stream_items)
    assert stream_items[-1].is_chunk is False
    clear_active_llm_event()

    # 3. Disabled switch skips event push completely
    store.update(
        {
            "executable": "agy",
            "workspace_dir": str(tmp_path / "ws"),
            "send_pre_tool_progress": False,
        }
    )
    ev.sent_messages.clear()
    bind_active_llm_event((ev.unified_msg_origin,), ev, reply_with_quote=True)
    off_resp = await provider.text_chat(prompt="go2", session_id=ev.unified_msg_origin)
    assert ev.sent_messages == []
    assert "我先查查看。" in (off_resp.completion_text or "")

    clear_active_llm_event()
    await provider.terminate()


async def test_on_agy_llm_request_skips_progress_binding_when_reply_content_safety_enabled() -> (
    None
):
    """When AstrBot reply content safety is enabled, skip binding early progress sender."""
    from types import SimpleNamespace

    import main as plugin_main
    from agy_provider.provider import (
        bind_active_llm_event,
        clear_active_llm_event,
        consume_active_llm_event,
    )

    cfg_holder: dict[str, Any] = {
        "content_safety": {"also_use_in_response": True},
        "platform_settings": {"reply_with_quote": True},
    }

    class _FakeCtx:
        def get_config(self, *, umo: str | None = None) -> dict[str, Any]:
            del umo
            return cfg_holder

    class _FakeEvt:
        unified_msg_origin = "agy-cli:GroupMessage:G_SAFE"
        session_id = "G_SAFE"

        def get_platform_name(self) -> str:
            return "aiocqhttp"

    fake_plugin = SimpleNamespace(context=_FakeCtx())
    req = SimpleNamespace(session_id="G_SAFE")
    ev = _FakeEvt()

    # Pre-bind a stale event to confirm on_agy_llm_request actively clears it when skipping
    bind_active_llm_event(("G_SAFE",), ev, reply_with_quote=True)
    await plugin_main.Main.on_agy_llm_request(fake_plugin, ev, req)  # type: ignore[arg-type]
    assert consume_active_llm_event("G_SAFE") is None

    # Disabling reply content safety restores normal binding with reply_with_quote=True
    cfg_holder["content_safety"]["also_use_in_response"] = False
    await plugin_main.Main.on_agy_llm_request(fake_plugin, ev, req)  # type: ignore[arg-type]
    consumed = consume_active_llm_event("G_SAFE")
    assert consumed == (ev, True)
    clear_active_llm_event()


async def test_text_only_provider_skips_qq_forward_image_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """modalities=['text'] must not download QQ forwarded image URLs while keeping text intact."""
    import json

    from agy_provider.config import PluginRuntimeConfig, RuntimeConfigStore
    from agy_provider.media import CachedMedia, MediaCacheManager
    from agy_provider.provider import AgyCliProvider

    ingest_calls: list[str] = []

    async def _fake_ingest(self: Any, source: str, *, proxy: str = "") -> CachedMedia:
        del self, proxy
        ingest_calls.append(source)
        return CachedMedia(
            path=tmp_path / "img.jpg",
            relative_path=".media_cache/img.jpg",
            read_path=str(tmp_path / "img.jpg"),
            size_bytes=123,
            mime_type="image/jpeg",
        )

    monkeypatch.setattr(MediaCacheManager, "ingest", _fake_ingest)

    captured_prompts: list[str] = []

    def _on_stdin(proc: FakeAgyProcess, line: str) -> None:
        msg = json.loads(line)
        captured_prompts.append(msg["message"]["content"])
        proc.stdout.feed_json({"event": "init", "init": {"conversation_id": "cid-txt"}})
        proc.stdout.feed_json(
            {"event": "result", "result": {"status": "SUCCESS", "response": "ok", "num_turns": 1}}
        )

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        return FakeAgyProcess(on_stdin_line=_on_stdin)

    roots = McpDiscoveryRoots(
        workspace_dir=tmp_path / "ws",
        global_config_dir=tmp_path / "global_cfg",
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "global_settings.json",
    )
    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping(
            {"executable": "agy", "workspace_dir": str(tmp_path / "ws")}
        )
    )
    forward_prompt = (
        "[转发消息]\n"
        "[附件1] 类型:图片 文件名:a.jpg "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=EHR_TEXT_ONLY\n"
        "请总结上面这段文字"
    )

    # 1. Pure text provider skips forward image download and keeps text intact
    text_provider = AgyCliProvider(
        {"id": "agy_text_only", "model": "gemini-3.8-flash", "modalities": ["text"]},
        {},
        config_store=store,
        data_dir=tmp_path / "data_text",
        process_factory=factory,
        mcp_discovery_roots=roots,
    )
    resp = await text_provider.text_chat(prompt=forward_prompt, session_id="s-text-only")
    assert resp.completion_text == "ok"
    assert ingest_calls == []
    assert "请总结上面这段文字" in captured_prompts[-1]
    assert "[附图" not in captured_prompts[-1]
    await text_provider.terminate()

    # 2. Default image-capable provider still downloads forward image URL
    mm_provider = AgyCliProvider(
        {"id": "agy_mm", "model": "gemini-3.8-flash", "modalities": ["text", "image"]},
        {},
        config_store=store,
        data_dir=tmp_path / "data_mm",
        process_factory=factory,
        mcp_discovery_roots=roots,
    )
    resp_mm = await mm_provider.text_chat(prompt=forward_prompt, session_id="s-mm")
    assert resp_mm.completion_text == "ok"
    assert len(ingest_calls) == 1
    assert "[附图 1:" in captured_prompts[-1]
    await mm_provider.terminate()


async def test_agy_status_reports_per_provider_mcp_override(tmp_path: Path) -> None:
    import types

    from astrbot.api.event import AstrMessageEvent

    import main as main_mod

    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping(
            {
                "workspace_dir": str(tmp_path / "ws"),
                "enabled_mcp_servers": ["memewiki"],
            }
        )
    )
    p_default = AgyCliProvider(
        {"id": "agy_chat", "type": "agy_cli_chat_completion", "model": "gemini-4-hydrogen-high"},
        {},
        config_store=store,
        data_dir=tmp_path / "d1",
    )
    p_caption = AgyCliProvider(
        {
            "id": "agy_caption",
            "type": "agy_cli_chat_completion",
            "model": "gemini-3.8-flash",
            "custom_extra_body": {"enabled_mcp_servers": []},
        },
        {},
        config_store=store,
        data_dir=tmp_path / "d2",
    )

    st_default = p_default.get_status()
    assert st_default["enabled_mcp_servers"] == ["memewiki"]
    assert st_default["mcp_servers_overridden"] is False

    st_caption = p_caption.get_status()
    assert st_caption["enabled_mcp_servers"] == []
    assert st_caption["mcp_servers_overridden"] is True

    pm = _FakeProviderManager([])
    pm.inst_map["agy_chat"] = p_default
    pm.inst_map["agy_caption"] = p_caption
    ctx = types.SimpleNamespace(provider_manager=pm)
    star = main_mod.Main(
        ctx,
        {"workspace_dir": str(tmp_path / "ws"), "enabled_mcp_servers": ["memewiki"]},
    )  # type: ignore[arg-type]

    ev = AstrMessageEvent(is_admin_flag=True)
    status_msgs = [m async for m in star.agy_status(ev)]
    status_text = status_msgs[0].get_plain_text()
    assert "agy_caption" in status_text
    assert "mcp=(none)" in status_text

    await p_default.terminate()
    await p_caption.terminate()


async def test_text_chat_preserves_slash_command_before_internal_media_path(
    tmp_path: Path,
) -> None:
    """Public text_chat() sanitizes internal cache paths without swallowing earlier /commands."""
    from tests.test_runner import FakeAgyProcess

    reply_with_path = (
        "请用 /agy status 检查附件 "
        "C:/Users/Alice Smith/.astrbot/data/plugin_data/astrbot_plugin_agy_cli/"
        "media_sessions/e_22b3ffd011554bc4/img_e52c9cc740e54b33.png，然后重试。"
    )

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        return FakeAgyProcess(
            scripted_turns=[
                [
                    {"event": "init", "conversation_id": "cid-san"},
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_index": 1,
                            "step_type": "agent_response",
                            "state": "DONE",
                            "text_delta": reply_with_path,
                        },
                    },
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "cid-san",
                            "status": "SUCCESS",
                            "response": reply_with_path,
                        },
                    },
                ]
            ]
        )

    roots = McpDiscoveryRoots(
        workspace_dir=tmp_path / "ws",
        global_config_dir=tmp_path / "global_cfg",
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "global_settings.json",
    )
    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping(
            {"executable": "agy", "workspace_dir": str(tmp_path / "ws")}
        )
    )
    provider = AgyCliProvider(
        {"id": "agy_san", "model": "gemini-4-hydrogen-high"},
        {},
        config_store=store,
        data_dir=tmp_path / "data",
        process_factory=factory,
        mcp_discovery_roots=roots,
    )
    try:
        resp = await provider.text_chat(prompt="check", session_id="s-san")
        assert resp.completion_text == "请用 /agy status 检查附件，然后重试。"
        assert "/agy status 检查附件" in resp.completion_text
        assert "media_sessions" not in resp.completion_text
    finally:
        await provider.terminate()


async def test_proactive_bare_session_id_canonicalizes_to_umo_and_reuses_warm_process(
    tmp_path: Path,
) -> None:
    """Proactive replies passing bare event.session_id must share the UMO warm process."""
    from types import SimpleNamespace

    import main as plugin_main
    from agy_provider.config import PluginRuntimeConfig as FreshRuntimeConfig
    from agy_provider.config import RuntimeConfigStore as FreshConfigStore
    from agy_provider.provider import AgyCliProvider as FreshAgyCliProvider
    from agy_provider.provider import clear_canonical_session
    from agy_provider.security import McpDiscoveryRoots as FreshMcpDiscoveryRoots
    from tests.test_runner import FakeAgyProcess

    spawned: list[FakeAgyProcess] = []

    def _turn(text: str) -> list[dict[str, Any]]:
        return [
            {"event": "init", "conversation_id": "cid-proactive"},
            {
                "event": "result",
                "result": {
                    "conversation_id": "cid-proactive",
                    "status": "SUCCESS",
                    "response": text,
                },
            },
        ]

    async def factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        proc = FakeAgyProcess(scripted_turns=[_turn("r1"), _turn("r2"), _turn("r3")])
        spawned.append(proc)
        return proc

    roots = FreshMcpDiscoveryRoots(
        workspace_dir=tmp_path / "ws",
        global_config_dir=tmp_path / "global_cfg",
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "global_settings.json",
    )
    store = FreshConfigStore(
        FreshRuntimeConfig.from_mapping(
            {"executable": "agy", "workspace_dir": str(tmp_path / "ws")}
        )
    )
    provider = FreshAgyCliProvider(
        {"id": "agy_group", "model": "gemini-4-hydrogen-high"},
        {},
        config_store=store,
        data_dir=tmp_path / "data",
        process_factory=factory,
        mcp_discovery_roots=roots,
    )
    umo = "agy-cli:GroupMessage:GROUP42"
    bare = "GROUP42"
    event = SimpleNamespace(
        unified_msg_origin=umo,
        session_id=bare,
        get_platform_name=lambda: "qq_official",
    )
    fake_plugin = SimpleNamespace(context=SimpleNamespace(get_config=lambda **_: {}))
    try:
        # Turn 1: @mention path passes full UMO
        await plugin_main.Main.on_agy_llm_request(
            fake_plugin,  # type: ignore[arg-type]
            event,  # type: ignore[arg-type]
            SimpleNamespace(session_id=umo),
        )
        r1 = await provider.text_chat(prompt="hello", session_id=umo)
        assert r1.completion_text == "r1"
        assert len(spawned) == 1

        # Turn 2: proactive reply passes bare group_id, with an interleaved stateless compression
        await plugin_main.Main.on_agy_llm_request(
            fake_plugin,  # type: ignore[arg-type]
            event,  # type: ignore[arg-type]
            SimpleNamespace(session_id=bare),
        )
        comp = await provider.text_chat(prompt="summarize", session_id=None, persist=False)
        assert comp.completion_text == "r1"
        assert len(spawned) == 2

        history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "r1"}]
        r2 = await provider.text_chat(prompt="follow-up", contexts=history, session_id=bare)
        assert r2.completion_text == "r2"
        # Reused Turn 1's warm process instead of spawning a duplicate bare-key warm process
        assert len(spawned) == 2
        status = provider.get_status()["pool"]
        assert status["warm_count"] == 1
        assert status["warm_sessions"][0]["num_turns"] == 2

        # Turn 3: streaming proactive reply also reuses the same warm process
        await plugin_main.Main.on_agy_llm_request(
            fake_plugin,  # type: ignore[arg-type]
            event,  # type: ignore[arg-type]
            SimpleNamespace(session_id=bare),
        )
        history2 = [
            *history,
            {"role": "user", "content": "follow-up"},
            {"role": "assistant", "content": "r2"},
        ]
        chunks = [
            item
            async for item in provider.text_chat_stream(
                prompt="stream-next", contexts=history2, session_id=bare
            )
        ]
        assert chunks[-1].completion_text == "r3"
        assert len(spawned) == 2
        assert provider.get_status()["pool"]["warm_sessions"][0]["num_turns"] == 3
    finally:
        clear_canonical_session()
        await provider.terminate()
