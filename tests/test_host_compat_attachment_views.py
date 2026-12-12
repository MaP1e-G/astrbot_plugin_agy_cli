"""Real host modality and persistence views retain attachment provenance."""

import tempfile
import unittest
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Import the fixture before AstrBot so its runtime root stays isolated.
from tests import test_host_compat_attachment_lineage as lineage
from tests.test_host_compat_attachments import (
    Message,
    ProviderRequest,
    Record,
    TextPart,
    TurnAttachmentManager,
    Video,
    append_audio_attachment,
    append_quoted_audio_attachment,
    append_video_attachment,
    bind_attachment_sources,
    build_sync_payload,
    dump_messages,
    sanitize_contexts_by_modalities,
)
from tests.test_host_compat_rag import ImageURLPart, _make_png_data_uri


class TestHostAttachmentViews(unittest.IsolatedAsyncioTestCase):
    def setup_case(self, root):
        return lineage.TestHostAttachmentLineage.setup_case(self, root)

    async def call(self, provider, request, contexts, streaming=False):
        kwargs = dict(
            contexts=contexts,
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=request.extra_user_content_parts,
        )
        if streaming:
            responses = [r async for r in provider.text_chat_stream(**kwargs)]
            self.assertEqual(responses[-1].completion_text, "done")
        else:
            self.assertEqual((await provider.text_chat(**kwargs)).completion_text, "done")

    def bind(self, req, paths, kind="Audio"):
        req.conversation = SimpleNamespace(cid="c")
        bind_attachment_sources(
            SimpleNamespace(
                session_id="session",
                message_obj=SimpleNamespace(message=[Record(file=str(path)) for path in paths]),
                _agy_attachment_capture=([(kind, str(path)) for path in paths], []),
            ),
            req,
        )

    async def test_current_image_placeholder_and_insertions_keep_real_wav_readable(self):
        for mode in ("image", "insert", "insert-temp", "image-insert-temp"):
            for streaming in (False, True):
                with (
                    self.subTest(mode=mode, streaming=streaming),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    paths, provider, prompts, copied = self.setup_case(root)
                    req = ProviderRequest(prompt="read", session_id="session")
                    if "image" in mode:
                        req.extra_user_content_parts.append(
                            ImageURLPart(
                                image_url=ImageURLPart.ImageURL(
                                    url=_make_png_data_uri((1, 2, 3)), id="extra"
                                )
                            )
                        )
                    append_audio_attachment(req, str(paths[0]))
                    self.bind(req, paths[:1])
                    if "insert" in mode:
                        part = TextPart(text="ordinary inserted text")
                        if "temp" in mode:
                            part.mark_as_temp()
                        req.extra_user_content_parts.insert(0, part)
                    try:
                        assembled = Message.model_validate(await req.assemble_context())
                        contexts, _ = sanitize_contexts_by_modalities([assembled], ["text"])
                        if "image" in mode:
                            self.assertTrue(
                                any(p.get("text") == "[Image]" for p in contexts[0]["content"])
                            )
                        await self.call(provider, req, contexts, streaming)
                        self.assertEqual(copied[-1], [paths[0].read_bytes()])
                        self.assertNotIn(str(paths[0]), prompts[-1])
                        saved = dump_messages([assembled])
                        saved_contexts, _ = sanitize_contexts_by_modalities(
                            [Message.model_validate(saved[0])], ["text"]
                        )
                        current = build_sync_payload(
                            contexts=contexts, extra_user_content_parts=req.extra_user_content_parts
                        )
                        persisted = build_sync_payload(contexts=saved_contexts)
                        self.assertEqual(current.incoming_fps, persisted.incoming_fps)
                        self.assertFalse(list(root.rglob("turn_*")))
                    finally:
                        lineage.clear_attachment_sources()
                        await provider.terminate()

    async def test_temporary_rag_removal_preserves_recorded_body_in_saved_history(self):
        suffix = "请转写[第二段]"
        for form in ("structured", "collapsed", "escaped"):
            for temporary_position in (0, 1):
                with (
                    self.subTest(form=form, position=temporary_position),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    paths, provider, prompts, copied = self.setup_case(root)
                    req = ProviderRequest(prompt="read", session_id="session")
                    append_audio_attachment(req, str(paths[0]))
                    req.extra_user_content_parts.insert(
                        temporary_position, TextPart(text="temporary RAG").mark_as_temp()
                    )
                    self.bind(req, paths[:1])
                    audio_index = 1 if temporary_position == 0 else 0
                    req.extra_user_content_parts[audio_index] = TextPart(
                        text=req.extra_user_content_parts[audio_index].text + suffix
                    )
                    try:
                        assembled = Message.model_validate(await req.assemble_context())
                        contexts, _ = sanitize_contexts_by_modalities(
                            [assembled], ["text", "image"]
                        )
                        await self.call(provider, req, contexts)
                        self.assertEqual(copied[-1], [paths[0].read_bytes()])
                        self.assertIn(suffix, prompts[-1])
                        saved = dump_messages([assembled])[0]
                        self.assertEqual(len(assembled.content), 3)
                        self.assertEqual(len(saved["content"]), 2)
                        if form != "structured":
                            saved = {
                                "role": "user",
                                "content": ("\n" if form == "collapsed" else "\\n").join(
                                    p["text"] for p in saved["content"]
                                ),
                            }
                        await provider.pool.close_all()
                        await provider.text_chat(
                            prompt="next",
                            contexts=[saved, {"role": "assistant", "content": "done"}],
                            session_id="session",
                            conversation_id="c",
                        )
                        self.assertIn(suffix, prompts[-1])
                        self.assertNotIn("temporary RAG", prompts[-1])
                        self.assertEqual(copied[-1], [])
                        self.assertFalse(list(root.rglob("att_*")))
                    finally:
                        lineage.clear_attachment_sources()
                        await provider.terminate()

    async def test_seven_notice_types_survive_host_view_combinations(self):
        kinds = (
            ("File", False, False),
            ("File", True, False),
            ("Audio", False, False),
            ("Audio", True, False),
            ("Video", False, False),
            ("Video", True, False),
            ("Video", True, True),
        )
        modes = (
            "baseline",
            "image",
            "temp-image",
            "insert-temp",
            "image-insert",
            "image-insert-temp",
            "temp-at-bind",
        )
        current_count = history_count = 0
        for (kind, quoted, remote), mode, streaming, caption in product(
            kinds, modes, (False, True), ("read", "")
        ):
            with self.subTest(
                kind=kind,
                quoted=quoted,
                remote=remote,
                mode=mode,
                streaming=streaming,
                caption=caption,
            ):
                await self.run_notice_case(kind, quoted, remote, mode, streaming, caption)
                current_count += 1
                history_count += 3
        self.assertEqual(current_count, 196)
        self.assertEqual(history_count, 588)

    async def run_notice_case(self, kind, quoted, remote, mode, streaming, caption):
        suffix = "请解释[正文]"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths, provider, prompts, copied = self.setup_case(root)
            req = ProviderRequest(prompt=caption, session_id="session")
            if "image" in mode:
                image = ImageURLPart(
                    image_url=ImageURLPart.ImageURL(url=_make_png_data_uri((1, 2, 3)), id="image")
                )
                req.extra_user_content_parts.append(
                    image.mark_as_temp() if mode == "temp-image" else image
                )
            if mode == "temp-at-bind":
                req.extra_user_content_parts.append(TextPart(text="RAG text").mark_as_temp())
            source = str(paths[0])
            if kind == "Audio":
                (append_quoted_audio_attachment if quoted else append_audio_attachment)(req, source)
            elif kind == "Video":
                if remote:
                    with patch.object(
                        Video, "convert_to_file_path", side_effect=ValueError("uncached")
                    ):
                        await append_video_attachment(
                            req,
                            Video(file="https://example.invalid/clip.mp4?page=1"),
                            quoted=quoted,
                        )
                else:
                    with patch.object(Video, "convert_to_file_path", return_value=source):
                        await append_video_attachment(req, Video(file=source), quoted=quoted)
            else:
                quote = " in quoted message" if quoted else ""
                req.extra_user_content_parts.append(
                    TextPart(text=f"[File Attachment{quote}: name notes.txt, path {source}]")
                )
            self.bind(req, [] if remote else paths[:1], kind)
            notice_index = len(req.extra_user_content_parts) - 1
            req.extra_user_content_parts[notice_index] = TextPart(
                text=req.extra_user_content_parts[notice_index].text + suffix
            )
            if "insert" in mode:
                inserted = TextPart(text="inserted text")
                if "temp" in mode:
                    inserted.mark_as_temp()
                req.extra_user_content_parts.insert(0, inserted)
            calls = []

            async def render(manager, media_kind, path, name=None):
                calls.append((media_kind, path))
                return "[authorized attachment staged]"

            try:
                assembled = Message.model_validate(await req.assemble_context())
                contexts, _ = sanitize_contexts_by_modalities([assembled], ["text"])
                with patch.object(TurnAttachmentManager, "render", render):
                    await self.call(provider, req, contexts, streaming)
                saved = dump_messages([assembled])[0]
                saved_contexts, _ = sanitize_contexts_by_modalities(
                    [Message.model_validate(saved)], ["text"]
                )
                with self.subTest(stage="current"):
                    self.assertEqual(len(calls), 0 if remote else 1)
                    self.assertIn(suffix, prompts[-1])
                    self.assertEqual(
                        build_sync_payload(
                            contexts=contexts, extra_user_content_parts=req.extra_user_content_parts
                        ).incoming_fps,
                        build_sync_payload(contexts=saved_contexts).incoming_fps,
                    )
                for form in ("structured", "collapsed", "escaped"):
                    history = saved_contexts[0]
                    if form != "structured":
                        history = {
                            "role": "user",
                            "content": ("\n" if form == "collapsed" else "\\n").join(
                                p["text"] for p in history["content"]
                            ),
                        }
                    await provider.pool.close_all()
                    calls.clear()
                    with patch.object(TurnAttachmentManager, "render", render):
                        await provider.text_chat(
                            prompt="next",
                            contexts=[history, {"role": "assistant", "content": "done"}],
                            session_id="session",
                            conversation_id="c",
                        )
                    with self.subTest(stage="history", form=form):
                        self.assertEqual(calls, [])
                        self.assertIn(suffix, prompts[-1])
                        self.assertEqual(copied[-1], [])
            finally:
                lineage.clear_attachment_sources()
                await provider.terminate()


if __name__ == "__main__":
    unittest.main()
