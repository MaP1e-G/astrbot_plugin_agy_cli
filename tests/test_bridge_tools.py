from types import SimpleNamespace

import pytest

from agy_provider import bridge_tools as tools


class Tool:
    name = "query"
    description = "A query"
    parameters = {"type": "object"}


class Guard(Tool):
    def __init__(self, wrapped):
        self._wrapped = wrapped
        self._mgr = object()
        self.resource_ref = SimpleNamespace(key="plugin:query")


@pytest.fixture(autouse=True)
def host_types(monkeypatch):
    monkeypatch.setattr(tools, "FunctionTool", Tool)
    monkeypatch.setattr(tools, "_PermissionGuardedTool", Guard)


def test_guard_reveals_blocked_inner_tools_but_unknown_proxy_stays_blocked():
    raw = Tool()
    guarded = Guard(raw)
    assert tools.classify_bridge_tool(guarded) == (True, "")
    assert tools.unwrap_known_host_tool(guarded) == (raw, guarded._mgr, "plugin:query")
    raw.is_background_task = True
    assert tools.classify_bridge_tool(guarded) == (False, "background_task")

    class Unknown(Guard):
        pass

    assert tools.classify_bridge_tool(Unknown(raw)) == (False, "unknown_proxy")
    assert tools.classify_bridge_tool(Guard(Unknown(raw))) == (False, "unknown_proxy")


def test_4294_guard_without_resource_ref_keeps_manager():
    raw = Tool()
    guarded = Guard(raw)
    del guarded.resource_ref
    assert tools.classify_bridge_tool(guarded) == (True, "")
    assert tools.unwrap_known_host_tool(guarded) == (raw, guarded._mgr, None)


def test_catalog_prioritizes_active_turn_blocks_over_global_and_lints_missing():
    blocked = Tool()
    blocked.active = False
    manager = SimpleNamespace(get_full_tool_set=lambda: SimpleNamespace(tools=[Tool()]))
    assert tools.build_mcp_tool_schemas(["query"], {"query": blocked}, manager) == []
    assert [s["name"] for s in tools.build_mcp_tool_schemas(["query"], {}, manager)] == ["query"]
    assert "[MISSING] absent" in tools.format_bridge_tools(["absent"], manager)


@pytest.mark.parametrize(
    "parameters", [None, False, [], "invalid", {}, {"type": "array"}, {"properties": None}]
)
def test_schema_catalog_normalizes_missing_or_non_object_parameters(parameters):
    tool = Tool()
    tool.description = None
    tool.parameters = parameters

    schema = tools.build_mcp_tool_schemas(["query"], {"query": tool})[0]

    assert schema["description"] == ""
    assert schema["inputSchema"] == {"type": "object", "properties": {}}


def test_schema_catalog_handles_missing_metadata_and_preserves_object_constraints():
    class Minimal(Tool):
        def __getattribute__(self, name):
            if name in ("description", "parameters"):
                raise AttributeError(name)
            return super().__getattribute__(name)

    schema = tools.build_mcp_tool_schemas(["query"], {"query": Minimal()})[0]
    assert schema["description"] == ""
    assert schema["inputSchema"] == {"type": "object", "properties": {}}

    tool = Tool()
    tool.parameters = {
        "properties": {"query": {"type": "string", "minLength": 1}},
        "required": ["query"],
        "additionalProperties": False,
        "minProperties": 1,
    }
    schema = tools.build_mcp_tool_schemas(["query"], {"query": tool})[0]
    assert schema["inputSchema"] == {"type": "object", **tool.parameters}
    assert "type" not in tool.parameters
