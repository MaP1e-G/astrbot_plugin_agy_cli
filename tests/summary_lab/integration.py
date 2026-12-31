"""Drive the production hook, provider and shared pool with synthetic host turns only."""

# ruff: noqa: E402
import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.summary_lab import probe as h  # noqa: I001
from tests.summary_lab.quality import make_provider
from agy_provider import native_turn, search_guard
from agy_provider.permission_source import PermissionRuntime
from agy_provider.summary import revision, SummaryStep
from agy_provider.config import AgyProviderError
from agy_provider.permissions import resolve_permissions


async def exercise(case):
    records = []
    p = make_provider(Path(h.tmp.name) / ("chain-" + case), 1, records, "web")
    config = p._config_store
    store = config.permissions.store
    host = NS(astrbot_config_mgr=h.Mock())
    host.astrbot_config_mgr.get_conf_info.side_effect = lambda umo: {"id": "test"}
    host.astrbot_config_mgr._create_message_config.side_effect = lambda umo: ({}, frozenset())
    config.permissions = PermissionRuntime(store, host)
    original = config.permissions
    if case == "sandbox":
        config.update(replace(config.get(), sandbox=True))
    if case == "hooks":
        folder = Path(config.get().workspace_dir) / ".agents"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "hooks.json").write_text("{}", encoding="utf-8")
    cli = []
    factory = p.pool._process_factory

    async def counted(*args, **kwargs):
        proc = await factory(*args, **kwargs)
        cli.append(proc)
        return proc

    p.pool._process_factory = counted
    msg = h.AstrBotMessage()
    msg.type = h.MessageType.GROUP_MESSAGE
    msg.group_id = "group"
    msg.sender = h.MessageMember("test", "test")
    msg.message = []
    event = h.AstrMessageEvent("now", msg, h.PlatformMetadata("qq", "", "test"), case)
    scheduler = object.__new__(h.PipelineScheduler)
    scheduler.ctx = NS(plugin_manager=NS(context=host))
    primary = h._RecordingFallbackProvider()
    done = []

    async def stage(ev):
        perms = h.AgentPermissions.from_event(ev)
        session = h.NativeAgentSession(NS(), "s", ev.unified_msg_origin)
        turn = session.active_turn = h.AgentTurn(session, h.AgentInput(ev, perms))
        runner = session._runner = h.ToolLoopAgentRunner()
        context = h.ContextWrapper(context=NS(event=ev, permissions=perms, _output_turn=turn))

        class Hooks(h.BaseAgentRunHooks):
            async def on_agent_begin(self, run):
                assert not native_turn.begin(ev, run, None, lambda _: False)
                assert "process" in vars(runner.request_context_manager)

            async def on_agent_done(self, run, resp):
                native_turn.end(run)
                done.append(True)

        rows = [
            m
            for i in range(90)
            for m in (
                {"role": "user", "content": "历史" * 500 + str(i)},
                {"role": "assistant", "content": "ok"},
            )
        ]
        rows[0]["content"] = [
            {"type": "text", "text": "old"},
            {"type": "image_url", "image_url": {"url": "https://example.invalid/never"}},
        ]
        if case == "oversize":
            rows[2]["content"] = "x" * 225000
        req = h.ProviderRequest(prompt="now", session_id="42", contexts=rows)
        req.conversation = NS(cid="fake", token_usage=110000)
        await runner.reset(
            provider=primary,
            request=req,
            run_context=context,
            streaming=False,
            tool_executor=h.BaseFunctionToolExecutor(),
            agent_hooks=Hooks(),
            llm_compress_provider=p,
            max_context_tokens=128000,
            llm_compress_keep_recent_ratio=0.15,
        )
        try:
            async for _ in runner.step():
                pass
        except RuntimeError as exc:
            assert case != "ok" and not h.desktop and "Context compression failed" in str(exc), (
                repr(exc)
            )
        if case == "ok":
            assert any("合成摘要" in str(m.content) for m in context.messages)
        assert done and "process" not in vars(runner.request_context_manager)

    scheduler._process_stages = stage
    try:
        await scheduler.execute(event)
        assert config.permissions is original
        if case == "ok":
            assert len(records) == 2 and len(cli) == 2 and primary.call_count == 1
            assert all(
                r["status"] == "success" and r["diagnostics"]["summary"]["parts"] == 2
                for r in records
            )
            assert not p.pool._warm_pool
        else:
            assert not cli and len(records) == 1, (case, len(cli), len(records))
            assert (
                records[0]["error_kind"]
                == {
                    "sandbox": "search_sandbox",
                    "hooks": "search_local_hooks",
                    "executable": "search_executable",
                    "oversize": "summary_round_or_chunk_limit",
                }[case]
            ), records[0]["error_kind"]
            assert primary.call_count == int(h.desktop)
        assert all(not r.get("stdin_prompt") and not r.get("raw_contexts") for r in records)
        print("PASS native", case)
    finally:
        await p.terminate()


async def race(case):
    records = []
    p = make_provider(Path(h.tmp.name) / case, 1, records)
    pool = p.pool
    config = p._config_store
    store = config.permissions.store
    config.permissions = PermissionRuntime(store, NS())
    op = NS(active=True, deadline=float("inf"), abort=asyncio.Event(), baseline=revision(config))
    step = SummaryStep(op, {"part": 1, "parts": 2})

    def save():
        store.save(store.state.policies)

    def call():
        return pool.run_turn(
            provider_id="synthetic",
            provider_config=p.provider_config,
            prompt="待整理记录",
            persist=False,
            summary=step,
            abort_signal=op.abort,
        )

    try:
        if case == "queue":
            async with pool._semaphore:
                task = asyncio.create_task(call())
                while not pool._active_requests:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
                save()
            await task
        elif case == "last_check":
            original = search_guard.SearchGuard.verify_files

            def change(self, path):
                result = original(self, path)
                save()
                return result

            with patch.object(search_guard.SearchGuard, "verify_files", change):
                await call()
    except AgyProviderError as exc:
        assert "summary_permission_changed" in str(exc), repr(exc)
        assert len(records) == 1 and not records[0]["sent_message_count"]
        assert not any(w.get("written") for w in records[0]["diagnostics"].get("prompt_writes", []))
        normal = resolve_permissions(
            p.provider_config, config.get(), store.state.policies, config_id=None, is_group=None
        )
        assert normal.search_web and normal.options.enable_url_read and normal.image_read
        assert normal.options.enabled_mcp_servers == ("sample",)
        print("PASS stale", case)
    else:
        raise AssertionError(case)
    finally:
        await p.terminate()


async def main():
    with patch.object(search_guard, "verified_executable", return_value="fake"):
        for case in ("ok", "sandbox", "hooks", "oversize"):
            await exercise(case)
        for case in ("queue", "last_check"):
            await race(case)
    with patch.object(search_guard, "verified_executable", return_value=None):
        await exercise("executable")


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), 30))
