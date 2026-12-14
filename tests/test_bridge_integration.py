"""Host hook and process lifecycle contracts for the MCP bridge."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agy_provider.bridge_context import capture_request, capture_run, consume_context


def test_host_scope_and_session_identity():
    event = SimpleNamespace(unified_msg_origin="qq:group:1", session_id="1")
    tool = SimpleNamespace(name="lookup")
    req = SimpleNamespace(session_id="1", func_tool=SimpleNamespace(tools=[tool]))
    capture_request(event, req, object(), True)
    capture_run(event, SimpleNamespace(context=SimpleNamespace(event=event), tools=None))
    assert consume_context("another") is None
    current = consume_context("1")
    assert current.host_tools_by_name == {}
    assert current.content_safety_response_enabled
    assert consume_context("1") is None

    capture_request(event, req, object(), False)
    legacy_run = SimpleNamespace(context=SimpleNamespace(event=event))
    capture_run(event, legacy_run)
    current = consume_context("qq:group:1")
    assert current.host_tools_by_name == {"lookup": tool}
    assert current.run_context is legacy_run


@pytest.mark.parametrize(
    ("bridge_enabled", "group_enabled", "private", "forwarded"),
    [
        (False, True, False, False),
        (True, False, False, False),
        (True, True, False, True),
        (True, False, True, True),
    ],
)
async def test_provider_selects_chat_context(bridge_enabled, group_enabled, private, forwarded):
    from agy_provider.config import PluginRuntimeConfig, RuntimeConfigStore
    from agy_provider.provider import AgyCliProvider

    pool = SimpleNamespace(run_turn=AsyncMock())
    provider = AgyCliProvider(
        {"id": "p", "model": "demo"},
        {},
        pool=pool,
        config_store=RuntimeConfigStore(
            PluginRuntimeConfig(
                bridge_enabled=bridge_enabled, bridge_allow_group_chat=group_enabled
            )
        ),
    )
    event = SimpleNamespace(
        unified_msg_origin="session",
        is_private_chat=lambda: private,
        get_message_type=lambda: "FriendMessage" if private else "GroupMessage",
        get_sender_id=lambda: "alice",
        get_platform_id=lambda: "qq",
    )
    req = SimpleNamespace(session_id="session", func_tool=SimpleNamespace(tools=[]))
    capture_request(event, req, object(), True, SimpleNamespace(url="http://127.0.0.1:1"))
    capture_run(event, SimpleNamespace(context=SimpleNamespace(event=event)))
    await provider.text_chat(prompt="hello", session_id="session")
    assert (pool.run_turn.await_args.kwargs.get("bridge_context") is not None) is forwarded


@pytest.mark.parametrize(
    "policy",
    [
        None,
        "allowed",
        "disabled",
        "changed",
        "collision",
        "unbound_collision",
        "unbound_denied",
        "legacy_collision",
        "late_collision",
        "replacement",
        "nested",
        "direct_error",
        "direct_eof",
        "direct_timeout",
        "direct_effort",
    ],
)
async def test_private_turn_http_execution_and_port_release(
    tmp_path, monkeypatch, fake_process_factory, policy
):
    import asyncio
    import json
    from contextvars import ContextVar
    from dataclasses import replace
    from pathlib import Path

    from aiohttp import ClientSession
    from astrbot.api.star import StarTools
    from astrbot.core.message.message_event_result import MessageChain

    import main
    from agy_provider import bridge_tools, permission_source
    from agy_provider.permissions import PermissionSet, Profile
    from tests.conftest import FakeAgyProcess
    from tests.test_provider import _make_provider
    from tests.test_runner import _success_events

    current = ContextVar("test_active_event", default=None)
    monkeypatch.setattr(permission_source, "_host_values", lambda: (None, current.get()))
    direct = str(policy).startswith("direct_")
    nested = []

    class LocalTool:
        name = "lookup"
        description = "Return this turn's sender"
        parameters = {"type": "object"}

        async def handler(self, event):
            if policy == "nested":
                nested.append(runtime.permissions.capture()[1])
                await provider.text_chat(prompt="child", session_id="other")
            if direct:
                event.result = MessageChain().message("sent")
                return None
            return event.get_sender_id()

    monkeypatch.setattr(bridge_tools, "FunctionTool", LocalTool)
    monkeypatch.setattr(StarTools, "get_data_dir", lambda _: tmp_path / "data")
    ready = asyncio.Event()

    def build(*_):
        if spawned:
            return FakeAgyProcess(scripted_turns=[_success_events("unexpected retry")])
        return FakeAgyProcess(on_stdin_line=lambda *_: ready.set())

    factory, spawned = fake_process_factory
    cfg = {
        "bridge_enabled": True,
        "enabled_bridge_tools": ["lookup"],
        "send_pre_tool_progress": False,
        "default_effort": "low" if policy == "direct_effort" else "",
    }
    manager = SimpleNamespace(_check_tool_permission=AsyncMock(return_value=None))
    registered = [LocalTool()]
    other = LocalTool()
    other.handler_module_path = "other"
    manager.get_registered_tools = lambda: registered
    host = SimpleNamespace(
        get_config=lambda **_: {},
        get_llm_tool_manager=lambda: manager,
        astrbot_config_mgr=SimpleNamespace(get_conf_info=lambda _: {"id": "club"}),
    )
    star = main.Main(host, cfg)
    original = main.RUNTIME_CONFIG_STORE.get()
    original_permissions = main.RUNTIME_CONFIG_STORE.permissions
    provider, runtime = _make_provider(
        tmp_path,
        {"id": "p", "model": "demo"},
        runtime_overrides=cfg,
        process_factory=factory(build),
    )
    logs = []
    runtime.update(replace(runtime.get(), call_log_enabled=True))
    provider.pool._call_log_recorder = logs.append
    event = SimpleNamespace(
        unified_msg_origin="private-session",
        is_private_chat=lambda: True,
        get_sender_id=lambda: "alice",
        get_platform_id=lambda: "qq",
        _execution_active=True,
        result=None,
        send=AsyncMock(),
        get_result=lambda: event.result,
        clear_result=lambda: setattr(event, "result", None),
    )
    task = None
    try:
        await star.initialize()
        runtime.permissions = main.RUNTIME_CONFIG_STORE.permissions
        if policy and policy not in {"unbound_collision", "unbound_denied"}:
            source = "other" if policy == "changed" else bridge_tools.tool_source(LocalTool())
            allowed = () if policy == "disabled" else ("lookup",)
            profile = Profile(
                "chat",
                "Private",
                (("bridge_tools", allowed), ("read_url", False)),
                (("bridge_tools:lookup", source),) if allowed else (),
            )
            star._policies.save(PermissionSet(profiles=(profile,), bindings=(("club", "chat"),)))
        if policy in {"collision", "unbound_collision", "legacy_collision"}:
            registered.append(other)
        if policy == "legacy_collision":
            del manager.get_registered_tools
            manager.func_list = list(reversed(registered))
        if policy == "replacement":
            registered[:] = [other]
        req = SimpleNamespace(
            session_id="private-session", func_tool=SimpleNamespace(tools=[LocalTool()])
        )
        await star.on_agy_llm_request(event, req)
        current.set(event)
        capture_run(event, SimpleNamespace(context=SimpleNamespace(context=host, event=event)))
        task = asyncio.create_task(provider.text_chat(prompt="lookup", session_id=req.session_id))
        await asyncio.wait_for(ready.wait(), 4)
        _, kwargs, proc = spawned[0]
        env = kwargs.get("env") or {}
        if policy in {
            "disabled",
            "changed",
            "collision",
            "replacement",
            "unbound_collision",
            "legacy_collision",
        }:
            assert "AGY_BRIDGE_URL" not in env
            proc.emit_stdout_event(
                {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
            )
            assert (await asyncio.wait_for(task, 4)).completion_text == "ok"
            assert logs[-1]["capabilities"]["bridge_tools"] == []
            manager._check_tool_permission.assert_not_awaited()
            return
        url = env["AGY_BRIDGE_URL"]
        async with ClientSession() as client:
            async with client.post(
                url + "/bridge/handshake",
                json={"bootstrap_token": env["AGY_BRIDGE_BOOTSTRAP_TOKEN"]},
            ) as response:
                token = (await response.json())["process_token"]
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "lookup"}}
            headers = {"Authorization": "Bearer " + token}
            if policy == "unbound_denied":
                manager._check_tool_permission.return_value = "denied"
                async with client.post(url + "/bridge/mcp", json=rpc, headers=headers) as response:
                    assert (await response.json())["result"]["isError"]
                proc.emit_stdout_event(
                    {"event": "result", "result": {"status": "SUCCESS", "response": ""}}
                )
                final = await asyncio.wait_for(task, 4)
                assert final.role == "assistant" and "未开放" in final.completion_text
                assert len(spawned) == len(proc.stdin_lines) == 1
                event.send.assert_not_awaited()
                return
            if policy == "late_collision":
                registered.append(other)
                async with client.post(url + "/bridge/mcp", json=rpc, headers=headers) as response:
                    assert (await response.json())["result"]["isError"]
                registered.pop()
                rpc["id"] = 2
            async with client.post(url + "/bridge/mcp", json=rpc, headers=headers) as response:
                result = (await response.json())["result"]
            if policy == "nested":
                assert nested == ["club"]
                for cmd, _, _ in spawned:
                    settings = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text())
                    assert "read_url(*)" in settings["permissions"]["deny"]
                assert len(spawned) == 2 and "AGY_BRIDGE_URL" not in spawned[1][1]["env"]
            if direct:
                event.send.assert_awaited_once()
                if policy == "direct_eof":
                    proc.finish(1)
                elif policy == "direct_timeout":

                    async def timeout():
                        raise TimeoutError

                    proc.stdout.readline = timeout
                    proc.emit_stdout_event({"event": "init"})
                else:
                    reason = (
                        "--effort is not supported for model demo"
                        if policy == "direct_effort"
                        else "failed"
                    )
                    proc.emit_stdout_event(
                        {"event": "result", "result": {"status": "ERROR", "error": reason}}
                    )
                final = await asyncio.wait_for(task, 4)
                assert final.role == "assistant" and not final.completion_text
                assert len(spawned) == 1 and len(proc.stdin_lines) == 1
                assert not provider.pool._warm_pool and proc.returncode is not None
                return
            assert result["content"][0]["text"] == "alice"
            manager._check_tool_permission.assert_awaited_once()
            proc.emit_stdout_event(
                {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
            )
            assert (await asyncio.wait_for(task, 4)).completion_text == "ok"
            assert logs[-1]["capabilities"]["bridge_tools"] == ["lookup"]
            assert logs[-1]["capabilities"]["source"] == ("binding" if policy else "inherit")
            assert token not in json.dumps(logs[-1]["capabilities"])
            async with client.post(url + "/bridge/mcp", json=rpc, headers=headers) as response:
                assert (await response.json())["result"]["isError"]
    finally:
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await provider.terminate()
        await star.terminate()
        main.RUNTIME_CONFIG_STORE.update(original)
        main.RUNTIME_CONFIG_STORE.permissions = original_permissions
    assert star._bridge is None
