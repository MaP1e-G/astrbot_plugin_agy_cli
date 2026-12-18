"""Exercise attachments through the real host's request serialization and configuration."""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import subprocess
import sys
import tempfile
import unittest
import wave
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
_HOST_ROOT = tempfile.TemporaryDirectory(prefix="astrbot_attachment_compat_")
os.environ["ASTRBOT_ROOT"] = _HOST_ROOT.name
atexit.register(_HOST_ROOT.cleanup)

from astrbot.core.agent.message import Message, TextPart, dump_messages  # noqa: E402
from astrbot.core.agent_media import (  # noqa: E402
    append_audio_attachment,
    append_quoted_audio_attachment,
    append_video_attachment,
)
from astrbot.core.config.astrbot_config import AstrBotConfig  # noqa: E402
from astrbot.core.message.components import File, Record, Reply, Video  # noqa: E402
from astrbot.core.provider.entities import ProviderRequest  # noqa: E402
from astrbot.core.provider.modalities import sanitize_contexts_by_modalities  # noqa: E402

from agy_provider.attachment_sources import (  # noqa: E402
    bind_attachment_sources,
    consume_attachment_sources,
)
from agy_provider.attachment_sources import (  # noqa: E402
    clear_attachment_sources as clear_attachment_sources,
)
from agy_provider.attachments import TurnAttachmentManager  # noqa: E402
from agy_provider.config import PluginRuntimeConfig, RuntimeConfigStore  # noqa: E402
from agy_provider.context_sync import (  # noqa: E402
    build_sync_payload,
    get_astrbot_attachment_temp_dir,
    plan_context_sync,
    render_prompt_for_agy,
)
from agy_provider.media import MediaCacheManager  # noqa: E402
from agy_provider.provider import AgyCliProvider  # noqa: E402
from agy_provider.security import McpDiscoveryRoots  # noqa: E402
from tests.test_host_compat_rag import _HostFakeProc  # noqa: E402


class TestHostAttachments(unittest.IsolatedAsyncioTestCase):
    async def test_file_outline_only_on_the_current_quote(self):
        quote = "<Quoted Message>\n[File:sample.txt]\n</Quoted Message>"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sample.txt").write_text("not attached")
            manager = TurnAttachmentManager(
                session_media_dir=root / "session",
                config=PluginRuntimeConfig().attachment_config(),
                allowed_root=root,
            )
            self.addCleanup(manager.cleanup)
            contexts = [{"role": "user", "content": quote}]
            for current in (True, False):
                plan = plan_context_sync(
                    build_sync_payload(contexts=contexts),
                    session_id="session",
                    conversation_id=None,
                    current_config_sig="c",
                    max_turns_per_session=80,
                    warm_session=None,
                )
                body = await render_prompt_for_agy(
                    plan, MediaCacheManager(root / "images"), attachment_manager=manager
                )
                self.assertEqual("请勿猜测路径" in body, current)
                self.assertNotIn("read_file(", body)
                self.assertFalse(manager.turn_dir.exists())
                contexts.append({"role": "user", "content": "next"})

    async def test_proactive_sources_require_components_and_builtin_origin(self):
        from astrbot.core.message.components import Plain

        from agy_provider.attachment_sources import acquire_attachment_sources

        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "current.txt"
            source.write_text("current")
            file = File(name=source.name, file=str(source))
            active = ProviderRequest(session_id="s", prompt="read")
            active._plugin_id = "astrbot team/astrbot"
            req = ProviderRequest(session_id="s", prompt="read")
            req._plugin_id = active._plugin_id
            event = SimpleNamespace(
                message_obj=SimpleNamespace(message=[]),
                session_id="s",
                is_at_or_wake_command=False,
                get_extra={"provider_request": active}.get,
            )

            def candidates(chain):
                event.message_obj.message = chain
                bind_attachment_sources(event, req)
                try:
                    return acquire_attachment_sources(
                        "s",
                        conversation_id=None,
                        prompt="read",
                        contexts=[],
                        extra_user_content_parts=req.extra_user_content_parts,
                    ).proactive
                finally:
                    clear_attachment_sources()

            quote = Reply(id="q", chain=[file])
            self.assertTrue(candidates([quote])[0].quoted)
            self.assertEqual(len(candidates([file, quote])), 1)
            self.assertFalse(candidates([Reply(id="outer", chain=[quote])]))
            notice = f"[File Attachment: name current.txt, path {source}]"
            self.assertFalse(candidates([Plain(notice)]))
            self.assertFalse(candidates([Plain("read")]))
            req.extra_user_content_parts.append(TextPart(text=notice))
            self.assertFalse(candidates([file]))
            req.extra_user_content_parts.clear()
            event.is_at_or_wake_command = True
            self.assertFalse(candidates([file]))
            event.is_at_or_wake_command = False
            active._plugin_id = "third/party"
            self.assertFalse(candidates([quote]))
            req._plugin_id = "third/party"
            self.assertFalse(candidates([file]))

    async def test_proactive_remote_video_policy_and_cleanup(self):
        from astrbot.core.utils import media_utils

        from agy_provider.attachments import ProactiveAttachment

        url = "https://example.invalid/sample.mp4?secret=hidden"
        item = ProactiveAttachment("Video", url, "", True)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "source.mp4"

            async def download(ref, path):
                self.assertEqual(ref, url)
                Path(path).write_bytes(b"\x00\x00\x00\x0cftypisom")

            manager = TurnAttachmentManager(
                session_media_dir=root / "session",
                config=PluginRuntimeConfig(enable_video_read=False).attachment_config(),
                allowed_root=root,
            )
            self.addCleanup(manager.cleanup)
            with (
                patch.object(media_utils, "_temp_media_path", return_value=target),
                patch.object(media_utils, "download_file", side_effect=download) as fetch,
            ):
                self.assertIn("已关闭", await manager.render_proactive(item))
                fetch.assert_not_awaited()
                manager.config = replace(
                    manager.config,
                    enable_video_read=True,
                    max_video_seconds=0,
                    max_attachments_per_turn=2,
                )
                hint = await manager.render_proactive(item)
                fetch.assert_awaited_once()
                self.assertIn("read_file(", hint)
                self.assertNotIn("secret", hint)
                self.assertFalse(target.exists())
                self.assertEqual(len(list(manager.turn_dir.glob("att_*"))), 1)
                fetch.side_effect = OSError(url)
                failed = await manager.render_proactive(item)
                self.assertNotIn("secret", failed)
                self.assertNotIn("read_file(", failed)
                self.assertIn("请勿猜测", failed)
                self.assertIn("数量上限", await manager.render_proactive(item))
                self.assertEqual(fetch.await_count, 2)
                manager.cleanup()
                self.assertFalse(manager.turn_dir.exists())

    async def test_query_and_file_audio_boundaries_have_identical_complete_render(self):
        suffix = " Please explain this, path /docs. Keep [this] exactly."
        with tempfile.TemporaryDirectory() as td:
            cache = MediaCacheManager(Path(td) / "images")

            async def render(notice, history):
                req = ProviderRequest(prompt="read", session_id="session")
                req.extra_user_content_parts.append(TextPart(text=notice + suffix))
                contexts, _ = sanitize_contexts_by_modalities(
                    [Message.model_validate(await req.assemble_context())], ["text", "image"]
                )
                if history:
                    contexts += [
                        {"role": "assistant", "content": "done"},
                        {"role": "user", "content": "next"},
                    ]
                plan = plan_context_sync(
                    build_sync_payload(contexts=contexts),
                    session_id="session",
                    conversation_id=None,
                    current_config_sig="c",
                    max_turns_per_session=80,
                    warm_session=None,
                )
                return await render_prompt_for_agy(plan, cache)

            async def video(ref):
                req = ProviderRequest()
                with patch.object(Video, "convert_to_file_path", side_effect=ValueError("offline")):
                    await append_video_attachment(req, Video(file=ref), quoted=True)
                return req.extra_user_content_parts[-1].text

            base_ref = "https://example.invalid/clip.mp4"
            for history in (False, True):
                baseline = await render(await video(base_ref), history)
                for query in (
                    "?labels[]=draft&format=preview",
                    "?filter[labels][]=draft&format=preview",
                    "?labels=[draft]&format=preview",
                ):
                    actual = await render(await video(base_ref + query), history)
                    self.assertEqual(actual, baseline)
                    self.assertNotIn("format=preview", actual)
                    self.assertIn(suffix, actual)
                for kind in ("File", "Audio"):
                    for quoted in (False, True):

                        def notice(name, kind=kind, quoted=quoted):
                            req = ProviderRequest()
                            path = f"/host/temp/{name}.{'txt' if kind == 'File' else 'wav'}"
                            if kind == "Audio":
                                append = (
                                    append_quoted_audio_attachment
                                    if quoted
                                    else append_audio_attachment
                                )
                                append(req, path)
                            else:
                                quote = " in quoted message" if quoted else ""
                                req.extra_user_content_parts.append(
                                    TextPart(
                                        text=(
                                            f"[File Attachment{quote}: "
                                            f"name {name}.txt, path {path}]"
                                        )
                                    )
                                )
                            return req.extra_user_content_parts[-1].text

                        baseline = await render(notice("summary"), history)
                        for name in ("summary[final", "summary]final", "summary] final"):
                            self.assertEqual(await render(notice(name), history), baseline)

    async def test_real_quoted_video_ref_preserves_following_question(self):
        for name in (
            "meeting, ref draft.mp4",
            "clip]cut.mp4",
            "clip[cut.mp4",
            "clip, ref clip]cut.mp4",
            "clip[[cut.mp4",
            "clip]]cut.mp4",
        ):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                req = ProviderRequest(prompt="read", session_id="session")
                ref = f"https://example.invalid/{name}"
                with patch.object(
                    Video, "convert_to_file_path", side_effect=ValueError("not cached")
                ):
                    await append_video_attachment(req, Video(file=ref), quoted=True)
                notice = req.extra_user_content_parts[-1].text
                self.assertIn(", ref ", notice)
                suffix = " Question, path /docs: explain this.\nKeep [, path C:/docs] exactly."
                req.extra_user_content_parts[-1] = TextPart(text=notice + suffix)
                assembled = Message.model_validate(await req.assemble_context())
                contexts, _ = sanitize_contexts_by_modalities([assembled], ["text", "image"])
                for history in (False, True):
                    payload = build_sync_payload(
                        contexts=contexts
                        if not history
                        else [
                            *contexts,
                            {"role": "assistant", "content": "done"},
                            {"role": "user", "content": "next"},
                        ]
                    )
                    plan = plan_context_sync(
                        payload,
                        session_id="session",
                        conversation_id=None,
                        current_config_sig="c",
                        max_turns_per_session=80,
                        warm_session=None,
                    )
                    rendered = await render_prompt_for_agy(plan, MediaCacheManager(root / "images"))
                    self.assertIn(suffix, rendered)
                    self.assertNotIn(ref, rendered)
                    self.assertNotIn("read_file", rendered)

    async def test_persisted_request_with_legacy_provider_call_shape(self):
        """4.24 runner omits conversation fields, retaining original extras and contexts."""
        from astrbot.core.db.po import Conversation

        from tests.test_host_compat_rag import _build_host_provider

        for streaming in (False, True):
            with self.subTest(streaming=streaming), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source = root / "notes.txt"
                source.write_text("contents", encoding="utf-8")
                prompts = []

                def builder(index, prompts=prompts):
                    def stdin(proc, line):
                        prompts.append(json.loads(line)["message"]["content"])
                        proc.stdout.feed_json(
                            {
                                "event": "result",
                                "result": {
                                    "status": "SUCCESS",
                                    "response": "done",
                                },
                            }
                        )

                    return _HostFakeProc(92000 + index, stdin)

                provider, _, _ = _build_host_provider(root, builder)
                provider.pool._allowed_attachment_dir = root
                req = ProviderRequest(
                    prompt="read",
                    session_id="session",
                    conversation=Conversation(platform_id="test", user_id="user", cid="persisted"),
                )
                req.extra_user_content_parts.append(
                    TextPart(text=f"[File Attachment: name notes.txt, path {source}]")
                )
                bind_attachment_sources(
                    SimpleNamespace(
                        session_id="session",
                        message_obj=SimpleNamespace(
                            message=[File(name="notes.txt", file=str(source))]
                        ),
                    ),
                    req,
                )
                contexts, _ = sanitize_contexts_by_modalities(
                    [Message.model_validate(await req.assemble_context())], ["text", "image"]
                )
                # Parameter shape verified against the 4.24.0 release source afe99955.
                arguments = dict(
                    contexts=contexts,
                    session_id=req.session_id,
                    extra_user_content_parts=req.extra_user_content_parts,
                )
                try:
                    if streaming:
                        responses = [r async for r in provider.text_chat_stream(**arguments)]
                        response = responses[-1]
                    else:
                        response = await provider.text_chat(**arguments)
                    self.assertEqual(response.completion_text, "done")
                    self.assertIn("read_file", prompts[-1])
                    self.assertNotIn(str(source), prompts[-1])
                    self.assertFalse(list(root.rglob("turn_*")))
                finally:
                    await provider.terminate()

    async def test_real_runner_fallback_keeps_attachment_with_delimiter_filename(self):
        from astrbot.core.agent.hooks import BaseAgentRunHooks
        from astrbot.core.agent.run_context import ContextWrapper
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor

        from tests.test_host_compat_rag import (
            ImageURLPart,
            _build_host_provider,
            _make_png_data_uri,
        )

        for name, text_only_fallback, caption in (
            ("meeting, ref draft.txt", False, "read"),
            ("meeting, path draft.txt", False, "read"),
            ("a, path b, ref c.txt", False, "read"),
            ("current.txt", True, "read"),
            ("current-no-caption.txt", True, ""),
        ):
            for streaming in (False, True):
                with (
                    self.subTest(name=name, streaming=streaming),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    source = root / name
                    source.write_text("contents", encoding="utf-8")
                    hints = []

                    def builder(index, fail=False, hints=hints, name=name, root=root):
                        def stdin(proc, line):
                            hints.append(json.loads(line)["message"]["content"])
                            self.assertIn("read_file", hints[-1])
                            self.assertIn(name, hints[-1])
                            copies = list(root.rglob("att_*"))
                            self.assertEqual(len(copies), 1)
                            self.assertEqual(copies[0].read_text(), "contents")
                            proc.stdout.feed_json(
                                {
                                    "event": "result",
                                    "result": {
                                        "status": "ERROR" if fail else "SUCCESS",
                                        "error": "candidate failed" if fail else "",
                                        "response": "done" if not fail else "",
                                    },
                                }
                            )

                        return _HostFakeProc(91000 + index, stdin)

                    primary, _, _ = _build_host_provider(
                        root / "primary", lambda index: builder(index, fail=True)
                    )
                    fallback, _, _ = _build_host_provider(
                        root / "fallback",
                        builder,
                        modalities=["text"] if text_only_fallback else None,
                    )
                    fallback.provider_config["id"] = "agy_fallback"
                    primary.pool._allowed_attachment_dir = root
                    fallback.pool._allowed_attachment_dir = root
                    req = ProviderRequest(prompt=caption, session_id="session")
                    if text_only_fallback:
                        req.extra_user_content_parts.append(
                            ImageURLPart(
                                image_url=ImageURLPart.ImageURL(
                                    url=_make_png_data_uri((20, 40, 60)), id="current-image"
                                )
                            ).mark_as_temp()
                        )
                        req.contexts = [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "previous image"},
                                    {
                                        "type": "image_url",
                                        "image_url": {
                                            "url": _make_png_data_uri((30, 60, 90)),
                                        },
                                    },
                                ],
                            },
                            {"role": "assistant", "content": "previous answer"},
                        ]
                    req.extra_user_content_parts.append(
                        TextPart(text=f"[File Attachment: name {name}, path {source}]")
                    )
                    event = SimpleNamespace(
                        session_id="session",
                        message_obj=SimpleNamespace(message=[File(name=name, file=str(source))]),
                    )
                    bind_attachment_sources(event, req)
                    runner = ToolLoopAgentRunner()
                    candidate_contexts = []
                    sanitize = runner._sanitize_contexts_for_provider

                    def capture_candidate(contexts, sanitize=sanitize, captured=candidate_contexts):
                        result = sanitize(contexts)
                        captured.append(dump_messages([Message.model_validate(m) for m in result]))
                        return result

                    runner._sanitize_contexts_for_provider = capture_candidate
                    try:
                        await runner.reset(
                            provider=primary,
                            request=req,
                            run_context=ContextWrapper(context=None, messages=[]),
                            tool_executor=BaseFunctionToolExecutor(),
                            agent_hooks=BaseAgentRunHooks(),
                            streaming=streaming,
                            fallback_providers=[fallback],
                        )
                        if not hasattr(runner, "_message_parts"):
                            runner._message_parts = []
                        if not hasattr(runner, "_message_indices"):
                            runner._message_indices = {}
                        responses = [r async for r in runner._iter_llm_responses_with_fallback()]
                        self.assertEqual(responses[-1].completion_text, "done")
                        self.assertEqual(len(hints), 2)
                        if text_only_fallback:
                            self.assertIn('"type": "image_url"', json.dumps(candidate_contexts[0]))
                            self.assertNotIn(
                                '"type": "image_url"', json.dumps(candidate_contexts[1])
                            )
                        self.assertFalse(list(root.rglob("turn_*")))
                    finally:
                        await primary.terminate()
                        await fallback.terminate()

    def test_actual_host_temp_helper_rejects_root_junction(self):
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path, get_astrbot_temp_path

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.dict(os.environ, {"ASTRBOT_ROOT": temporary}),
        ):
            data = Path(get_astrbot_data_path())
            root = data / "temp"
            root.mkdir(parents=True)
            self.assertEqual(get_astrbot_attachment_temp_dir(), root)
            root.rmdir()
            target = Path(temporary) / "outside"
            target.mkdir()
            if sys.platform == "win32":
                result = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(root), str(target)],
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            else:
                root.symlink_to(target, target_is_directory=True)
            self.assertEqual(Path(get_astrbot_temp_path()), target)
            self.assertIsNone(get_astrbot_attachment_temp_dir())

    async def test_observer_preserves_group_wakeup_and_rate_limit(self):
        from datetime import timedelta
        from unittest.mock import Mock

        from astrbot.core.message.components import At, Plain
        from astrbot.core.pipeline.rate_limit_check.stage import RateLimitStage
        from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
        from astrbot.core.platform.astr_message_event import AstrMessageEvent
        from astrbot.core.platform.astrbot_message import AstrBotMessage, Group, MessageMember
        from astrbot.core.platform.message_type import MessageType
        from astrbot.core.platform.platform_metadata import PlatformMetadata
        from astrbot.core.star.star_handler import EventType, star_handlers_registry

        from main import Main

        handlers = [h for h in star_handlers_registry if h.handler.__module__ == Main.__module__]
        observer = next(h for h in handlers if h.handler_name == "observe_agy_attachments")
        self.assertEqual(observer.event_type, EventType.OnWaitingLLMRequestEvent)
        adapter_handlers = [h for h in handlers if h.event_type == EventType.AdapterMessageEvent]
        config = {"admins_id": [], "wake_prefix": ["/"], "plugin_set": ["*"]}
        stage = WakingCheckStage()
        stage.ctx = SimpleNamespace(
            astrbot_config=config,
            plugin_manager=SimpleNamespace(context=SimpleNamespace(get_config=lambda **kw: config)),
        )
        stage.ignore_bot_self_message = False
        stage.ignore_at_all = True
        stage.friend_message_needs_wake_prefix = False
        stage.disable_builtin_commands = False
        stage.no_permission_reply = False
        stage._umo_auto_name_recorder = SimpleNamespace(schedule=Mock())
        limiter = RateLimitStage()
        limiter.rate_limit_count = 1
        limiter.rate_limit_time = timedelta(seconds=60)
        limiter.rl_strategy = "discard"

        def event(mentioned):
            message = AstrBotMessage()
            message.type = MessageType.GROUP_MESSAGE
            message.self_id = "bot"
            message.sender = MessageMember(user_id="user")
            message.group = Group(group_id="group")
            message.message_id = "message"
            message.raw_message = None
            message.message = [At(qq="bot"), Plain("hello")] if mentioned else [Plain("hello")]
            return AstrMessageEvent(
                "hello", message, PlatformMetadata("qq_official", "test", "qq"), "group"
            )

        with patch.object(
            star_handlers_registry, "get_handlers_by_event_type", return_value=adapter_handlers
        ):
            ordinary = event(False)
            await stage.process(ordinary)
            self.assertTrue(ordinary.is_stopped())
            self.assertFalse(limiter.event_timestamps)
            mentioned = event(True)
            await stage.process(mentioned)
            self.assertFalse(mentioned.is_stopped())
            await limiter.process(mentioned)
            self.assertFalse(mentioned.is_stopped())
            self.assertEqual(len(limiter.event_timestamps[mentioned.unified_msg_origin]), 1)

    async def test_host_error_response_hides_cli_error_and_eof_paths(self):
        from astrbot.core.agent.hooks import BaseAgentRunHooks
        from astrbot.core.agent.run_context import ContextWrapper
        from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
        from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor

        from tests.test_host_compat_rag import _build_host_provider

        for mode in ("error", "eof"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                path = root / "media_sessions/s_abcd/turn_abcd/att_1_abcdef12.wav"

                def builder(index, mode=mode, path=path):
                    def stdin(proc, _line):
                        detail = f"read failed {path.as_posix()}"
                        if mode == "error":
                            proc.stdout.feed_json(
                                {"event": "result", "result": {"status": "ERROR", "error": detail}}
                            )
                        else:
                            proc.stderr.feed_json({"error": detail})
                            proc.terminate()

                    return _HostFakeProc(90000 + index, stdin)

                provider, _, _ = _build_host_provider(root, builder)
                runner = ToolLoopAgentRunner()
                try:
                    await runner.reset(
                        provider=provider,
                        request=ProviderRequest(prompt="hello", session_id="session"),
                        run_context=ContextWrapper(
                            context=None, messages=[Message(role="user", content="hello")]
                        ),
                        tool_executor=BaseFunctionToolExecutor(),
                        agent_hooks=BaseAgentRunHooks(),
                        streaming=True,
                        fallback_providers=[],
                    )
                    if not hasattr(runner, "_message_parts"):
                        runner._message_parts = []
                    if not hasattr(runner, "_message_indices"):
                        runner._message_indices = {}
                    responses = [r async for r in runner._iter_llm_responses_with_fallback()]
                    delivered = "".join(r.completion_text for r in responses)
                    self.assertIn("read failed", delivered)
                    self.assertNotIn("media_sessions", delivered)
                    self.assertNotIn(root.as_posix(), delivered)
                finally:
                    await provider.terminate()

    async def test_same_group_requests_have_one_shot_component_sources(self):
        async def request(path):
            event = SimpleNamespace(
                session_id="group",
                message_obj=SimpleNamespace(message=[File(name="file", file=path)]),
            )
            bind_attachment_sources(event, SimpleNamespace(session_id="group"))
            await asyncio.sleep(0)
            self.assertEqual(consume_attachment_sources("other"), ())
            self.assertEqual(consume_attachment_sources("group"), (("File", path),))
            self.assertEqual(consume_attachment_sources("group"), ())

        await asyncio.gather(request("C:/temp/one.txt"), request("C:/temp/two.txt"))

    async def test_attachment_only_provenance_and_cold_replay(self):
        """Real empty-caption serialization and per-instance remote converter observation."""
        from main import Main

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for kind, quoted in ((k, q) for k in ("File", "Video", "Audio") for q in (False, True)):
                with self.subTest(kind=kind, quoted=quoted):
                    source = (
                        root
                        / {"File": "notes.txt", "Video": "video.mp4", "Audio": "voice.wav"}[kind]
                    )
                    if kind == "File":
                        source.write_text("contents", encoding="utf-8")
                        component = File(name="notes.txt", file=str(source))
                        method = "get_file"
                    elif kind == "Video":
                        source.write_bytes(b"\x00\x00\x00\x0cftypisom")
                        component = Video(file="https://example.invalid/video.mp4")
                        method = "convert_to_file_path"
                    else:
                        with wave.open(str(source), "wb") as wav:
                            wav.setparams((1, 2, 8000, 0, "NONE", "NONE"))
                            wav.writeframes(bytes(160))
                        component = Record(file="https://example.invalid/voice.wav")
                        method = "convert_to_file_path"
                    event = SimpleNamespace(
                        session_id="session",
                        unified_msg_origin="session",
                        message_obj=SimpleNamespace(
                            message=[Reply(id="quote", chain=[component]) if quoted else component]
                        ),
                    )
                    req = ProviderRequest(prompt="", session_id="session")

                    async def materialize(path=str(source)):
                        return path

                    # Stand in for the host's downloader, retaining real Pydantic components.
                    object.__setattr__(component, method, materialize)
                    await Main.observe_agy_attachments(None, event)
                    actual_path = await getattr(component, method)()
                    suffix = " in quoted message" if quoted else ""
                    name = "" if kind == "Audio" else f"name {source.name}, "
                    notice = f"[{kind} Attachment{suffix}: {name}path {actual_path}]"
                    req.extra_user_content_parts.append(TextPart(text=notice))
                    assembled = Message.model_validate(await req.assemble_context())
                    contexts, _ = sanitize_contexts_by_modalities([assembled], ["text", "image"])
                    self.assertEqual(contexts[0]["content"][0]["text"], notice)
                    plugin = SimpleNamespace(context=SimpleNamespace(get_config=lambda **kw: {}))
                    from agy_provider.provider import RUNTIME_CONFIG_STORE

                    with patch.object(
                        RUNTIME_CONFIG_STORE,
                        "get",
                        return_value=PluginRuntimeConfig(
                            send_pre_tool_progress=False,
                        ),
                    ):
                        await Main.on_agy_llm_request(plugin, event, req)
                    sources = consume_attachment_sources("session")
                    self.assertIn((kind, str(source)), sources)
                    manager = TurnAttachmentManager(
                        session_media_dir=root / "session",
                        config=replace(
                            PluginRuntimeConfig().attachment_config(), max_video_seconds=0
                        ),
                        allowed_root=root,
                    )
                    try:
                        for history in (False, True):
                            messages = (
                                contexts
                                if not history
                                else [
                                    *contexts,
                                    {"role": "assistant", "content": "done"},
                                    {"role": "user", "content": "next"},
                                ]
                            )
                            payload = build_sync_payload(
                                contexts=messages, attachment_sources=sources if not history else ()
                            )
                            plan = plan_context_sync(
                                payload,
                                session_id="session",
                                conversation_id=None,
                                current_config_sig="c",
                                max_turns_per_session=80,
                                warm_session=None,
                            )
                            rendered = await render_prompt_for_agy(
                                plan, MediaCacheManager(root / "images"), attachment_manager=manager
                            )
                            self.assertNotIn(str(source), rendered)
                            if history:
                                self.assertIn("历史轮次", rendered)
                                self.assertNotIn("read_file", rendered)
                            else:
                                self.assertIn("read_file", rendered)
                                self.assertEqual(len(list(manager.turn_dir.glob("att_*"))), 1)
                    finally:
                        manager.cleanup()

    def test_real_config_overrides_and_legacy_temp_resolution(self):
        schema = json.loads((Path(__file__).parents[1] / "_conf_schema.json").read_text("utf-8"))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "multimodal_attachments": {
                            "enable_video_read": False,
                            "max_audio_mb": 23,
                            "allowed_file_extensions": ["md"],
                        }
                    }
                ),
                encoding="utf-8",
            )
            loaded = AstrBotConfig(config_path=str(path), schema=schema)
            cfg = PluginRuntimeConfig.from_mapping(loaded)
            self.assertFalse(cfg.enable_video_read)
            self.assertEqual(cfg.max_audio_mb, 23)
            self.assertEqual(cfg.allowed_file_extensions, ("md",))
            with patch.dict(sys.modules, {"astrbot.core.utils.image_input": None}):
                self.assertIsNotNone(get_astrbot_attachment_temp_dir())

    async def test_serialized_attachments_warm_reuse_and_requote(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "audio.wav"
            with wave.open(str(source), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", "NONE"))
                wav.writeframes(bytes(16000))
            video = root / "video.mp4"
            video.write_bytes(b"\x00\x00\x00\x0cftypisom")
            document = root / "document.txt"
            document.write_text("hello", encoding="utf-8")
            data = root / "data"
            spawned = []
            observed_counts = []

            def on_stdin(proc, line):
                prompt = json.loads(line)["message"]["content"]
                copies = list(data.rglob("att_*"))
                observed_counts.append(len(copies))
                self.assertNotIn(str(source), prompt)
                self.assertNotIn(str(document), prompt)
                self.assertNotIn(str(video), prompt)
                for copy in copies:
                    self.assertGreater(copy.stat().st_size, 0)
                proc.stdout.feed_json(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "response": "done",
                            "conversation_id": "cid",
                            "num_turns": len(proc.stdin_lines),
                        },
                    }
                )

            async def factory(*args, **kwargs):
                proc = _HostFakeProc(90000 + len(spawned), on_stdin)
                spawned.append(proc)
                return proc

            config = PluginRuntimeConfig(
                executable="agy", workspace_dir=str(root / "ws"), max_video_seconds=0
            )
            store = RuntimeConfigStore(config)
            provider = AgyCliProvider(
                {"id": "host", "type": "agy_cli_chat_completion", "model": "model"},
                {},
                config_store=store,
                data_dir=data,
                process_factory=factory,
                allowed_attachment_dir=root,
                mcp_discovery_roots=McpDiscoveryRoots(
                    root / "ws", root / "global", root / "builtin", root / "settings.json"
                ),
                graceful_close_timeout=0,
            )
            history = []
            try:
                for turn in range(3):
                    req = ProviderRequest(prompt=f"turn {turn}")
                    req.conversation = SimpleNamespace(cid="conversation")
                    if turn != 1:
                        append_audio_attachment(req, str(source))
                        append_quoted_audio_attachment(req, str(source))
                        req.extra_user_content_parts.append(
                            TextPart(text=f"[File Attachment: name document.txt, path {document}]")
                        )
                        with patch.object(Video, "convert_to_file_path", return_value=str(video)):
                            await append_video_attachment(
                                req, Video(file=str(video)), quoted=turn == 2
                            )
                    message = Message.model_validate(await req.assemble_context())
                    contexts, _ = sanitize_contexts_by_modalities(
                        [*history, message], ["text", "image"]
                    )
                    bind_attachment_sources(
                        SimpleNamespace(
                            session_id="session",
                            message_obj=SimpleNamespace(
                                message=[
                                    File(name="document.txt", file=str(document)),
                                    Record(file=str(source)),
                                    Video(file=str(video)),
                                ]
                                if turn != 1
                                else []
                            ),
                        ),
                        req,
                    )
                    response = await provider.text_chat(
                        contexts=contexts,
                        extra_user_content_parts=req.extra_user_content_parts,
                        session_id="session",
                        conversation_id="conversation",
                    )
                    self.assertEqual(response.completion_text, "done")
                    self.assertFalse(list(data.rglob("turn_*")))
                    history = [
                        Message.model_validate(m)
                        for m in dump_messages(
                            [*history, message, Message(role="assistant", content="done")]
                        )
                    ]
                    if turn == 0:
                        store.update(replace(config, max_file_mb=1))
                self.assertEqual(len(spawned), 1)
                self.assertEqual(observed_counts, [3, 0, 3])
                with patch.dict(sys.modules, {"astrbot.core.utils.image_input": None}):
                    response = await provider.text_chat(
                        prompt="legacy audio",
                        audio_urls=[str(source)],
                        persist=False,
                    )
                self.assertEqual(response.completion_text, "done")
                self.assertEqual(observed_counts[-1], 1)
                self.assertFalse(list(data.rglob("turn_*")))
            finally:
                await provider.terminate()


if __name__ == "__main__":
    unittest.main()
