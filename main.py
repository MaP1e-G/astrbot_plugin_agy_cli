"""AstrBot Star plugin entrypoint for astrbot_plugin_agy_cli."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import os
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderMetaData, ProviderType
from astrbot.api.star import Context, Star
from astrbot.core.provider.register import provider_cls_map, provider_registry

if __package__:
    from .agy_provider import bridge_context, native_turn, permission_source
    from .agy_provider.attachment_sources import (
        bind_attachment_sources,
        clear_attachment_sources,
        observe_attachment_materialization,
    )
    from .agy_provider.bridge_service import BridgeService
    from .agy_provider.bridge_tools import build_mcp_tool_schemas, format_chat_bridge_tools
    from .agy_provider.call_log_service import CallLogService, call_log_config_dict
    from .agy_provider.config import (
        DEFAULT_CONFIG_TMPL,
        PROVIDER_TYPE_NAME,
        migrate_legacy_plugin_config_file,
    )
    from .agy_provider.permission_store import PermissionStore
    from .agy_provider.permission_web import PermissionAPI
    from .agy_provider.provider import (
        RUNTIME_CONFIG_STORE,
        AgyCliProvider,
        bind_active_llm_event,
        bind_canonical_session,
        clear_active_llm_event,
        clear_canonical_session,
    )
    from .agy_provider.scheduling import ScheduleStore
    from .agy_provider.security import prune_bridge_workspaces
else:
    from agy_provider import bridge_context, native_turn, permission_source
    from agy_provider.attachment_sources import (
        bind_attachment_sources,
        clear_attachment_sources,
        observe_attachment_materialization,
    )
    from agy_provider.bridge_service import BridgeService
    from agy_provider.bridge_tools import build_mcp_tool_schemas, format_chat_bridge_tools
    from agy_provider.call_log_service import CallLogService, call_log_config_dict
    from agy_provider.config import (
        DEFAULT_CONFIG_TMPL,
        PROVIDER_TYPE_NAME,
        migrate_legacy_plugin_config_file,
    )
    from agy_provider.permission_store import PermissionStore
    from agy_provider.permission_web import PermissionAPI
    from agy_provider.provider import (
        RUNTIME_CONFIG_STORE,
        AgyCliProvider,
        bind_active_llm_event,
        bind_canonical_session,
        clear_active_llm_event,
        clear_canonical_session,
    )
    from agy_provider.scheduling import ScheduleStore
    from agy_provider.security import prune_bridge_workspaces


def _migrate_host_plugin_config_if_needed() -> None:
    """Migrate legacy flat plugin config on disk before AstrBotConfig prunes old top-level keys."""
    try:
        from astrbot.core.utils.astrbot_path import (
            get_astrbot_config_path,
            get_astrbot_plugin_path,
        )

        plugin_dir = Path(os.path.abspath(__file__)).parent
        plugins_root = Path(os.path.abspath(get_astrbot_plugin_path()))
        if os.path.normcase(str(plugin_dir.parent)) != os.path.normcase(str(plugins_root)):
            return
        config_path = Path(get_astrbot_config_path()) / f"{plugin_dir.name}_config.json"
    except Exception:
        return

    migrate_legacy_plugin_config_file(config_path)


_migrate_host_plugin_config_if_needed()


def _resolve_plugin_data_dir() -> Path:
    try:
        from astrbot.api.star import StarTools

        get_data_dir = StarTools.get_data_dir
    except (ImportError, AttributeError):
        return Path.cwd() / ".tmp_plugin_data" / "astrbot_plugin_agy_cli"
    # A failed lookup of an existing installation cannot be treated as a
    # fresh install with no policies in a different directory.
    return Path(get_data_dir("astrbot_plugin_agy_cli"))


_HANDOFF_ATTR = "_agy_cli_reload_handoff"


def _is_managed_inst(inst: object) -> bool:
    if isinstance(inst, AgyCliProvider):
        return True
    cfg = getattr(inst, "provider_config", None)
    return isinstance(cfg, Mapping) and cfg.get("type") == PROVIDER_TYPE_NAME


def _is_managed_enabled_config(pm: Any, raw_cfg: Mapping[str, Any]) -> bool:
    merged = (
        pm.get_merged_provider_config(dict(raw_cfg))
        if hasattr(pm, "get_merged_provider_config")
        else dict(raw_cfg)
    )
    return merged.get("type") == PROVIDER_TYPE_NAME and bool(merged.get("enable", False))


def _unregister_provider_adapter() -> None:
    provider_cls_map.pop(PROVIDER_TYPE_NAME, None)
    provider_registry[:] = [pm for pm in provider_registry if pm.type != PROVIDER_TYPE_NAME]


def _register_provider_adapter() -> None:
    _unregister_provider_adapter()
    tmpl = copy.deepcopy(DEFAULT_CONFIG_TMPL)
    meta = ProviderMetaData(
        id="default",
        model=None,
        type=PROVIDER_TYPE_NAME,
        desc="Official Antigravity (agy) CLI headless stream-json Chat Provider.",
        provider_type=ProviderType.CHAT_COMPLETION,
        cls_type=AgyCliProvider,
        default_config_tmpl=tmpl,
        provider_display_name="Antigravity CLI (agy)",
    )
    provider_registry.append(meta)
    provider_cls_map[PROVIDER_TYPE_NAME] = meta


class Main(Star):
    """AstrBot plugin managing AgyCliProvider lifecycle, hot reload, and /agy commands."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context, config)
        if not hasattr(self, "config") or self.config is None:
            self.config = config if config is not None else {}
        self._call_log_service = CallLogService()
        self._bridge: BridgeService | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._policies: PermissionStore | None = None

    async def initialize(self) -> None:
        """Publish plugin runtime config, register adapter, and rebind instances on hot reload."""
        async with self._lifecycle_lock:
            await self._stop_bridge()
            await self._initialize()

    async def _stop_bridge(self) -> None:
        if RUNTIME_CONFIG_STORE.bridge_service is self._bridge:
            RUNTIME_CONFIG_STORE.bridge_service = None
        if self._bridge is not None:
            await self._bridge.stop()
            self._bridge = None

    async def _initialize(self) -> None:
        runtime_cfg = RUNTIME_CONFIG_STORE.update(getattr(self, "config", None))
        plugin_data_dir = _resolve_plugin_data_dir()
        if self._policies:
            await asyncio.to_thread(self._policies.close)
        self._policies = await asyncio.to_thread(PermissionStore, plugin_data_dir)
        RUNTIME_CONFIG_STORE.schedule = await asyncio.to_thread(ScheduleStore, plugin_data_dir)
        RUNTIME_CONFIG_STORE.permissions = permission_source.PermissionRuntime(
            self._policies, self.context
        )
        if self._policies.state.status not in ("new", "ok"):
            logger.warning("AGY CLI 权限配置异常 (%s)，请检查管理页。", self._policies.state.status)
        try:
            PermissionAPI(
                self.context,
                self._policies,
                RUNTIME_CONFIG_STORE,
                self._iter_managed_providers,
                plugin_data_dir,
                plugin_config=self.config,
            ).register()
        except Exception as exc:
            logger.warning("AGY CLI 管理页不可用 (%s)", type(exc).__name__)
        # One startup migration also runs with Bridge disabled and before any chat.
        # Live leases survive until their process exits; later maintenance retries them.
        try:
            await asyncio.to_thread(
                prune_bridge_workspaces, plugin_data_dir, (), retire_legacy=True
            )
        except OSError as exc:
            logger.warning("Bridge workspace startup cleanup failed (%s)", type(exc).__name__)
        if runtime_cfg.bridge_enabled:
            if __package__:
                from .agy_provider.bridge_executor import execute_bridge_tool
            else:
                from agy_provider.bridge_executor import execute_bridge_tool

            self._bridge = BridgeService(
                partial(
                    execute_bridge_tool,
                    bridge_tool_timeout_seconds=runtime_cfg.bridge_tool_timeout_seconds,
                ),
                lambda slot, turn: build_mcp_tool_schemas(
                    slot.allowed_tool_names,
                    turn.host_tools_by_name if turn else {},
                    self.context.get_llm_tool_manager(),
                ),
            )
            await self._bridge.start(
                len(runtime_cfg.enabled_bridge_tools), len(runtime_cfg.enabled_group_bridge_tools)
            )
            RUNTIME_CONFIG_STORE.bridge_service = self._bridge
        await self._call_log_service.start(
            runtime_cfg,
            data_dir=plugin_data_dir,
            providers_getter=self._collect_provider_statuses,
            config_getter=lambda: call_log_config_dict(RUNTIME_CONFIG_STORE.get()),
        )
        _register_provider_adapter()

        pm = getattr(self.context, "provider_manager", None)
        if pm is None:
            return

        handoff = getattr(pm, _HANDOFF_ATTR, None)
        is_hot_reload = (getattr(pm, "_mcp_init_task", None) is not None) or (handoff is not None)
        if not is_hot_reload:
            return

        with contextlib.suppress(AttributeError):
            delattr(pm, _HANDOFF_ATTR)

        curr = getattr(pm, "curr_provider_inst", None)
        should_restore_curr = (curr is None) or _is_managed_inst(curr)
        preserved_non_managed_curr = None if should_restore_curr else curr
        preserved_non_managed_id = (
            preserved_non_managed_curr.provider_config.get("id")
            if preserved_non_managed_curr is not None
            and isinstance(getattr(preserved_non_managed_curr, "provider_config", None), Mapping)
            else None
        )

        for raw_cfg in list(getattr(pm, "providers_config", []) or []):
            if isinstance(raw_cfg, Mapping) and _is_managed_enabled_config(pm, raw_cfg):
                await pm.reload(dict(raw_cfg))

        inst_map = getattr(pm, "inst_map", {})
        if should_restore_curr:
            candidates = [
                handoff.get("prev_curr_provider_id") if isinstance(handoff, Mapping) else None,
                getattr(pm, "default_chat_provider_id", None),
            ]
            for cand_id in candidates:
                if not isinstance(cand_id, str) or not cand_id:
                    continue
                target = inst_map.get(cand_id)
                if target is not None and _is_managed_inst(target):
                    pm.curr_provider_inst = target
                    break
        elif preserved_non_managed_curr is not None:
            # Real AstrBot ProviderManager.load_provider() overwrites curr_provider_inst
            # whenever a reloaded managed provider matches default_chat_provider_id.
            # Restore the user's still-valid non-managed provider selection.
            still_valid = preserved_non_managed_curr in getattr(pm, "provider_insts", []) or (
                isinstance(preserved_non_managed_id, str)
                and inst_map.get(preserved_non_managed_id) is preserved_non_managed_curr
            )
            if still_valid:
                pm.curr_provider_inst = preserved_non_managed_curr

        logger.info("astrbot_plugin_agy_cli hot-reload synchronization completed.")

    async def terminate(self) -> None:
        """Persist reload handoff on host ProviderManager and terminate managed providers."""
        async with self._lifecycle_lock:
            await self._terminate()

    async def _terminate(self) -> None:
        if self._policies:
            await asyncio.to_thread(self._policies.close)
        permission_source.clear_event()
        try:
            pm = getattr(self.context, "provider_manager", None)
            if pm is not None:
                curr = getattr(pm, "curr_provider_inst", None)
                prev_curr_id = (
                    curr.provider_config.get("id")
                    if (curr is not None and _is_managed_inst(curr))
                    else None
                )
                setattr(
                    pm,
                    _HANDOFF_ATTR,
                    {"reloaded": True, "prev_curr_provider_id": prev_curr_id},
                )
                for pid, inst in list(getattr(pm, "inst_map", {}).items()):
                    if _is_managed_inst(inst):
                        try:
                            await pm.terminate_provider(pid)
                        except Exception as exc:
                            logger.warning(
                                "Failed to terminate managed agy provider %s during unload: %s",
                                pid,
                                exc,
                            )
        finally:
            try:
                await self._call_log_service.stop()
            except Exception as exc:
                logger.warning("Failed to stop CallLogService during unload: %s", exc)
            clear_active_llm_event()
            clear_attachment_sources()
            clear_canonical_session()
            bridge_context.clear_context()
            await self._stop_bridge()
            _unregister_provider_adapter()

    @filter.on_waiting_llm_request(priority=1000)
    async def observe_agy_attachments(self, event: AstrMessageEvent) -> None:
        """Observe materialization after host wakeup/admission, before input assembly."""
        observe_attachment_materialization(event)

    @filter.on_llm_request()
    async def on_agy_llm_request(self, event: AstrMessageEvent, req: Any) -> None:
        """Bind active chat event so AgyCliProvider can push pre-tool progress messages."""
        permission_source.bind_event(self.context, event)
        bind_attachment_sources(event, req)
        umo = getattr(event, "unified_msg_origin", None)
        bind_canonical_session(
            (getattr(req, "session_id", None), umo, getattr(event, "session_id", None)),
            umo,
        )
        runtime = RUNTIME_CONFIG_STORE.get()
        if runtime.bridge_enabled:
            bridge_context.capture_request(
                event, req, self.context, self._review_enabled(event), self._bridge
            )
        else:
            bridge_context.clear_context()
        if not runtime.send_pre_tool_progress:
            clear_active_llm_event()
            return
        get_platform = getattr(event, "get_platform_name", None)
        if callable(get_platform) and get_platform() == "webchat":
            clear_active_llm_event()
            return
        reply_with_quote = False
        get_cfg = getattr(self.context, "get_config", None)
        if callable(get_cfg):
            try:
                host_cfg = get_cfg(umo=getattr(event, "unified_msg_origin", None))
                if isinstance(host_cfg, Mapping):
                    cs = host_cfg.get("content_safety")
                    if isinstance(cs, Mapping) and bool(cs.get("also_use_in_response", False)):
                        clear_active_llm_event()
                        return
                    ps = host_cfg.get("platform_settings")
                    if isinstance(ps, Mapping) and "reply_with_quote" in ps:
                        reply_with_quote = bool(ps["reply_with_quote"])
            except Exception as exc:
                logger.debug("Failed to read host config in on_agy_llm_request: %s", exc)
        bind_active_llm_event(
            (
                getattr(req, "session_id", None),
                getattr(event, "unified_msg_origin", None),
                getattr(event, "session_id", None),
            ),
            event,
            reply_with_quote=reply_with_quote,
        )

    def _review_enabled(self, event: AstrMessageEvent) -> bool:
        try:
            cfg = self.context.get_config(umo=event.unified_msg_origin)
            return bool(cfg.get("content_safety", {}).get("also_use_in_response", False))
        except Exception:
            return True

    if hasattr(filter, "on_agent_begin"):

        @filter.on_agent_begin()
        async def on_agy_agent_begin(self, event: AstrMessageEvent, run_context: Any) -> None:
            bridge = None
            if RUNTIME_CONFIG_STORE.get().bridge_enabled:
                if not bridge_context.matches_event(event):
                    bridge_context.capture_request(
                        event, None, self.context, self._review_enabled(event), self._bridge
                    )
                bridge = bridge_context.capture_run(event, run_context)
            if native_turn.begin(event, run_context, bridge, _is_managed_inst):
                clear_canonical_session()
                bridge_context.clear_context()

    if hasattr(filter, "on_agent_done"):

        @filter.on_agent_done()
        async def on_agy_agent_done(
            self, event: AstrMessageEvent, run_context: Any, resp: Any
        ) -> None:
            native_turn.end(run_context)
            permission_source.clear_event()
            clear_canonical_session()
            bridge_context.clear_context()
            clear_attachment_sources()

    @filter.on_llm_response()
    async def on_agy_llm_response(self, event: AstrMessageEvent, resp: Any) -> None:
        """Clean up any unconsumed task-local event binding after the LLM call completes."""
        del event, resp
        permission_source.clear_event()
        clear_canonical_session()
        bridge_context.clear_context()
        clear_active_llm_event()
        clear_attachment_sources()

    def _iter_managed_providers(self) -> list[AgyCliProvider]:
        pm = getattr(self.context, "provider_manager", None)
        if pm is None:
            return []
        inst_map = getattr(pm, "inst_map", {})
        return [inst for inst in inst_map.values() if _is_managed_inst(inst)]

    def _collect_provider_statuses(self) -> list[dict[str, Any]]:
        statuses: list[dict[str, Any]] = []
        for inst in self._iter_managed_providers():
            get_status = getattr(inst, "get_status", None)
            if callable(get_status):
                try:
                    statuses.append(dict(get_status()))
                except Exception as exc:
                    logger.debug("Failed to collect status for provider %r: %s", inst, exc)
        return statuses

    @filter.command_group("agy")
    def agy(self) -> None:
        """Antigravity CLI Provider 运维指令组"""

    @filter.permission_type(filter.PermissionType.ADMIN)
    @agy.command("tools")
    async def agy_tools(self, event: AstrMessageEvent):
        """查看宿主工具目录与 Bridge 全局白名单"""
        runtime = RUNTIME_CONFIG_STORE.get()
        catalog = await format_chat_bridge_tools(
            runtime.enabled_bridge_tools,
            runtime.enabled_group_bridge_tools,
            self.context.get_llm_tool_manager(),
            bridge_allow_group_chat=runtime.bridge_allow_group_chat,
        )
        yield event.plain_result(f"bridge: {self._bridge_status()}\n{catalog}")

    def _bridge_status(self) -> str:
        if self._bridge is None:
            return "disabled"
        if self._bridge.url:
            count = len(RUNTIME_CONFIG_STORE.get().enabled_bridge_tools)
            return f"{self._bridge.url} (enabled, whitelist={count})"
        if self._bridge.last_error:
            return f"enabled (bind failed: {self._bridge.last_error})"
        return "disabled"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @agy.command("status")
    async def agy_status(self, event: AstrMessageEvent):
        """查看受管 agy Provider 暖进程、熔断器与 MCP 白名单状态"""
        runtime_cfg = RUNTIME_CONFIG_STORE.get()
        managed = self._iter_managed_providers()
        mcp_list = ", ".join(runtime_cfg.enabled_mcp_servers) or "(none)"

        lines = [
            f"Agy CLI Provider 状态 (受管实例: {len(managed)})",
            f"enabled_mcp_servers: {mcp_list}",
            self._call_log_service.get_status_line(),
            f"bridge: {self._bridge_status()}",
            "group_bridge: "
            f"bridge_allow_group_chat={str(runtime_cfg.bridge_allow_group_chat).lower()} "
            f"whitelist={len(runtime_cfg.enabled_group_bridge_tools)}",
        ]
        if not managed:
            lines.append("当前无已启用的 agy_cli_chat_completion 实例。")
            yield event.plain_result("\n".join(lines))
            return

        for inst in managed:
            st = inst.get_status()
            pool_st = st["pool"]
            cb = pool_st["circuit_breaker"]
            cb_text = (
                f"OPEN ({cb['remaining_seconds']}s, {cb['reason']})" if cb["open"] else "CLOSED"
            )
            mcp_override_suffix = ""
            if st.get("mcp_servers_overridden"):
                prov_mcp = ", ".join(st.get("enabled_mcp_servers") or ()) or "(none)"
                mcp_override_suffix = f" mcp={prov_mcp}"
            if st.get("bridge_tools_overridden"):
                tools = ", ".join(st.get("enabled_bridge_tools") or ()) or "(none)"
                mcp_override_suffix += f" bridge_tools={tools}"
            if st.get("group_bridge_tools_overridden"):
                group_tools = ", ".join(st.get("enabled_group_bridge_tools") or ()) or "(none)"
                mcp_override_suffix += f" group_bridge_tools={group_tools}"
            standby = pool_st.get("standby", {})
            if runtime_cfg.prewarm_enabled and standby:
                mcp_override_suffix += f" standby={standby['ready']} starting={standby['starting']}"
            lines.append(
                f"- [{st['id']}] model={st['model'] or '(default)'} "
                f"modalities={st['modalities']} warm={pool_st['warm_count']} "
                f"cb={cb_text}{mcp_override_suffix}"
            )
            for sess in pool_st["warm_sessions"]:
                lines.append(
                    f"  • {sess['session_tail']} pid={sess['pid']} "
                    f"cid={sess['agy_cid_prefix'] or '-'} "
                    f"turns={sess['num_turns']} idle={sess['idle_seconds']}s"
                )

        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @agy.command("reset")
    async def agy_reset(self, event: AstrMessageEvent, scope: str = "all"):
        """复位 agy 暖进程池或熔断器（参数: all 或 cb）"""
        norm = (scope or "all").strip().lower()
        if norm not in ("all", "cb"):
            yield event.plain_result("用法: /agy reset [all|cb]")
            return

        managed = self._iter_managed_providers()
        if not managed:
            yield event.plain_result("当前无已启用的 agy_cli_chat_completion 实例。")
            return

        closed_total = 0
        for inst in managed:
            res = await inst.reset(norm)
            closed_total += int(res.get("closed_sessions", 0))

        if norm == "cb":
            yield event.plain_result(f"已清空 {len(managed)} 个受管实例的熔断器状态。")
        else:
            yield event.plain_result(
                f"已复位 {len(managed)} 个受管实例：关闭 {closed_total} 个暖进程并清空熔断器。"
            )
