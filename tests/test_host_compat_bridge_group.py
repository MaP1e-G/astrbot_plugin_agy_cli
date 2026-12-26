"""Production provider group turns with real host events, permissions, HTTP and an OS process."""

import asyncio
import atexit
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_root = tempfile.TemporaryDirectory(prefix="astrbot_group_bridge_")
os.environ["ASTRBOT_ROOT"] = _root.name
atexit.register(_root.cleanup)

from aiohttp import ClientSession  # noqa: E402
from astrbot.core import resource_settings  # noqa: E402
from astrbot.core.agent.run_context import ContextWrapper  # noqa: E402
from astrbot.core.agent.tool import FunctionTool, ToolSet  # noqa: E402
from astrbot.core.astr_agent_runtime.tools.message_tools import GetGroupMessageHistoryTool  # noqa: E402
from astrbot.core.platform.astr_message_event import AstrMessageEvent  # noqa: E402
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember  # noqa: E402
from astrbot.core.platform.message_type import MessageType  # noqa: E402
from astrbot.core.platform.platform_metadata import PlatformMetadata  # noqa: E402
from astrbot.core.provider.entities import ProviderRequest  # noqa: E402
from astrbot.core.provider.func_tool_manager import FunctionToolManager  # noqa: E402
from astrbot.core.star.star import star_map  # noqa: E402
from astrbot.core.utils.plugin_scope import current_plugin_id  # noqa: E402

from agy_provider.bridge_context import capture_request, capture_run  # noqa: E402
from agy_provider.bridge_executor import execute_bridge_tool  # noqa: E402
from agy_provider.bridge_service import BridgeService  # noqa: E402
from agy_provider.config import PluginRuntimeConfig, RuntimeConfigStore  # noqa: E402
from agy_provider.provider import AgyCliProvider  # noqa: E402
from agy_provider.security import McpDiscoveryRoots  # noqa: E402

# Each turn exposes its real PID in a chunk, then delivers a terminal result.
_CLI = """
import json, os, sys
for line in sys.stdin:
    print(json.dumps({"event":"assistant","delta":str(os.getpid())}), flush=True)
    print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"ok"}}), flush=True)
"""


def group_event(sender, role):
    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.group_id = "42"
    message.sender = MessageMember(sender, sender)
    message.message = []
    event = AstrMessageEvent("lookup", message, PlatformMetadata("qq", "", "account"), "42")
    event.role = role
    event.plugins_name = []
    return event


class TestGroupProvider(unittest.IsolatedAsyncioTestCase):
    async def test_group_members_share_pid_and_recheck_policy_on_every_call(self):
        await self._check_group_turns(group_event("A", "member"), group_event("B", "admin"))

    async def test_onebot_group_members_recheck_policy_on_shared_pid(self):
        from tests.test_host_compat_onebot import onebot_event

        alice, bob = await onebot_event(101), await onebot_event(102)
        alice.plugins_name = bob.plugins_name = []
        bob.role = "admin"
        await self._check_group_turns(alice, bob)

    async def _check_group_turns(self, alice, bob):
        received = []

        async def read_group(event):
            self.assertEqual(current_plugin_id.get(), "group_reader")
            received.append(event)
            return event.get_group_id()

        forbidden = AsyncMock(return_value="unexpected")
        history = GetGroupMessageHistoryTool()
        lookup = FunctionTool(
            name="third_party_group_read",
            description="Read group id",
            parameters={"type": "object"},
            handler=read_group,
            handler_module_path="data.plugins.group_reader.main",
        )
        self.enterContext(
            patch.dict(
                star_map,
                {
                    lookup.handler_module_path: SimpleNamespace(
                        name="group_reader", plugin_id="group_reader"
                    )
                },
            )
        )
        admin = FunctionTool(
            name="admin_only",
            description="Admin tool",
            parameters={"type": "object"},
            handler=forbidden,
        )
        manager = FunctionToolManager()
        private_only = FunctionTool(
            name="private_only",
            description="Private tool",
            parameters={"type": "object"},
            handler=forbidden,
        )
        manager.func_list.extend([history, lookup, admin, private_only])
        tools = manager.get_full_tool_set()
        admin_key = resource_settings.tool_ref(admin).key
        lookup_key = resource_settings.tool_ref(lookup).key
        self.assertEqual(lookup_key, "plugin/group_reader/tools/third_party_group_read")
        policies = {admin_key: {"permission": "admin"}}

        async def get_setting(scope, owner, key, default=None):
            if scope == resource_settings.SETTINGS_SCOPE and owner == "global":
                return policies.get(key, default)
            return default

        self.enterContext(patch.object(resource_settings.sp, "get_async", get_setting))
        # An empty legacy preference can be stored as null on an upgraded host.
        self.enterContext(
            patch.object(resource_settings.sp, "global_get", AsyncMock(return_value=None))
        )
        checker = self.enterContext(
            patch.object(manager, "_check_tool_permission", wraps=manager._check_tool_permission)
        )
        records = AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=1,
                    sender_id=alice.get_sender_id(),
                    sender_name="A",
                    created_at=datetime.now(UTC),
                    content={"message": [{"type": "plain", "text": "shared record"}]},
                )
            ]
        )
        host = SimpleNamespace(
            get_config=lambda **_: {
                "provider_ltm_settings": {"group_message_history_enable": True}
            },
            get_llm_tool_manager=lambda: manager,
            message_history_manager=SimpleNamespace(get=records),
        )
        service = BridgeService(execute_bridge_tool, lambda *_: [])
        self.assertTrue(await service.start())
        self.addAsyncCleanup(service.stop)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        workspace = root / "workspace"
        settings = PluginRuntimeConfig.from_mapping(
            {
                "workspace_dir": str(workspace),
                "executable": "agy",
                "bridge_enabled": True,
                "bridge_allow_group_chat": True,
                "enabled_bridge_tools": [private_only.name],
                "enabled_group_bridge_tools": [history.name, lookup.name, admin.name],
            }
        )
        launches = []

        async def launch(*_args, **kwargs):
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-S",
                "-u",
                "-c",
                _CLI,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **kwargs,
            )
            launches.append((proc, kwargs["env"]))
            return proc

        provider = AgyCliProvider(
            {"id": "group_provider", "type": "agy_cli_chat_completion", "model": "demo"},
            {},
            config_store=RuntimeConfigStore(settings),
            data_dir=root / "data",
            temp_dir=root / "temp",
            process_factory=launch,
            mcp_discovery_roots=McpDiscoveryRoots(
                workspace, root / "global", root / "plugins", root / "settings.json"
            ),
        )
        self.addAsyncCleanup(provider.terminate)
        client = await self.enterAsyncContext(ClientSession(base_url=service.url))
        headers = {}

        async def call(name):
            data = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": {}},
            }
            async with client.post("/bridge/mcp", json=data, headers=headers) as response:
                self.assertEqual(response.status, 200)
                return (await response.json())["result"]

        conversation = []
        for event in (alice, bob):
            visible = (
                tools
                if event is bob
                else ToolSet(tools=[tool for tool in tools.tools if tool.name != history.name])
            )
            run = ContextWrapper(context=SimpleNamespace(event=event, context=host), tools=visible)
            req = ProviderRequest(
                prompt="lookup", session_id=event.unified_msg_origin, func_tool=tools
            )
            capture_request(event, req, host, False, service)
            capture_run(event, run)
            stream = provider.text_chat_stream(
                prompt=req.prompt, contexts=list(conversation), session_id=req.session_id
            )
            try:
                chunk = await anext(stream)
                self.assertTrue(chunk.is_chunk)
                self.assertEqual(len(launches), 1)
                self.assertEqual(chunk.completion_text, str(launches[0][0].pid))
                if event is alice:
                    async with client.post(
                        "/bridge/handshake",
                        json={"bootstrap_token": launches[0][1]["AGY_BRIDGE_BOOTSTRAP_TOKEN"]},
                    ) as response:
                        self.assertEqual(response.status, 200)
                        headers["Authorization"] = (
                            "Bearer " + (await response.json())["process_token"]
                        )
                result = await call(lookup.name)
                self.assertFalse(result["isError"], result)
                self.assertEqual(result["content"][0]["text"], "42")
                self.assertIs(received[-1], event)
                self.assertIs(checker.await_args.args[1], run)
                self.assertTrue((await call(admin.name))["isError"])
                self.assertTrue((await call(private_only.name))["isError"])
                if event is alice:
                    self.assertTrue((await call(history.name))["isError"])
                    records.assert_not_awaited()
                if event is bob:
                    result = await call(history.name)
                    self.assertFalse(result["isError"], result)
                    self.assertIn("shared record", result["content"][0]["text"])
                    self.assertEqual(records.await_args.kwargs["user_id"], bob.unified_msg_origin)
                    self.assertIs(checker.await_args.args[1], run)
                    policies[lookup_key] = {"permission": "admin"}
                    self.assertTrue((await call(lookup.name))["isError"])
                    self.assertEqual(received, [alice, bob])
                    self.assertEqual(bob.role, "admin")
                final = await anext(stream)
                self.assertFalse(final.is_chunk)
                self.assertEqual(final.completion_text, "ok")
                self.assertIsNone(next(iter(service._slots.values())).active_turn)
            finally:
                await stream.aclose()
            conversation.extend(
                [{"role": "user", "content": req.prompt}, {"role": "assistant", "content": "ok"}]
            )
        forbidden.assert_not_awaited()
        self.assertIsNone(launches[0][0].returncode)
