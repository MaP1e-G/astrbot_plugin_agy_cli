"""Real host serialization for confirmed-boundary priority and default index eviction."""

import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from agy_provider.attachment_notices import NoticeIndex
from tests.test_host_compat_attachments import (
    MediaCacheManager,
    Message,
    ProviderRequest,
    Record,
    TextPart,
    append_audio_attachment,
    bind_attachment_sources,
    build_sync_payload,
    plan_context_sync,
    render_prompt_for_agy,
    sanitize_contexts_by_modalities,
)
from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc


class TestHostAttachmentPriority(unittest.IsolatedAsyncioTestCase):
    async def test_current_confirmed_short_boundary_wins_over_long_history(self):
        for streaming in (False, True):
            for seeded in (False, True):
                with (
                    self.subTest(streaming=streaming, seeded=seeded),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    source = root / "audio.wav"
                    with wave.open(str(source), "wb") as writer:
                        writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
                        writer.writeframes(bytes(160))
                    prompts, counts = [], []

                    def builder(index, prompts=prompts, counts=counts, root=root):
                        def stdin(proc, line):
                            prompts.append(json.loads(line)["message"]["content"])
                            counts.append(len(list(root.rglob("att_*"))))
                            proc.stdout.feed_json(
                                {
                                    "event": "result",
                                    "result": {"status": "SUCCESS", "response": "done"},
                                }
                            )

                        return _HostFakeProc(95000 + index, stdin)

                    provider, _, _ = _build_host_provider(root, builder)
                    provider.pool._allowed_attachment_dir = root

                    async def call(req, provider=provider, streaming=streaming):
                        contexts, _ = sanitize_contexts_by_modalities(
                            [Message.model_validate(await req.assemble_context())],
                            ["text", "image"],
                        )
                        kwargs = dict(
                            contexts=contexts,
                            session_id="session",
                            conversation_id="c",
                            extra_user_content_parts=req.extra_user_content_parts,
                        )
                        if streaming:
                            return [r async for r in provider.text_chat_stream(**kwargs)]
                        return await provider.text_chat(**kwargs)

                    body = "Please transcribe [prefix]"
                    try:
                        if seeded:
                            req = ProviderRequest(prompt="read", session_id="session")
                            req.conversation = SimpleNamespace(cid="c")
                            append_audio_attachment(req, str(source) + "]Please transcribe [prefix")
                            bind_attachment_sources(SimpleNamespace(session_id="session"), req)
                            await call(req)
                            await provider.pool.close_all()
                        req = ProviderRequest(prompt="read", session_id="session")
                        req.conversation = SimpleNamespace(cid="c")
                        append_audio_attachment(req, str(source))
                        bind_attachment_sources(
                            SimpleNamespace(
                                session_id="session",
                                message_obj=SimpleNamespace(message=[Record(file=str(source))]),
                            ),
                            req,
                        )
                        original = req.extra_user_content_parts[0].text
                        req.extra_user_content_parts[0] = TextPart(text=original + body)
                        await call(req)
                        self.assertIn("read_file", prompts[-1])
                        self.assertIn(body, prompts[-1])
                        self.assertNotIn(str(source), prompts[-1])
                        self.assertEqual(counts[-1], 1)
                        self.assertFalse(list(root.rglob("turn_*")))
                    finally:
                        await provider.terminate()

    async def test_default_eviction_relearns_the_independent_complete_history_block(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            req = ProviderRequest(prompt="read")
            append_audio_attachment(req, "/host/temp/audio.wav]final.wav")
            full = req.extra_user_content_parts[0].text
            short = "[Audio Attachment: path /host/temp/audio.wav]"
            contexts, _ = sanitize_contexts_by_modalities(
                [Message.model_validate(await req.assemble_context())], ["text", "image"]
            )
            contexts += [
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "next"},
            ]

            async def render(index):
                scope = ("s", "c")
                payload = build_sync_payload(
                    contexts=contexts,
                    attachment_notice_history=index.remember(scope, ()),
                    attachment_notice_blocks=index.block_boundaries(scope),
                )
                plan = plan_context_sync(
                    payload,
                    session_id="s",
                    conversation_id="c",
                    current_config_sig="cfg",
                    max_turns_per_session=80,
                    warm_session=None,
                )
                return await render_prompt_for_agy(plan, MediaCacheManager(root / "images"))

            expected = await render(NoticeIndex())
            for partial in (False, True):
                with self.subTest(partial=partial):
                    index = NoticeIndex()
                    scope = ("s", "c")
                    index.remember(scope, (full, short))
                    index.remember_block(scope, full, (full, short) if partial else (full,))
                    index.remember(
                        scope,
                        (
                            *(
                                f"[Audio Attachment: path /host/temp/padding_{n}.wav]"
                                for n in range(255)
                            ),
                            short,
                        ),
                    )
                    self.assertEqual(await render(index), expected)
                    self.assertEqual(index.block_boundaries(scope), {})


if __name__ == "__main__":
    unittest.main()
