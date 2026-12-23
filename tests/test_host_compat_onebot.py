"""OneBot v11 array messages through AstrBot's real adapter, with no QQ connection."""

from __future__ import annotations

import atexit
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
_HOST_ROOT = tempfile.TemporaryDirectory(prefix="astrbot_onebot_compat_")
os.environ["ASTRBOT_ROOT"] = _HOST_ROOT.name
atexit.register(_HOST_ROOT.cleanup)

from aiocqhttp import Event  # noqa: E402
from astrbot.core.platform.platform_metadata import PlatformMetadata  # noqa: E402
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter  # noqa: E402
from astrbot.core.provider.entities import ProviderRequest  # noqa: E402

from agy_provider import call_log_telemetry, permission_source  # noqa: E402
from agy_provider.attachment_sources import (  # noqa: E402
    acquire_attachment_sources,
    bind_attachment_sources,
    clear_attachment_sources,
)
from agy_provider.bridge_context import event_identity  # noqa: E402
from agy_provider.provider import (  # noqa: E402
    bind_active_llm_event,
    bind_canonical_session,
    clear_active_llm_event,
    clear_canonical_session,
)
from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc  # noqa: E402


def segment(kind, **data):
    return {"type": kind, "data": data}


def payload(sender, group, parts, message_id=123):
    return dict(
        message_id=message_id,
        self_id=999,
        post_type="message",
        message_type="group" if group else "private",
        sub_type="normal" if group else "friend",
        user_id=sender,
        sender={"user_id": sender, "nickname": "tester", "role": "owner"},
        group_id=group,
        message=parts,
    )


async def onebot_event(
    sender=42,
    group=42,
    *,
    parts=None,
    quoted=None,
    platform="llbot-lab",
    file_url="https://example.invalid/a.pdf",
):
    async def action(action, **kwargs):
        if action == "get_group_member_info":
            return {"card": "bot"}
        if action in ("get_group_file_url", "get_private_file_url"):
            return {"url": file_url, "file_name": "a.pdf"}
        if action == "get_msg":
            return payload(222, group, quoted, message_id=kwargs["message_id"])
        raise AssertionError(action)

    # Bypass server construction. Only the action API and send operations are mocked.
    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.bot = SimpleNamespace(
        call_action=AsyncMock(side_effect=action),
        send_group_msg=AsyncMock(),
        send_private_msg=AsyncMock(),
    )
    adapter.metadata = PlatformMetadata(
        name="aiocqhttp", description="", id=platform, support_streaming_message=False
    )
    raw = Event.from_payload(payload(sender, group, parts or [segment("text", text="ping")]))
    return adapter.create_event(await adapter._convert_handle_message_event(raw))


def active_sources(event, notices=()):
    request = ProviderRequest(session_id=event.session_id, prompt="read")
    request.extra_user_content_parts.extend(SimpleNamespace(text=n) for n in notices)
    request._plugin_id = "astrbot team/astrbot"
    event.set_extra("provider_request", request)
    event.is_at_or_wake_command = False
    bind_attachment_sources(event, request)
    try:
        return acquire_attachment_sources(
            event.session_id,
            conversation_id=None,
            prompt="read",
            contexts=[],
            extra_user_content_parts=request.extra_user_content_parts,
        )
    finally:
        clear_attachment_sources()


def fake_cli(idx):
    def respond(proc, line):
        proc.stdout.feed_json(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "conversation_id": f"c{idx}",
                    "response": "ok",
                    "num_turns": len(proc.stdin_lines),
                },
            }
        )

    return _HostFakeProc(5300 + idx, respond)


class TestOneBot(unittest.IsolatedAsyncioTestCase):
    async def test_origin_drives_policy_and_bridge_identity(self):
        group = await onebot_event()
        other = await onebot_event(55)
        private = await onebot_event(group=None)
        second = await onebot_event(platform="llbot-second")
        profiles = {
            "llbot-lab:GroupMessage:42": "group",
            "llbot-lab:FriendMessage:42": "private",
            "llbot-second:GroupMessage:42": "second",
        }
        host = SimpleNamespace(
            astrbot_config_mgr=SimpleNamespace(get_conf_info=lambda umo: {"id": profiles[umo]})
        )
        self.addCleanup(permission_source.clear_event)
        for event, profile in [
            (group, "group"),
            (other, "group"),
            (private, "private"),
            (second, "second"),
        ]:
            event._execution_active = True
            permission_source.bind_event(host, event)
            self.assertEqual(permission_source.config_id(host), profile)
            event._execution_active = False
            self.assertIsNone(permission_source.config_id(host))
            self.assertFalse(event.is_admin())
        self.assertIsNone(event_identity(group, allow_group=False))
        self.assertEqual(
            event_identity(private, allow_group=False).scope, ("llbot-lab", "private", "42")
        )
        ids = [event_identity(e, allow_group=True) for e in (group, other, second)]
        self.assertEqual(ids[0].scope, ids[1].scope)
        self.assertNotEqual(ids[0].scope, ids[2].scope)
        self.assertEqual([i.sender for i in ids], ["42", "55", "42"])

    async def test_quote_mention_image_and_forward(self):
        image = segment("image", file="now.png", url="https://example.invalid/now.png")
        old = segment("image", file="old.png", url="https://example.invalid/old.png")
        event = await onebot_event(
            parts=[
                segment("reply", id="987"),
                segment("at", qq="999"),
                segment("text", text="ping"),
                image,
                segment("forward", id="456"),
            ],
            quoted=[segment("text", text="previous"), old],
        )
        parts = event.message_obj.message
        self.assertEqual(
            [type(p).__name__ for p in parts], ["Reply", "At", "Plain", "Image", "Forward"]
        )
        self.assertEqual(str(parts[0].id), "987")
        self.assertEqual(parts[0].chain[0].text, "previous")
        self.assertEqual(parts[0].chain[1].url, old["data"]["url"])
        self.assertEqual(
            (str(parts[1].qq), parts[2].text, parts[3].url, str(parts[4].id)),
            ("999", "ping", image["data"]["url"], "456"),
        )
        self.assertFalse(active_sources(event).proactive)

    async def test_group_policy_blocks_current_and_quoted_images_before_ingestion(self):
        from agy_provider.media import MediaCacheManager
        from agy_provider.permission_store import PermissionStore
        from agy_provider.permissions import PermissionSet, Profile

        event = await onebot_event(
            parts=[
                segment("reply", id="987"),
                segment("image", file="now.png", url="https://example.invalid/now.png"),
            ],
            quoted=[segment("image", file="old.png", url="https://example.invalid/old.png")],
        )
        quote, image = event.message_obj.message
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        provider, procs, _ = _build_host_provider(root, fake_cli)
        self.addAsyncCleanup(provider.terminate)
        store = PermissionStore(root / "data")
        self.addCleanup(store.close)
        store.save(
            PermissionSet(
                profiles=(Profile("chat", "Chat", (("enable_image_read", False),)),),
                bindings=(("group", "chat"),),
            )
        )
        host = SimpleNamespace(
            astrbot_config_mgr=SimpleNamespace(
                get_conf_info=lambda umo: {
                    "id": "group" if umo == event.unified_msg_origin else "other"
                }
            )
        )
        provider._config_store.permissions = permission_source.PermissionRuntime(store, host)
        event._execution_active = True
        permission_source.bind_event(host, event)
        self.addCleanup(permission_source.clear_event)
        with patch.object(MediaCacheManager, "ingest", new_callable=AsyncMock) as ingest:
            await provider.text_chat(
                prompt="look",
                session_id=event.unified_msg_origin,
                image_urls=[image.url, quote.chain[0].url],
            )
            ingest.assert_not_awaited()
        self.assertNotIn("example.invalid", procs[0].stdin_lines[0])
        self.assertIn("图片", procs[0].stdin_lines[0])

    async def test_file_actions_and_unavailable_file(self):
        parts = [segment("file", file_id="7", file="a.pdf")]
        for group, action in [(42, "get_group_file_url"), (None, "get_private_file_url")]:
            event = await onebot_event(group=group, parts=parts)
            self.assertEqual(event.bot.call_action.await_args.kwargs["action"], action)
            self.assertEqual(event.message_obj.message[0].url, "https://example.invalid/a.pdf")
            self.assertFalse(active_sources(event).sources)
        missing = await onebot_event(parts=parts, file_url="")
        self.assertFalse(active_sources(missing).sources)
        self.assertFalse(any(item.source for item in active_sources(missing).proactive))

    async def test_proactive_media_with_opaque_file_and_remote_url(self):
        for kind, label, name in [
            ("video", "Video", "clip.mp4"),
            ("record", "Audio", "sample.amr"),
        ]:
            with self.subTest(kind=kind):
                url = "https://example.invalid/" + name
                media = segment(kind, file=name, url=url)
                event = await onebot_event(
                    parts=[media, segment("reply", id="987")],
                    quoted=[segment(kind, file=name, url=url + "?quoted")],
                )
                binding = active_sources(event)
                self.assertFalse(binding.sources)
                self.assertEqual(
                    [(a.kind, a.source, a.quoted) for a in binding.proactive],
                    [(label, url, False), (label, url + "?quoted", True)],
                )

    async def test_notice_only_suppresses_the_matching_attachment(self):
        first = str(Path(_HOST_ROOT.name) / "first.mp4")
        other = "https://example.invalid/second.mp4"
        event = await onebot_event(
            parts=[
                segment("video", file=first),
                segment("video", file="second.mp4", url=other),
            ]
        )
        notice = f"[Video Attachment: name first.mp4, path {first}]"
        items = active_sources(event, [notice]).proactive
        self.assertEqual([item.source for item in items], [other])

    async def test_remote_record_checks_permission_and_cleans_up(self):
        import wave

        from agy_provider.attachments import TurnAttachmentManager
        from agy_provider.config import PluginRuntimeConfig

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        url = "https://example.invalid/record?signature=sensitive"
        event = await onebot_event(parts=[segment("record", file="voice.amr", url=url)])
        item = active_sources(event).proactive[0]
        manager = TurnAttachmentManager(
            session_media_dir=root / "session",
            config=PluginRuntimeConfig(enable_audio_read=False).attachment_config(),
            allowed_root=root,
        )
        self.addCleanup(manager.cleanup)

        async def download(ref, path, max_bytes):
            self.assertEqual(ref, url)
            self.assertEqual(max_bytes, manager.config.max_audio_mb * 1024 * 1024)
            with wave.open(str(path), "wb") as audio:
                audio.setparams((1, 2, 8000, 0, "NONE", ""))
                audio.writeframes(bytes(1600))

        with patch("agy_provider.attachments.download_attachment", side_effect=download) as fetch:
            self.assertIn("已关闭", await manager.render_proactive(item))
            fetch.assert_not_awaited()
            manager.config = replace(manager.config, enable_audio_read=True)
            hint = await manager.render_proactive(item)
            fetch.assert_awaited_once()
            self.assertIn("read_file(", hint)
            self.assertNotIn("sensitive", hint)
            self.assertFalse(fetch.await_args.args[1].parent.exists())
            manager.cleanup()
            self.assertFalse(manager.turn_dir.exists())

    async def test_converted_audio_over_limit_is_rejected_and_cleaned(self):
        from astrbot.core.utils import media_utils

        from agy_provider.attachments import ProactiveAttachment, TurnAttachmentManager
        from agy_provider.config import PluginRuntimeConfig

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = TurnAttachmentManager(
            session_media_dir=root / "session",
            config=PluginRuntimeConfig(enable_audio_read=True, max_audio_mb=1).attachment_config(),
            allowed_root=root,
        )
        self.addCleanup(manager.cleanup)

        async def download(ref, path, max_bytes):
            path.write_bytes(b"compressed")

        async def convert(path, output_path):
            with Path(output_path).open("wb") as output:
                output.truncate(1024 * 1024 + 1)
            return output_path

        with (
            patch("agy_provider.attachments.download_attachment", side_effect=download),
            patch.object(media_utils, "ensure_wav", side_effect=convert),
        ):
            item = ProactiveAttachment("Audio", "https://example.invalid/voice", "", True)
            self.assertIn("超出大小上限", await manager.render_proactive(item))
        self.assertTrue(manager.permission_denied)
        self.assertFalse(list(root.iterdir()))

    async def test_cancelled_audio_conversion_removes_only_its_own_files(self):
        import asyncio

        from astrbot.core.utils import media_utils

        from agy_provider.attachments import ProactiveAttachment, TurnAttachmentManager
        from agy_provider.config import PluginRuntimeConfig

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sentinel = root / "someone_else.wav"
        sentinel.write_bytes(b"keep")
        manager = TurnAttachmentManager(
            session_media_dir=root / "session",
            config=PluginRuntimeConfig(enable_audio_read=True).attachment_config(),
            allowed_root=root,
        )
        self.addCleanup(manager.cleanup)
        started = asyncio.Event()

        async def download(ref, path, max_bytes):
            path.write_bytes(b"test audio")

        async def convert(path, output_path):
            Path(output_path).write_bytes(b"partial")
            started.set()
            await asyncio.Event().wait()

        with (
            patch("agy_provider.attachments.download_attachment", side_effect=download),
            patch.object(media_utils, "ensure_wav", side_effect=convert),
        ):
            item = ProactiveAttachment("Audio", "https://example.invalid/voice", "", True)
            task = asyncio.create_task(manager.render_proactive(item))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(list(root.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"keep")

    async def test_proactive_fallback_never_trusts_secondary_paths(self):
        path = Path(_HOST_ROOT.name) / "local.mp4"
        for file, url in [
            ("clip.mp4", str(path)),
            ("clip.mp4", path.as_uri()),
            ("clip.mp4", ""),
            ("../clip.mp4", "https://example.invalid/a.mp4"),
            ("base64://YQ==", "https://example.invalid/a.mp4"),
        ]:
            with self.subTest(file=file, url=url):
                event = await onebot_event(
                    parts=[segment("video", file=file, url=url, path=str(path))]
                )
                binding = active_sources(event)
                self.assertFalse(binding.sources)
                self.assertFalse(binding.proactive[0].source)

    async def test_progress_routes_by_message_type_and_self_id(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        provider, _, _ = _build_host_provider(root, fake_cli)
        self.addAsyncCleanup(provider.terminate)
        self.addCleanup(clear_active_llm_event)
        provider._config_store.update(
            replace(provider._config_store.get(), send_pre_tool_progress=True)
        )
        for group in (42, None):
            event = await onebot_event(sender=55, group=group)
            key = event.unified_msg_origin
            bind_active_llm_event([key], event, reply_with_quote=True)
            send = provider._build_progress_sender(key, True)
            self.assertTrue(await send("checking"))
            target = event.bot.send_group_msg if group else event.bot.send_private_msg
            target.assert_awaited_once()
            args = target.await_args.kwargs
            self.assertEqual(args["self_id"], 999)
            self.assertEqual(args["group_id" if group else "user_id"], group or 55)
            reply, text = args["message"]
            self.assertEqual((reply["type"], str(reply["data"]["id"])), ("reply", "123"))
            self.assertEqual(text["data"]["text"], "checking")
            self.assertIsNone(provider._build_progress_sender(key, True))

    async def test_warm_sessions_and_call_records_follow_canonical_origin(self):
        calls, events = [], []
        recorder = SimpleNamespace(record_call=calls.append, record_session_event=events.append)
        self.enterContext(
            patch.object(call_log_telemetry, "get_shared_call_log_recorder", return_value=recorder)
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        provider, procs, _ = _build_host_provider(root, fake_cli)
        self.addAsyncCleanup(provider.terminate)
        self.addCleanup(clear_canonical_session)
        provider._config_store.update(replace(provider._config_store.get(), call_log_enabled=True))
        inputs = [
            await onebot_event(),
            await onebot_event(55),
            await onebot_event(group=None),
            await onebot_event(platform="llbot-second"),
        ]
        for i, event in enumerate(inputs):
            bind_canonical_session([event.session_id], event.unified_msg_origin)
            history = (
                [{"role": "user", "content": "ping"}, {"role": "assistant", "content": "ok"}]
                if i == 1
                else []
            )
            result = await provider.text_chat(
                session_id=event.session_id, prompt="ping", contexts=history
            )
            self.assertEqual(result.completion_text, "ok")
        self.assertEqual([len(p.stdin_lines) for p in procs], [2, 1, 1])
        self.assertEqual([c["session_id"] for c in calls], [e.unified_msg_origin for e in inputs])
        self.assertEqual([c["warm_hit"] for c in calls], [False, True, False, False])
        self.assertEqual([c["pid"] for c in calls], [5300, 5300, 5301, 5302])
        self.assertEqual({e.call_id for e in events if e.call_id}, {c["id"] for c in calls})
        self.assertEqual(len({e.session_ref for e in events}), 3)
