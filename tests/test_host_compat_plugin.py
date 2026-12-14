"""Host-compatibility tests for Star lifecycle, CommandFilter reflection, and ProviderManager."""

from __future__ import annotations

import asyncio
import atexit
import copy
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

# Isolate ASTRBOT_ROOT before importing astrbot so no stray data/ dir is created in repo root.
_COMPAT_ASTRBOT_ROOT = tempfile.mkdtemp(prefix="astrbot_plugin_compat_")
os.environ["ASTRBOT_ROOT"] = _COMPAT_ASTRBOT_ROOT
atexit.register(shutil.rmtree, _COMPAT_ASTRBOT_ROOT, True)

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from astrbot.core.provider.entities import ProviderType  # noqa: E402
from astrbot.core.provider.provider import Provider  # noqa: E402
from astrbot.core.provider.register import provider_cls_map, provider_registry  # noqa: E402
from astrbot.core.star.filter.command import CommandFilter  # noqa: E402
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter  # noqa: E402
from astrbot.core.star.star_handler import star_handlers_registry  # noqa: E402


class _DummyOpenAIProvider(Provider):
    def __init__(self, cfg: dict[str, Any], settings: dict[str, Any]) -> None:
        super().__init__(copy.deepcopy(cfg), settings)
        self._key = ""
        self.set_model(str(cfg.get("model") or "gpt-4o"))

    def get_current_key(self) -> str:
        return self._key

    def set_key(self, key: str) -> None:
        self._key = key

    async def get_models(self) -> list[str]:
        return ["gpt-4o"]

    async def text_chat(self, *args: Any, **kwargs: Any):
        raise NotImplementedError

    async def terminate(self) -> None:
        return None


class _HostLikeProviderManager:
    """Minimal ProviderManager matching AstrBot 4.29.4 reload/terminate/curr_provider_inst rules."""

    def __init__(self, configs: list[dict[str, Any]], default_id: str) -> None:
        self.providers_config = configs
        self.provider_sources_config: list[dict[str, Any]] = []
        self.provider_settings: dict[str, Any] = {}
        self.default_chat_provider_id = default_id
        self.provider_insts: list[Provider] = []
        self.inst_map: dict[str, Provider] = {}
        self.curr_provider_inst: Provider | None = None
        self._mcp_init_task: asyncio.Task[None] | None = None
        self.reload_lock = asyncio.Lock()
        self.construct_counts: dict[str, int] = {}

    def get_merged_provider_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(cfg)

    async def initialize(self) -> None:
        for cfg in self.providers_config:
            if cfg.get("enable", True):
                await self.reload(cfg)
        if self.default_chat_provider_id in self.inst_map:
            self.curr_provider_inst = self.inst_map[self.default_chat_provider_id]
        elif self.provider_insts:
            self.curr_provider_inst = self.provider_insts[0]
        self._mcp_init_task = asyncio.create_task(asyncio.sleep(0))
        await self._mcp_init_task

    async def terminate_provider(self, provider_id: str) -> None:
        inst = self.inst_map.get(provider_id)
        if inst is None:
            return
        if inst in self.provider_insts:
            self.provider_insts.remove(inst)
        if self.curr_provider_inst is inst:
            self.curr_provider_inst = None
        if getattr(inst, "terminate", None):
            await inst.terminate()  # type: ignore[attr-defined]
        del self.inst_map[provider_id]

    async def reload(self, provider_config: dict[str, Any]) -> None:
        async with self.reload_lock:
            pid = provider_config["id"]
            await self.terminate_provider(pid)
            if provider_config.get("enable", True):
                ptype = provider_config["type"]
                if ptype == "openai_chat_completion":
                    inst: Provider = _DummyOpenAIProvider(provider_config, self.provider_settings)
                else:
                    meta = provider_cls_map[ptype]
                    inst = meta.cls_type(copy.deepcopy(provider_config), self.provider_settings)
                    await inst.initialize()
                self.construct_counts[pid] = self.construct_counts.get(pid, 0) + 1
                self.provider_insts.append(inst)
                self.inst_map[pid] = inst
                # Match AstrBot 4.29.4 ProviderManager.load_provider() (manager.py:831-837):
                # reloading default_chat_provider_id overwrites curr_provider_inst.
                if self.default_chat_provider_id == pid:
                    self.curr_provider_inst = inst
            if len(self.provider_insts) == 0:
                self.curr_provider_inst = None
            elif self.curr_provider_inst is None and self.provider_insts:
                self.curr_provider_inst = self.provider_insts[0]


class _HostContext:
    def __init__(self, pm: _HostLikeProviderManager) -> None:
        self.provider_manager = pm


class TestHostCompatPluginLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_policy_routing_with_optional_host_apis(self):
        from types import SimpleNamespace

        from agy_provider.config import RuntimeConfigStore
        from agy_provider.permission_source import PermissionRuntime, bind_event, clear_event
        from agy_provider.permission_store import PermissionStore
        from agy_provider.permission_web import PermissionAPI
        from agy_provider.permissions import PermissionSet, Profile

        routes = []
        host = SimpleNamespace(
            astrbot_config_mgr=SimpleNamespace(get_conf_info=lambda _: {"id": "group"}),
            register_web_api=lambda path, *_: routes.append(path),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = PermissionStore(Path(directory))
            store.save(
                PermissionSet(
                    profiles=(
                        Profile("text", "Text", (("search_web", False),)),
                        Profile("other", "Other", (("read_url", False),)),
                    ),
                    bindings=(("group", "text"),),
                    fallback_id="other",
                )
            )
            runtime = PermissionRuntime(PermissionStore(Path(directory)), host)
            api = PermissionAPI(
                host, runtime.store, RuntimeConfigStore(), lambda: [], Path(directory)
            )
            api.register()
            try:
                from astrbot.api.web import json_response, request
            except ImportError:
                self.assertFalse(routes)
            else:
                self.assertTrue(callable(json_response) and request is not None)
                self.assertEqual(len(routes), 4)

            async def selected():
                policies, config_id, blocked = runtime.capture()
                self.assertFalse(blocked)
                return policies.select(config_id).id

            self.assertEqual(await selected(), "other")
            bind_event(host, SimpleNamespace(unified_msg_origin="test:GroupMessage:123"))
            try:
                self.assertEqual(await selected(), "text")
                self.assertEqual(await asyncio.create_task(selected()), "other")
            finally:
                clear_event()
            self.assertEqual(await selected(), "other")

    async def test_real_main_handlers_reflection_and_admin_filters(self) -> None:
        import main as main_mod

        self.assertNotIn("__del__", main_mod.Main.__dict__)

        handlers = star_handlers_registry.get_handlers_by_module_name(main_mod.__name__)
        by_name = {md.handler_name: md for md in handlers}

        self.assertIn("agy", by_name)
        self.assertIn("agy_status", by_name)
        self.assertIn("agy_reset", by_name)
        self.assertIn("on_agy_llm_request", by_name)
        self.assertIn("on_agy_llm_response", by_name)
        from astrbot.core.star.star_handler import EventType

        self.assertEqual(by_name["on_agy_llm_request"].event_type, EventType.OnLLMRequestEvent)
        self.assertEqual(by_name["on_agy_llm_response"].event_type, EventType.OnLLMResponseEvent)

        # Group handler must NOT have PermissionTypeFilter
        self.assertFalse(
            any(isinstance(f, PermissionTypeFilter) for f in by_name["agy"].event_filters)
        )

        # Each subcommand MUST pass CommandFilter.init_handler_md(eval_str=True) and bind ADMIN
        for name in ("agy_status", "agy_reset", "agy_tools"):
            md = by_name[name]
            cmd_filters = [f for f in md.event_filters if isinstance(f, CommandFilter)]
            self.assertEqual(len(cmd_filters), 1)
            cmd_filters[0].init_handler_md(md)  # runs inspect.signature(handler, eval_str=True)

            perm_filters = [f for f in md.event_filters if isinstance(f, PermissionTypeFilter)]
            self.assertEqual(len(perm_filters), 1)
            self.assertEqual(perm_filters[0].permission_type, PermissionType.ADMIN)

    async def test_real_register_cold_start_hot_reload_and_disable_enable(self) -> None:
        import importlib

        import main as main_mod

        with tempfile.TemporaryDirectory() as tmp_ws:
            configs = [
                {"id": "openai/gpt-4o", "type": "openai_chat_completion", "enable": True},
                {"id": "agy_1", "type": "agy_cli_chat_completion", "enable": True, "model": "m1"},
                {"id": "agy_2", "type": "agy_cli_chat_completion", "enable": True, "model": "m2"},
            ]
            pm = _HostLikeProviderManager(configs, default_id="agy_2")
            ctx = _HostContext(pm)
            plugin_cfg = {"workspace_dir": tmp_ws, "enabled_mcp_servers": []}

            star = main_mod.Main(ctx, plugin_cfg)  # type: ignore[arg-type]
            await star.initialize()
            meta = provider_cls_map.get("agy_cli_chat_completion")
            self.assertIsNotNone(meta)
            assert meta is not None
            self.assertEqual(meta.provider_type, ProviderType.CHAT_COMPLETION)
            self.assertIsNotNone(meta.default_config_tmpl)
            self.assertEqual(meta.default_config_tmpl["provider_type"], "chat_completion")
            self.assertEqual(len(pm.inst_map), 0)

            # Cold start: ProviderManager.initialize() loads each provider once
            await pm.initialize()
            self.assertEqual(pm.construct_counts, {"openai/gpt-4o": 1, "agy_1": 1, "agy_2": 1})
            self.assertIs(pm.curr_provider_inst, pm.inst_map["agy_2"])
            self.assertIn(pm.inst_map["agy_2"], pm.provider_insts)

            # Hot reload across _purge_modules()
            old_agy1 = pm.inst_map["agy_1"]
            old_agy2 = pm.inst_map["agy_2"]
            await star.terminate()
            self.assertNotIn("agy_cli_chat_completion", provider_cls_map)
            self.assertFalse(any(p.type == "agy_cli_chat_completion" for p in provider_registry))

            for mod_name in [
                k for k in list(sys.modules) if k == "main" or k.startswith("agy_provider")
            ]:
                sys.modules.pop(mod_name, None)

            reloaded_main = importlib.import_module("main")
            new_star = reloaded_main.Main(
                ctx,  # type: ignore[arg-type]
                {"workspace_dir": tmp_ws, "enabled_mcp_servers": ["memewiki"]},
            )
            await new_star.initialize()

            self.assertIsNot(pm.inst_map["agy_1"], old_agy1)
            self.assertIsNot(pm.inst_map["agy_2"], old_agy2)
            self.assertIs(pm.curr_provider_inst, pm.inst_map["agy_2"])

            # Disable -> switch to openai/gpt-4o -> Re-enable without re-import
            await new_star.terminate()
            pm.curr_provider_inst = pm.inst_map["openai/gpt-4o"]
            await new_star.initialize()
            self.assertIn("agy_cli_chat_completion", provider_cls_map)
            self.assertIn("agy_1", pm.inst_map)
            self.assertIn("agy_2", pm.inst_map)
            self.assertIs(pm.curr_provider_inst, pm.inst_map["openai/gpt-4o"])

            await new_star.terminate()

    def test_import_as_nested_astrbot_plugin_package_without_repo_on_sys_path(self) -> None:
        """Guard against ModuleNotFoundError when AstrBot loads data.plugins.<dir>.main."""
        import subprocess

        import astrbot

        repo_path = Path(_REPO_ROOT).resolve()
        parent_dir = str(repo_path.parent)
        pkg_name = repo_path.name
        astrbot_app = str(Path(astrbot.__file__).resolve().parent.parent)
        probe = (
            "import importlib, os, shutil, sys, tempfile\n"
            f"repo_norm = os.path.normcase(os.path.abspath({str(repo_path)!r}))\n"
            "sys.path = [\n"
            "    p for p in sys.path\n"
            "    if p != '' and os.path.normcase(os.path.abspath(p)) != repo_norm\n"
            "]\n"
            f"sys.path.insert(0, {astrbot_app!r})\n"
            f"sys.path.insert(0, {parent_dir!r})\n"
            "td = tempfile.mkdtemp(prefix='astrbot_pkg_import_')\n"
            "os.environ['ASTRBOT_ROOT'] = td\n"
            "try:\n"
            f"    mod = importlib.import_module('{pkg_name}.main')\n"
            "    assert hasattr(mod, 'Main')\n"
            f"    assert mod.AgyCliProvider.__module__.startswith('{pkg_name}.agy_provider')\n"
            "finally:\n"
            "    shutil.rmtree(td, ignore_errors=True)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=astrbot_app,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")

    def test_grouped_schema_and_legacy_config_migration_with_real_astrbot_config(self) -> None:
        """Verify real AstrBotConfig preserves settings after legacy flat-to-grouped migration."""
        import json

        from astrbot.core.config.astrbot_config import AstrBotConfig

        from agy_provider.config import (
            PluginRuntimeConfig,
            migrate_legacy_plugin_config_file,
        )

        schema_path = Path(_REPO_ROOT) / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as td:
            fresh_path = Path(td) / "fresh_config.json"
            fresh_cfg = AstrBotConfig(config_path=str(fresh_path), schema=schema)
            self.assertEqual(
                PluginRuntimeConfig.from_mapping(fresh_cfg),
                PluginRuntimeConfig(),
            )

            legacy_path = Path(td) / "legacy_config.json"
            legacy_payload = {
                "executable": "D:/tools/agy.exe",
                "cli_runtime": {"agent": "old-custom-agent"},
                "workspace_dir": "D:/agy_ws",
                "default_effort": "high",
                "enabled_mcp_servers": ["memewiki", "google_lens"],
                "bridge_enabled": True,
                "enabled_bridge_tools": ["get_weather"],
                "bridge_allow_group_chat": True,
                "enabled_group_bridge_tools": ["get_group_message_history"],
                "send_pre_tool_progress": False,
                "max_warm_processes": 9,
                "call_log_enabled": True,
                "call_log_port": 18888,
            }
            legacy_path.write_text(
                json.dumps(legacy_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            self.assertTrue(migrate_legacy_plugin_config_file(legacy_path))
            loaded = AstrBotConfig(config_path=str(legacy_path), schema=schema)
            runtime_cfg = PluginRuntimeConfig.from_mapping(loaded)

            self.assertNotIn("agent", loaded["cli_runtime"])
            self.assertEqual(runtime_cfg.executable, "D:/tools/agy.exe")
            self.assertEqual(runtime_cfg.workspace_dir, "D:/agy_ws")
            self.assertEqual(runtime_cfg.default_effort, "high")
            self.assertEqual(runtime_cfg.enabled_mcp_servers, ("memewiki", "google_lens"))
            self.assertTrue(runtime_cfg.bridge_enabled)
            self.assertEqual(runtime_cfg.enabled_bridge_tools, ("get_weather",))
            self.assertTrue(runtime_cfg.bridge_allow_group_chat)
            self.assertEqual(runtime_cfg.enabled_group_bridge_tools, ("get_group_message_history",))
            self.assertFalse(runtime_cfg.send_pre_tool_progress)
            self.assertEqual(runtime_cfg.max_warm_processes, 9)
            self.assertTrue(runtime_cfg.call_log_enabled)
            self.assertEqual(runtime_cfg.call_log_port, 18888)
