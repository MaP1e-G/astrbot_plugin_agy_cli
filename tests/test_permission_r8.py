"""Regressions for dashboard, runtime and recovery discrepancies found in R8."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agy_provider import permission_store as ps
from agy_provider.context_sync import build_sync_payload, plan_context_sync, render_prompt_for_agy
from agy_provider.media import ImageBudget, ImageStats
from agy_provider.permissions import PermissionSet
from agy_provider.security import McpDiscoveryRoots
from tests import test_permission_web
from tests.test_permission_turn import install, process
from tests.test_permissions import document

api = test_permission_web.api


def request(doc):
    return json.dumps({"draft": doc, "provider": "p", "group": False, "config": "club"})


@pytest.mark.parametrize("field", ["mcp_servers", "bridge_tools"])
async def test_explicit_origin_change_and_stale_entry(api, monkeypatch, field):
    api.runtime.update(
        {
            "bridge_enabled": True,
            "enabled_bridge_tools": ["weather", "gone"],
            "enabled_mcp_servers": ["weather", "gone"],
        }
    )
    origins = {"mcp_servers": {}, "bridge_tools": {}}
    origins[field].update(weather="first", gone="unavailable")
    monkeypatch.setattr(api, "_inventory", AsyncMock(return_value=origins))
    doc = document({field: ["weather", "gone"]})
    doc["revision"] = 0
    _, saved = await api.handle("save", "owner", json.dumps(doc))
    doc = saved["document"]
    pins = doc["profiles"][0]["sources"]
    del origins[field]["gone"]
    for origin in ("", "replacement"):
        origins[field]["weather"] = origin
        pins[field + ":weather"] = "replacement" if not origin else "spoof"
        assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 400
    del pins[field + ":weather"]
    _, preview = await api.handle("preview", "owner", request(doc))
    assert preview["effective"][field] == []
    pins[field + ":weather"] = "replacement"
    status, preview = await api.handle("preview", "owner", request(doc))
    assert status == 200 and preview["effective"][field] == ["weather"]
    status, saved = await api.handle("save", "owner", json.dumps(doc))
    assert status == 200
    assert saved["document"]["profiles"][0]["sources"] == pins
    doc = saved["document"]
    doc["profiles"].append(
        {
            "id": "copy",
            "name": "Copy",
            "rules": {field: ["weather"]},
            "sources": {field + ":weather": "replacement"},
        }
    )
    assert (await api.handle("preview", "owner", request(doc)))[0] == 200
    assert (await api.handle("save", "owner", json.dumps(doc)))[0] == 200


@pytest.mark.parametrize("mode", ["inherit", "pinned", "unbound"])
async def test_duplicate_native_mcp_preview_and_turn(
    api, tmp_path, fake_process_factory, monkeypatch, mode
):
    factory, spawned = fake_process_factory
    rules = {"mcp_servers": ["one"]} if mode == "pinned" else {"read_url": False}
    provider, store = install(tmp_path, factory(process), rules)
    roots = provider.pool._mcp_discovery_roots
    monkeypatch.setattr(McpDiscoveryRoots, "default", lambda _: roots)
    api.runtime.update({"enabled_mcp_servers": ["one"]})
    api.store = store
    doc = store.state.policies.to_dict()
    if mode == "unbound":
        doc.update(bindings={}, fallback_id=None)
    ws = roots.workspace_dir / ".agents/mcp_config.json"
    ws.parent.mkdir(parents=True, exist_ok=True)
    ws.write_text('{"mcpServers":{"one":{"command":"mock"}}}')
    status, saved = await api.handle("save", "owner", json.dumps(doc))
    assert status == 200
    other = roots.global_config_dir / "mcp_config.json"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(ws.read_bytes())
    try:
        for index, expected in enumerate(([], ["one"], [])):
            if index == 1:
                other.unlink()
            if index == 2:
                ws.unlink()
            status, preview = await api.handle("preview", "owner", request(saved["document"]))
            assert status == 200 and preview["effective"]["mcp_servers"] == expected
            await provider.text_chat(prompt="hello", session_id=str(index))
            cmd = spawned[-1][0]
            settings = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_bytes())
            assert ("mcp(one/*)" in settings["permissions"]["allow"]) == bool(expected)
    finally:
        await provider.terminate()


@pytest.mark.parametrize("damage", ["marker", "invalid", "copies", "all"])
async def test_live_damage_repair_without_restart(api, damage):
    store = api.store
    store.save(PermissionSet())
    stale = store.state.policies.to_dict()
    if damage == "copies":
        store.path.write_bytes(b"bad")
        store.backup(1).unlink()
    elif damage == "invalid":
        store.marker.write_bytes(b"bad")
    else:
        store.marker.unlink()
        if damage == "all":
            store.path.parent.rename(store.path.parent.with_name("lost"))
    assert (await api.handle("save", "owner", json.dumps(stale)))[0] == 409
    assert store.state.status == "blocked"
    _, state = await api.handle("state", "owner")
    assert state["health"] == "blocked" and state["repair_token"]
    repair = {"draft": state["document"], "repair_token": state["repair_token"]}
    assert (await api.handle("save", "owner", json.dumps(repair)))[0] == 200
    assert (await api.handle("save", "owner", json.dumps(stale)))[0] == 409


async def test_live_backup_and_external_writer(api):
    store = api.store
    first = store.save(PermissionSet())
    store.path.unlink()
    _, result = await api.handle("state", "owner")
    assert result["health"] == "backup"
    second = store.save(first)
    store.path.write_bytes(b"damaged")
    third = store.save(second)
    assert store.path.with_suffix(".damaged").read_bytes() == b"damaged"
    external = ps.PermissionStore(api.data_dir)
    fourth = external.save(third)
    with pytest.raises(ps.Conflict):
        store.save(third)
    assert store.state.policies == fourth and store.state.status == "ok"


def test_live_rollback_does_not_reenable_old_permissions(tmp_path):
    store = ps.PermissionStore(tmp_path)
    first = store.save(PermissionSet())
    old = store.marker.read_bytes()
    store.save(first)
    store.marker.write_bytes(old)
    for _ in range(2):
        assert store.refresh().status == "blocked"
    assert store.state.policies.revision == 2


def test_same_revision_replacement_stays_blocked_after_repeated_refresh(tmp_path):
    from agy_provider.permissions import Profile

    store = ps.PermissionStore(tmp_path)
    store.save(
        PermissionSet(profiles=(Profile("id", "Name", (("read_url", False),)),), fallback_id="id")
    )
    other = ps.PermissionStore(tmp_path / "different")
    other.save(PermissionSet())
    store.path.write_bytes(other.path.read_bytes())
    store.marker.write_bytes(other.marker.read_bytes())
    token = store.refresh().repair_token
    assert token and store.refresh().repair_token == token
    assert store.state.status == "blocked"


@pytest.mark.parametrize("limit", [0, 3, None])
async def test_forward_text_only_rewrites_verified_user_images(limit):
    qq = "[附件1] 类型:图片 URL:https://qpic.cn/download?fileid=x"
    plain = "[附件1] 类型:图片 URL:https://example.com/a.png"
    plain += "\n[附件2] 类型:图片 URL:https://[invalid"
    payload = build_sync_payload(
        contexts=[
            {"role": "user", "content": qq + "\n" + qq},
            {"role": "assistant", "content": qq},
            {"role": "user", "content": plain},
        ]
    )
    plan = plan_context_sync(
        payload,
        session_id="s",
        conversation_id="c",
        current_config_sig="sig",
        max_turns_per_session=20,
        warm_session=None,
    )
    stats = ImageStats()
    budget = ImageBudget(limit, stats=stats)
    text = await render_prompt_for_agy(plan, SimpleNamespace(), image_budget=budget)
    assert plain in text and not budget.permission_denied
    assert text.count(qq) == (1 if limit == 0 else 3)
    assert stats.received == stats.history == stats.blocked == int(limit == 0)
