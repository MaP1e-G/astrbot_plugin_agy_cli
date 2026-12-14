"""AstrBot tool identity, eligibility, schemas and the administrator's inventory."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from importlib import import_module
from typing import Any

_HIGH_RISK_TOOLS = frozenset(
    {
        "future_task",
        "send_message_to_user",
        "astrbot_execute_shell",
        "astrbot_shell_session",
        "astrbot_execute_ipython",
        "astrbot_execute_python",
        "astrbot_file_write_tool",
        "astrbot_file_edit_tool",
    }
)

try:
    from astrbot.core.agent.tool import FunctionTool
except ImportError:  # Legacy hosts without this API have no proven local tool types.
    FunctionTool = ()

try:
    from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool
except ImportError:
    _PermissionGuardedTool = None


def unwrap_known_host_tool(tool: Any) -> tuple[Any, Any, str | None]:
    """Only remove the host's exact permission wrapper, keeping its security metadata."""
    if type(tool) is _PermissionGuardedTool:
        resource = getattr(tool, "resource_ref", None)
        return tool._wrapped, tool._mgr, resource.key if resource is not None else None
    return tool, None, None


def classify_bridge_tool(tool: Any) -> tuple[bool, str]:
    if type(tool) is not _PermissionGuardedTool and hasattr(tool, "_wrapped"):
        return False, "unknown_proxy"
    raw, _, _ = unwrap_known_host_tool(tool)
    if hasattr(raw, "_wrapped") or not isinstance(raw, FunctionTool):
        return False, "unknown_proxy"
    for item in (tool, raw):
        # Also covers legacy host locations and subclasses of blocked tool classes.
        classes = {cls.__name__ for cls in type(item).__mro__}
        if "MCPTool" in classes:
            return False, "external_mcp"
        if "HandoffTool" in classes:
            return False, "handoff_tool"
        if getattr(item, "is_background_task", False):
            return False, "background_task"
        if not getattr(item, "active", True):
            return False, "inactive"
    return True, ""


def tool_map(toolset: Any) -> dict[str, Any]:
    items = getattr(toolset, "tools", toolset)
    if isinstance(items, Mapping):
        items = items.values()
    return {tool.name: tool for tool in (items or ()) if getattr(tool, "name", "")}


def _catalog(host_tools_by_name: Mapping[str, Any], manager: Any) -> dict[str, Any]:
    result = {}
    for module, cls_name in (
        ("message_tools", "GetGroupMessageHistoryTool"),
        ("message_tools", "SendMessageToUserTool"),
        ("cron_tools", "FutureTaskTool"),
        ("knowledge_base_tools", "KnowledgeBaseQueryTool"),
    ):
        try:
            cls = getattr(
                import_module(f"astrbot.core.astr_agent_runtime.tools.{module}"), cls_name
            )
        except (ImportError, AttributeError):
            continue
        tool = cls()
        result[tool.name] = tool
    if manager is not None:
        getter = getattr(manager, "get_full_tool_set", None)
        result.update(tool_map(getter() if getter else getattr(manager, "func_list", ())))
    result.update(host_tools_by_name)
    return result


def tool_source(tool: Any) -> str:
    """Stable identity for policy selections, including AstrBot resource wrappers."""
    try:
        resources = import_module("astrbot.core.resource_settings")
    except ImportError:
        return getattr(tool, "handler_module_path", None) or type(tool).__module__
    ref = resources.tool_ref(tool)
    return ref.source_id or getattr(tool, "handler_module_path", None) or ref.source


def permission_origins(manager: Any) -> dict[str, str]:
    """Detect collisions before the host reduces the catalog to one tool per name."""
    registered = getattr(manager, "get_registered_tools", None)
    legacy = getattr(manager, "func_list", None)
    if callable(registered):
        candidates = [*_catalog({}, None).values(), *registered()]
    elif isinstance(legacy, (list, tuple)):
        candidates = [*_catalog({}, None).values(), *legacy]
    else:
        candidates = _catalog({}, manager).values()
    result: dict[str, str] = {}
    for tool in candidates:
        if classify_bridge_tool(tool)[0]:
            origin = tool_source(tool)
            result[tool.name] = origin if result.get(tool.name, origin) == origin else ""
    return result


def matches_origin(
    name: str, inventory: Mapping[str, str], pins: Mapping[str, str], tool: Any = None
) -> bool:
    """Check the catalog before trusting a session's already de-duplicated tool."""
    origin = inventory.get(name)
    expected = pins.get("bridge_tools:" + name)
    if not origin or (expected is not None and expected != origin):
        return False
    return tool is None or tool_source(tool) == origin


def build_mcp_tool_schemas(
    allowed_tool_names: Collection[str], host_tools_by_name: Mapping[str, Any], manager: Any = None
) -> list[dict[str, Any]]:
    catalog = _catalog(host_tools_by_name, manager)
    return [
        {
            "name": name,
            "description": getattr(tool, "description", None) or "",
            "inputSchema": _object_input_schema(getattr(tool, "parameters", None)),
        }
        for name in sorted(set(allowed_tool_names) & catalog.keys())
        if classify_bridge_tool(tool := catalog[name])[0]
    ]


def _object_input_schema(parameters: Any) -> dict[str, Any]:
    """MCP tool arguments are objects, including tools with no host schema."""
    schema = dict(parameters) if isinstance(parameters, dict) else {}
    schema["type"] = "object"
    if not isinstance(schema.get("properties"), dict):
        schema["properties"] = {}
    return schema


def format_bridge_tools(allowed_tool_names: Collection[str], manager: Any = None) -> str:
    return _format_catalog(_catalog({}, manager), allowed_tool_names)


async def format_chat_bridge_tools(
    private_names: Collection[str],
    group_names: Collection[str],
    manager: Any,
    *,
    bridge_allow_group_chat: bool = False,
) -> str:
    from .bridge_permissions import group_policy_block_reason

    catalog = _catalog({}, manager)
    group_blocks = {}
    for name in sorted(set(group_names) & catalog.keys()):
        tool = catalog[name]
        if classify_bridge_tool(tool)[0]:
            group_blocks[name] = await group_policy_block_reason(tool, manager)
    return (
        f"私聊 (enabled_bridge_tools)\n{_format_catalog(catalog, private_names)}\n"
        "群聊 (enabled_group_bridge_tools, "
        f"bridge_allow_group_chat={str(bridge_allow_group_chat).lower()})\n"
        f"{_format_catalog(catalog, group_names, group_blocks)}"
    )


def _format_catalog(
    catalog: Mapping[str, Any],
    allowed_tool_names: Collection[str],
    group_blocks: Mapping[str, str] | None = None,
) -> str:
    lines = []
    for name in sorted(set(allowed_tool_names) | catalog.keys()):
        if name not in catalog:
            lines.append(f"[MISSING] {name}")
            continue
        tool = catalog[name]
        _, blocked = classify_bridge_tool(tool)
        listed = name in allowed_tool_names
        if group_blocks is not None:
            blocked = blocked or group_blocks.get(name, "")
        tag = "ALLOW" if listed else "DENY"
        if blocked:
            tag = f"BLOCKED: {blocked}"
        source = getattr(tool, "handler_module_path", "") or type(tool).__module__
        risk = " [HIGH-RISK]" if name in _HIGH_RISK_TOOLS else ""
        detail = " [LISTED]" if group_blocks is not None and listed and blocked else ""
        lines.append(f"[{tag}] {name} ({source}){risk}{detail}")
    return "\n".join(lines) or "(none)"
