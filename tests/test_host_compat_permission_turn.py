"""Reload the plugin during a streaming reply with a simulated CLI."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests.test_host_compat_plugin import _HostContext, _HostLikeProviderManager
from tests.test_host_compat_rag import _HostFakeProc, _make_png_data_uri


class TestPermissionReload(unittest.IsolatedAsyncioTestCase):
    async def test_save_and_reload_after_first_chunk(self) -> None:
        import main
        from agy_provider.permissions import PermissionSet, Profile

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(main, "_resolve_plugin_data_dir", return_value=root))
        self.enterContext(patch("agy_provider.provider._default_data_dir", return_value=root))
        pm = _HostLikeProviderManager(
            [
                {
                    "id": "agy1",
                    "type": "agy_cli_chat_completion",
                    "enable": True,
                    "model": "m1",
                    "modalities": ["text", "image"],
                }
            ],
            default_id="agy1",
        )
        ctx = _HostContext(pm)
        cfg = {"workspace_dir": str(root / "ws"), "executable": "agy"}
        star = main.Main(ctx, cfg)
        await star.initialize()
        await pm.initialize()
        old = pm.inst_map["agy1"]
        first_chunk = asyncio.Event()
        proc = _HostFakeProc(
            88137, lambda p, _: p.stdout.feed_json({"event": "assistant", "delta": "half "})
        )
        old.pool._process_factory = AsyncMock(return_value=proc)
        old.pool._graceful_close_timeout = 0.1

        async def stream():
            responses = []
            async for response in old.text_chat_stream(prompt="one", session_id="chat"):
                responses.append((response.role, response.is_chunk))
                if response.is_chunk:
                    first_chunk.set()
            return responses

        task = asyncio.create_task(stream())
        store = star._policies
        try:
            await asyncio.wait_for(first_chunk.wait(), 5)
            saved = store.save(
                PermissionSet(
                    profiles=(Profile("text", "Text", (("enable_image_read", False),)),),
                    fallback_id="text",
                )
            )
        finally:
            await asyncio.wait_for(star.terminate(), 5)
            replies = await asyncio.wait_for(task, 3)
        self.assertEqual(replies, [("assistant", True), ("err", False)])
        self.assertTrue(store.closed)
        self.assertFalse(old.pool._active_handles)
        self.assertFalse(old.pool._warm_pool)
        self.assertIsNotNone(proc.returncode)
        self.assertEqual(len(proc.stdin_lines), 1)

        new = main.Main(ctx, cfg)
        self.addAsyncCleanup(new.terminate)
        await new.initialize()
        self.assertEqual(new._policies.state.policies, saved)
        provider = pm.inst_map["agy1"]
        self.assertIsNot(provider, old)
        self.assertIs(pm.curr_provider_inst, provider)
        result = {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
        next_proc = _HostFakeProc(88138, lambda p, _: p.stdout.feed_json(result))
        provider.pool._process_factory = AsyncMock(return_value=next_proc)
        provider.pool._graceful_close_timeout = 0.1
        response = await provider.text_chat(
            prompt="two", session_id="chat", image_urls=[_make_png_data_uri((1, 2, 3))]
        )
        self.assertEqual(response.completion_text, "ok")
        self.assertEqual(len(next_proc.stdin_lines), 1)
        self.assertIn("当前会话未开放图片理解", next_proc.stdin_lines[0])
        self.assertNotIn("read_file(", next_proc.stdin_lines[0])
