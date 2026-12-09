"""Exercise the real host wrapper and generator across the side-effect boundary."""

import asyncio
import atexit
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_root = tempfile.TemporaryDirectory(prefix="astrbot_bridge_execution_")
os.environ["ASTRBOT_ROOT"] = _root.name
atexit.register(_root.cleanup)

from astrbot.core.agent.run_context import ContextWrapper  # noqa: E402
from astrbot.core.agent.tool import FunctionTool  # noqa: E402
from astrbot.core.message.interactive_ui import ViewResult  # noqa: E402
from astrbot.core.message.message_event_result import MessageEventResult  # noqa: E402
from astrbot.core.provider.func_tool_manager import FunctionToolManager  # noqa: E402

from agy_provider.bridge_executor import execute_bridge_tool  # noqa: E402
from agy_provider.bridge_service import ActiveTurnBinding  # noqa: E402


class Event:
    plugins_name = []

    def __init__(self):
        self.result = object()
        self.send = AsyncMock()

    def clear_result(self):
        self.result = None

    def set_result(self, value):
        self.result = value

    def get_result(self):
        return self.result

    def is_stopped(self):
        return False


class TestWrappedLocalExecution(unittest.IsolatedAsyncioTestCase):
    async def test_multiple_host_yields_and_view_result(self):
        async def callback(event):
            yield MessageEventResult().message("first")
            yield MessageEventResult().message("second")
            yield ViewResult(name="card", data={}, text="fallback text")

        manager = FunctionToolManager()
        manager._check_tool_permission = AsyncMock(return_value=None)
        manager.func_list.append(
            FunctionTool(
                name="demo", description="sample", parameters={"type": "object"}, handler=callback
            )
        )
        wrapper = manager.get_full_tool_set().get_tool("demo")
        for reviewed in (False, True):
            with self.subTest(reviewed=reviewed):
                event = Event()
                original = event.get_result()
                run = ContextWrapper(
                    context=SimpleNamespace(
                        event=event, context=SimpleNamespace(get_llm_tool_manager=lambda: manager)
                    )
                )
                turn = ActiveTurnBinding(
                    "1",
                    "group",
                    event,
                    run,
                    {"demo": wrapper},
                    time.monotonic() + 5,
                    asyncio.Event(),
                    None,
                    reviewed,
                    ("qq", "group", "member"),
                )
                with patch(
                    "astrbot.core.message.interactive_ui.emit_view", new_callable=AsyncMock
                ) as emit:
                    result = await execute_bridge_tool(
                        SimpleNamespace(allowed_tool_names={"demo"}),
                        turn,
                        "demo",
                        {},
                        asyncio.Event(),
                    )
                self.assertFalse(result["isError"], result)
                emit.assert_not_awaited()
                answer = result["content"][0]["text"]
                self.assertIn("fallback text", answer)
                if reviewed:
                    event.send.assert_not_awaited()
                    self.assertIn("first\nsecond", answer)
                else:
                    self.assertEqual(
                        [call.args[0].get_plain_text() for call in event.send.await_args_list],
                        ["first", "second"],
                    )
                self.assertIs(event.get_result(), original)
        self.assertEqual(manager._check_tool_permission.await_count, 2)
