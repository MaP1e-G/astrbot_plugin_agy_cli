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


async def test_private_turn_http_execution_and_port_release(
    tmp_path, monkeypatch, fake_process_factory
):
    import asyncio

    from aiohttp import ClientSession
    from astrbot.api.star import StarTools

    import main
    from agy_provider import bridge_tools
    from tests.conftest import FakeAgyProcess
    from tests.test_provider import _make_provider

    class LocalTool:
        name = "lookup"
        description = "Return this turn's sender"
        parameters = {"type": "object"}

        async def handler(self, event):
            return event.get_sender_id()

    monkeypatch.setattr(bridge_tools, "FunctionTool", LocalTool)
    monkeypatch.setattr(StarTools, "get_data_dir", lambda _: tmp_path / "data")
    ready = asyncio.Event()

    def build(*_):
        return FakeAgyProcess(on_stdin_line=lambda *_: ready.set())

    factory, spawned = fake_process_factory
    cfg = {
        "bridge_enabled": True,
        "enabled_bridge_tools": ["lookup"],
        "send_pre_tool_progress": False,
    }
    manager = SimpleNamespace(_check_tool_permission=AsyncMock(return_value=None))
    host = SimpleNamespace(get_config=lambda **_: {}, get_llm_tool_manager=lambda: manager)
    star = main.Main(host, cfg)
    original = main.RUNTIME_CONFIG_STORE.get()
    provider, _ = _make_provider(
        tmp_path,
        {"id": "p", "model": "demo"},
        runtime_overrides=cfg,
        process_factory=factory(build),
    )
    event = SimpleNamespace(
        unified_msg_origin="private-session",
        is_private_chat=lambda: True,
        get_sender_id=lambda: "alice",
        get_platform_id=lambda: "qq",
        get_result=lambda: None,
        clear_result=lambda: None,
    )
    task = None
    try:
        await star.initialize()
        req = SimpleNamespace(
            session_id="private-session", func_tool=SimpleNamespace(tools=[LocalTool()])
        )
        await star.on_agy_llm_request(event, req)
        capture_run(event, SimpleNamespace(context=SimpleNamespace(context=host, event=event)))
        task = asyncio.create_task(provider.text_chat(prompt="lookup", session_id=req.session_id))
        await asyncio.wait_for(ready.wait(), 4)
        _, kwargs, proc = spawned[0]
        env = kwargs["env"]
        url = env["AGY_BRIDGE_URL"]
        async with ClientSession() as client:
            async with client.post(
                url + "/bridge/handshake",
                json={"bootstrap_token": env["AGY_BRIDGE_BOOTSTRAP_TOKEN"]},
            ) as response:
                token = (await response.json())["process_token"]
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "lookup"}}
            headers = {"Authorization": "Bearer " + token}
            async with client.post(url + "/bridge/mcp", json=rpc, headers=headers) as response:
                result = (await response.json())["result"]
            assert result["content"][0]["text"] == "alice"
            manager._check_tool_permission.assert_awaited_once()
            proc.emit_stdout_event(
                {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
            )
            assert (await asyncio.wait_for(task, 4)).completion_text == "ok"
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
    assert star._bridge is None
