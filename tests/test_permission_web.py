import json
from types import SimpleNamespace as NS

import pytest

from agy_provider.config import RuntimeConfigStore
from agy_provider.permission_store import PermissionStore
from agy_provider.permission_web import PermissionAPI
from tests.test_permissions import document


@pytest.fixture
def api(tmp_path):
    host = NS(
        get_config=lambda: {"dashboard": {"username": "owner"}},
        astrbot_config_mgr=NS(
            get_conf_list=lambda: [
                {"id": "default", "name": "Default"},
                {"id": "club", "name": "Club"},
            ]
        ),
        get_llm_tool_manager=lambda: None,
    )
    providers = [
        NS(
            provider_config={
                "id": "p",
                "key": "SECRET",
                "custom_extra_body": {"enable_url_read": False},
            }
        )
    ]
    return PermissionAPI(
        host, PermissionStore(tmp_path), RuntimeConfigStore(), lambda: providers, tmp_path
    )


class DashboardConfig(dict):
    async def save_config_async(self, patch):
        self.update(patch)


async def test_session_schedule_is_independent_and_revision_checked(api):
    from agy_provider.scheduling import ScheduleStore

    api.runtime.schedule = ScheduleStore(api.data_dir)
    assert (await api.handle("schedule", "guest"))[0] == 403
    code, state = await api.handle("schedule", "owner")
    assert code == 200 and not state["default"]["enabled"]
    state["overrides"]["club"] = dict(state["default"], enabled=True, wait_ms=1500)

    async def save(body):
        return await api.handle("schedule-save", "owner", json.dumps(body).encode())

    for value in (True, 40, -100, 11000, 1500.5):
        assert (await save(dict(state, default=dict(state["default"], wait_ms=value))))[0] == 400
    assert (await save(dict(state, overrides={"missing": state["default"]})))[0] == 400
    code, updated = await save(state)
    assert code == 200 and updated["revision"] == 1
    assert (await save(state))[0] == 409
    assert api.store.state.policies.revision == 0
    assert api.runtime.generation == 0
    assert ScheduleStore(api.data_dir).state.overrides["club"].wait_ms == 1500
    updated["overrides"] = {}
    assert (await save(updated))[0] == 200
    assert not ScheduleStore(api.data_dir).state.overrides


async def test_process_settings(api):
    config = DashboardConfig(pool_and_reliability={"max_turns_per_session": 55}, secret="SECRET")
    api.plugin_config = config
    assert (await api.handle("processes", "guest"))[0] == 403
    code, data = await api.handle("processes", "owner")
    assert code == 200 and "SECRET" not in json.dumps(data)
    data.pop("counts")
    values = data["settings"]
    values.update(prewarm_enabled=True, prewarm_startup=["group|club|p"], prewarm_capacity=1)

    async def post(**changes):
        payload = {**data, "settings": {**values, **changes}}
        return (await api.handle("process-save", "owner", json.dumps(payload).encode()))[0]

    assert await post(executable="other") == 400
    assert await post(prewarm_excluded=["p"]) == 400
    assert await post(prewarm_capacity=True) == 400
    assert await post(prewarm_startup=["group|unknown|p"]) == 400
    assert await post(prewarm_startup=["group||p", "private||p"]) == 400
    assert await post() == 200
    assert config["pool_and_reliability"]["max_turns_per_session"] == 55
    assert api.runtime.get().prewarm_startup == ("group|club|p",)
    assert await post() == 409


async def test_process_save_failure_keeps_runtime(api):
    class Fail(DashboardConfig):
        async def save_config_async(self, patch):
            self.update(patch)
            raise OSError

    api.plugin_config = Fail(pool_and_reliability={"idle_ttl_seconds": 7200})
    _, data = await api.handle("processes", "owner")
    data.pop("counts")
    data["settings"]["idle_ttl_seconds"] = 0
    assert (await api.handle("process-save", "owner", json.dumps(data).encode()))[0] == 503
    assert api.runtime.get().idle_ttl_seconds == 7200
    assert api.plugin_config["pool_and_reliability"]["idle_ttl_seconds"] == 7200


async def test_dashboard(api):
    for who in [None, "guest", "api_key:1"]:
        assert (await api.handle("state", who))[0] == 403
    doc = document({"enable_video_read": False})
    doc["revision"] = 0
    status, catalog = await api.handle("catalog", "owner")
    assert status == 200 and "SECRET" not in json.dumps(catalog)
    status, preview = await api.handle(
        "preview",
        "owner",
        json.dumps({"draft": doc, "provider": "p", "group": True, "config": "club"}),
    )
    assert status == 200 and preview["effective"]["read_url"] is False
    assert preview["effective"]["enable_video_read"] is False
    assert not api.store.path.exists()
    assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 200
    assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 409
    assert (await api.handle("save", "owner", b'{"revision":1,"revision":2}'))[0] == 400
    api.store.close()
    assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 409


@pytest.mark.parametrize("damage", ["missing", "invalid", "copies"])
async def test_only_current_repair_can_replace_damaged_state(api, damage):
    _, initial = await api.handle("state", "owner")
    doc = document({"read_url": False})
    doc["revision"] = 0
    _, saved = await api.handle("save", "owner", json.dumps(doc))
    if damage == "copies":
        api.store.path.write_bytes(b"broken")
        api.store.backup(1).unlink()
        stale = saved["document"]
    else:
        if damage == "missing":
            api.store.marker.unlink()
        else:
            api.store.marker.write_bytes(b"bad")
        stale = initial["document"]
    api.store = PermissionStore(api.data_dir)
    assert api.store.state.status == "blocked"
    assert (await api.handle("save", "owner", json.dumps(stale)))[0] == 409
    _, old = await api.handle("state", "owner")
    api.store = PermissionStore(api.data_dir)
    _, current = await api.handle("state", "owner")

    async def repair(state):
        body = {"draft": state["document"], "repair_token": state["repair_token"]}
        return await api.handle("save", "owner", json.dumps(body))

    assert (await repair(old))[0] == 409
    assert api.store.state.status == "blocked"
    status, fixed = await repair(current)
    assert status == 200 and fixed["health"] == "ok"
    assert (await repair(current))[0] == 409
    api.store = PermissionStore(api.data_dir)
    assert (await api.handle("save", "owner", json.dumps(saved["document"])))[0] == 409
    body = {"draft": fixed["document"], "generation": fixed["generation"]}
    assert (await api.handle("save", "owner", json.dumps(body)))[0] == 200


async def test_no_client_selected_origin(api):
    doc = document({"bridge_tools": ["unknown"]})
    doc["revision"] = 0
    doc["profiles"][0]["sources"] = {"bridge_tools:unknown": "spoof"}
    assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 400
    assert not api.store.path.exists()


async def test_duplicate_sources_are_not_selectable(api, monkeypatch):
    from agy_provider import bridge_tools

    monkeypatch.setattr(bridge_tools, "FunctionTool", NS)
    tools = [NS(name="lookup", handler_module_path=module) for module in ("one", "two")]
    api.host.get_llm_tool_manager = lambda: NS(get_registered_tools=lambda: tools)
    result = await api._inventory()
    assert result["bridge_tools"]["lookup"] == ""
    doc = document({"bridge_tools": ["lookup"]})
    doc["revision"] = 0
    assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 400


async def test_preview_rechecks_saved_source_when_catalog_changes(api, monkeypatch):
    from agy_provider import bridge_tools

    monkeypatch.setattr(bridge_tools, "FunctionTool", NS)
    a, b = [NS(name="lookup", handler_module_path=module) for module in ("one", "two")]
    tools = [a]
    api.host.get_llm_tool_manager = lambda: NS(get_registered_tools=lambda: tools)
    api.runtime.update({"bridge_enabled": True, "enabled_bridge_tools": ["lookup"]})
    doc = document({"bridge_tools": ["lookup"]})
    doc["revision"] = 0
    status, saved = await api.handle("save", "owner", json.dumps(doc))
    assert status == 200
    data = {"draft": saved["document"], "group": False, "config": "club", "provider": "p"}
    for registered, expected in (([a], ["lookup"]), ([a, b], []), ([b], []), ([a], ["lookup"])):
        tools[:] = registered
        status, result = await api.handle("preview", "owner", json.dumps(data))
        assert status == 200 and result["effective"]["bridge_tools"] == expected


async def test_changed_tool_source_requires_explicit_reselection(api, monkeypatch):
    inventory = {"bridge_tools": {"weather": "first"}, "mcp_servers": {}}

    async def discover():
        return inventory

    monkeypatch.setattr(api, "_inventory", discover)
    doc = document({"bridge_tools": ["weather"]})
    doc["revision"] = 0
    doc["profiles"][0]["sources"] = {"bridge_tools:weather": "first"}
    inventory["bridge_tools"]["weather"] = "replacement"
    assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 400
    inventory["bridge_tools"]["weather"] = "first"
    status, result = await api.handle("save", "owner", json.dumps(doc))
    assert status == 200
    inventory["bridge_tools"]["weather"] = "replacement"
    doc = result["document"]
    status, result = await api.handle("save", "owner", json.dumps(doc))
    assert status == 200
    assert result["document"]["profiles"][0]["sources"] == {"bridge_tools:weather": "first"}


async def test_copied_configuration_stays_unbound(api):
    doc = document({"search_web": False})
    doc["revision"] = 0
    doc["bindings"]["unregistered"] = "bound"
    assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 400
    del doc["bindings"]["unregistered"]
    data = {"draft": doc, "group": False, "config": "copy", "provider": "p"}
    status, result = await api.handle("preview", "owner", json.dumps(data))
    assert status == 200 and result["profile"] == "other" and not result["blocked"]
    data["simulate"] = "bound"
    status, result = await api.handle("preview", "owner", json.dumps(data))
    assert status == 200 and result["profile"] == "bound" and result["blocked"]
    assert not api.store.path.exists()


@pytest.mark.parametrize(
    "model",
    ["gemini-4-neon-low", "gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "future-chat"],
)
@pytest.mark.parametrize("linux", [False, True], ids=["windows", "linux"])
async def test_search_preview_never_launches_cli(api, monkeypatch, model, linux):
    from agy_provider import search_guard
    from agy_provider.permissions import template_rules

    monkeypatch.setattr(search_guard, "WINDOWS", not linux)
    monkeypatch.setattr(search_guard, "LINUX", linux)
    monkeypatch.setattr(search_guard, "LINUX_TESTED_VERSION", "test")
    monkeypatch.setattr(
        search_guard, "verified_executable", lambda *a, **kw: pytest.fail("CLI started")
    )
    api.providers()[0].provider_config["model"] = model
    _, state = await api.handle("state", "owner")
    assert "models" not in state["search_support"]
    assert state["search_support"]["tested_version"] == ("test" if linux else "1.5.30")
    doc = document(template_rules("text"))
    doc["revision"] = 0
    request = json.dumps({"draft": doc, "provider": "p", "group": True, "config": "club"})
    status, preview = await api.handle("preview", "owner", request)
    assert status == 200 and not preview["blocked"]
    assert preview["search_status"] == "check_on_start"
    hooks = api.data_dir / "workspace" / ".agents" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_text("{}")
    status, preview = await api.handle("preview", "owner", request)
    assert status == 200 and preview["blocked"]
    assert preview["search_status"] == "local_hooks"
    hooks.unlink()
    original = type(hooks).is_symlink
    monkeypatch.setattr(type(hooks), "is_symlink", lambda p: p == hooks or original(p))
    status, preview = await api.handle("preview", "owner", request)
    assert status == 200 and preview["search_status"] == "local_hooks"


async def test_schedule_refresh_and_confirmed_repair(api):
    from agy_provider.scheduling import ScheduleStore

    store = api.runtime.schedule = ScheduleStore(api.data_dir)

    async def get():
        code, data = await api.handle("schedule", "owner")
        assert code == 200
        return data

    async def save(data):
        return await api.handle("schedule-save", "owner", json.dumps(data).encode())

    old = await get()
    external = {k: old[k] for k in ("default", "overrides", "revision")}
    external = dict(external, default=dict(old["default"], enabled=True))
    store.path.write_text(json.dumps(external))
    fresh = await get()
    assert fresh["default"]["enabled"] and store.state.default.enabled
    assert (await save(old))[0] == 409
    store.path.write_bytes(b"broken")
    damaged = await get()
    assert damaged["damaged"] and not store.state.default.enabled
    assert (await save(damaged))[0] == 409
    assert store.path.read_bytes() == b"broken"
    store.path.write_bytes(b"changed")
    assert (await save(dict(damaged, confirm_repair=True)))[0] == 409
    assert not list(api.data_dir.glob("scheduling.*.bak"))
    code, result = await save(dict(await get(), confirm_repair=True))
    assert code == 200 and not result["damaged"] and result["revision"] == 1
    (backup,) = api.data_dir.glob("scheduling.*.bak")
    assert backup.read_bytes() == b"changed"
    assert result == await get()


@pytest.mark.parametrize("row", ["broken", "bad||p", "group||", "group||p"])
async def test_disabled_standby_allows_removing_legacy_errors(api, row):
    from dataclasses import replace

    api.plugin_config = DashboardConfig()
    api.runtime.update(replace(api.runtime.get(), prewarm_startup=(row,), prewarm_excluded=("p",)))

    async def save(**changes):
        _, state = await api.handle("processes", "owner")
        state.pop("counts")
        state["settings"].update(**changes)
        return await api.handle("process-save", "owner", json.dumps(state).encode())

    assert await save(prewarm_enabled=True) == (400, {"error": "invalid_processes"})
    assert (await save(idle_ttl_seconds=5))[0] == 200
    assert (await save(prewarm_startup=[]))[0] == 200
    assert (await save(prewarm_startup=[row]))[0] == 400
