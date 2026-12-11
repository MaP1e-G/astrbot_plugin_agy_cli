"""Notice-index isolation and matcher lifetime under the real AstrBot runtime."""

import gc
import json
import tempfile
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace

from agy_provider.attachment_notices import NoticeIndex, notice_pattern

# This fixture establishes an isolated ASTRBOT_ROOT before host imports.
from tests.test_host_compat_attachments import (
    Message,
    ProviderRequest,
    append_audio_attachment,
    bind_attachment_sources,
    sanitize_contexts_by_modalities,
)
from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc


class TestHostAttachmentIndex(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_conversation_scope_plain_stream_and_return_to_a(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prompts = []

                def builder(index, prompts=prompts):
                    def stdin(proc, line):
                        prompts.append(json.loads(line)["message"]["content"])
                        proc.stdout.feed_json({"event": "assistant", "delta": "one"})
                        proc.stdout.feed_json({"event": "assistant", "delta": " two"})
                        proc.stdout.feed_json(
                            {
                                "event": "result",
                                "result": {"status": "SUCCESS", "response": "one two"},
                            }
                        )

                    return _HostFakeProc(94000 + index, stdin)

                provider, _, _ = _build_host_provider(root, builder)

                async def arguments(req):
                    bind_attachment_sources(SimpleNamespace(session_id="session"), req)
                    contexts = [*req.contexts, Message.model_validate(await req.assemble_context())]
                    contexts, _ = sanitize_contexts_by_modalities(contexts, ["text", "image"])
                    # AstrBot 4.24.0's call shape omits conversation fields.
                    return dict(
                        contexts=contexts,
                        session_id=req.session_id,
                        extra_user_content_parts=req.extra_user_content_parts,
                    )

                async def call(kwargs, provider=provider, streaming=streaming):
                    if streaming:
                        return [r async for r in provider.text_chat_stream(**kwargs)]
                    return await provider.text_chat(**kwargs)

                try:
                    req_a = ProviderRequest(prompt="read", session_id="session")
                    req_a.conversation = SimpleNamespace(cid="A")
                    append_audio_attachment(req_a, "/host/temp/audio.wav")
                    old = req_a.extra_user_content_parts[0].text
                    await call(await arguments(req_a))
                    self.assertEqual(
                        provider.pool._attachment_notice_index.remember(("session", "A"), ()),
                        (old,),
                    )
                    await provider.pool.close_all()
                    req_b = ProviderRequest(prompt="plain B", session_id="session")
                    req_b.conversation = SimpleNamespace(cid="B")
                    responses = [
                        r async for r in provider.text_chat_stream(**await arguments(req_b))
                    ]
                    self.assertEqual(
                        [r.completion_text for r in responses if r.is_chunk], ["one", " two"]
                    )
                    self.assertEqual(
                        provider.pool._attachment_notice_index.remember(("session", "B"), ()), ()
                    )
                    self.assertEqual(
                        provider.pool._attachment_notice_index.remember(("session", ""), ()), ()
                    )
                    await provider.pool.close_all()
                    suffix = "请转写[保留]"
                    req_a2 = ProviderRequest(
                        prompt="next",
                        session_id="session",
                        contexts=[
                            {"role": "user", "content": "read\n" + old + suffix},
                            {"role": "assistant", "content": "one two"},
                        ],
                    )
                    req_a2.conversation = SimpleNamespace(cid="A")
                    await call(await arguments(req_a2))
                    self.assertIn(suffix, prompts[-1])
                    self.assertNotIn("/host/temp", prompts[-1])
                    self.assertIn("历史轮次", prompts[-1])
                    await provider.pool.close_all()
                    req_a3 = ProviderRequest(prompt="next again", session_id="session")
                    req_a3.conversation = SimpleNamespace(cid="A")
                    historical = ProviderRequest()
                    append_audio_attachment(historical, "/host/temp/audio.wav]alternate.wav")
                    req_a3.contexts = [
                        {
                            "role": "user",
                            "content": [
                                part.model_dump_for_context()
                                for part in historical.extra_user_content_parts
                            ],
                        },
                        {"role": "assistant", "content": "done"},
                    ]
                    await call(await arguments(req_a3))
                    self.assertNotIn("alternate.wav", prompts[-1])
                    self.assertIn("历史轮次", prompts[-1])
                finally:
                    await provider.terminate()

    def test_matcher_snapshots_release_after_index_eviction_and_clear(self):
        refs = []
        index = NoticeIndex(max_entries=1)
        for number in range(4):
            text = (
                f"[Video Attachment: name v.mp4, ref https://example.invalid/v.mp4?nonce={number}]"
            )
            matcher = notice_pattern(index.remember(("s", "c"), (text,)))
            refs.append(weakref.ref(matcher))
            self.assertEqual(len(list(matcher.finditer(text))), 1)
            del matcher
        index.clear()
        gc.collect()
        self.assertTrue(all(ref() is None for ref in refs))


if __name__ == "__main__":
    unittest.main()
