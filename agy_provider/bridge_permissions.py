"""Read the host's tool policy without assuming a member or administrator identity."""

from __future__ import annotations

from importlib import import_module
from typing import Any

from .bridge_tools import unwrap_known_host_tool


def host_resource_settings():
    try:
        return import_module("astrbot.core.resource_settings")
    except ModuleNotFoundError as exc:
        if exc.name != "astrbot.core.resource_settings":
            raise
        return None


async def group_policy_block_reason(
    tool: Any, manager: Any, *, resource_key: str | None = None
) -> str:
    """Return the group ceiling's denial reason, or an empty string for a member tool."""
    try:
        raw, wrapped_manager, wrapped_key = unwrap_known_host_tool(tool)
        if raw is not tool:
            manager, resource_key = wrapped_manager, wrapped_key
        if manager is None:
            return "policy_unavailable"
        resources = host_resource_settings()
        if resources is None:
            if raw is tool and not hasattr(manager, "_check_tool_permission"):
                return ""  # Pre-permission hosts authorize local tools through their turn tool set.
            if not callable(getattr(manager, "_check_tool_permission", None)):
                return "policy_unavailable"
            # AstrBot 4.29.4 has name-based permissions and no resource_settings module.
            host = import_module("astrbot.core.provider.func_tool_manager")
            legacy = await host.sp.global_get("tool_permissions", {})
            defaults = legacy.get("_default", {}) if isinstance(legacy, dict) else {}
            permission = defaults.get(raw.name) if isinstance(defaults, dict) else None
            if permission is None:
                permission = manager._default_permission(raw.name)
            if not isinstance(permission, str):
                return "policy_unavailable"
            return "admin" if permission == "admin" else ""
        if not callable(getattr(manager, "_check_tool_permission", None)):
            return "policy_unavailable"
        if resource_key is None and raw is tool:
            resource_key = resources.tool_ref(raw).key
        if not isinstance(resource_key, str) or not resource_key:
            return "policy_unavailable"

        settings = await resources.sp.get_async(
            resources.SETTINGS_SCOPE, "global", resource_key, {}
        )
        if not isinstance(settings, dict):
            return "policy_unavailable"
        if "permission" in settings:
            permission = settings["permission"]
        else:
            legacy = await resources.legacy_setting("tool_permissions", {})
            defaults = legacy.get("_default", {}) if isinstance(legacy, dict) else {}
            permission = defaults.get(raw.name) if isinstance(defaults, dict) else None
        if permission is None:
            permission = manager._default_permission(raw.name)
        if not isinstance(permission, str):
            return "policy_unavailable"
        return "admin" if permission == "admin" else ""
    except Exception:
        # A failed read cannot establish the ceiling. Never expose host exceptions in commands.
        return "policy_unavailable"
