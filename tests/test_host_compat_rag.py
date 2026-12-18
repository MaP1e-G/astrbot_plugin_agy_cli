"""Host-compatibility tests using real AstrBot 4.29.4 serialization, compressor, and runner."""

from __future__ import annotations

import asyncio
import atexit
import base64
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from PIL import Image

# Isolate ASTRBOT_ROOT before importing astrbot so no stray data/ dir is created in repo root.
_COMPAT_ASTRBOT_ROOT = tempfile.mkdtemp(prefix="astrbot_compat_")
os.environ["ASTRBOT_ROOT"] = _COMPAT_ASTRBOT_ROOT
atexit.register(shutil.rmtree, _COMPAT_ASTRBOT_ROOT, True)

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from astrbot.core.agent import message as _astrbot_message_mod  # noqa: E402
from astrbot.core.agent.context.compressor import LLMSummaryCompressor  # noqa: E402
from astrbot.core.agent.hooks import BaseAgentRunHooks  # noqa: E402
from astrbot.core.agent.message import ImageURLPart, Message, TextPart  # noqa: E402
from astrbot.core.agent.run_context import ContextWrapper  # noqa: E402
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner  # noqa: E402
from astrbot.core.agent.tool import FunctionTool, ToolSet  # noqa: E402
from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor  # noqa: E402
from astrbot.core.provider.entities import LLMResponse, ProviderRequest  # noqa: E402
from astrbot.core.provider.modalities import sanitize_contexts_by_modalities  # noqa: E402
from astrbot.core.provider.provider import Provider  # noqa: E402

from agy_provider.bridge_context import capture_request, capture_run  # noqa: E402
from agy_provider.bridge_service import BridgeService  # noqa: E402
from agy_provider.config import (  # noqa: E402
    AgyProviderError,
    PluginRuntimeConfig,
    RuntimeConfigStore,
)
from agy_provider.context_sync import (  # noqa: E402
    WarmSessionSnapshot,
    build_sync_payload,
    compute_assistant_turn_fp,
    plan_context_sync,
    render_prompt_for_agy,
)
from agy_provider.media import MediaCacheManager  # noqa: E402
from agy_provider.protocol import CliErrorKind  # noqa: E402
from agy_provider.provider import AgyCliProvider  # noqa: E402
from agy_provider.security import McpDiscoveryRoots  # noqa: E402

dump_messages_with_checkpoints = getattr(
    _astrbot_message_mod,
    "dump_messages_with_checkpoints",
    _astrbot_message_mod.dump_messages,
)


def _make_png_data_uri(color: tuple[int, int, int]) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (6, 6), color=color).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


class _HostStreamReader:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    def feed_json(self, obj: dict[str, Any]) -> None:
        self._queue.put_nowait((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def feed_eof(self) -> None:
        self._queue.put_nowait(None)

    async def readline(self) -> bytes:
        item = await self._queue.get()
        return b"" if item is None else item


class _HostStreamWriter:
    def __init__(self, on_write: Any) -> None:
        self._on_write = on_write
        self.closed = False

    def write(self, data: bytes) -> None:
        self._on_write(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True


class _HostFakeProc:
    def __init__(self, pid: int, on_stdin: Any) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.stdout = _HostStreamReader()
        self.stderr = _HostStreamReader()
        self.stdin_lines: list[str] = []
        self._on_stdin = on_stdin
        self._done = asyncio.Event()
        self.stdin = _HostStreamWriter(self._handle)

    def _handle(self, data: bytes) -> None:
        for line in data.decode("utf-8").splitlines():
            if line.strip():
                self.stdin_lines.append(line)
                self._on_stdin(self, line)

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = 0
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._done.set()

    def kill(self) -> None:
        self.terminate()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode or 0


def _build_host_provider(
    tmp_root: Path,
    proc_builder: Any,
    *,
    modalities: list[str] | None = None,
) -> tuple[AgyCliProvider, list[_HostFakeProc], Path]:
    ws = tmp_root / "ws"
    data_dir = tmp_root / "data"
    store = RuntimeConfigStore(
        PluginRuntimeConfig.from_mapping({"executable": "agy", "workspace_dir": str(ws)})
    )
    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=tmp_root / "g_cfg",
        builtin_plugins_dir=tmp_root / "b_plg",
        global_settings_path=tmp_root / "g_settings.json",
    )
    procs: list[_HostFakeProc] = []

    async def factory(*_args: Any, **_kwargs: Any) -> _HostFakeProc:
        p = proc_builder(len(procs))
        procs.append(p)
        return p

    provider = AgyCliProvider(
        {
            "id": "agy_host",
            "type": "agy_cli_chat_completion",
            "model": "unknown-slug",
            "modalities": modalities
            if modalities is not None
            else ["text", "image", "audio", "tool_use"],
        },
        {},
        config_store=store,
        data_dir=data_dir,
        process_factory=factory,
        mcp_discovery_roots=roots,
        temp_dir=tmp_root / "sys_temp",
        graceful_close_timeout=0.05,
    )
    return provider, procs, ws


class _RecordingFallbackProvider(Provider):
    def __init__(self, reply_text: str = "fallback reply") -> None:
        super().__init__(
            {"id": "fallback_p", "type": "openai_chat_completion", "modalities": ["text"]}, {}
        )
        self.set_model("fallback-model")
        self._key = "k"
        self.call_count = 0
        self._reply_text = reply_text

    def get_current_key(self) -> str:
        return self._key

    def set_key(self, key: str) -> None:
        self._key = key

    async def get_models(self) -> list[str]:
        return ["fallback-model"]

    async def text_chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
        self.call_count += 1
        return LLMResponse(role="assistant", completion_text=self._reply_text)

    async def text_chat_stream(self, *args: Any, **kwargs: Any):
        self.call_count += 1
        yield LLMResponse(role="assistant", completion_text=self._reply_text, is_chunk=True)
        yield LLMResponse(role="assistant", completion_text=self._reply_text, is_chunk=False)


class TestHostCompatRagPartA(unittest.IsolatedAsyncioTestCase):
    async def test_two_turn_ordinary_rag_living_memory_and_extra_image_warm_hit_same_pid(
        self,
    ) -> None:
        rag_text = "[Related Knowledge Base Results]\nAstrBot RAG snippet"
        mem_text = "<RAG-Faiss-Memory>Remembered user preference</RAG-Faiss-Memory>"
        extra_img_uri = _make_png_data_uri((11, 22, 33))
        persistent_img_uri = _make_png_data_uri((44, 55, 66))

        extra_parts = [
            TextPart(text=rag_text).mark_as_temp(),
            TextPart(text=mem_text).mark_as_temp(),
            ImageURLPart(
                image_url=ImageURLPart.ImageURL(url=extra_img_uri, id="tmp-img")
            ).mark_as_temp(),
        ]
        req1 = ProviderRequest(
            prompt="Question 1",
            image_urls=[persistent_img_uri],
            extra_user_content_parts=extra_parts,
        )
        msg1_dict = await req1.assemble_context()
        msg1 = Message.model_validate(msg1_dict)
        sanitized_t1, _ = sanitize_contexts_by_modalities([msg1], ["text", "image"])

        with tempfile.TemporaryDirectory() as tmp_dir:

            def builder(idx: int) -> _HostFakeProc:
                def on_stdin(proc: _HostFakeProc, _line: str) -> None:
                    turn_no = len(proc.stdin_lines)
                    proc.stdout.feed_json({"event": "init", "conversation_id": "agy-e2e-1"})
                    proc.stdout.feed_json(
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "conversation_id": "agy-e2e-1",
                                "response": f"Answer {turn_no}",
                                "num_turns": turn_no,
                            },
                        }
                    )

                return _HostFakeProc(pid=5100 + idx, on_stdin=on_stdin)

            provider, procs, _ = _build_host_provider(Path(tmp_dir), builder)
            resp1 = await provider.text_chat(
                contexts=sanitized_t1,
                session_id="host-e2e-s1",
                conversation_id="host-c1",
                system_prompt="System X",
                extra_user_content_parts=extra_parts,
            )
            self.assertEqual(resp1.completion_text, "Answer 1")
            self.assertEqual(len(procs), 1)
            sent1 = json.loads(procs[0].stdin_lines[0])["message"]["content"]
            self.assertEqual(sent1.count(rag_text), 1)
            self.assertEqual(sent1.count(mem_text), 1)

            # Simulate persisted history after Turn 1 via real dump_messages_with_checkpoints()
            persisted_user1 = Message(
                role="user",
                content=[
                    TextPart(text="Question 1"),
                    TextPart(text=rag_text).mark_as_temp(),
                    TextPart(text=mem_text).mark_as_temp(),
                    ImageURLPart(
                        image_url=ImageURLPart.ImageURL(url=extra_img_uri, id="tmp-img")
                    ).mark_as_temp(),
                    ImageURLPart(image_url=ImageURLPart.ImageURL(url=persistent_img_uri)),
                ],
            )
            persisted_asst1 = Message(role="assistant", content="Answer 1")
            dumped_history = dump_messages_with_checkpoints([persisted_user1, persisted_asst1])

            req2 = ProviderRequest(
                prompt="Question 2",
                extra_user_content_parts=[
                    TextPart(text="[Related Knowledge Base Results]\nTurn2").mark_as_temp()
                ],
            )
            msg2_dict = await req2.assemble_context()
            sanitized_t2, _ = sanitize_contexts_by_modalities(
                [*dumped_history, msg2_dict], ["text", "image"]
            )

            resp2 = await provider.text_chat(
                contexts=sanitized_t2,
                session_id="host-e2e-s1",
                conversation_id="host-c1",
                system_prompt="System X",
                extra_user_content_parts=req2.extra_user_content_parts,
            )
            self.assertEqual(resp2.completion_text, "Answer 2")
            # End-to-end same PID reused on Turn 2!
            self.assertEqual(len(procs), 1)
            self.assertEqual(len(procs[0].stdin_lines), 2)
            sent2 = json.loads(procs[0].stdin_lines[1])["message"]["content"]
            self.assertIn("Question 2", sent2)
            self.assertNotIn("Question 1", sent2)
            self.assertNotIn("Answer 1", sent2)
            await provider.terminate()

    async def test_pure_audio_supports_audio_false_warm_hit_on_turn2(self) -> None:
        rag_part = TextPart(text="[Related Knowledge Base Results]\nvoice context").mark_as_temp()
        req1_adjusted = ProviderRequest(
            prompt=None,
            image_urls=[],
            audio_urls=[],
            extra_user_content_parts=[rag_part],
        )
        msg1_dict = await req1_adjusted.assemble_context()
        msg1_dict["content"].append({"type": "text", "text": "[Audio]"})
        sanitized_t1, _ = sanitize_contexts_by_modalities([msg1_dict], ["text", "image"])

        payload1 = build_sync_payload(
            contexts=sanitized_t1,
            extra_user_content_parts=[rag_part],
        )

        persisted_u1 = Message(
            role="user",
            content=[rag_part, TextPart(text="[Audio]")],
        )
        persisted_a1 = Message(role="assistant", content="Heard you.")
        dumped_history = dump_messages_with_checkpoints([persisted_u1, persisted_a1])

        req2 = ProviderRequest(prompt="Next text")
        msg2_dict = await req2.assemble_context()
        sanitized_t2, _ = sanitize_contexts_by_modalities(
            [*dumped_history, msg2_dict], ["text", "image"]
        )
        payload2 = build_sync_payload(contexts=sanitized_t2)

        snap = WarmSessionSnapshot(
            pid=777,
            agy_conversation_id="agy-audio-1",
            astrbot_conversation_id="c-audio",
            config_sig="sig",
            system_hash=payload1.system_hash,
            committed_fps=(payload1.incoming_fps[0], compute_assistant_turn_fp("Heard you.")),
            num_turns=1,
        )
        plan2 = plan_context_sync(
            payload2,
            session_id="s-audio",
            conversation_id="c-audio",
            current_config_sig="sig",
            max_turns_per_session=80,
            warm_session=snap,
        )
        self.assertTrue(plan2.warm_hit)
        self.assertEqual(len(plan2.messages_to_send), 1)
        rendered2 = await render_prompt_for_agy(
            plan2, MediaCacheManager(Path(tempfile.gettempdir()) / "agy_unused_audio")
        )
        self.assertIn("Next text", rendered2)

    async def test_ambiguous_omitted_ephemeral_image_preserves_persistent_image_b(self) -> None:
        missing_image = Path(self.enterContext(tempfile.TemporaryDirectory())) / "missing.png"
        rag_part = TextPart(text="[Related Knowledge Base Results]\nrag").mark_as_temp()
        missing_ephemeral_img = ImageURLPart(
            image_url=ImageURLPart.ImageURL(url=missing_image.as_posix())
        ).mark_as_temp()
        persistent_b_uri = _make_png_data_uri((123, 45, 67))

        extra_parts = [rag_part, missing_ephemeral_img]
        req1 = ProviderRequest(
            prompt="Check image B",
            image_urls=[persistent_b_uri],
            extra_user_content_parts=extra_parts,
        )
        msg1_dict = await req1.assemble_context()
        sanitized_t1, _ = sanitize_contexts_by_modalities([msg1_dict], ["text", "image"])
        payload1 = build_sync_payload(
            contexts=sanitized_t1,
            extra_user_content_parts=extra_parts,
        )

        persisted_u1 = Message(
            role="user",
            content=[
                TextPart(text="Check image B"),
                rag_part,
                ImageURLPart(image_url=ImageURLPart.ImageURL(url=persistent_b_uri)),
            ],
        )
        dumped = dump_messages_with_checkpoints([persisted_u1])
        sanitized_persisted, _ = sanitize_contexts_by_modalities(dumped, ["text", "image"])
        payload_persisted = build_sync_payload(contexts=sanitized_persisted)

        self.assertEqual(payload1.incoming_fps, payload_persisted.incoming_fps)


class TestHostCompatCompressorAndFallback(unittest.IsolatedAsyncioTestCase):
    async def test_oversized_summary_uses_host_truncation_without_fake_reply(self):
        from astrbot.core.agent.context.config import ContextConfig
        from astrbot.core.agent.context.manager import ContextManager

        with tempfile.TemporaryDirectory() as td:
            provider, procs, _ = _build_host_provider(
                Path(td), lambda i: _HostFakeProc(8900 + i, lambda *_: self.fail("write"))
            )
            try:
                history = [
                    Message(role=role, content=text)
                    for _ in range(100)
                    for role, text in (("user", "甲" * 250), ("assistant", "乙" * 750))
                ]
                history.append(Message(role="user", content="latest"))
                manager = ContextManager(
                    ContextConfig(
                        max_context_tokens=40000,
                        llm_compress_provider=provider,
                        llm_compress_keep_recent_ratio=0.30,
                    )
                )
                result = await manager.process(history)
                self.assertEqual(len(procs), 1)
                self.assertEqual(procs[0].stdin_lines, [])
                self.assertLess(len(result), len(history))
                self.assertEqual(result, history[-len(result) :])
                self.assertEqual(result[-1].content, "latest")
                self.assertTrue(any(m.role == "assistant" for m in result))
            finally:
                await provider.terminate()

    @unittest.skipUnless(hasattr(LLMResponse, "context_token_usage"), "legacy AstrBot")
    async def test_context_estimate_is_independent_of_cli_usage(self) -> None:
        """A costly CLI turn must not force the next short turn through compression."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from astrbot.core.astr_agent_runtime.history import save_agent_history

        def on_stdin(proc, _line):
            # Cumulative CLI counters from a tool-heavy turn and its follow-up.
            n = len(proc.stdin_lines)
            proc.stdout.feed_json({"event": "assistant", "delta": "ok"})
            proc.stdout.feed_json(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "ok",
                        "num_turns": n,
                        "usage": {
                            "input_tokens": 16581 * n,
                            "cache_read_tokens": 152716 * n,
                            "output_tokens": 4539 * n,
                        },
                    },
                }
            )

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        provider, _, _ = _build_host_provider(
            Path(tmp.name), lambda i: _HostFakeProc(8500 + i, on_stdin)
        )
        self.addAsyncCleanup(provider.terminate)
        conversation = SimpleNamespace(cid="test", token_usage=0)
        summary = _RecordingFallbackProvider("summary")
        runner = ToolLoopAgentRunner()

        async def step(history, streaming):
            req = ProviderRequest(
                prompt="hello", session_id="chat", contexts=history, conversation=conversation
            )
            await runner.reset(
                provider=provider,
                request=req,
                streaming=streaming,
                run_context=ContextWrapper(context=None),
                tool_executor=BaseFunctionToolExecutor(),
                agent_hooks=BaseAgentRunHooks(),
                max_context_tokens=128000,
                llm_compress_provider=summary,
                llm_compress_keep_recent_ratio=0,
            )
            async for _ in runner.step():
                pass
            response = runner.final_llm_resp
            self.assertEqual(response.usage.total, 173836)
            self.assertEqual(runner.stats.token_usage.total, 173836)
            self.assertEqual(response.context_token_usage, 0)
            self.assertEqual(conversation.token_usage, 0)
            commit = AsyncMock()
            await save_agent_history(
                req=req,
                llm_response=response,
                all_messages=runner.run_context.messages,
                runner_stats=runner.stats,
                commit=commit,
            )
            self.assertEqual(commit.await_args.args[1], 0)

        await step([], False)
        history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "ok"}]
        await step(history, True)
        self.assertEqual(summary.call_count, 0)
        # A genuine 120k-token history still exceeds the 82% threshold.
        history[0]["content"] = "a" * 400000
        original = summary.text_chat

        async def steer_during_summary(**kwargs):
            if summary.call_count == 0:
                self.assertIsNotNone(runner.follow_up(message_text="one more thing"))
            return await original(**kwargs)

        summary.text_chat = steer_during_summary
        await step(history, False)
        self.assertEqual(summary.call_count, 1)

    async def test_compressor_layered_preflight_vs_sent_failure_preserves_history(self) -> None:
        history = [
            Message(role="user", content="Old turn 1"),
            Message(role="assistant", content="Old answer 1"),
            Message(role="user", content="Old turn 2"),
            Message(role="assistant", content="Old answer 2"),
        ]

        # (a) Pre-flight open breaker -> stdin == 0, provider raises AgyProviderError,
        #     and compressor returns original history untouched.
        with tempfile.TemporaryDirectory() as td1:
            provider1, procs1, _ = _build_host_provider(
                Path(td1), lambda i: _HostFakeProc(6000 + i, lambda _p, _l: None)
            )
            provider1.pool.circuit_breaker.trip(
                CliErrorKind.RATE_LIMIT,
                "429 quota",
                rate_limit_cooldown_seconds=60,
                fatal_error_pause_seconds=600,
            )
            with self.assertRaises(AgyProviderError):
                await provider1.text_chat(
                    contexts=[{"role": "user", "content": "x"}], request_max_retries=1
                )
            self.assertEqual(len(procs1), 0)

            compressor1 = LLMSummaryCompressor(provider=provider1, keep_recent_ratio=0.0)
            out1 = await compressor1(history)
            self.assertEqual(out1, history)
            self.assertEqual(len(procs1), 0)
            await provider1.terminate()

        # (b) Sent-then-failed (empty reply) -> stdin == 1, provider raises AgyProviderError,
        #     and compressor returns original history untouched.
        with tempfile.TemporaryDirectory() as td2:

            def empty_builder(idx: int) -> _HostFakeProc:
                def on_stdin(proc: _HostFakeProc, _line: str) -> None:
                    proc.stdout.feed_json(
                        {"event": "result", "result": {"status": "SUCCESS", "response": ""}}
                    )

                return _HostFakeProc(6100 + idx, on_stdin)

            provider2, procs2, _ = _build_host_provider(Path(td2), empty_builder)
            with self.assertRaises(AgyProviderError):
                await provider2.text_chat(
                    contexts=[{"role": "user", "content": "x"}], request_max_retries=1
                )
            self.assertEqual(len(procs2), 1)
            self.assertEqual(len(procs2[0].stdin_lines), 1)

            compressor2 = LLMSummaryCompressor(provider=provider2, keep_recent_ratio=0.0)
            out2 = await compressor2(history)
            self.assertEqual(out2, history)
            self.assertEqual(len(procs2), 2)
            self.assertEqual(len(procs2[1].stdin_lines), 1)
            await provider2.terminate()

    async def test_tool_loop_runner_func_tool_clearing_and_streaming_fallback_contracts(
        self,
    ) -> None:
        async def _collect_runner(
            primary: Provider, fallback: Provider, prompt: str = "hi"
        ) -> list[LLMResponse]:
            runner = ToolLoopAgentRunner()
            req = ProviderRequest(
                prompt=prompt,
                session_id="runner-s1",
                func_tool=ToolSet([FunctionTool(name="dummy", description="d", parameters={})]),
            )
            await runner.reset(
                provider=primary,
                request=req,
                run_context=ContextWrapper(
                    context=None,
                    messages=[Message(role="user", content=prompt)],
                ),
                tool_executor=BaseFunctionToolExecutor(),
                agent_hooks=BaseAgentRunHooks(),
                streaming=True,
                fallback_providers=[fallback],
            )
            self.assertIsNone(runner._func_tool_for_provider())
            if not hasattr(runner, "_message_parts"):
                runner._message_parts = []
            if not hasattr(runner, "_message_indices"):
                runner._message_indices = {}
            return [r async for r in runner._iter_llm_responses_with_fallback()]

        with tempfile.TemporaryDirectory() as td:
            provider, procs, _ = _build_host_provider(
                Path(td), lambda i: _HostFakeProc(8950 + i, lambda *_: self.fail("write"))
            )
            try:
                fallback = _RecordingFallbackProvider()
                await _collect_runner(provider, fallback, "群" * 61000)
                self.assertEqual(fallback.call_count, 1)
                self.assertEqual(procs[0].stdin_lines, [])
            finally:
                await provider.terminate()

        # 1. Post-chunk failure -> role="err" terminal, fallback called 0 times
        with tempfile.TemporaryDirectory() as td1:

            def post_fail_builder(idx: int) -> _HostFakeProc:
                def on_stdin(proc: _HostFakeProc, _line: str) -> None:
                    proc.stdout.feed_json({"event": "assistant", "delta": "half "})
                    proc.stdout.feed_json(
                        {"event": "result", "result": {"status": "ERROR", "error": "mid crash"}}
                    )

                return _HostFakeProc(7000 + idx, on_stdin)

            p1, _, _ = _build_host_provider(Path(td1), post_fail_builder)
            fb1 = _RecordingFallbackProvider()
            res1 = await _collect_runner(p1, fb1)
            self.assertEqual([r.is_chunk for r in res1], [True, False])
            self.assertEqual(res1[-1].role, "err")
            self.assertEqual(fb1.call_count, 0)
            await p1.terminate()

        # 2. Chunks + empty SUCCESS result.response -> accumulated text, stdin == 1, fallback == 0
        with tempfile.TemporaryDirectory() as td2:

            def empty_succ_builder(idx: int) -> _HostFakeProc:
                def on_stdin(proc: _HostFakeProc, _line: str) -> None:
                    proc.stdout.feed_json({"event": "assistant", "delta": "Alpha "})
                    proc.stdout.feed_json({"event": "assistant", "delta": "Beta"})
                    proc.stdout.feed_json(
                        {"event": "result", "result": {"status": "SUCCESS", "response": ""}}
                    )

                return _HostFakeProc(7100 + idx, on_stdin)

            p2, procs2, _ = _build_host_provider(Path(td2), empty_succ_builder)
            fb2 = _RecordingFallbackProvider()
            res2 = await _collect_runner(p2, fb2)
            self.assertEqual([r.is_chunk for r in res2], [True, True, False])
            self.assertEqual(res2[-1].role, "assistant")
            self.assertEqual(res2[-1].completion_text, "Alpha Beta")
            self.assertEqual(len(procs2[0].stdin_lines), 1)
            self.assertEqual(fb2.call_count, 0)
            await p2.terminate()

        # 3. Pre-chunk failure -> raises AgyProviderError (no 3x retry) & triggers fallback
        with tempfile.TemporaryDirectory() as td3:

            def pre_fail_builder(idx: int) -> _HostFakeProc:
                def on_stdin(proc: _HostFakeProc, _line: str) -> None:
                    proc.stdout.feed_json(
                        {"event": "result", "result": {"status": "ERROR", "error": "pre fail"}}
                    )

                return _HostFakeProc(7200 + idx, on_stdin)

            p3, procs3, _ = _build_host_provider(Path(td3), pre_fail_builder)
            fb3 = _RecordingFallbackProvider("fallback success")
            res3 = await _collect_runner(p3, fb3)
            self.assertEqual(len(procs3), 1)  # NO 3x retry on primary
            self.assertEqual(fb3.call_count, 1)
            self.assertEqual(res3[-1].completion_text, "fallback success")
            await p3.terminate()

        # 4. Once Bridge has replied, neither a late failure nor an empty success
        # should trigger another attempt or hand the turn to a fallback provider.
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        service = BridgeService(AsyncMock(), lambda *_: [])
        self.assertTrue(await service.start())
        self.addAsyncCleanup(service.stop)
        event = SimpleNamespace(
            unified_msg_origin="runner-s1",
            is_private_chat=lambda: True,
            get_platform_id=lambda: "qq",
            get_sender_id=lambda: "7",
        )
        req = SimpleNamespace(session_id="runner-s1", func_tool=ToolSet())
        for result in ({"status": "ERROR", "error": "late"}, {"status": "SUCCESS", "response": ""}):
            with self.subTest(status=result["status"]), tempfile.TemporaryDirectory() as td4:

                def after_delivery(proc, _line, terminal=result):
                    (slot,) = service._slots.values()
                    slot.active_turn.delivered = True
                    proc.stdout.feed_json({"event": "result", "result": terminal})

                p4, procs4, _ = _build_host_provider(
                    Path(td4), lambda idx: _HostFakeProc(7300 + idx, after_delivery)
                )
                try:
                    store = p4._config_store
                    store.update(
                        replace(store.get(), bridge_enabled=True, enabled_bridge_tools=("lookup",))
                    )
                    capture_request(event, req, None, False, service)
                    capture_run(event, ContextWrapper(context=SimpleNamespace(event=event)))
                    fb4 = _RecordingFallbackProvider()
                    res4 = await _collect_runner(p4, fb4)
                    self.assertEqual(fb4.call_count, 0)
                    self.assertEqual(len(procs4), 1)
                    self.assertEqual(len(procs4[0].stdin_lines), 1)
                    self.assertEqual(len(res4), 1)
                    self.assertEqual(res4[0].role, "assistant")
                    self.assertFalse(res4[0].completion_text)
                finally:
                    await p4.terminate()
