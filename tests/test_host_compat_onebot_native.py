"""Real OneBot preprocessing, proactive dispatch, native turn and AGY image policy."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

# isort: off
# This fixture isolates ASTRBOT_ROOT before any AstrBot module is loaded.
from tests.test_host_compat_onebot import fake_cli, onebot_event, segment
from tests.test_host_compat_rag import _build_host_provider

from PIL import Image
from astrbot.builtin_stars.astrbot import main as builtin
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.runtime import AgentInput, AgentPermissions, AgentTurn
from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
from astrbot.core.agent_input import prepare_input_content
from astrbot.core.astr_agent_runtime.main_agent.request import collect_initial_request
from astrbot.core.astr_agent_runtime.session import NativeAgentSession
from astrbot.core.message.components import Reply
from astrbot.core.pipeline.preprocess_stage.stage import PreProcessStage
from astrbot.core.star.star_manager import PluginManager
from astrbot.core.utils import media_utils
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.image_input import prepare_request_images

import main
from agy_provider.permission_source import PermissionRuntime
from agy_provider.permission_store import PermissionStore
from agy_provider.permissions import PermissionSet, Profile


# isort: on
async def _run_turn(root, active, n, limit=None, stream=False, mode="normal"):
    cfg = {
        "provider_ltm_settings": dict(
            group_icl_enable=False,
            image_caption=False,
            active_reply=dict(
                enable=True, method="possibility_reply", possibility_reply=1, whitelist=["42"]
            ),
        ),
        "provider_settings": {"image_caption_prompt": ""},
    }
    manager = NS(
        get_curr_conversation_id=AsyncMock(return_value="cid"),
        get_conversation=AsyncMock(return_value=NS(cid="cid", token_usage=0)),
    )
    ctx = NS(
        conversation_manager=manager,
        get_using_provider_async=AsyncMock(return_value=True),
        get_config=lambda **kw: cfg,
    )
    handler = builtin.Main.__new__(builtin.Main)
    handler.context = ctx
    handler.group_chat_context = builtin.GroupChatContext(None, ctx)
    plugin = NS(context=ctx)
    meta = PluginManager._load_plugin_metadata(str(Path(builtin.__file__).parent))
    stage = PreProcessStage()
    await stage.initialize(NS(astrbot_config={}, plugin_manager=NS(context=ctx)))
    url = "https://example.invalid/sample"

    async def fakefetch(ref, path):
        Image.new("RGB", (32, 32), (int(ref[-1]) * 30, 100, 200)).save(path, "PNG")

    parts = [segment("reply", id="987"), segment("text", text="please describe")]
    if not active:
        parts.insert(1, segment("at", qq="999"))
    e = await onebot_event(
        parts=parts,
        quoted=[segment("image", file="sample.png", url=url + str(i)) for i in range(n)],
    )
    e.is_at_or_wake_command = not active
    e._execution_active = True
    e.plugins_name = []
    with patch.object(media_utils, "download_file", side_effect=fakefetch):
        await stage.process(e)
    comp = e.message_obj.message[0].chain[0]
    assert comp.path == comp.file == comp.url
    assert Path(comp.file).is_relative_to(get_astrbot_temp_path())
    if mode == "outside":
        other = root / "outside.png"
        Image.new("RGB", (32, 32), (1, 2, 3)).save(other)
        comp.file = comp.url = comp.path = str(other)
    if mode == "duplicate":
        e.message_obj.message[0].chain.append(comp)
    if mode == "nested":
        e.message_obj.message[0].chain = [Reply(id="1", chain=[comp])]
    items = [i async for i in handler.on_message(e)]
    if active:
        orig = items[0]
        orig._plugin_id = meta.plugin_id
        e.set_extra("provider_request", orig)
    if mode == "existing":
        # Different drive/path casing still identifies the same local image on Windows.
        items[0].image_urls = [comp.file.swapcase() if os.name == "nt" else comp.file]
    await main.Main.observe_agy_attachments(plugin, e)
    quoted = set()
    config = NS(
        provider_wake_prefix="", provider_settings={}, file_extract_enabled=False, timezone="UTC"
    )
    req, qref = await collect_initial_request(e, ctx, config, quoted_image_refs=quoted)
    if not active:
        req.conversation = NS(cid="cid", token_usage=0)
    provider, procs, _ = _build_host_provider(root, fake_cli)
    store = provider._config_store
    store.update(replace(store.get(), call_log_enabled=True))
    policy = PermissionStore(root / "data")
    if limit is not None:
        rule = ("enable_image_read", False) if limit == 0 else ("max_images_per_turn", limit)
        policy.save(PermissionSet(profiles=(Profile("chat", "Chat", (rule,)),), fallback_id="chat"))
        store.permissions = PermissionRuntime(policy, ctx)
    records = []
    provider.pool._call_log_recorder = records.append
    prepared = await prepare_input_content(
        e,
        ctx,
        config,
        provider,
        req,
        collected_request=True,
        quote_image_ref=qref,
        quoted_image_refs=quoted,
    )

    async def prep():
        await prepare_request_images(
            req, e, max_size=prepared.image_max_size, prepared=prepared.images, supports_image=True
        )

    await prep()
    assert len(req.image_urls) == (n if not active or mode == "existing" else 0)
    await main.Main.on_agy_llm_request(plugin, e, req)
    await prep()
    perms = AgentPermissions.from_event(e)
    session = NativeAgentSession(NS(), "s", e.unified_msg_origin)
    turn = AgentTurn(session, AgentInput(e, perms))
    session.active_turn = turn
    runner = ToolLoopAgentRunner()
    session._runner = runner
    context = ContextWrapper(context=NS(event=e, permissions=perms, _output_turn=turn))

    class Hooks(BaseAgentRunHooks):
        async def on_agent_begin(self, run):
            await main.Main.on_agy_agent_begin(plugin, e, run)

        async def on_agent_done(self, run, resp):
            await main.Main.on_agy_agent_done(plugin, e, run, resp)

    try:
        await runner.reset(
            provider=provider,
            request=req,
            run_context=context,
            streaming=stream,
            tool_executor=BaseFunctionToolExecutor(),
            agent_hooks=Hooks(),
        )
        async with asyncio.timeout(5):
            async for _ in runner.step():
                pass
        body = json.loads(procs[0].stdin_lines[0])["message"]["content"]
        assert comp.file not in body and url not in body
        exp = 0 if mode == "nested" else n
        allowed = exp if limit is None else min(limit, exp)
        failed = int(mode == "outside")
        stats = records[0]["capabilities"]["images"]
        assert records[0]["image_count"] == exp == stats["received"]
        assert (
            stats["blocked"] == exp - allowed
            and stats["allowed"] == allowed
            and stats["failed"] == failed
        )
        assert body.count("read_file(") == allowed - failed
        assert records[0]["session_id"] == e.unified_msg_origin
        assert records[0]["status"] == "success"
        assert str(root / "outside.png") not in body
    finally:
        await provider.terminate()
        policy.close()


class TestNativeOneBot(unittest.IsolatedAsyncioTestCase):
    async def test_quoted_images_reach_only_the_owning_turn(self):
        for stream in (False, True):
            for active, n, limit, mode in [
                (False, 1, None, "normal"),
                (True, 1, None, "normal"),
                (True, 2, 1, "normal"),
                (True, 1, 0, "normal"),
                (True, 1, None, "outside"),
                (True, 1, None, "duplicate"),
                (True, 1, None, "nested"),
                (True, 1, None, "existing"),
            ]:
                with (
                    self.subTest(stream=stream, active=active, limit=limit, mode=mode),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    await _run_turn(Path(tmp), active, n, limit, stream, mode)
