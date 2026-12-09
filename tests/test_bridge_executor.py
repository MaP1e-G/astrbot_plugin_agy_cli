import asyncio
import base64
import io
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from mcp.types import CallToolResult, ImageContent
from PIL import Image

from agy_provider import bridge_executor as executor
from agy_provider import bridge_tools
from agy_provider.media import MediaCacheManager


class Event:
    def __init__(self):
        self.result = "original"
        self.sent = []

    def get_result(self):
        return self.result

    def clear_result(self):
        self.result = None

    def set_result(self, result):
        self.result = result

    async def send(self, message):
        self.sent.append(message.get_plain_text())


class Tool:
    name = "query"
    description = "query"
    parameters = {"type": "object"}
    handler = None


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(bridge_tools, "FunctionTool", Tool)
    event = Event()
    tool = Tool()
    manager = SimpleNamespace(_check_tool_permission=allow)
    context = SimpleNamespace(get_llm_tool_manager=lambda: manager)
    binding = SimpleNamespace(
        event=event,
        run_context=SimpleNamespace(context=SimpleNamespace(context=context, event=event)),
        host_tools_by_name={"query": tool},
        deadline=time.monotonic() + 30,
        cancel_event=asyncio.Event(),
        exec_lock=asyncio.Lock(),
        media_cache_dir=None,
        content_safety_response_enabled=False,
        had_tool_timeout=False,
        had_tool_cancelled=False,
    )
    slot = SimpleNamespace(allowed_tool_names=("query",))
    return slot, binding, tool, manager


async def allow(*_):
    return None


async def invoke(setup):
    slot, binding, *_ = setup
    return await executor.execute_bridge_tool(slot, binding, "query", {}, asyncio.Event())


@pytest.mark.parametrize("audit", [True, False])
async def test_multi_yield_side_effect_order_and_hook_result_isolation(setup, monkeypatch, audit):
    _, binding, tool, _ = setup
    binding.content_safety_response_enabled = audit

    async def handler(event):
        for text in ("first", "second"):
            event.set_result(MessageChain(chain=[Plain(text)]))
            yield None
        yield CallToolResult(content=[], structuredContent={"count": 2}, isError=True)

    tool.handler = handler
    calls = []

    async def hook(event, name, *args):
        calls.append(name)
        event.set_result("from hook")

    monkeypatch.setattr(executor, "_hook", hook)
    result = await invoke(setup)
    assert result["isError"]
    assert '"count": 2' in result["content"][0]["text"]
    assert binding.event.sent == ([] if audit else ["first", "second"])
    assert calls == ["OnUsingLLMToolEvent", "OnLLMToolRespondEvent"]
    assert binding.event.get_result() == "original"


@pytest.mark.parametrize("denied", ["allowlist", "scope", "permission", "unknown_proxy", "schema"])
async def test_denied_checks_do_not_enter_handler(setup, denied):
    slot, binding, tool, mgr = setup
    invoked = []

    async def handler(event):
        invoked.append(event)
        return "unexpected"

    tool.handler = handler
    if denied == "allowlist":
        slot.allowed_tool_names = ()
    elif denied == "scope":
        binding.host_tools_by_name = {}
    elif denied == "permission":

        async def deny(*args):
            return "Permission denied"

        mgr._check_tool_permission = deny
    elif denied == "schema":
        tool.parameters = {"type": "object", "required": ["required"]}
    else:
        tool._wrapped = Tool()
    assert (await invoke(setup))["isError"]
    assert invoked == []


@pytest.mark.parametrize("where", ["queue", "permission"])
async def test_timeout_bounds_lock_and_permission(setup, where):
    _, binding, tool, mgr = setup
    calls = []

    async def handler(event):
        calls.append(event)
        return "unexpected"

    tool.handler = handler
    if where == "queue":
        await binding.exec_lock.acquire()
    else:

        async def hang(*args):
            await asyncio.Future()

        mgr._check_tool_permission = hang
    binding.deadline = time.monotonic() + 0.05
    assert (await asyncio.wait_for(invoke(setup), 1))["isError"]
    assert binding.had_tool_timeout and calls == []


async def test_image_result_is_ingested_under_the_bound_session(setup, tmp_path):
    _, binding, tool, _ = setup
    binding.media_cache_dir = tmp_path / "s_1"
    old = tmp_path / "s_old" / "old.png"
    old.parent.mkdir()
    old.write_bytes(b"old")
    os.utime(old, (1, 1))
    protected = tmp_path / "s_active"
    protected.mkdir()
    os.utime(protected, (1, 1))
    binding.media_cache = MediaCacheManager(
        binding.media_cache_dir,
        max_files=1,
        max_bytes_mb=1,
        prune_root=tmp_path,
        protected_dirs=[protected],
        use_abs_read_path=True,
    )
    buffer = io.BytesIO()
    Image.new("RGB", (3, 2)).save(buffer, format="PNG")
    asset = ImageContent(
        type="image", data=base64.b64encode(buffer.getvalue()).decode(), mimeType="image/png"
    )

    async def handler(event):
        return CallToolResult(content=[asset])

    tool.handler = handler
    response = await invoke(setup)
    assert not response["isError"]
    (image_file,) = binding.media_cache_dir.glob("*.png")
    assert image_file.as_posix() in response["content"][0]["text"]
    assert not old.exists()
    assert protected.is_dir()


@pytest.mark.parametrize(
    ("capabilities", "allowed"),
    [
        ("legacy", True),
        ("modern", False),
        ("no_manager", False),
        ("wrapped", False),
        ("broken_checker", False),
    ],
)
@pytest.mark.parametrize("is_group", [False, True])
async def test_permission_subsystem_capability(setup, monkeypatch, capabilities, allowed, is_group):
    _, binding, raw, manager = setup
    binding.is_group_chat = is_group
    del manager._check_tool_permission
    module = "astrbot.core.resource_settings"
    monkeypatch.setitem(sys.modules, module, None)
    if capabilities == "modern":
        monkeypatch.setitem(
            sys.modules, module, SimpleNamespace(tool_ref=lambda _: SimpleNamespace(key="x"))
        )
    elif capabilities == "no_manager":
        binding.run_context.context.context.get_llm_tool_manager = lambda: None
    elif capabilities == "wrapped":

        class Guard(Tool):
            _wrapped = raw
            _mgr = manager
            resource_ref = SimpleNamespace(key="x")

        monkeypatch.setattr(bridge_tools, "_PermissionGuardedTool", Guard)
        binding.host_tools_by_name["query"] = Guard()
    elif capabilities == "broken_checker":
        manager._check_tool_permission = None

    calls = []

    async def handler(event):
        calls.append(event)
        return "ok"

    raw.handler = handler
    answer = await invoke(setup)
    assert answer["isError"] is not allowed
    assert calls == ([binding.event] if allowed else [])


@pytest.fixture
def group_resources(monkeypatch):
    resources = SimpleNamespace(
        SETTINGS_SCOPE="global_resource_settings",
        tool_ref=lambda _: SimpleNamespace(key="astrbot/tools/query"),
        sp=SimpleNamespace(get_async=AsyncMock(return_value={})),
        legacy_setting=AsyncMock(return_value={}),
    )
    monkeypatch.setitem(sys.modules, "astrbot.core.resource_settings", resources)
    return resources


@pytest.mark.parametrize("wrapped", [False, True])
async def test_group_ceiling_rechecks_policy_before_each_call(
    setup, group_resources, monkeypatch, wrapped
):
    _, bound, raw, manager = setup
    bound.is_group_chat = True
    key = "plugin/example/tools/query" if wrapped else "astrbot/tools/query"
    if wrapped:

        class Guard(Tool):
            _wrapped = raw
            _mgr = manager
            resource_ref = SimpleNamespace(key=key)

        monkeypatch.setattr(bridge_tools, "_PermissionGuardedTool", Guard)
        bound.host_tools_by_name["query"] = Guard()
    manager._default_permission = Mock(return_value="admin")
    manager._check_tool_permission = AsyncMock(return_value=None)
    raw.handler = AsyncMock(return_value="ok")
    group_resources.legacy_setting.return_value = {"_default": {"query": "admin"}}
    group_resources.sp.get_async.return_value = {"permission": "member"}
    assert not (await invoke(setup))["isError"]
    manager._check_tool_permission.assert_awaited_once_with("query", bound.run_context, key)
    raw.handler.assert_awaited_once_with(bound.event)

    group_resources.sp.get_async.return_value = {"permission": "admin"}
    group_resources.legacy_setting.return_value = {"_default": {"query": "member"}}
    assert (await invoke(setup))["isError"]
    group_resources.sp.get_async.return_value = {}
    assert not (await invoke(setup))["isError"]
    group_resources.legacy_setting.return_value = {}
    assert (await invoke(setup))["isError"]
    assert raw.handler.await_count == manager._check_tool_permission.await_count == 2
    manager._default_permission.assert_called_once_with("query")
    assert all(
        call.args == (group_resources.SETTINGS_SCOPE, "global", key, {})
        for call in group_resources.sp.get_async.await_args_list
    )


@pytest.mark.parametrize("source", ["resource", "legacy", "default", "malformed"])
async def test_group_policy_read_failures_deny_before_hooks(
    setup, group_resources, source, monkeypatch
):
    _, bound, raw, manager = setup
    bound.is_group_chat = True
    manager._default_permission = Mock(return_value="member")
    reads = {
        "resource": group_resources.sp.get_async,
        "legacy": group_resources.legacy_setting,
        "default": manager._default_permission,
    }
    if source == "malformed":
        group_resources.sp.get_async.return_value = []
    else:
        reads[source].side_effect = RuntimeError("sensitive detail")
    raw.handler = AsyncMock(return_value="unexpected")
    hook = AsyncMock()
    monkeypatch.setattr(executor, "_hook", hook)
    result = await invoke(setup)
    assert result["isError"] and "sensitive detail" not in str(result)
    hook.assert_not_awaited()
    raw.handler.assert_not_awaited()


async def test_group_member_policy_still_requires_active_speaker_permission(setup, group_resources):
    _, bound, tool, manager = setup
    bound.is_group_chat = True
    group_resources.sp.get_async.return_value = {"permission": "member"}
    manager._check_tool_permission = AsyncMock(return_value="member unavailable for this sender")
    tool.handler = AsyncMock(return_value="unexpected")
    result = await invoke(setup)
    assert result["isError"]
    assert "member unavailable for this sender" in result["content"][0]["text"]
    manager._check_tool_permission.assert_awaited_once_with(
        "query", bound.run_context, "astrbot/tools/query"
    )
    tool.handler.assert_not_awaited()


async def test_concurrent_calls_serialize_event_result(setup):
    slot, binding, tool, _ = setup
    first_inside, second_queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    entered = []

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                second_queued.set()
            return await super().acquire()

    binding.exec_lock = ObservedLock()

    async def handler(event, label):
        entered.append(label)
        event.set_result(MessageChain(chain=[Plain(label)]))
        if label == "first":
            first_inside.set()
            await release.wait()
        yield None

    tool.handler = handler

    async def call(label):
        return await executor.execute_bridge_tool(
            slot, binding, "query", {"label": label}, asyncio.Event()
        )

    first = asyncio.create_task(call("first"))
    await asyncio.wait_for(first_inside.wait(), 2)
    second = asyncio.create_task(call("second"))
    try:
        await asyncio.wait_for(second_queued.wait(), 2)
        assert entered == ["first"]
    finally:
        release.set()
        answers = await asyncio.gather(first, second)
    assert all(not r["isError"] for r in answers)
    assert entered == binding.event.sent == ["first", "second"]
    assert binding.event.get_result() == "original"


async def test_long_result_is_bounded_and_view_is_text_only(setup):
    _, binding, tool, _ = setup

    class ViewResult:
        text = "interaction unavailable"

    async def handler(event):
        yield ViewResult()
        yield "x" * 80000

    tool.handler = handler
    result = await invoke(setup)
    text = result["content"][0]["text"]
    assert text.startswith(ViewResult.text)
    assert len(text) == executor.MAX_TOOL_RESULT_CHARS and "截断" in text
    assert binding.event.sent == []


async def test_rpc_cancellation_during_permission_never_runs_callback(setup):
    slot, binding, tool, manager = setup
    started, cancel = asyncio.Event(), asyncio.Event()

    async def permission(*args):
        started.set()
        await asyncio.Future()

    manager._check_tool_permission = permission
    calls = []

    async def handler(event):
        calls.append(event)

    tool.handler = handler
    rpc = asyncio.create_task(executor.execute_bridge_tool(slot, binding, "query", {}, cancel))
    await asyncio.wait_for(started.wait(), 1)
    cancel.set()
    assert (await asyncio.wait_for(rpc, 1))["isError"]
    assert binding.had_tool_cancelled
    assert calls == [] and binding.event.get_result() == "original"
