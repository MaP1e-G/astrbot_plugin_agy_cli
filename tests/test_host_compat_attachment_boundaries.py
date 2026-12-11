"""Real host notice snapshots survive text concatenation and cold process replay."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# The shared host fixture isolates ASTRBOT_ROOT before importing AstrBot.
from tests.test_host_compat_attachments import (
    Message,
    ProviderRequest,
    TextPart,
    Video,
    append_audio_attachment,
    append_video_attachment,
    bind_attachment_sources,
    sanitize_contexts_by_modalities,
)
from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc


class TestHostNoticeBoundaries(unittest.IsolatedAsyncioTestCase):
    async def test_boundaries_survive_current_and_collapsed_history(self):
        for case in (
            "query-dot",
            "query-adjacent",
            "audio-zh",
            "file-alias",
            "no-extension",
            "relative",
        ):
            for streaming in (False, True):
                with (
                    self.subTest(case=case, streaming=streaming),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    req = ProviderRequest(prompt="read", session_id="session")
                    req.conversation = SimpleNamespace(cid="conversation")
                    sources = []
                    if case.startswith("query") or case == "relative":
                        ref = {
                            "query-dot": "https://example.invalid/clip.mp4?label=].draft&format=preview",
                            "query-adjacent": "https://example.invalid/clip.mp4?page=1",
                            "relative": "clip.mp4",
                        }[case]
                        with patch.object(
                            Video, "convert_to_file_path", side_effect=ValueError("offline")
                        ):
                            await append_video_attachment(req, Video(file=ref), quoted=True)
                        suffix = (
                            "Please summarize."
                            if case == "query-adjacent"
                            else " Explain, path /docs."
                        )
                    elif case == "file-alias":
                        source = root / "cache.txt"
                        source.write_text("contents", encoding="utf-8")
                        sources.append(("File", str(source)))
                        req.extra_user_content_parts.append(
                            TextPart(text=(f"[File Attachment: name original.txt, path {source}]"))
                        )
                        suffix = "请总结。"
                    else:
                        source = root / ("voice.wav" if case == "audio-zh" else "recording")
                        append_audio_attachment(req, str(source))
                        suffix = "请转写。" if case == "audio-zh" else " Please summarize."
                    suffix += " [正文保留]"
                    original = req.extra_user_content_parts[-1].text
                    bind_attachment_sources(
                        SimpleNamespace(
                            session_id="session", _agy_attachment_capture=(sources, [])
                        ),
                        req,
                    )
                    # A later hook concatenates the independent block and body.
                    req.extra_user_content_parts[-1] = TextPart(text=original + suffix)
                    contexts, _ = sanitize_contexts_by_modalities(
                        [Message.model_validate(await req.assemble_context())], ["text", "image"]
                    )
                    prompts = []

                    def builder(
                        index, prompts=prompts, suffix=suffix, original=original, case=case
                    ):
                        def stdin(proc, line):
                            text = json.loads(line)["message"]["content"]
                            prompts.append(text)
                            self.assertIn(suffix, text)
                            self.assertNotIn(original, text)
                            self.assertNotIn("format=preview", text)
                            self.assertNotIn("example.invalid", text)
                            self.assertEqual(
                                "read_file" in text, case == "file-alias" and len(prompts) == 1
                            )
                            proc.stdout.feed_json(
                                {
                                    "event": "result",
                                    "result": {"status": "SUCCESS", "response": "done"},
                                }
                            )

                        return _HostFakeProc(93000 + index, stdin)

                    provider, _, _ = _build_host_provider(root, builder)
                    provider.pool._allowed_attachment_dir = root

                    async def call(provider=provider, streaming=streaming, **kwargs):
                        if streaming:
                            return [r async for r in provider.text_chat_stream(**kwargs)]
                        return await provider.text_chat(**kwargs)

                    try:
                        await call(
                            contexts=contexts,
                            extra_user_content_parts=req.extra_user_content_parts,
                            session_id="session",
                            conversation_id="conversation",
                        )
                        await provider.pool.close_all()
                        history = [
                            {"role": "user", "content": "read\n" + original + suffix},
                            {"role": "assistant", "content": "done"},
                        ]
                        await call(
                            prompt="next",
                            contexts=history,
                            session_id="session",
                            conversation_id="conversation",
                        )
                        await provider.pool.close_all()
                        await call(
                            prompt="next again",
                            contexts=[*contexts, {"role": "assistant", "content": "done"}],
                            session_id="session",
                            conversation_id="conversation",
                        )
                        self.assertEqual(len(prompts), 3)
                        self.assertIn("历史轮次", prompts[-1])
                        self.assertFalse(list(root.rglob("turn_*")))
                    finally:
                        await provider.terminate()
                    self.assertEqual(
                        provider.pool._attachment_notice_index.remember(
                            ("session", "conversation"), ()
                        ),
                        (),
                    )


if __name__ == "__main__":
    unittest.main()
