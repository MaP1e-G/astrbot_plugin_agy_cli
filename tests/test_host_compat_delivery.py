"""Host-compat tests verifying real AstrBot 4.30.3 present_turn delivery contract."""

from __future__ import annotations

import asyncio
import atexit
import base64
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
_HOST_ROOT = tempfile.TemporaryDirectory(prefix="astrbot_delivery_compat_")
os.environ["ASTRBOT_ROOT"] = _HOST_ROOT.name
atexit.register(_HOST_ROOT.cleanup)

from mcp.types import CallToolResult, ImageContent  # noqa: E402
from PIL import Image  # noqa: E402

from agy_provider.bridge_executor import _consume  # noqa: E402
from agy_provider.bridge_service import ActiveTurnBinding  # noqa: E402
from agy_provider.config import PluginRuntimeConfig, RuntimeConfigStore  # noqa: E402
from agy_provider.media import MediaCacheManager  # noqa: E402
from agy_provider.provider import AgyCliProvider  # noqa: E402
from agy_provider.security import McpDiscoveryRoots  # noqa: E402
from tests.test_host_compat_rag import _HostFakeProc  # noqa: E402


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(10, 80, 120)).save(buf, format="PNG")
    return buf.getvalue()


def _extract_read_path(prompt: str) -> str:
    match = re.search(r'read_file\("([^"\n]+)"\)', prompt)
    assert match is not None, f"expected read_file hint in prompt: {prompt!r}"
    return match.group(1)


def _make_provider(root: Path, factory) -> AgyCliProvider:
    ws = root / "workspace"
    cfg = PluginRuntimeConfig.from_mapping(
        {
            "executable": "agy",
            "workspace_dir": str(ws),
            "timeout_seconds": 5,
            "max_retries": 0,
        }
    )
    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=root / "global_cfg",
        builtin_plugins_dir=root / "builtin_plugins",
        global_settings_path=root / "global_settings.json",
    )
    return AgyCliProvider(
        {"id": "agy_host_delivery", "model": "gemini-2.5-pro", "modalities": ["text", "image"]},
        {},
        config_store=RuntimeConfigStore(cfg),
        data_dir=root / "data",
        process_factory=factory,
        mcp_discovery_roots=roots,
        temp_dir=root / "sys_temp",
        allowed_attachment_dir=root,
        graceful_close_timeout=0.05,
    )


class _ProviderTurnAdapter:
    """Adapt AgyCliProvider.text_chat_stream() to AstrBot 4.30.3 AgentTurn events."""

    def __init__(self, stream_coro_factory) -> None:
        self._stream_factory = stream_coro_factory
        self.cancellation_requested = False
        self.input = SimpleNamespace(
            event=SimpleNamespace(
                unified_msg_origin="test:FriendMessage:u1",
                get_platform_name=lambda: "webchat",
                set_extra=lambda *a, **kw: None,
                get_extra=lambda *a, **kw: None,
                trace=SimpleNamespace(record=lambda *a, **kw: None),
            )
        )
        self.final_history_text: str = ""

    async def events(self):
        from astrbot.core.agent.events import (
            MessageCompleted,
            TextDelta,
            TurnFinished,
        )
        from astrbot.core.agent.output import PlainOutput
        from astrbot.core.agent.runtime import TurnResult, TurnStatus

        msg_id = "msg-1"
        final_text = ""
        async for resp in self._stream_factory():
            text = resp.completion_text or ""
            if resp.is_chunk:
                if text:
                    yield SimpleNamespace(
                        payload=TextDelta(message_id=msg_id, part_index=0, text=text)
                    )
            else:
                final_text = text
                self.final_history_text = text
                content = (PlainOutput(text=text),) if text else ()
                yield SimpleNamespace(payload=MessageCompleted(message_id=msg_id, content=content))

        content = (PlainOutput(text=final_text),) if final_text else ()
        yield SimpleNamespace(
            payload=TurnFinished(result=TurnResult(status=TurnStatus.COMPLETED, content=content))
        )


class TestHostCompatDeliveryContract(unittest.IsolatedAsyncioTestCase):
    """Verify real AstrBot present_turn(streaming=True) delivers complete safe answers once."""

    async def _collect_presented_text(self, stream_factory) -> tuple[list[str], str]:
        from astrbot.core.agent_output import present_turn

        adapter = _ProviderTurnAdapter(stream_factory)
        presented: list[str] = []
        async for chain in present_turn(adapter, streaming=True):
            text = "".join(getattr(comp, "text", "") for comp in chain.chain)
            if text:
                presented.append(text)
        return presented, adapter.final_history_text

    async def test_plain_text_streams_incrementally_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def on_stdin(proc, _line):
                proc.stdout.feed_json({"event": "init", "conversation_id": "c-plain"})
                proc.stdout.feed_json({"event": "assistant", "delta": "Hello "})
                proc.stdout.feed_json({"event": "assistant", "delta": "world"})
                proc.stdout.feed_json(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "conversation_id": "c-plain",
                            "response": "Hello world",
                            "num_turns": 1,
                        },
                    }
                )

            async def factory(*args, **kwargs):
                return _HostFakeProc(401, on_stdin)

            provider = _make_provider(root, factory)
            try:
                presented, history_text = await self._collect_presented_text(
                    lambda: provider.text_chat_stream(prompt="hi", session_id="s_plain")
                )
                self.assertEqual(presented, ["Hello ", "world"])
                self.assertEqual("".join(presented), "Hello world")
                self.assertEqual(history_text, "Hello world")
            finally:
                await provider.terminate()

    async def test_buffered_from_first_chunk_delivers_safe_answer_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "host_img_root"
            root.mkdir()
            img_path = root / "photo.png"
            img_path.write_bytes(_png_bytes())

            def on_stdin(proc, line):
                prompt = json.loads(line)["message"]["content"]
                cached = _extract_read_path(prompt)
                response = f"Answer: {cached} done"
                cut = response.index("media_sessions") + 6
                proc.stdout.feed_json({"event": "init", "conversation_id": "c-img"})
                proc.stdout.feed_json({"event": "assistant", "delta": response[:cut]})
                proc.stdout.feed_json({"event": "assistant", "delta": response[cut:]})
                proc.stdout.feed_json(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "conversation_id": "c-img",
                            "response": response,
                            "num_turns": 1,
                        },
                    }
                )

            async def factory(*args, **kwargs):
                return _HostFakeProc(402, on_stdin)

            provider = _make_provider(root, factory)
            try:
                presented, history_text = await self._collect_presented_text(
                    lambda: provider.text_chat_stream(
                        prompt="look", session_id="s_img", image_urls=[str(img_path)]
                    )
                )
                self.assertEqual(presented, ["Answer: done"])
                self.assertEqual(history_text, "Answer: done")
                self.assertNotIn("host_img_root", "".join(presented))
                self.assertNotIn("media_sessions", "".join(presented).lower())
            finally:
                await provider.terminate()

    async def test_mid_turn_image_after_opening_delta_delivers_full_safe_answer_once(self) -> None:
        """R19-01: opening delta + mid-turn PNG ingest must NOT lose the rest in present_turn."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "host_mid_root"
            root.mkdir()
            captured_caches: list[MediaCacheManager] = []
            orig_init = MediaCacheManager.__init__

            def spy_init(self_cache, *args, **kwargs):
                orig_init(self_cache, *args, **kwargs)
                captured_caches.append(self_cache)

            b64_png = base64.b64encode(_png_bytes()).decode("ascii")

            async def fake_tool_handler(_event):
                return CallToolResult(
                    content=[ImageContent(type="image", data=b64_png, mimeType="image/png")]
                )

            fake_tool = SimpleNamespace(name="capture", handler=fake_tool_handler)
            opening_seen = asyncio.Event()

            def on_stdin(proc, _line):
                async def drive() -> None:
                    proc.stdout.feed_json({"event": "init", "conversation_id": "c-host-mid"})
                    proc.stdout.feed_json({"event": "assistant", "delta": "Checking. "})
                    await asyncio.wait_for(opening_seen.wait(), timeout=2.0)

                    cache = captured_caches[-1]
                    event = SimpleNamespace()
                    binding = ActiveTurnBinding(
                        turn_id="t1",
                        session_id="s_host_mid",
                        event=event,
                        run_context=SimpleNamespace(context=SimpleNamespace(event=event)),
                        host_tools_by_name={"capture": fake_tool},
                        deadline=10**9,
                        cancel_event=asyncio.Event(),
                        media_cache_dir=cache.media_cache_dir,
                        media_cache=cache,
                        content_safety_response_enabled=False,
                        principal=("test", "s_host_mid", "u1"),
                        group_origin=None,
                    )
                    tool_res = await _consume(binding, fake_tool, {}, lambda: None)
                    cached = _extract_read_path(tool_res["content"][0]["text"])
                    post = f"Answer: {cached} done"
                    cut = post.index("media_sessions") + 6
                    proc.stdout.feed_json({"event": "assistant", "delta": post[:cut]})
                    proc.stdout.feed_json({"event": "assistant", "delta": post[cut:]})
                    proc.stdout.feed_json(
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "conversation_id": "c-host-mid",
                                "response": f"Checking. {post}",
                                "num_turns": 1,
                            },
                        }
                    )

                asyncio.get_running_loop().create_task(drive())

            async def factory(*args, **kwargs):
                return _HostFakeProc(403, on_stdin)

            with patch.object(MediaCacheManager, "__init__", spy_init):
                provider = _make_provider(root, factory)
                try:

                    async def observed_stream():
                        async for resp in provider.text_chat_stream(
                            prompt="check", session_id="s_host_mid"
                        ):
                            if resp.is_chunk and resp.completion_text == "Checking. ":
                                opening_seen.set()
                            yield resp

                    presented, history_text = await self._collect_presented_text(observed_stream)
                    visible = "".join(presented)
                    self.assertEqual(visible, "Checking. Answer: done")
                    self.assertEqual(history_text, "Checking. Answer: done")
                    self.assertNotIn("host_mid_root", visible)
                    self.assertNotIn("media_sessions", visible.lower())
                    self.assertNotIn("img_", visible)
                finally:
                    await provider.terminate()


if __name__ == "__main__":
    unittest.main()
