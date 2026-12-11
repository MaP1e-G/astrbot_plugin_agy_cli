"""Real AstrBot request serialization preserves per-block and per-message lineage."""

import json
import re
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from tests.test_host_compat_attachments import (
    Message,
    ProviderRequest,
    Record,
    TextPart,
    append_audio_attachment,
    bind_attachment_sources,
    clear_attachment_sources,
    sanitize_contexts_by_modalities,
)
from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc


class TestHostAttachmentLineage(unittest.IsolatedAsyncioTestCase):
    def setup_case(self, root):
        paths = [root / "clip.wav", root / "clip.wav] draft.wav"]
        for n, path in enumerate(paths, 1):
            with wave.open(str(path), "wb") as writer:
                writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
                writer.writeframes(bytes([n]) * 160)
        prompts, copied = [], []

        def builder(index):
            def stdin(proc, line):
                text = json.loads(line)["message"]["content"]
                prompts.append(text)
                copied.append(
                    [Path(p).read_bytes() for p in re.findall(r'read_file\("([^"\n]+)"\)', text)]
                )
                proc.stdout.feed_json(
                    {"event": "result", "result": {"status": "SUCCESS", "response": "done"}}
                )

            return _HostFakeProc(96000 + index, stdin)

        provider, _, _ = _build_host_provider(root, builder)
        provider.pool._allowed_attachment_dir = root
        return paths, provider, prompts, copied

    async def request(self, provider, label, paths, suffix="", streaming=False):
        req = ProviderRequest(prompt=label, session_id="session")
        req.conversation = SimpleNamespace(cid="c")
        for path in paths:
            append_audio_attachment(req, str(path))
        bind_attachment_sources(
            SimpleNamespace(
                session_id="session",
                message_obj=SimpleNamespace(message=[Record(file=str(path)) for path in paths]),
            ),
            req,
        )
        req.extra_user_content_parts[0] = TextPart(
            text=req.extra_user_content_parts[0].text + suffix
        )
        contexts, _ = sanitize_contexts_by_modalities(
            [Message.model_validate(await req.assemble_context())], ["text", "image"]
        )
        kwargs = dict(
            contexts=contexts,
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=req.extra_user_content_parts,
        )
        if streaming:
            result = [r async for r in provider.text_chat_stream(**kwargs)]
            self.assertEqual(result[-1].completion_text, "done")
        else:
            self.assertEqual((await provider.text_chat(**kwargs)).completion_text, "done")
        return contexts[0]

    def history_form(self, message, form):
        if form == "structured":
            return message
        return {
            "role": "user",
            "content": "\n".join(part["text"] for part in message["content"]),
        }

    async def test_current_pair_reads_two_distinct_files(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                paths, provider, prompts, copied = self.setup_case(root)
                try:
                    await self.request(
                        provider, "read pair", paths, " draft.wav] keep both", streaming
                    )
                    self.assertEqual(copied[-1], [p.read_bytes() for p in paths])
                    self.assertIn(" draft.wav] keep both", prompts[-1])
                    self.assertNotIn(str(root), prompts[-1].replace(root.as_posix(), ""))
                    self.assertFalse(list(root.rglob("turn_*")))
                finally:
                    clear_attachment_sources()
                    await provider.terminate()

    async def test_cold_history_preserves_body_in_both_forms(self):
        for form in ("structured", "collapsed"):
            with self.subTest(form=form), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                paths, provider, prompts, copied = self.setup_case(root)
                try:
                    await self.request(provider, "original long", paths[1:])
                    await provider.pool.close_all()
                    message = await self.request(
                        provider, "original short", paths[:1], " draft.wav] keep this"
                    )
                    await provider.pool.close_all()
                    await provider.text_chat(
                        prompt="next",
                        contexts=[
                            self.history_form(message, form),
                            {"role": "assistant", "content": "done"},
                        ],
                        session_id="session",
                        conversation_id="c",
                    )
                    self.assertIn(" draft.wav] keep this", prompts[-1])
                    self.assertEqual(copied[-1], [])
                    self.assertFalse(list(root.rglob("att_*")))
                finally:
                    clear_attachment_sources()
                    await provider.terminate()

    async def test_identical_blocks_keep_each_messages_boundary(self):
        for form in ("structured", "collapsed"):
            for same_label in (False, True):
                with (
                    self.subTest(form=form, same_label=same_label),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    paths, provider, prompts, copied = self.setup_case(root)
                    try:
                        first = await self.request(
                            provider, "read" if same_label else "long", paths[1:]
                        )
                        await provider.pool.close_all()
                        second = await self.request(
                            provider, "read" if same_label else "short", paths[:1], " draft.wav]"
                        )
                        self.assertEqual(first["content"][1], second["content"][1])
                        await provider.pool.close_all()
                        await provider.text_chat(
                            prompt="again",
                            contexts=[
                                self.history_form(first, form),
                                {"role": "assistant", "content": "done"},
                                self.history_form(second, form),
                                {"role": "assistant", "content": "done"},
                            ],
                            session_id="session",
                            conversation_id="c",
                        )
                        self.assertEqual(prompts[-1].count(" draft.wav]"), 1)
                        self.assertEqual(copied[-1], [])
                        self.assertFalse(list(root.rglob("att_*")))
                    finally:
                        clear_attachment_sources()
                        await provider.terminate()


if __name__ == "__main__":
    unittest.main()
