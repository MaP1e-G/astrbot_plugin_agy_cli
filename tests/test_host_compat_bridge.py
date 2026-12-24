"""Run with the AstrBot host interpreter and its source tree on PYTHONPATH."""

import asyncio
import atexit
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

_root = tempfile.TemporaryDirectory(prefix="astrbot_bridge_compat_")
os.environ["ASTRBOT_ROOT"] = _root.name
atexit.register(_root.cleanup)

from astrbot.core.agent.mcp_client import MCPClient, MCPTool  # noqa: E402
from astrbot.core.agent.tool import FunctionTool, ToolSet  # noqa: E402
from astrbot.core.astr_agent_runtime.tools.message_tools import GetGroupMessageHistoryTool  # noqa: E402
from astrbot.core.platform.message_type import MessageType  # noqa: E402
from astrbot.core.provider.func_tool_manager import FunctionToolManager  # noqa: E402
from mcp.types import Tool  # noqa: E402

from agy_provider.bridge_context import capture_request, capture_run, consume_context  # noqa: E402
from agy_provider.bridge_executor import execute_bridge_tool  # noqa: E402
from agy_provider.bridge_service import ActiveTurnBinding, BridgeService  # noqa: E402
from agy_provider.bridge_tools import build_mcp_tool_schemas, classify_bridge_tool  # noqa: E402


async def _proactive_request(event, component, quoted):
    """Use the built-in group handler and the real host request collector."""
    from astrbot.builtin_stars.astrbot import main as builtin
    from astrbot.core.agent_media import append_quoted_content
    from astrbot.core.astr_agent_runtime.main_agent.request import collect_initial_request
    from astrbot.core.message.components import File, Plain, Reply
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.star.star_manager import PluginManager

    from agy_provider.attachment_sources import observe_attachment_materialization

    extras = {}
    event.get_extra = extras.get
    event.set_extra = extras.__setitem__
    event.is_at_or_wake_command = False
    event.session_id = "42"
    event.message_str = "first"
    event.get_platform_name = lambda: "qq_official"
    event.request_llm = lambda **kw: AstrMessageEvent.request_llm(event, **kw)
    event.message_obj.message = [
        Reply(id="q", chain=[component]) if quoted else component,
        Plain("first"),
    ]
    manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="cid"),
        get_conversation=AsyncMock(return_value=SimpleNamespace(cid="cid", token_usage=0)),
    )
    ctx = SimpleNamespace(
        conversation_manager=manager,
        get_using_provider_async=AsyncMock(return_value=True),
        get_config=lambda **kw: {"provider_ltm_settings": {"group_icl_enable": False}},
    )
    handler = SimpleNamespace(
        context=ctx,
        group_context_enabled=lambda e: True,
        group_chat_context=SimpleNamespace(need_active_reply=AsyncMock(return_value=True)),
    )
    (original,) = [req async for req in builtin.Main.on_message(handler, event)]
    # StarRequestSubStage tags the yielded request before the waiting hook.
    plugin = PluginManager._load_plugin_metadata(str(Path(builtin.__file__).parent))
    original._plugin_id = plugin.plugin_id
    extras["provider_request"] = original
    observe_attachment_materialization(event)
    if isinstance(component, File):
        await component.get_file()
    req, _ = await collect_initial_request(event, ctx, SimpleNamespace())
    await append_quoted_content(event, req, "", ctx)
    assert all(" Attachment" not in p.text for p in req.extra_user_content_parts)
    return req


class TestHostExecutor(unittest.IsolatedAsyncioTestCase):
    async def test_cold_replay_after_host_modality_conversion(self):
        from astrbot.core.agent.hooks import BaseAgentRunHooks
        from astrbot.core.agent.run_context import ContextWrapper
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.agent.runtime import AgentInput, AgentPermissions, AgentTurn
        from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
        from astrbot.core.astr_agent_runtime.session import NativeAgentSession
        from astrbot.core.provider.entities import ProviderRequest

        from agy_provider import native_turn
        from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc

        def reply(proc, line):
            proc.stdout.feed_json({"event": "assistant", "delta": "ok"})
            proc.stdout.feed_json(
                {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
            )

        class Hooks(BaseAgentRunHooks):
            async def on_agent_begin(self, run):
                native_turn.begin(run.context.event, run, None, lambda obj: obj is self.provider)

            async def on_agent_done(self, run, resp):
                native_turn.end(run)

        for case in ("control", "image", "audio", "empty", "tool"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                provider, procs, _ = _build_host_provider(
                    Path(tmp),
                    lambda i: _HostFakeProc(8600 + i, reply),
                    modalities=["text"] if case == "image" else ["text", "image"],
                )
                self.addAsyncCleanup(provider.terminate)
                provider._config_store.update(
                    replace(provider._config_store.get(), call_log_enabled=True)
                )
                records = []
                provider.pool._call_log_recorder = records.append
                origin = "qq:GroupMessage:42"
                event = SimpleNamespace(
                    unified_msg_origin=origin,
                    _execution_active=True,
                    plugins_name=[],
                    message_obj=SimpleNamespace(message=[]),
                    get_self_id=lambda: "bot",
                    get_extra=lambda *_: None,
                    get_message_str=lambda: "now",
                    get_message_type=lambda: MessageType.GROUP_MESSAGE,
                    get_sender_id=lambda: "a",
                    is_private_chat=lambda: False,
                    get_platform_id=lambda: "qq",
                )
                perms = AgentPermissions.from_event(event)
                session = NativeAgentSession(SimpleNamespace(), "s", origin)
                turn = AgentTurn(session, AgentInput(event, perms))
                session.active_turn = turn
                runner = session._runner = ToolLoopAgentRunner()
                context = ContextWrapper(
                    context=SimpleNamespace(event=event, permissions=perms, _output_turn=turn)
                )

                hooks = Hooks()
                hooks.provider = provider
                first = [{"type": "text", "text": "OLD-" + "a" * 95000}]
                if case in ("image", "audio"):
                    key = case + "_url"
                    first.append({"type": key, key: {"url": "https://example.invalid/never-read"}})
                history = [{"role": "user", "content": first}]
                if case == "tool":
                    history += [
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {"name": "lookup", "arguments": "{}"},
                                }
                            ],
                        },
                        {"role": "tool", "tool_call_id": "call-1", "content": "PRIVATE-RESULT"},
                    ]
                history += [
                    {"role": "assistant", "content": "" if case == "empty" else "old answer"},
                    {"role": "user", "content": "RECENT-" + "b" * 95000},
                    {"role": "assistant", "content": "recent answer"},
                ]
                req = ProviderRequest(prompt="now", session_id="42", contexts=history)
                req.conversation = SimpleNamespace(cid="chat", token_usage=0)
                await runner.reset(
                    provider=provider,
                    request=req,
                    run_context=context,
                    streaming=case == "tool",
                    tool_executor=BaseFunctionToolExecutor(),
                    agent_hooks=hooks,
                )
                async with asyncio.timeout(5):
                    async for _ in runner.step():
                        pass
                (check,) = records[0]["diagnostics"]["prompt_writes"]
                self.assertTrue(check["trimmed"], check)
                self.assertEqual(check["messages"]["omitted"], {"empty": 1, "tool": 3}.get(case, 2))
                self.assertEqual(check["omitted_rounds"], 1)
                body = json.loads(procs[0].stdin_lines[0])["message"]["content"]
                self.assertTrue("RECENT-" in body and body.endswith("now"))
                self.assertFalse("PRIVATE-RESULT" in body or "OLD-" in body)

    async def test_debounce_steering_only_submits_combined_prompt(self):
        import struct
        import wave

        from astrbot.core.agent.hooks import BaseAgentRunHooks
        from astrbot.core.agent.message import TextPart, dump_messages
        from astrbot.core.agent.run_context import ContextWrapper
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.agent.runtime import AgentInput, AgentPermissions, AgentTurn
        from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
        from astrbot.core.astr_agent_runtime.session import NativeAgentSession
        from astrbot.core.message.components import File, Record, Video
        from astrbot.core.provider.entities import ProviderRequest

        from agy_provider import native_turn
        from agy_provider.attachment_sources import (
            bind_attachment_sources,
            clear_attachment_sources,
        )
        from agy_provider.provider import bind_active_llm_event, clear_active_llm_event
        from agy_provider.scheduling import Delay, Schedule
        from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc

        def reply(proc, line):
            if pushing and len(proc.stdin_lines) == 1:
                proc.stdout.feed_json({"event": "assistant", "delta": "Checking."})
                proc.stdout.feed_json(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_id": "t1",
                            "step_type": "tool",
                            "state": "RUNNING",
                            "tool_name": "lookup",
                        },
                    }
                )
            proc.stdout.feed_json({"event": "assistant", "delta": "ok"})
            proc.stdout.feed_json(
                {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
            )

        origin = "qq:GroupMessage:42"

        pushing = False

        async def exercise(
            streaming, *, file=False, same=True, count=1, progress=False, proactive=None, long=False
        ):
            nonlocal pushing
            pushing = progress
            with (
                self.subTest(streaming=streaming, file=file, same=same, proactive=proactive),
                tempfile.TemporaryDirectory() as tmp,
            ):
                provider, processes, _ = _build_host_provider(
                    Path(tmp), lambda i: _HostFakeProc(8400 + i, reply)
                )
                store = provider._config_store
                store.update(replace(store.get(), call_log_enabled=True))
                store.schedule = SimpleNamespace(state=Schedule(default=Delay(True, 200, 1000)))
                records = []
                provider.pool._call_log_recorder = records.append
                event = SimpleNamespace(
                    unified_msg_origin=origin,
                    _execution_active=True,
                    plugins_name=[],
                    message_obj=SimpleNamespace(message=[]),
                    get_self_id=lambda: "bot",
                    get_extra=lambda *_: None,
                    get_message_str=lambda: "second",
                    get_message_type=lambda: MessageType.GROUP_MESSAGE,
                    get_sender_id=lambda: "alice",
                    is_private_chat=lambda: False,
                    get_platform_id=lambda: "qq",
                )
                perms = AgentPermissions.from_event(event)
                session = NativeAgentSession(SimpleNamespace(), "s", origin)
                turn = AgentTurn(session, AgentInput(event, perms))
                session.active_turn = turn
                runner = ToolLoopAgentRunner()
                session._runner = runner
                context = ContextWrapper(
                    context=SimpleNamespace(event=event, permissions=perms, _output_turn=turn)
                )

                class Hooks(BaseAgentRunHooks):
                    async def on_agent_begin(self, run):
                        native_turn.begin(event, run, None, lambda obj: obj is provider)

                    async def on_agent_done(self, run, resp):
                        native_turn.end(run)

                original = provider.pool.stream_turn

                async def observed(**kwargs):
                    if len(records) < count:
                        follow = SimpleNamespace(**vars(event))
                        follow.message_obj = SimpleNamespace(message=[])
                        if not same:
                            follow.get_sender_id = lambda: "bob"
                        if file:
                            follow.get_message_str = lambda: (
                                f"second [File Attachment: name fake.txt, path {other}]"
                            )
                        asyncio.get_running_loop().call_soon(turn.steer, AgentInput(follow, perms))
                    async with aclosing(original(**kwargs)) as stream:
                        async for item in stream:
                            yield item

                provider.pool.stream_turn = observed
                try:
                    req = ProviderRequest(
                        prompt="first",
                        session_id="42",
                        contexts=[],
                        extra_user_content_parts=[TextPart(text="temp-rag").mark_as_temp()],
                    )
                    other = Path(tmp) / "fake.txt"
                    if file:
                        other.write_text("not attached")
                        source = Path(tmp) / f"first.{file}"
                        if file == "mp4":

                            def box(kind, payload):
                                return struct.pack(">I4s", 8 + len(payload), kind) + payload

                            header = bytes(12) + struct.pack(">II", 1000, 2000)
                            source.write_bytes(
                                box(b"ftyp", b"isom") + box(b"moov", box(b"mvhd", header))
                            )
                            component = Video(file=str(source))
                            notice = f"[Video Attachment: name {source.name}, path {source}]"
                        elif file == "wav":
                            with wave.open(str(source), "wb") as audio:
                                audio.setparams((1, 2, 8000, 80, "NONE", "none"))
                                audio.writeframes(bytes(160))
                            component = Record(file=str(source))
                            notice = f"[Audio Attachment: path {source}]"
                        else:
                            source.write_text(
                                "%PDF-1.4 synthetic" if file == "pdf" else "synthetic"
                            )
                            component = File(name=source.name, file=str(source))
                            notice = f"[File Attachment: name {source.name}, path {source}]"
                        provider.pool._allowed_attachment_dir = Path(tmp)
                        if proactive:
                            req = await _proactive_request(event, component, proactive == "quote")
                            req.extra_user_content_parts.append(
                                TextPart(text="temp-rag").mark_as_temp()
                            )
                        else:
                            event.message_obj.message = [component]
                            req.extra_user_content_parts.append(TextPart(text=notice))
                        bind_attachment_sources(event, req)
                    if long:
                        req.conversation = SimpleNamespace(cid="replay-test", token_usage=0)
                        req.contexts = [
                            msg
                            for i in range(10)
                            for msg in (
                                {"role": "user", "content": f"old-{i} " + "群" * 6400},
                                {"role": "assistant", "content": "done"},
                            )
                        ]
                    event.send = AsyncMock()
                    if progress:
                        bind_active_llm_event([origin, "42"], event)
                    await runner.reset(
                        provider=provider,
                        request=req,
                        run_context=context,
                        streaming=streaming,
                        tool_executor=BaseFunctionToolExecutor(),
                        agent_hooks=Hooks(),
                    )
                    async with asyncio.timeout(5):
                        async for _ in runner.step():
                            pass
                    self.assertEqual(
                        [r["status"] for r in records], ["aborted"] * count + ["success"]
                    )
                    if count:
                        self.assertEqual(records[0]["cold_reason"], "debounced")
                    self.assertIn("debounce_ms", records[-1]["diagnostics"])
                    self.assertEqual(len(processes), 1)
                    self.assertEqual(len(processes[0].stdin_lines), 1)
                    expected = ["first", "temp-rag"]
                    if long:
                        self.assertNotIn("old-0 ", processes[0].stdin_lines[0])
                        self.assertIn("old-9 ", processes[0].stdin_lines[0])
                        check = records[-1]["diagnostics"]["prompt_writes"][0]
                        self.assertTrue(check["trimmed"])
                        self.assertLessEqual(check["body_bytes"], 150000)
                    if count:
                        expected.extend(["second", "This is a steer"])
                    for text in expected:
                        self.assertIn(text, processes[0].stdin_lines[0])
                    self.assertEqual(
                        event.send.await_count, int(progress and same and not streaming)
                    )
                    if file:
                        body = json.loads(processes[0].stdin_lines[0])["message"]["content"]
                        self.assertEqual(body.count("read_file("), int(same))
                        self.assertNotIn(str(other), body)
                        self.assertNotIn(str(source), body)
                        self.assertFalse(list(Path(tmp).rglob("att_*")))
                    # AstrBot drops temporary retrieval text and steering instructions
                    # from the next request. Both user messages must still match.
                    history = dump_messages(context.messages)
                    if proactive:
                        self.assertNotIn("read_file(", str(history))
                        self.assertNotIn(str(source), str(history))
                        if not same and proactive == "quote":
                            # After a sender change the quote belongs to history.
                            self.assertIn("缺少当前消息的可信附件来源", body)
                            self.assertNotIn("引用仅含附件占位符", body)
                    self.assertNotIn("temp-rag", str(history))
                    self.assertNotIn("This is a steer", str(history))
                    await provider.text_chat(
                        session_id=origin,
                        conversation=req.conversation,
                        contexts=history,
                        prompt="third",
                    )
                    self.assertTrue(records[-1]["warm_hit"], records[-1]["diagnostics"])
                    self.assertEqual(len(processes), 1)
                    self.assertEqual(records[-1]["sent_message_count"], 1)
                    self.assertIn("third", processes[0].stdin_lines[1])
                    self.assertNotIn("second", processes[0].stdin_lines[1])
                finally:
                    clear_active_llm_event()
                    clear_attachment_sources()
                    await provider.terminate()

        await exercise(False)
        await exercise(True)
        await exercise(False, progress=True)
        await exercise(False, long=True)
        await exercise(True, long=True, file="txt")
        for streaming in (False, True):
            for ext in ("txt", "pdf", "wav", "mp4"):
                await exercise(streaming, file=ext, progress=True, count=2)
            await exercise(streaming, file="txt", same=False, progress=True)
            for ext in ("txt", "wav", "mp4"):
                await exercise(streaming, file=ext, proactive="direct", count=0)
                await exercise(streaming, file=ext, proactive="quote", count=1)
            await exercise(streaming, file="txt", proactive="quote", same=False)

    async def test_native_steering_restarts_keep_origin_and_check_sender(self):
        from astrbot.core.agent.hooks import BaseAgentRunHooks
        from astrbot.core.agent.run_context import ContextWrapper
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.agent.runtime import AgentInput, AgentPermissions, AgentTurn
        from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
        from astrbot.core.astr_agent_runtime.session import NativeAgentSession
        from astrbot.core.provider.entities import ProviderRequest

        from agy_provider import bridge_context, native_turn
        from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc

        origin = "qq:GroupMessage:42"

        def event(sender):
            return SimpleNamespace(
                unified_msg_origin=origin,
                session_id="42",
                _execution_active=True,
                plugins_name=[],
                message_obj=SimpleNamespace(message=[]),
                get_platform_id=lambda: "qq",
                get_sender_id=lambda: sender,
                get_self_id=lambda: "bot",
                get_message_type=lambda: MessageType.GROUP_MESSAGE,
                is_private_chat=lambda: False,
                get_extra=lambda *_: None,
                get_message_str=lambda: "",
                get_message_outline=lambda: "[图片]",
            )

        async def exercise(streaming, sender):
            with (
                self.subTest(streaming=streaming, sender=sender),
                tempfile.TemporaryDirectory() as tmp,
            ):
                service = BridgeService(AsyncMock(), lambda *_: [])
                self.assertTrue(await service.start())
                self.addAsyncCleanup(service.stop)
                original = event("alice")
                perms = AgentPermissions.from_event(original)
                session = NativeAgentSession(SimpleNamespace(), "s", origin)
                turn = AgentTurn(session, AgentInput(original, perms))
                session.active_turn = turn
                runner = ToolLoopAgentRunner()
                session._runner = runner
                calls = []
                request = ProviderRequest(
                    prompt="start", session_id="42", contexts=[], func_tool=ToolSet()
                )
                context = ContextWrapper(
                    context=SimpleNamespace(event=original, permissions=perms, _output_turn=turn)
                )

                def on_stdin(proc, line):
                    calls.append(
                        [s.active_turn.principal for s in service._slots.values() if s.active_turn]
                    )
                    if len(calls) == 1:
                        self.assertIsNotNone(turn.steer(AgentInput(event(sender), perms)))
                    else:
                        proc.stdout.feed_json({"event": "assistant", "delta": "ok"})
                        proc.stdout.feed_json(
                            {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
                        )

                provider, processes, _ = _build_host_provider(
                    Path(tmp), lambda i: _HostFakeProc(8100 + i, on_stdin)
                )
                store = provider._config_store
                store.bridge_service = service
                store.update(
                    replace(
                        store.get(),
                        bridge_enabled=True,
                        bridge_allow_group_chat=True,
                        enabled_group_bridge_tools=("lookup",),
                    )
                )

                class Hooks(BaseAgentRunHooks):
                    async def on_agent_begin(self, run):
                        capture_request(original, request, None, True, service)
                        bridge = capture_run(original, run)
                        native_turn.begin(original, run, bridge, lambda obj: obj is provider)
                        bridge_context.clear_context()

                    async def on_agent_done(self, run, resp):
                        native_turn.end(run)

                try:
                    await runner.reset(
                        provider=provider,
                        request=request,
                        run_context=context,
                        streaming=streaming,
                        tool_executor=BaseFunctionToolExecutor(),
                        agent_hooks=Hooks(),
                    )
                    async with asyncio.timeout(6):
                        async for _ in runner.step():
                            pass
                    principal = ("qq", origin, "alice")
                    self.assertEqual(calls, [[principal], [principal] if sender == "alice" else []])
                    self.assertIn(("agy_host", origin), provider.pool._warm_pool)
                    self.assertNotIn("steer", vars(turn))
                    self.assertIn(
                        "请勿猜测文件名",
                        json.loads(processes[-1].stdin_lines[0])["message"]["content"],
                    )
                finally:
                    await provider.terminate()

        await exercise(False, "alice")
        await exercise(True, "alice")
        await exercise(False, "bob")

    async def test_host_step_closes_provider_after_terminal_and_reuses_warm_pid(self):
        from astrbot.core.agent.hooks import BaseAgentRunHooks
        from astrbot.core.agent.run_context import ContextWrapper
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
        from astrbot.core.provider.entities import ProviderRequest

        from agy_provider.bridge_service import BridgeService
        from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc

        event = SimpleNamespace(
            unified_msg_origin="qq:private:7",
            get_platform_id=lambda: "qq",
            get_sender_id=lambda: "7",
            is_private_chat=lambda: True,
        )
        service = BridgeService(AsyncMock(), lambda *_: [])
        self.assertTrue(await service.start())
        self.addAsyncCleanup(service.stop)
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        active_turns = []

        def on_stdin(proc, _line):
            (slot,) = service._slots.values()
            active_turns.append(slot.active_turn.turn_id)
            proc.stdout.feed_json({"event": "assistant", "delta": "ok"})
            proc.stdout.feed_json(
                {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
            )

        provider, processes, _ = _build_host_provider(
            Path(work.name), lambda idx: _HostFakeProc(8000 + idx, on_stdin)
        )
        self.addAsyncCleanup(provider.terminate)
        store = provider._config_store
        store.update(replace(store.get(), bridge_enabled=True, enabled_bridge_tools=("lookup",)))
        original_stream = provider.text_chat_stream
        closed_after = []

        async def observe_close(**kwargs):
            async with aclosing(original_stream(**kwargs)) as source:
                async for response in source:
                    if not response.is_chunk:
                        (slot,) = service._slots.values()
                        self.assertIsNone(slot.active_turn)
                    try:
                        yield response
                    except GeneratorExit:
                        closed_after.append((response.is_chunk, response.completion_text))
                        raise

        provider.text_chat_stream = observe_close
        history = []
        for prompt in ("first", "next"):
            request = ProviderRequest(
                session_id=event.unified_msg_origin,
                prompt=prompt,
                contexts=list(history),
                func_tool=ToolSet(),
            )
            runner = ToolLoopAgentRunner()
            context = ContextWrapper(context=SimpleNamespace(event=event))
            await runner.reset(
                provider=provider,
                request=request,
                run_context=context,
                streaming=True,
                tool_executor=BaseFunctionToolExecutor(),
                agent_hooks=BaseAgentRunHooks(),
            )
            capture_request(event, request, None, True, service)
            capture_run(event, context)
            async for _ in runner.step():
                pass
            self.assertEqual(runner.final_llm_resp.completion_text, "ok")
            self.assertEqual(len(processes), 1)
            self.assertIsNone(processes[0].returncode)
            history.extend(
                [{"role": "user", "content": prompt}, {"role": "assistant", "content": "ok"}]
            )
        self.assertEqual(closed_after, [(False, "ok"), (False, "ok")])
        self.assertEqual(len(set(active_turns)), 2)
        self.assertEqual(len(processes[0].stdin_lines), 2)

    async def test_real_history_tool_with_current_event(self):
        history = GetGroupMessageHistoryTool()
        manager = FunctionToolManager()
        manager.func_list.append(history)
        manager._check_tool_permission = AsyncMock(return_value=None)
        guarded = manager.get_full_tool_set().tools[0]
        record = SimpleNamespace(
            id=101,
            sender_id="7",
            sender_name="Alice",
            created_at=datetime.now(UTC),
            content={"message": [{"type": "plain", "text": "host-history-sample"}]},
        )
        host = SimpleNamespace(
            get_config=lambda **_: {
                "provider_ltm_settings": {"group_message_history_enable": True}
            },
            message_history_manager=SimpleNamespace(get=AsyncMock(return_value=[record])),
            get_llm_tool_manager=lambda: manager,
        )
        event = SimpleNamespace(
            get_message_type=lambda: MessageType.GROUP_MESSAGE,
            get_platform_id=lambda: "qq",
            unified_msg_origin="demo",
            get_extra=lambda *_: None,
            get_result=lambda: None,
            clear_result=Mock(),
            plugins_name=[],
            is_stopped=lambda: False,
        )
        context = SimpleNamespace(context=SimpleNamespace(event=event, context=host))
        turn = ActiveTurnBinding(
            "turn",
            "demo",
            event,
            context,
            {history.name: guarded},
            time.monotonic() + 10,
            asyncio.Event(),
            None,
            True,
            ("qq", "demo", "7"),
        )
        service = BridgeService(
            execute_bridge_tool,
            lambda slot, active: build_mcp_tool_schemas(
                slot.allowed_tool_names, active.host_tools_by_name, manager
            ),
        )
        self.assertTrue(await service.start())
        self.addAsyncCleanup(service.stop)
        slot = service.allocate_process_slot("p", turn.session_id, [history.name], None)
        self.assertTrue(service.bind_turn(slot.slot_id, turn))
        adapter = Path(__file__).resolve().parents[1] / "mcp_servers" / "astrbot_bridge_adapter.py"
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            str(adapter),
            env={
                **os.environ,
                "AGY_BRIDGE_URL": service.url,
                "AGY_BRIDGE_BOOTSTRAP_TOKEN": slot.bootstrap_token,
            },
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": history.name, "arguments": {}},
            }
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            await proc.stdin.drain()
            result = json.loads(await asyncio.wait_for(proc.stdout.readline(), 5))["result"]
            proc.stdin.close()
            self.assertEqual(await asyncio.wait_for(proc.wait(), 2), 0)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        self.assertFalse(result["isError"], result)
        self.assertIn("host-history-sample", result["content"][0]["text"])
        manager._check_tool_permission.assert_awaited_once()


class TestBridgeHostContracts(unittest.TestCase):
    def test_bridge_command_and_hooks_use_host_filters(self):
        from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
        from astrbot.core.star.star_handler import EventType, star_handlers_registry

        import main

        handlers = {
            item.handler_name: item
            for item in star_handlers_registry.get_handlers_by_module_name(main.__name__)
        }
        self.assertEqual(handlers["on_agy_agent_begin"].event_type, EventType.OnAgentBeginEvent)
        self.assertEqual(handlers["on_agy_agent_done"].event_type, EventType.OnAgentDoneEvent)
        self.assertTrue(
            any(
                isinstance(f, PermissionTypeFilter) and f.permission_type == PermissionType.ADMIN
                for f in handlers["agy_tools"].event_filters
            )
        )

    def test_manager_wrappers_preserve_inner_restrictions(self):
        manager = FunctionToolManager()
        background = FunctionTool(
            name="scheduled", description="", parameters={}, is_background_task=True
        )
        external = MCPTool(Tool(name="lookup", inputSchema={}), MCPClient(), "remote")
        history = GetGroupMessageHistoryTool()
        manager.func_list.extend([external, background, history])
        tools = {tool.name: tool for tool in manager.get_full_tool_set().tools}
        self.assertEqual(classify_bridge_tool(tools[external.name]), (False, "external_mcp"))
        self.assertEqual(classify_bridge_tool(tools[background.name]), (False, "background_task"))
        self.assertEqual(
            [s["name"] for s in build_mcp_tool_schemas(tools.keys(), tools)], [history.name]
        )

    def test_legacy_toolset_and_explicit_empty_run_scope(self):
        event = SimpleNamespace(unified_msg_origin="qq:group:1", session_id="1")
        tool = GetGroupMessageHistoryTool()
        request = SimpleNamespace(session_id="1", func_tool=ToolSet(tools=[tool]))
        legacy = SimpleNamespace(context=SimpleNamespace(event=event))
        capture_request(event, request, None, True)
        capture_run(event, legacy)
        self.assertEqual(consume_context("1").host_tools_by_name, {tool.name: tool})
        capture_request(event, request, None, True)
        capture_run(event, SimpleNamespace(context=legacy.context, tools=None))
        self.assertEqual(consume_context("1").host_tools_by_name, {})
