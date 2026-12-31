"""Offline summary experiment. Synthetic inputs only, fake CLI, real host runner."""

# ruff: noqa: E402
import asyncio
import atexit
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

app = Path(sys.argv[1]).resolve(strict=True)
sys.path[:0] = [str(Path(__file__).resolve().parents[2]), str(app)]
tmp = tempfile.TemporaryDirectory(prefix="summary_observer_")
os.environ["ASTRBOT_ROOT"] = tmp.name
atexit.register(os.chdir, Path.cwd())
os.chdir(tmp.name)

from astrbot.core.agent.context.manager import ContextManager
from astrbot.core.agent.runtime import AgentInput, AgentPermissions, AgentTurn
from astrbot.core.astr_agent_runtime.session import NativeAgentSession
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata

from agy_provider import native_turn
from agy_provider.permission_source import config_id
from tests.test_host_compat_rag import (
    BaseAgentRunHooks,
    BaseFunctionToolExecutor,
    ContextWrapper,
    LLMResponse,
    ProviderRequest,
    ToolLoopAgentRunner,
    _build_host_provider,
    _HostFakeProc,
    _RecordingFallbackProvider,
)

assert __debug__
assert Path(sys.modules[ContextManager.__module__].__file__).resolve().is_relative_to(app)
desktop = hasattr(ContextManager, "_run_compression")
from tests.summary_lab.recovery import Stop, recover
from tests.summary_lab.source import Unverified, current, identify, install


def classify(p, kwargs):
    try:
        source = identify(current.get(), p, kwargs)
    except Unverified as err:
        return str(err)
    return "retry" if source.retry else "first"


async def exercise(case):
    msg = AstrBotMessage()
    msg.type = MessageType.GROUP_MESSAGE
    msg.group_id = case
    msg.sender = MessageMember("someone", "someone")
    msg.message = []
    event = AstrMessageEvent("now", msg, PlatformMetadata("qq", "", "test"), case)
    config = Mock()
    config.get_conf_info.side_effect = lambda umo: {"id": "cfg-" + umo}
    config._create_message_config.side_effect = lambda umo: ({}, frozenset())
    host = NS(astrbot_config_mgr=config)
    scheduler = object.__new__(PipelineScheduler)
    scheduler.ctx = NS(plugin_manager=NS(context=host))

    def reply(proc, line):
        proc.stdout.feed_json({"event": "assistant", "delta": "ok"})
        proc.stdout.feed_json(
            {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
        )

    p, procs, _ = _build_host_provider(
        Path(tmp.name) / case,
        lambda i: _HostFakeProc(8500 + i, reply),
        modalities=["text"] if case == "image_budget" else None,
    )
    original = p.text_chat
    primary = _RecordingFallbackProvider() if case == "other_main" else p
    labels = []
    ids = []
    saved = []
    pending = []
    ready = asyncio.Event()
    restored = []
    delayed = []
    writes = []
    children = []

    async def endpoint(**kwargs):
        op = current.get()
        if kwargs.get("session_id"):
            assert op is None
            writes.append("main")
            return LLMResponse(role="assistant", completion_text="ok")
        assert config_id(host) == "cfg-" + event.unified_msg_origin
        try:
            source = identify(op, p, kwargs)
            kind = "retry" if source.retry else "first"
        except Unverified as err:
            kind = str(err)
        labels.append(kind)
        if op and kind in ("first", "retry"):
            ids.append(op.stamp)
            if case == "tools":
                assert len(source.rounds) == 1
                assert any(m._turn_continuation for m in op.raw)
                assert any(m.role == "tool" for m in op.raw)
                assert all(
                    "_turn_continuation" not in x and x["role"] != "tool" and "tool_calls" not in x
                    for x in kwargs["contexts"]
                )
                assert all("TEMP_SECRET" not in str(x) for x in kwargs["contexts"])

            async def detached():
                await ready.wait()
                delayed.append((current.get() is op, classify(p, kwargs)))

            pending.append(asyncio.create_task(detached()))
        if case == "retry" and len(labels) == 1:
            raise RuntimeError("synthetic first failure")
        if case == "retry_guard":

            async def fail(i, frame, abort):
                children.append(i)
                assert "example.invalid" not in frame
                return ""

            try:
                await recover(op, source, kwargs["contexts"], "C2", fail, lambda: 0)
            except Stop as exc:
                writes.append(str(exc))
                raise
            raise AssertionError("expected a failed recovery")
        if case in ("overflow", "image_budget"):
            if case == "image_budget":
                assert kind == "first" and "image_url" not in str(kwargs["contexts"])
            return await original(**kwargs)
        if case == "cancel":
            raise asyncio.CancelledError()
        saved.append(kwargs)
        await asyncio.sleep(0)
        return LLMResponse(role="assistant", completion_text="ok")

    async def wrapper(**kw):
        if case == "modified":
            kw["contexts"] = kw["contexts"][:-1]
        if case == "child":
            return await asyncio.create_task(endpoint(**kw))
        return await endpoint(**kw)

    p.text_chat = wrapper if case in ("modified", "wrapped", "child") else endpoint

    async def stage(ev):
        perms = AgentPermissions.from_event(ev)
        session = NativeAgentSession(NS(), "s", ev.unified_msg_origin)
        turn = session.active_turn = AgentTurn(session, AgentInput(ev, perms))
        runner = session._runner = ToolLoopAgentRunner()
        context = ContextWrapper(context=NS(event=ev, permissions=perms, _output_turn=turn))

        class Hooks(BaseAgentRunHooks):
            async def on_agent_begin(self, run):
                restore = install(runner, turn)
                assert restore
                restored.append(restore)
                if case == "nested":
                    manager = runner.request_context_manager
                    await manager.process(run.messages)
                    await asyncio.create_task(manager.process(run.messages))
                if case == "other_main":
                    assert native_turn._current.get() is None

            async def on_agent_done(self, run, resp):
                restored[-1]()

        parts = [{"type": "text", "text": "old " * 500}]
        if case == "retry":
            parts.append(
                {"type": "image_url", "image_url": {"url": "https://example.invalid/never"}}
            )
        history = [{"role": "user", "content": parts}, {"role": "assistant", "content": "answer"}]
        if case == "tools":
            history[1:1] = [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "type": "function",
                            "id": "t",
                            "function": {"name": "look", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "content": "payload", "tool_call_id": "t"},
                {"role": "user", "content": "next", "_turn_continuation": True},
                {
                    "role": "user",
                    "content": "TEMP_SECRET",
                    "_turn_continuation": True,
                    "_no_save": True,
                },
            ]
        if case in ("overflow", "retry_guard"):
            history = [
                m
                for _ in range(90)
                for m in (
                    {"role": "user", "content": "群" * 1000},
                    {"role": "assistant", "content": "ok"},
                )
            ]
            if case == "retry_guard":
                history[0]["content"] = [
                    {"type": "text", "text": "old"},
                    {"type": "image_url", "image_url": {"url": "https://example.invalid/never"}},
                ]
        if case == "image_budget":
            history = [
                m
                for i in range(140)
                for m in (
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": f"https://example.invalid/{i}"},
                            }
                        ],
                    },
                    {"role": "assistant", "content": "ok"},
                )
            ]
        req = ProviderRequest(prompt="now", session_id="42", contexts=history)
        req.conversation = NS(
            cid="chat", token_usage=110000 if case in ("overflow", "retry_guard") else 0
        )
        await runner.reset(
            provider=primary,
            request=req,
            run_context=context,
            streaming=False,
            tool_executor=BaseFunctionToolExecutor(),
            agent_hooks=Hooks(),
            llm_compress_provider=p,
            max_context_tokens=128000
            if case in ("overflow", "image_budget", "retry_guard")
            else 128,
            llm_compress_keep_recent_ratio=0.15,
        )
        if case == "image_budget":
            count = runner.request_context_manager.token_counter.count_tokens(context.messages)
            assert count > 104960
            print("image_budget estimated tokens", count)
        try:
            async for _ in runner.step():
                pass
        except RuntimeError as e:
            assert (
                case in ("overflow", "retry_guard")
                and not desktop
                and "Context compression failed" in str(e)
            ), repr(e)
            writes.append("compression_error")
        except asyncio.CancelledError:
            assert case == "cancel"
            writes.append("cancelled")
        finally:
            ready.set()
            await asyncio.gather(*pending)
            assert all(item == (True, "outside") for item in delayed)
            assert current.get() is None
            assert restored and "process" not in vars(runner.request_context_manager)
        if case == "wrapped":
            assert classify(p, saved[0]) == "outside"
        if case == "other_main":
            assert primary.call_count == 1

    scheduler._process_stages = stage
    try:
        await scheduler.execute(event)
        expected = {
            "nested": ["outside", "outside", "first"],
            "retry": ["first", "retry"],
            "retry_guard": ["first", "retry"] if desktop else ["first"],
            "modified": ["instruction"],
            "child": ["other_task"],
        }.get(case, ["first"])
        assert labels == expected, (case, labels)
        if case == "retry":
            assert len(set(ids)) == 1
        if case == "retry_guard":
            assert len(set(ids)) == 1 and children == [0], children
            assert writes == (
                ["empty", "already_attempted", "main"]
                if desktop
                else ["empty", "compression_error"]
            ), writes
        if case == "overflow":
            assert writes == (["main"] if desktop else ["compression_error"]), writes
            assert sum(len(x.stdin_lines) for x in procs) == 0
        if case == "cancel":
            assert writes == ["cancelled"], writes
        if case == "image_budget":
            import json

            lines = [line for proc in procs for line in proc.stdin_lines]
            assert len(lines) == 1 and writes == ["main"]
            print(
                "image_budget summary body bytes",
                len(json.loads(lines[0])["message"]["content"].encode()),
            )
        print(case, labels, writes, "copy-closed", len(delayed))
    finally:
        await p.terminate()


async def main():
    await asyncio.gather(exercise("other_main"), exercise("wrapped"))
    for case in (
        "tools",
        "nested",
        "modified",
        "child",
        "cancel",
        "overflow",
        "image_budget",
        "retry_guard",
    ):
        await exercise(case)
    if desktop:
        await exercise("retry")
    print("PASS observer desktop_retry=", desktop)


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), 20))
