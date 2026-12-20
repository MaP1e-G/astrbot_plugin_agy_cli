"""Exercise AstrBot's real task scopes, caption and summary APIs without an LLM."""

import asyncio
import atexit
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

_root = tempfile.TemporaryDirectory(prefix="agy_permission_source_")
os.environ["ASTRBOT_ROOT"] = _root.name
atexit.register(_root.cleanup)

from astrbot.api.provider import Provider  # noqa: E402
from astrbot.builtin_stars.astrbot.group_chat_context import GroupChatContext  # noqa: E402
from astrbot.core.agent.context.compressor import LLMSummaryCompressor  # noqa: E402
from astrbot.core.agent.message import Message  # noqa: E402
from astrbot.core.config.runtime import current_message_config  # noqa: E402
from astrbot.core.pipeline.scheduler import PipelineScheduler  # noqa: E402
from astrbot.core.platform.astr_message_event import (  # noqa: E402
    AstrMessageEvent,
    current_message_event,
)
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember  # noqa: E402
from astrbot.core.platform.message_type import MessageType  # noqa: E402
from astrbot.core.platform.platform_metadata import PlatformMetadata  # noqa: E402


def _caption_provider(temp, records):
    from tests.test_host_compat_rag import _build_host_provider, _HostFakeProc

    def reply(proc, line):
        proc.stdout.feed_json({"event": "assistant", "delta": "ok"})
        proc.stdout.feed_json(
            {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}
        )

    provider, _, _ = _build_host_provider(Path(temp), lambda i: _HostFakeProc(8600 + i, reply))
    provider.pool._call_log_recorder = records.append
    return provider


class TestHostPermissionSource(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_discovery_and_assets_in_normal_install(self):
        import shutil

        from astrbot.core.star.star_manager import PluginManager
        from astrbot.dashboard.services.plugin_page_service import PluginPageService

        repo = Path(__file__).resolve().parents[1]
        name = "astrbot_plugin_agy_cli"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "plugins"
            target = root / name
            target.mkdir(parents=True)
            shutil.copy2(repo / "metadata.yaml", target / "metadata.yaml")
            shutil.copytree(repo / "views", target / "views")
            plugin = PluginManager._load_plugin_metadata(str(target))
            plugin.root_dir_name = name
            plugin.activated = True
            host = SimpleNamespace(
                plugin_store_path=str(root), context=SimpleNamespace(get_all_stars=lambda: [plugin])
            )
            service = PluginPageService(host)
            pages = await service.serialize_plugin_pages(plugin)
            self.assertEqual([(p["name"], p["title"]) for p in pages], [("dashboard", "AGY CLI")])
            for file in ("index.html", "app.js", "fields.js", "style.css"):
                payload = await service.serve_page_content(
                    plugin_name=name,
                    view_name="dashboard",
                    asset_path=file,
                    asset_token="",
                    username="owner",
                    locale="zh-CN",
                    theme=None,
                )
                self.assertTrue(payload.content)
                if file == "index.html":
                    self.assertIn("bridge-sdk.js", payload.content)
                elif file.endswith(".js"):
                    self.assertIn("javascript", payload.content_type)

            # An externally linked checkout resolves outside plugin_store_path.
            # The host intentionally omits pages whose resolved root escapes this path.
            host.plugin_store_path = str(root / "elsewhere")
            plugin.root_dir_name = str(target)
            self.assertEqual(await service.serialize_plugin_pages(plugin), [])

    async def test_real_caption_provider_suppresses_disabled_image(self):
        from astrbot.core.platform.astr_message_event import event_context

        from agy_provider.config import PluginRuntimeConfig, RuntimeConfigStore
        from agy_provider.permission_source import PermissionRuntime
        from agy_provider.permission_store import PermissionStore
        from agy_provider.permissions import PermissionSet, Profile
        from agy_provider.provider import AgyCliProvider

        with tempfile.TemporaryDirectory() as temp:
            store = PermissionStore(Path(temp))
            store.save(
                PermissionSet(
                    profiles=(Profile("chat", "Chat", (("enable_image_read", False),)),),
                    fallback_id="chat",
                )
            )
            runtime = RuntimeConfigStore(PluginRuntimeConfig(call_log_enabled=True))
            runtime.permissions = PermissionRuntime(store, SimpleNamespace())
            records = []
            provider = AgyCliProvider(
                {"id": "agy", "model": "mock"},
                {},
                config_store=runtime,
                data_dir=Path(temp),
                call_log_recorder=records.append,
                process_factory=Mock(side_effect=AssertionError("unexpected CLI launch")),
            )
            host = SimpleNamespace(get_provider_by_id=lambda _: provider)
            msg = AstrBotMessage()
            msg.type = MessageType.GROUP_MESSAGE
            msg.sender = MessageMember("11", "user")
            msg.message = []
            event = AstrMessageEvent("sample", msg, PlatformMetadata("qq", "", "test"), "101")
            event.is_at_or_wake_command = True
            with event_context(event):
                caption = await GroupChatContext(Mock(), host).get_image_caption(
                    "synthetic", "agy", "caption"
                )
            self.assertEqual(caption, "")
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["status"], "blocked")
            self.assertEqual(records[0]["error_kind"], "caption_disabled")
            self.assertEqual(records[0]["diagnostics"], {"caption_source": "group"})
            self.assertEqual(records[0]["capabilities"]["profile"], "Chat")
            self.assertEqual(records[0]["capabilities"]["images"]["blocked"], 1)
            self.assertTrue(records[0]["is_stateless"])
            self.assertNotIn("synthetic", json.dumps(records))
            await provider.terminate()

    async def test_optional_caption_probe_does_not_interrupt_image_requests(self):
        from dataclasses import replace
        from unittest.mock import patch

        from agy_provider import provider as adapter
        from tests.test_host_compat_rag import _make_png_data_uri

        with tempfile.TemporaryDirectory() as temp:
            records = []
            provider = _caption_provider(temp, records)
            store = provider._config_store
            probe = Mock(side_effect=PermissionError("frame access denied"))
            try:
                with patch.object(adapter, "sys", SimpleNamespace(_getframe=probe)):
                    for enabled in (False, True):
                        store.update(replace(store.get(), call_log_enabled=enabled))
                        result = await provider.text_chat(
                            prompt="image", image_urls=[_make_png_data_uri((1, 2, 3))]
                        )
                        self.assertEqual(result.completion_text, "ok")
                        self.assertEqual(probe.call_count, int(enabled))
                self.assertEqual(len(records), 1)
                self.assertNotIn("caption_source", records[0]["diagnostics"] or {})
            finally:
                await provider.terminate()

    async def test_caption_sources_and_message_scope_without_model(self):
        from contextlib import AsyncExitStack
        from dataclasses import replace

        from astrbot.api.message_components import Reply
        from astrbot.api.provider import ProviderRequest
        from astrbot.core.agent_media import _request_img_caption, append_quoted_content
        from astrbot.core.platform.astr_message_event import event_context

        from tests.test_host_compat_rag import _make_png_data_uri

        records = []
        img = _make_png_data_uri((1, 2, 3))
        async with AsyncExitStack() as stack:
            temp = stack.enter_context(tempfile.TemporaryDirectory())
            provider = _caption_provider(temp, records)
            store = provider._config_store
            store.update(replace(store.get(), call_log_enabled=True, call_log_record_prompt=False))
            stack.push_async_callback(provider.terminate)
            host = SimpleNamespace(get_provider_by_id=lambda _: provider)
            msg = AstrBotMessage()
            msg.type = MessageType.GROUP_MESSAGE
            msg.group_id = "101"
            msg.sender = MessageMember("11", "user")
            msg.message = [Reply(id="1", message_str="quoted")]
            meta = PlatformMetadata("qq", "", "test")
            event = AstrMessageEvent("sample", msg, meta, "101")
            event.is_at_or_wake_command = True
            with event_context(event):
                await GroupChatContext(Mock(), host).get_image_caption(img, "agy", "caption")
                await _request_img_caption("agy", {"image_caption_prompt": "caption"}, [img], host)
                await append_quoted_content(event, ProviderRequest(), "agy", host, image_ref=img)
                await provider.text_chat(prompt="caption", image_urls=[img], persist=False)
                await provider.text_chat(prompt="chat", session_id="same")
            with event_context(AstrMessageEvent("next", msg, meta, "101")):
                await provider.text_chat(prompt="chat", session_id="same")
            await provider.text_chat(prompt="outside", session_id="same")
            self.assertTrue(
                all(r["status"] == "success" and not r["stdin_prompt"] for r in records)
            )
            d = [row["diagnostics"] or {} for row in records]
            self.assertEqual(
                [i.get("caption_source") for i in d],
                ["group", "request", "quote", None, None, None, None],
            )
            self.assertEqual(len({i["event_ref"] for i in d[:5]}), 1)
            self.assertIs(d[0]["wake_detected"], True)
            self.assertTrue(all("wake_detected" not in i for i in d[1:]))
            self.assertNotEqual(d[4]["event_ref"], d[5]["event_ref"])
            self.assertNotIn("event_ref", d[6])
            self.assertNotIn(event.trace.trace_id, json.dumps(d))
            self.assertTrue(all(i["event_age_ms"] >= 0 for i in d[:6]))

    async def test_plugin_dashboard_dispatch_and_unload(self):
        from astrbot.core.star.context import Context
        from astrbot.dashboard.api.plugins import _call_plugin_extension
        from starlette.requests import Request

        from agy_provider.config import RuntimeConfigStore
        from agy_provider.permission_store import PermissionStore
        from agy_provider.permission_web import BASE, PermissionAPI

        host = SimpleNamespace(
            registered_web_apis=[],
            get_config=lambda: {"dashboard": {"username": "owner"}},
            get_llm_tool_manager=lambda: None,
            astrbot_config_mgr=SimpleNamespace(get_conf_list=lambda: [{"id": "default"}]),
        )
        host.register_web_api = Context.register_web_api.__get__(host)
        app = SimpleNamespace(
            state=SimpleNamespace(core_lifecycle=SimpleNamespace(star_context=host))
        )

        async def call(user, action="state", body=None):
            async def receive():
                return {"type": "http.request", "body": json.dumps(body).encode()}

            route = BASE + action
            req = Request(
                {
                    "type": "http",
                    "method": "GET" if body is None else "POST",
                    "path": "/api/plug" + route,
                    "headers": [],
                    "query_string": b"username=owner",
                    "app": app,
                },
                receive,
            )
            return await _call_plugin_extension(route.lstrip("/"), req, user)

        with tempfile.TemporaryDirectory() as temp:

            def register():
                store = PermissionStore(Path(temp))
                PermissionAPI(host, store, RuntimeConfigStore(), lambda: [], Path(temp)).register()
                return store

            store = register()
            self.assertEqual((await call("guest")).status_code, 403)
            result = await call("owner")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertEqual((await call("owner", "catalog")).status_code, 200)
            doc = json.loads(result.body)["document"]
            self.assertEqual((await call("api_key:1", "save", doc)).status_code, 403)
            self.assertEqual((await call("owner", "save", doc)).status_code, 200)
            store.close()
            self.assertEqual((await call("owner")).status_code, 409)
            new = register()
            self.assertEqual(len(host.registered_web_apis), 4)
            self.assertEqual(json.loads((await call("owner")).body)["document"]["revision"], 1)
            new.close()

    async def test_dashboard_adapter_replaces_callback_and_exposes_host_identity(self):
        from astrbot.api import web
        from astrbot.core.star.context import Context
        from astrbot.dashboard.api.plugins import _call_plugin_extension
        from starlette.requests import Request

        context = SimpleNamespace(registered_web_apis=[])
        route = "/astrbot_plugin_agy_cli/permissions/preview"

        async def preview():
            return (web.request.username, web.request.plugin_name, web.request.method)

        Context.register_web_api(context, route, Mock(), ["POST"], "old")
        Context.register_web_api(context, route, preview, ["POST"], "new")
        self.assertEqual(len(context.registered_web_apis), 1)
        lifecycle = SimpleNamespace(star_context=context)
        app = SimpleNamespace(state=SimpleNamespace(core_lifecycle=lifecycle))
        req = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/plug" + route,
                "query_string": b"username=ignored",
                "headers": [],
                "app": app,
            }
        )
        # The host auth dependency runs before this adapter. This is not a login test.
        result = await _call_plugin_extension(route.lstrip("/"), req, "test-admin")
        self.assertEqual(result, ("test-admin", "astrbot_plugin_agy_cli", "POST"))

    async def test_host_caption_reads_completion_even_when_role_is_error(self):
        provider = Mock(spec=Provider)
        provider.text_chat.return_value = SimpleNamespace(role="err", completion_text="placeholder")
        ctx = SimpleNamespace(get_provider_by_id=lambda _: provider)
        caption = await GroupChatContext(Mock(), ctx).get_image_caption(
            "synthetic", "agy", "caption"
        )
        self.assertEqual(caption, "placeholder")

    async def test_two_groups_and_detached_children(self):
        from agy_provider.permission_source import config_id

        manager = Mock()
        manager.get_conf_info.side_effect = lambda umo: {"id": "cfg-" + umo}
        manager._create_message_config.side_effect = lambda umo: ({"group": umo}, frozenset())
        host = SimpleNamespace(astrbot_config_mgr=manager)
        scheduler = object.__new__(PipelineScheduler)
        scheduler.ctx = SimpleNamespace(plugin_manager=SimpleNamespace(context=host))
        barrier = asyncio.Barrier(2)
        released = asyncio.Event()
        detached = []
        observations = []

        async def record(**kwargs):
            await asyncio.sleep(0)
            scope = current_message_config.get()
            event = current_message_event.get()
            expected = "cfg-" + event.unified_msg_origin if event._execution_active else None
            self.assertEqual(config_id(host), expected)
            observations.append((scope, event, kwargs, scope.active, event._execution_active))
            return SimpleNamespace(role="assistant", completion_text="sample")

        provider = Mock(spec=Provider)
        provider.provider_config = {"modalities": ["text", "image"]}
        provider.text_chat = record
        host.get_provider_by_id = lambda _: provider
        captions = GroupChatContext(manager, host)
        compressor = LLMSummaryCompressor(provider, keep_recent_ratio=0)

        async def background():
            await released.wait()
            await record()

        async def stages(event):
            await barrier.wait()
            await captions.get_image_caption("synthetic", "agy", "caption")
            await compressor(
                [Message(role="user", content="one"), Message(role="assistant", content="two")]
            )
            await record()
            detached.append(asyncio.create_task(background()))

        scheduler._process_stages = stages

        def group(key):
            message = AstrBotMessage()
            message.type = MessageType.GROUP_MESSAGE
            message.group_id = key
            message.sender = MessageMember("user", "user")
            message.message = []
            return AstrMessageEvent("sample", message, PlatformMetadata("qq", "", "test"), key)

        groups = [group("101"), group("202")]
        await asyncio.gather(*(scheduler.execute(event) for event in groups))
        released.set()
        await asyncio.gather(*detached)
        self.assertIsNone(current_message_config.get())
        self.assertIsNone(current_message_event.get())
        for event in groups:
            calls = [row for row in observations if row[1] is event]
            self.assertEqual([c[3:] for c in calls], [(True, True)] * 3 + [(False, False)])
            for scope, _, _, _, _ in calls:
                self.assertEqual(scope.umo, event.unified_msg_origin)
                self.assertEqual(scope.config["group"], event.unified_msg_origin)
            self.assertIs(calls[0][2]["persist"], False)
            self.assertNotEqual(calls[0][2]["session_id"], event.unified_msg_origin)
            self.assertIn("contexts", calls[1][2])
            self.assertNotIn("session_id", calls[1][2])
            self.assertEqual(calls[2][2], {})
