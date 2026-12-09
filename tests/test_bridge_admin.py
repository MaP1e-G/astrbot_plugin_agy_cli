import errno
import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest
from aiohttp import ClientSession, web

import main
from agy_provider import bridge_tools


@pytest.fixture
def admin_star(monkeypatch, tmp_path):
    config = main.RUNTIME_CONFIG_STORE.get()
    monkeypatch.setattr(main, "_resolve_plugin_data_dir", lambda: tmp_path)
    host = SimpleNamespace(get_config=Mock(return_value={}), get_llm_tool_manager=Mock())
    star = main.Main(host, {"bridge_enabled": True, "send_pre_tool_progress": False})
    yield star
    main.RUNTIME_CONFIG_STORE.update(config)


async def command_text(command):
    event = SimpleNamespace(plain_result=str)
    return "\n".join([message async for message in command(event)])


async def test_command_catalog_status_and_credential_redaction(admin_star, monkeypatch, caplog):
    class Tool:
        def __init__(self, name):
            self.name = name

    class Knowledge(Tool):
        def __init__(self):
            super().__init__("astr_kb_search")

    def host_module(path):
        if path.endswith(".knowledge_base_tools"):
            return SimpleNamespace(KnowledgeBaseQueryTool=Knowledge)
        raise ImportError(path)

    monkeypatch.setattr(bridge_tools, "import_module", host_module)
    monkeypatch.setattr(bridge_tools, "FunctionTool", Tool)
    risks = (
        "future_task",
        "send_message_to_user",
        "astrbot_execute_shell",
        "astrbot_shell_session",
        "astrbot_execute_ipython",
        "astrbot_execute_python",
        "astrbot_file_write_tool",
        "astrbot_file_edit_tool",
    )
    blocked = Tool("blocked")
    blocked.active = False
    manager = SimpleNamespace(
        func_list=[Tool(name) for name in (*risks, "lookup", "history", "restricted", "unreadable")]
        + [blocked]
    )
    star = admin_star
    star.context.get_llm_tool_manager.return_value = manager
    star.config["enabled_bridge_tools"] = ["lookup", "missing"]
    star.config["bridge_allow_group_chat"] = True
    star.config["enabled_group_bridge_tools"] = ["history", "restricted", "unreadable", "blocked"]
    from agy_provider import bridge_permissions

    async def policy(tool, host_manager):
        assert host_manager is manager
        return {"restricted": "admin", "unreadable": "policy_unavailable"}.get(tool.name, "")

    monkeypatch.setattr(bridge_permissions, "group_policy_block_reason", policy)
    provider = SimpleNamespace(
        get_status=lambda: {
            "id": "test",
            "model": "model",
            "modalities": ["text"],
            "pool": {"warm_count": 0, "warm_sessions": [], "circuit_breaker": {"open": False}},
            "bridge_tools_overridden": True,
            "enabled_bridge_tools": ["lookup"],
            "group_bridge_tools_overridden": True,
            "enabled_group_bridge_tools": [],
        }
    )
    monkeypatch.setattr(star, "_iter_managed_providers", lambda: [provider])
    caplog.set_level(logging.INFO, logger="astrbot")
    try:
        await star.initialize()
        url = star._bridge.url
        slot = star._bridge.allocate_process_slot("p", "session", ["lookup"], None)
        bootstrap = slot.bootstrap_token
        async with (
            ClientSession() as client,
            client.post(f"{url}/bridge/handshake", json={"bootstrap_token": bootstrap}) as response,
        ):
            process_token = (await response.json())["process_token"]
        status = await command_text(star.agy_status)
        listing = await command_text(star.agy_tools)
        assert (
            f"Agy MCP Bridge listening on {url} (private_whitelist=2, group_whitelist=4)"
            in caplog.text
        )
        assert f"bridge: {url} (enabled, whitelist=2)" in status.splitlines()
        assert "group_bridge: bridge_allow_group_chat=true whitelist=4" in status.splitlines()
        assert " bridge_tools=lookup group_bridge_tools=(none)" in status
        private, group = listing.split(
            "群聊 (enabled_group_bridge_tools, bridge_allow_group_chat=true)\n"
        )
        assert "私聊 (enabled_bridge_tools)\n" in private
        for entry in (
            "[ALLOW] lookup",
            "[DENY] history",
            "[DENY] astr_kb_search",
            "[BLOCKED: inactive] blocked",
            "[MISSING] missing",
        ):
            assert entry in private
        assert "[DENY] lookup" in group and "[ALLOW] history" in group
        group_lines = group.splitlines()
        for name, reason in (("restricted", "admin"), ("unreadable", "policy_unavailable")):
            assert any(
                line.startswith(f"[BLOCKED: {reason}] {name} ") and "[LISTED]" in line
                for line in group_lines
            )
        assert any(
            line.startswith("[BLOCKED: inactive] blocked ") and "[LISTED]" in line
            for line in group_lines
        )
        for name in risks:
            line = next(s for s in listing.splitlines() if s.startswith(f"[DENY] {name} "))
            assert "[HIGH-RISK]" in line
        assert url in listing and url in caplog.text
        for secret in (bootstrap, process_token):
            assert secret and secret not in listing + status + caplog.text
    finally:
        await star.terminate()


async def test_bind_failure_has_actionable_safe_reason(admin_star, monkeypatch, caplog):
    marker = "private-exception-value"
    monkeypatch.setattr(
        web.TCPSite, "start", AsyncMock(side_effect=OSError(errno.EADDRINUSE, marker))
    )
    try:
        await admin_star.initialize()
        reason = admin_star._bridge.last_error
        assert reason and "EADDRINUSE" in reason
        status = await command_text(admin_star.agy_status)
        assert f"bridge: enabled (bind failed: {reason})" in status.splitlines()
        assert marker not in status + caplog.text
    finally:
        await admin_star.terminate()


async def test_status_shows_model_override_with_group_switch_off(admin_star, tmp_path, monkeypatch):
    from tests.test_provider import _make_provider

    model, _ = _make_provider(
        tmp_path,
        {
            "id": "p",
            "model": "demo",
            "custom_extra_body": {"enabled_group_bridge_tools": ["history"]},
        },
        runtime_overrides={"bridge_enabled": True, "bridge_allow_group_chat": False},
    )
    monkeypatch.setattr(admin_star, "_iter_managed_providers", lambda: [model])
    admin_star.context.get_llm_tool_manager.return_value = SimpleNamespace(func_list=[])
    try:
        await admin_star.initialize()
        status = await command_text(admin_star.agy_status)
        assert "group_bridge: bridge_allow_group_chat=false whitelist=0" in status.splitlines()
        assert "group_bridge_tools=history" in status
        listing = await command_text(admin_star.agy_tools)
        assert (
            "群聊 (enabled_group_bridge_tools, bridge_allow_group_chat=false)"
            in listing.splitlines()
        )
    finally:
        await model.terminate()
        await admin_star.terminate()


async def test_repeat_initialize_disable_and_reload_release_listener(admin_star):
    star = admin_star
    services = []
    try:
        await star.initialize()
        first = star._bridge
        services.append(first)
        await star.initialize()
        second = star._bridge
        services.append(second)
        assert first is not second and not first.url and second.url
        port = urlsplit(second.url).port
        star.config["bridge_enabled"] = False
        await star.initialize()
        assert star._bridge is None and not second.url
        assert "bridge: disabled" in (await command_text(star.agy_status)).splitlines()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
        star.config["bridge_enabled"] = True
        await star.initialize()
        third = star._bridge
        services.append(third)
        await star.terminate()
        assert not third.url
        await star.initialize()
        assert star._bridge.url
    finally:
        await star.terminate()
        for service in services:
            await service.stop()


async def test_disabled_bridge_skips_host_lookup_and_review(admin_star, monkeypatch):
    star = admin_star
    star.config["bridge_enabled"] = False
    review = Mock(side_effect=AssertionError("unexpected response review lookup"))
    monkeypatch.setattr(star, "_review_enabled", review)
    try:
        await star.initialize()
        event = SimpleNamespace(unified_msg_origin="test")
        await star.on_agy_llm_request(event, SimpleNamespace())
        await star.on_agy_agent_begin(event, SimpleNamespace())
        review.assert_not_called()
        star.context.get_config.assert_not_called()
    finally:
        await star.terminate()
