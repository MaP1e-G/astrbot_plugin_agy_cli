from __future__ import annotations

import asyncio
import copy
import json
import logging
import socket
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, StarTools
from astrbot.core.provider.register import provider_cls_map

import main as main_mod
from agy_provider.call_log_service import CallLogService, call_log_config_dict
from agy_provider.call_log_store import CallLogStore
from agy_provider.config import PluginRuntimeConfig
from agy_provider.provider import RUNTIME_CONFIG_STORE, AgyCliProvider
from agy_provider.runner import get_shared_call_log_recorder, set_shared_call_log_recorder
from agy_provider.security import McpDiscoveryRoots
from tests.conftest import FakeAgyProcess


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    assert port >= 1024
    return port


def _can_bind_port(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _make_roots(tmp_path: Path, ws: Path) -> McpDiscoveryRoots:
    return McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=tmp_path / "global_cfg",
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "global_settings.json",
    )


class _IntegrationProviderManager:
    """Minimal ProviderManager injecting FakeAgyProcess factories into managed AgyCliProviders."""

    def __init__(
        self,
        configs: list[dict[str, Any]],
        *,
        data_dir: Path,
        roots: McpDiscoveryRoots,
        temp_dir: Path,
        process_factory: Any,
        default_id: str = "agy_cli",
    ) -> None:
        self.providers_config = configs
        self.provider_settings: dict[str, Any] = {}
        self.default_chat_provider_id = default_id
        self.provider_insts: list[Any] = []
        self.inst_map: dict[str, Any] = {}
        self.curr_provider_inst: Any = None
        self._mcp_init_task: Any = None

        self._data_dir = data_dir
        self._roots = roots
        self._temp_dir = temp_dir
        self._process_factory = process_factory

    def get_merged_provider_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(cfg)

    async def initialize_all(self) -> None:
        for cfg in self.providers_config:
            if cfg.get("enable", True):
                await self.reload(cfg)
        if self.default_chat_provider_id in self.inst_map:
            self.curr_provider_inst = self.inst_map[self.default_chat_provider_id]
        elif self.provider_insts:
            self.curr_provider_inst = self.provider_insts[0]
        self._mcp_init_task = "done"

    async def terminate_provider(self, pid: str) -> None:
        inst = self.inst_map.pop(pid, None)
        if inst is None:
            return
        if inst in self.provider_insts:
            self.provider_insts.remove(inst)
        if self.curr_provider_inst is inst:
            self.curr_provider_inst = None
        if hasattr(inst, "terminate"):
            await inst.terminate()

    async def reload(self, cfg: dict[str, Any]) -> None:
        pid = cfg["id"]
        await self.terminate_provider(pid)
        if cfg.get("enable", True):
            meta = provider_cls_map[cfg["type"]]
            inst: AgyCliProvider = meta.cls_type(
                copy.deepcopy(cfg),
                self.provider_settings,
                data_dir=self._data_dir,
                process_factory=self._process_factory,
                mcp_discovery_roots=self._roots,
                temp_dir=self._temp_dir,
            )
            await inst.initialize()
            self.provider_insts.append(inst)
            self.inst_map[pid] = inst
        if self.curr_provider_inst is None and self.provider_insts:
            self.curr_provider_inst = self.provider_insts[0]


@pytest.fixture(autouse=True)
def _restore_shared_recorder_and_runtime_config():
    prev_recorder = get_shared_call_log_recorder()
    prev_cfg = RUNTIME_CONFIG_STORE.get()
    try:
        yield
    finally:
        set_shared_call_log_recorder(prev_recorder)
        RUNTIME_CONFIG_STORE.update(prev_cfg)


async def test_default_disabled_creates_no_db_no_port_and_reports_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = tmp_path / "plugin_data"
    ws = tmp_path / "ws"
    monkeypatch.setattr(
        StarTools,
        "get_data_dir",
        lambda _name="astrbot_plugin_agy_cli": data_dir,
    )

    pm = _IntegrationProviderManager(
        [],
        data_dir=data_dir,
        roots=_make_roots(tmp_path, ws),
        temp_dir=tmp_path / "tmp",
        process_factory=None,
    )
    ctx = Context()
    ctx.provider_manager = pm  # type: ignore[attr-defined]

    star = main_mod.Main(ctx, {"workspace_dir": str(ws)})
    try:
        with caplog.at_level(logging.INFO, logger="astrbot"):
            await star.initialize()
        assert not any(
            "AGY Call Logs Viewer started" in rec.getMessage()
            or "http://127.0.0.1:" in rec.getMessage()
            for rec in caplog.records
        )
        assert star._call_log_service.enabled is False
        assert star._call_log_service.running is False
        assert star._call_log_service.url == ""
        assert get_shared_call_log_recorder() is None
        assert not (data_dir / "logs").exists()
        assert not (data_dir / "logs" / "call_logs.db").exists()

        ev = AstrMessageEvent(is_admin_flag=True)
        status_msgs = [m async for m in star.agy_status(ev)]
        status_text = status_msgs[0].get_plain_text()
        assert "enabled_mcp_servers:" in status_text
        assert "call_log: disabled" in status_text
    finally:
        await star.terminate()


async def test_end_to_end_enabled_provider_turn_http_api_and_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = tmp_path / "plugin_data"
    ws = tmp_path / "ws"
    port = _find_free_port()
    monkeypatch.setattr(
        StarTools,
        "get_data_dir",
        lambda _name="astrbot_plugin_agy_cli": data_dir,
    )

    turn_counter = [0]

    def _on_stdin(proc: FakeAgyProcess, line: str) -> None:
        turn_counter[0] += 1
        idx = turn_counter[0]
        payload = json.loads(line)
        content = payload["message"]["content"]
        if idx == 1:
            proc.stdout.feed_json({"event": "init", "conversation_id": "agy-cid-e2e-1"})
            proc.stdout.feed_json(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "step_type": "thought",
                        "thought_delta": "Inspecting workspace first",
                    },
                }
            )
            proc.stdout.feed_json(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 2,
                        "step_type": "planner_response",
                        "response": "Checking tool now...",
                    },
                }
            )
            proc.stdout.feed_json(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "step_type": "mcp_tool",
                        "tool_name": "lookup_docs",
                        "server_name": "docs_mcp",
                        "state": "STEP_STATE_DONE",
                        "output": {"hits": 3},
                    },
                }
            )
            proc.stdout.feed_json(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 4,
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": "Checking tool now...\nFinal answer for " + content,
                    },
                }
            )
            proc.stdout.feed_json(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "agy-cid-e2e-1",
                        "status": "SUCCESS",
                        "response": "Checking tool now...\nFinal answer for " + content,
                        "num_turns": 1,
                        "usage": {
                            "input_tokens": 120,
                            "cache_read_tokens": 30,
                            "output_tokens": 45,
                        },
                    },
                }
            )
        else:
            proc.stdout.feed_json(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "agy-cid-e2e-1",
                        "status": "SUCCESS",
                        "response": "Warm reply: " + content,
                        "num_turns": 2,
                        "usage": {
                            "input_tokens": 140,
                            "cache_read_tokens": 120,
                            "output_tokens": 60,
                        },
                    },
                }
            )

    spawned_procs: list[FakeAgyProcess] = []

    async def fake_factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        proc = FakeAgyProcess(pid=43210, on_stdin_line=_on_stdin)
        spawned_procs.append(proc)
        return proc

    provider_cfg = {
        "id": "agy_primary",
        "type": "agy_cli_chat_completion",
        "enable": True,
        "model": "gemini-2.5-pro-high",
        "custom_extra_body": {"effort": "high"},
    }
    pm = _IntegrationProviderManager(
        [provider_cfg],
        data_dir=data_dir,
        roots=_make_roots(tmp_path, ws),
        temp_dir=tmp_path / "tmp",
        process_factory=fake_factory,
        default_id="agy_primary",
    )
    ctx = Context()
    ctx.provider_manager = pm  # type: ignore[attr-defined]

    plugin_cfg = {
        "executable": "agy",
        "workspace_dir": str(ws),
        "enabled_mcp_servers": ["docs_mcp"],
        "call_log_enabled": True,
        "call_log_port": port,
        "call_log_record_prompt": True,
        "call_log_record_response": True,
        "call_log_record_tools": True,
        "call_log_record_thinking": True,
        "call_log_record_raw_contexts": True,
        "call_log_max_records": 500,
        "call_log_retention_days": 7,
    }
    star = main_mod.Main(ctx, plugin_cfg)
    try:
        with caplog.at_level(logging.INFO, logger="astrbot"):
            await star.initialize()
        await pm.initialize_all()

        expected_url = f"http://127.0.0.1:{port}/"
        info_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.INFO]
        assert any(
            "AGY Call Logs Viewer started:" in msg and expected_url in msg for msg in info_messages
        )
        assert star._call_log_service.enabled is True
        assert star._call_log_service.running is True
        assert star._call_log_service.url == f"http://127.0.0.1:{port}/"
        assert (data_dir / "logs" / "call_logs.db").is_file()

        provider: AgyCliProvider = pm.inst_map["agy_primary"]

        # Cold turn (non-stream) + warm turn (stream)
        r1 = await provider.text_chat(
            prompt="hello cold turn",
            session_id="sess-e2e-01",
            conversation_id="conv-e2e-01",
            system_prompt="Be concise.",
        )
        assert "Final answer for" in r1.completion_text

        stream_chunks = [
            chunk
            async for chunk in provider.text_chat_stream(
                contexts=[
                    {"role": "user", "content": "hello cold turn"},
                    {"role": "assistant", "content": r1.completion_text},
                    {"role": "user", "content": "hello warm turn"},
                ],
                session_id="sess-e2e-01",
                conversation_id="conv-e2e-01",
                system_prompt="Be concise.",
            )
        ]
        assert stream_chunks[-1].completion_text.startswith("Warm reply:")

        await star._call_log_service.flush(timeout=2.0)

        ev = AstrMessageEvent(is_admin_flag=True)
        status_msgs = [m async for m in star.agy_status(ev)]
        status_text = status_msgs[0].get_plain_text()
        assert f"call_log: http://127.0.0.1:{port}/ (enabled)" in status_text

        base_url = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as client:
            # 1. GET /
            async with client.get(f"{base_url}/") as resp_html:
                assert resp_html.status == 200
                assert "text/html" in resp_html.headers.get("Content-Type", "")
                html = await resp_html.text()
                assert "AGY Observatory" in html

            # 2. GET /api/status
            async with client.get(f"{base_url}/api/status?window=24h") as resp_status:
                assert resp_status.status == 200
                status_json = await resp_status.json()
                assert status_json["ok"] is True
                assert status_json["url"] == f"{base_url}/"
                assert status_json["config"] == call_log_config_dict(RUNTIME_CONFIG_STORE.get())
                summary = status_json["summary"]
                assert summary["total_calls"] == 2
                assert summary["success_count"] == 2
                assert summary["warm_hit_count"] == 1
                assert summary["cold_start_count"] == 1
                assert summary["total_input_tokens"] == 140
                assert summary["total_cached_tokens"] == 120
                assert summary["total_output_tokens"] == 60
                assert summary["total_tokens"] == 320

                providers = status_json["providers"]
                assert len(providers) == 1
                assert providers[0]["id"] == "agy_primary"
                assert providers[0]["model"] == "gemini-2.5-pro-high"
                assert providers[0]["pool"]["warm_count"] == 1
                warm_sess = providers[0]["pool"]["warm_sessions"][0]
                assert warm_sess["pid"] == 43210
                assert warm_sess["agy_cid_prefix"] == "agy-cid-"
                assert warm_sess["num_turns"] == 2

            # 3. GET /api/calls
            async with client.get(f"{base_url}/api/calls") as resp_list:
                assert resp_list.status == 200
                list_json = await resp_list.json()
                assert list_json["total"] == 2
                items = list_json["items"]
                assert len(items) == 2

                warm_item = items[0]
                cold_item = items[1]
                assert warm_item["warm_hit"] is True
                assert warm_item["is_stream"] is True
                assert warm_item["cold_reason"] == ""
                assert cold_item["warm_hit"] is False
                assert cold_item["is_stream"] is False
                assert cold_item["cold_reason"] == "no_warm_session"
                assert cold_item["tool_call_count"] == 1
                assert "stdin_prompt" not in cold_item
                assert "final_response" not in cold_item

            # 4. GET /api/calls/{id}
            cold_id = cold_item["id"]
            async with client.get(f"{base_url}/api/calls/{cold_id}") as resp_detail:
                assert resp_detail.status == 200
                detail = (await resp_detail.json())["item"]
                assert detail["id"] == cold_id
                assert detail["provider_id"] == "agy_primary"
                assert detail["cli_model"] == "gemini-2.5-pro"
                assert detail["cli_effort"] == "high"
                assert detail["pid"] == 43210
                assert detail["agy_conversation_id"] == "agy-cid-e2e-1"
                assert detail["cold_reason"] == "no_warm_session"
                assert "hello cold turn" in (detail["stdin_prompt"] or "")
                assert "Final answer for" in (detail["final_response"] or "")
                assert "Inspecting workspace first" in (detail["thinking_text"] or "")
                assert detail["tool_events"] is not None
                assert len(detail["tool_events"]) == 1
                assert detail["tool_events"][0]["tool_name"] == "lookup_docs"
                assert detail["tool_events"][0]["mcp_server"] == "docs_mcp"
                assert detail["input_tokens"] == 120
                assert detail["cached_tokens"] == 30
                assert detail["output_tokens"] == 45
                assert detail["total_tokens"] == 195
                assert detail["raw_contexts"]["system_prompt"] == "Be concise."
                assert detail["recorded_flags"] == {
                    "prompt": True,
                    "response": True,
                    "tools": True,
                    "thinking": True,
                    "raw_contexts": True,
                }
    finally:
        await star.terminate()


async def test_hot_reload_preserves_history_releases_port_and_db_handles_and_disables_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "plugin_data"
    ws = tmp_path / "ws"
    port_a = _find_free_port()
    port_b = _find_free_port()
    while port_b == port_a:
        port_b = _find_free_port()

    monkeypatch.setattr(
        StarTools,
        "get_data_dir",
        lambda _name="astrbot_plugin_agy_cli": data_dir,
    )

    def _on_stdin(proc: FakeAgyProcess, line: str) -> None:
        text = json.loads(line)["message"]["content"]
        proc.stdout.feed_json({"event": "init", "conversation_id": "cid-reload"})
        proc.stdout.feed_json(
            {
                "event": "result",
                "result": {
                    "conversation_id": "cid-reload",
                    "status": "SUCCESS",
                    "response": "echo:" + text,
                    "num_turns": 1,
                },
            }
        )

    async def fake_factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        return FakeAgyProcess(pid=51001, on_stdin_line=_on_stdin)

    provider_cfg = {
        "id": "agy_reload",
        "type": "agy_cli_chat_completion",
        "enable": True,
        "model": "gemini-2.5-flash",
    }
    pm = _IntegrationProviderManager(
        [provider_cfg],
        data_dir=data_dir,
        roots=_make_roots(tmp_path, ws),
        temp_dir=tmp_path / "tmp",
        process_factory=fake_factory,
        default_id="agy_reload",
    )
    ctx = Context()
    ctx.provider_manager = pm  # type: ignore[attr-defined]

    # Phase 1: Initialize on port A and record 1 call
    star1 = main_mod.Main(
        ctx,
        {
            "executable": "agy",
            "workspace_dir": str(ws),
            "call_log_enabled": True,
            "call_log_port": port_a,
        },
    )
    await star1.initialize()
    await pm.initialize_all()

    resp1 = await pm.inst_map["agy_reload"].text_chat(prompt="first reload turn", session_id="s-r1")
    assert "first reload turn" in resp1.completion_text

    # Terminate star1 -> must drain pending write, release port A, and release SQLite handles
    await star1.terminate()
    assert get_shared_call_log_recorder() is None
    assert star1._call_log_service.running is False
    assert _can_bind_port(port_a) is True

    # Windows SQLite handle release check: DB and WAL/SHM files must not prevent rename/reopen
    db_path = data_dir / "logs" / "call_logs.db"
    assert db_path.is_file()
    backup_copy = data_dir / "logs" / "call_logs.db.bak"
    db_path.rename(backup_copy)
    backup_copy.rename(db_path)

    # Phase 2: Hot reload onto port B -> verify prior history survives and new calls work
    star2 = main_mod.Main(
        ctx,
        {
            "executable": "agy",
            "workspace_dir": str(ws),
            "call_log_enabled": True,
            "call_log_port": port_b,
        },
    )
    try:
        await star2.initialize()
        assert star2._call_log_service.url == f"http://127.0.0.1:{port_b}/"

        resp2 = await pm.inst_map["agy_reload"].text_chat(
            prompt="second reload turn", session_id="s-r2"
        )
        assert "second reload turn" in resp2.completion_text
        await star2._call_log_service.flush(timeout=2.0)

        async with aiohttp.ClientSession() as client:
            async with client.get(f"http://127.0.0.1:{port_b}/api/calls") as r_calls:
                assert r_calls.status == 200
                data = await r_calls.json()
                assert data["total"] == 2
                previews = [item["prompt_preview"] for item in data["items"]]
                assert any("first reload turn" in p for p in previews)
                assert any("second reload turn" in p for p in previews)
    finally:
        await star2.terminate()

    assert _can_bind_port(port_b) is True

    # Phase 3: Re-initialize with call_log_enabled=False -> server stopped & /agy status disabled
    star3 = main_mod.Main(
        ctx,
        {
            "executable": "agy",
            "workspace_dir": str(ws),
            "call_log_enabled": False,
            "call_log_port": port_b,
        },
    )
    try:
        await star3.initialize()
        assert star3._call_log_service.enabled is False
        assert star3._call_log_service.running is False
        assert get_shared_call_log_recorder() is None
        assert _can_bind_port(port_b) is True

        async with aiohttp.ClientSession() as client:
            with pytest.raises(aiohttp.ClientError):
                await client.get(f"http://127.0.0.1:{port_b}/api/health")

        ev = AstrMessageEvent(is_admin_flag=True)
        status_text = [m async for m in star3.agy_status(ev)][0].get_plain_text()
        assert "call_log: disabled" in status_text
    finally:
        await star3.terminate()


async def test_port_conflict_degrades_gracefully_and_keeps_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "plugin_data"
    ws = tmp_path / "ws"
    monkeypatch.setattr(
        StarTools,
        "get_data_dir",
        lambda _name="astrbot_plugin_agy_cli": data_dir,
    )

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    occupied_port = int(blocker.getsockname()[1])

    def _on_stdin(proc: FakeAgyProcess, _line: str) -> None:
        proc.stdout.feed_json({"event": "init", "conversation_id": "cid-conflict"})
        proc.stdout.feed_json(
            {
                "event": "result",
                "result": {
                    "conversation_id": "cid-conflict",
                    "status": "SUCCESS",
                    "response": "still works",
                    "num_turns": 1,
                },
            }
        )

    async def fake_factory(*_cmd: str, **_kwargs: Any) -> FakeAgyProcess:
        return FakeAgyProcess(pid=52002, on_stdin_line=_on_stdin)

    pm = _IntegrationProviderManager(
        [
            {
                "id": "agy_conflict",
                "type": "agy_cli_chat_completion",
                "enable": True,
                "model": "gemini-2.5-flash",
            }
        ],
        data_dir=data_dir,
        roots=_make_roots(tmp_path, ws),
        temp_dir=tmp_path / "tmp",
        process_factory=fake_factory,
        default_id="agy_conflict",
    )
    ctx = Context()
    ctx.provider_manager = pm  # type: ignore[attr-defined]

    star = main_mod.Main(
        ctx,
        {
            "executable": "agy",
            "workspace_dir": str(ws),
            "call_log_enabled": True,
            "call_log_port": occupied_port,
        },
    )
    try:
        # Must NOT crash Main.initialize()
        await star.initialize()
        await pm.initialize_all()

        svc = star._call_log_service
        assert svc.enabled is True
        assert svc.running is False
        assert svc.url == ""
        assert svc.web_error != ""
        assert svc.store is not None

        ev = AstrMessageEvent(is_admin_flag=True)
        status_text = [m async for m in star.agy_status(ev)][0].get_plain_text()
        assert "call_log: enabled (web failed:" in status_text

        # Recording to SQLite still succeeds despite web server failure
        resp = await pm.inst_map["agy_conflict"].text_chat(
            prompt="recorded despite port conflict",
            session_id="s-conflict",
        )
        assert resp.completion_text == "still works"
        await svc.flush(timeout=2.0)

        listed = svc.store.list_calls()
        assert listed["total"] == 1
        assert "recorded despite port conflict" in listed["items"][0]["prompt_preview"]
    finally:
        await star.terminate()
        blocker.close()


async def test_service_store_failure_queue_overflow_and_post_stop_enqueue_safety(
    tmp_path: Path,
) -> None:
    # 1. Store init failure degrades cleanly without raising
    blocking_file = tmp_path / "not_a_dir"
    blocking_file.write_text("occupied", encoding="utf-8")

    svc_bad_store = CallLogService()
    cfg_enabled = PluginRuntimeConfig.from_mapping(
        {"call_log_enabled": True, "call_log_port": _find_free_port()}
    )
    try:
        await svc_bad_store.start(
            cfg_enabled,
            data_dir=blocking_file,
            providers_getter=list,
        )
        assert svc_bad_store.enabled is True
        assert svc_bad_store.running is False
        assert svc_bad_store.store is None
        assert svc_bad_store.store_error != ""
        assert svc_bad_store.get_status_line().startswith("call_log: enabled (store failed:")
        assert get_shared_call_log_recorder() is None
    finally:
        await svc_bad_store.stop()

    # 2. Bounded queue drops oldest without blocking/raising; post-stop enqueue is safe no-op
    svc = CallLogService(queue_maxsize=2, drain_timeout=1.5)
    port = _find_free_port()
    cfg_small_q = PluginRuntimeConfig.from_mapping(
        {"call_log_enabled": True, "call_log_port": port}
    )
    try:
        await svc.start(
            cfg_small_q,
            data_dir=tmp_path / "q_data",
            providers_getter=list,
        )
        for idx in range(5):
            svc.enqueue(
                {
                    "id": f"rec-{idx}-{uuid.uuid4().hex[:6]}",
                    "created_at": 1700000000.0 + idx,
                    "prompt_preview": f"prompt-{idx}",
                }
            )
        await svc.flush(timeout=2.0)
        assert svc.store is not None
        listed = svc.store.list_calls(limit=10)
        assert listed["total"] >= 2
        # Newest items are guaranteed preserved when dropping oldest
        previews = [item["prompt_preview"] for item in listed["items"]]
        assert "prompt-3" in previews
        assert "prompt-4" in previews

        # Idempotent stop + safe post-stop enqueue
        await svc.stop()
        await svc.stop()
        svc.enqueue({"id": "after-stop", "prompt_preview": "ignored"})
        assert svc.enabled is False
        assert svc.running is False
        assert svc.get_status_line() == "call_log: disabled"
    finally:
        await svc.stop()


async def test_service_recorder_error_isolation_and_same_port_reconfigure(
    tmp_path: Path,
) -> None:
    svc = CallLogService()
    port = _find_free_port()
    data_dir = tmp_path / "svc_data"
    cfg = PluginRuntimeConfig.from_mapping({"call_log_enabled": True, "call_log_port": port})
    try:
        await svc.start(cfg, data_dir=data_dir, providers_getter=list)
        assert svc.running is True

        # Enqueue an invalid object that raises inside store.append -> writer must stay alive
        svc.enqueue("not-a-mapping-or-record")  # type: ignore[arg-type]
        svc.enqueue({"id": "valid-after-bad", "prompt_preview": "survived"})
        await svc.flush(timeout=2.0)

        assert svc.store is not None
        assert svc.store.list_calls()["total"] == 1

        # Re-start directly on the SAME port without explicit stop() first
        await svc.start(cfg, data_dir=data_dir, providers_getter=list)
        assert svc.running is True
        assert svc.url == f"http://127.0.0.1:{port}/"
        assert svc.store is not None
        assert svc.store.list_calls()["total"] == 1
    finally:
        await svc.stop()
        await asyncio.sleep(0)


async def test_service_startup_prunes_immediately_when_retention_shrinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "prune_data"
    port = _find_free_port()
    base_now = time.time()

    # Phase 1: Write 70 records (25 five days old, 45 one minute old) under max_records=100
    svc1 = CallLogService()
    cfg1 = PluginRuntimeConfig.from_mapping(
        {
            "call_log_enabled": True,
            "call_log_port": port,
            "call_log_max_records": 100,
            "call_log_retention_days": 14,
        }
    )
    try:
        await svc1.start(cfg1, data_dir=data_dir, providers_getter=list)
        for i in range(25):
            svc1.enqueue(
                {
                    "id": f"old-{i:02d}",
                    "created_at": base_now - 5 * 86400 + i,
                    "prompt_preview": f"old-{i:02d}",
                }
            )
        for i in range(45):
            svc1.enqueue(
                {
                    "id": f"fresh-{i:02d}",
                    "created_at": base_now - 60 + i,
                    "prompt_preview": f"fresh-{i:02d}",
                }
            )
        await svc1.flush(timeout=2.0)
        assert svc1.store is not None
        assert svc1.store.list_calls()["total"] == 70
    finally:
        await svc1.stop()

    # Phase 2: Restart with smaller max_records=50 -> prunes immediately on startup with 0 writes
    svc2 = CallLogService()
    cfg2 = PluginRuntimeConfig.from_mapping(
        {
            "call_log_enabled": True,
            "call_log_port": port,
            "call_log_max_records": 50,
            "call_log_retention_days": 14,
        }
    )
    try:
        await svc2.start(cfg2, data_dir=data_dir, providers_getter=list)
        assert svc2.store is not None
        res2 = svc2.store.list_calls(limit=100)
        assert res2["total"] == 50
        ids2 = [item["id"] for item in res2["items"]]
        assert "old-00" not in ids2
        assert "old-24" in ids2
        assert "fresh-44" in ids2
    finally:
        await svc2.stop()

    # Phase 3: Restart with retention_days=1 -> remaining 5-day-old rows pruned on startup
    svc3 = CallLogService()
    cfg3 = PluginRuntimeConfig.from_mapping(
        {
            "call_log_enabled": True,
            "call_log_port": port,
            "call_log_max_records": 50,
            "call_log_retention_days": 1,
        }
    )
    try:
        await svc3.start(cfg3, data_dir=data_dir, providers_getter=list)
        assert svc3.store is not None
        res3 = svc3.store.list_calls(limit=100)
        assert res3["total"] == 45
        assert all(item["id"].startswith("fresh-") for item in res3["items"])
    finally:
        await svc3.stop()

    # Phase 4: Startup prune failure must warn and never prevent service from starting
    monkeypatch.setattr(
        CallLogStore,
        "prune",
        lambda _self, *, now=None: (_ for _ in ()).throw(RuntimeError("simulated prune error")),
    )
    svc4 = CallLogService()
    try:
        await svc4.start(cfg3, data_dir=data_dir, providers_getter=list)
        assert svc4.running is True
        assert svc4.store is not None
    finally:
        await svc4.stop()
        await asyncio.sleep(0)
