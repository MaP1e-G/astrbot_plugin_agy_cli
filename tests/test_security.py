from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest

from agy_provider.config import AgyProviderError
from agy_provider.security import (
    VALID_PERMISSION_ACTIONS,
    McpDiscoveryRoots,
    audit_global_settings,
    build_settings_dict,
    discover_mcp_servers,
    init_workspace,
    validate_clean_workspace,
    write_settings_file,
)


def _extract_action_name(rule: str) -> str:
    match = re.match(r"^([a-z_]+)\(", rule)
    assert match is not None, f"Unexpected rule format: {rule}"
    return match.group(1)


def test_init_workspace_creates_expected_layout_and_preserves_existing_mcp_config(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    paths = init_workspace(ws)

    assert paths.workspace_dir == ws.resolve()
    assert paths.media_cache_dir.is_dir()
    assert paths.agents_dir.is_dir()
    assert paths.mcp_config_path.is_file()
    assert json.loads(paths.mcp_config_path.read_text(encoding="utf-8")) == {"mcpServers": {}}

    # Modify mcp_config.json and re-run init_workspace: must NOT overwrite existing content
    custom = {"mcpServers": {"google_lens": {"command": "python", "args": ["server.py"]}}}
    paths.mcp_config_path.write_text(json.dumps(custom), encoding="utf-8")

    init_workspace(ws)
    assert json.loads(paths.mcp_config_path.read_text(encoding="utf-8")) == custom


def test_validate_clean_workspace_rejects_unexpected_root_entries(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    validate_clean_workspace(ws)

    stray_file = ws / "secret.txt"
    stray_file.write_text("do not leak", encoding="utf-8")
    with pytest.raises(AgyProviderError, match="secret.txt"):
        validate_clean_workspace(ws)

    stray_file.unlink()
    validate_clean_workspace(ws)

    stray_dir = ws / "extra_dir"
    stray_dir.mkdir()
    with pytest.raises(AgyProviderError, match="extra_dir"):
        validate_clean_workspace(ws)


def test_init_workspace_fails_on_preexisting_dirty_workspace(tmp_path: Path) -> None:
    ws = tmp_path / "dirty_ws"
    ws.mkdir()
    (ws / "README.md").write_text("existing project", encoding="utf-8")

    with pytest.raises(AgyProviderError, match="README.md"):
        init_workspace(ws)

    assert not (ws / ".media_cache").exists()
    assert not (ws / ".agents").exists()


def test_discover_mcp_servers_three_sources_and_plugin_manifest_priority(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    global_cfg = tmp_path / "global_cfg"
    global_cfg.mkdir()
    builtin_plugins = tmp_path / "builtin_plugins"
    builtin_plugins.mkdir()

    # Source 1: workspace .agents/mcp_config.json
    (ws / ".agents" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"google_lens": {}, "memewiki": {}}}),
        encoding="utf-8",
    )

    # Source 2: global mcp_config.json
    (global_cfg / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"global_tool": {}}}),
        encoding="utf-8",
    )

    # Source 3a: workspace plugin with BOTH .antigravity-plugin/plugin.json and root plugin.json
    ws_plugin_a = ws / ".agents" / "plugins" / "dir_name_ignored"
    (ws_plugin_a / ".antigravity-plugin").mkdir(parents=True)
    (ws_plugin_a / ".antigravity-plugin" / "plugin.json").write_text(
        json.dumps({"name": "high_prio_name"}),
        encoding="utf-8",
    )
    (ws_plugin_a / "plugin.json").write_text(
        json.dumps({"name": "low_prio_name"}),
        encoding="utf-8",
    )
    (ws_plugin_a / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"tool_a": {}}}),
        encoding="utf-8",
    )

    # Source 3b: global plugin with only root plugin.json
    gl_plugin_b = global_cfg / "plugins" / "dir_b"
    gl_plugin_b.mkdir(parents=True)
    (gl_plugin_b / "plugin.json").write_text(
        json.dumps({"name": "root_manifest_name"}),
        encoding="utf-8",
    )
    (gl_plugin_b / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"tool_b": {}}}),
        encoding="utf-8",
    )

    # Source 3c: builtin plugin with no manifest -> dir basename
    bi_plugin_c = builtin_plugins / "builtin_dir_name"
    bi_plugin_c.mkdir(parents=True)
    (bi_plugin_c / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"tool_c": {}}}),
        encoding="utf-8",
    )

    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=global_cfg,
        builtin_plugins_dir=builtin_plugins,
        global_settings_path=tmp_path / "antigravity-cli" / "settings.json",
    )
    result1 = discover_mcp_servers(roots)

    assert result1.server_ids == frozenset(
        {
            "google_lens",
            "memewiki",
            "global_tool",
            "high_prio_name_tool_a",
            "root_manifest_name_tool_b",
            "builtin_dir_name_tool_c",
        }
    )

    # Any edit in any of the 3 sources refreshes sources_hash
    (global_cfg / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"global_tool": {"args": ["--v2"]}}}),
        encoding="utf-8",
    )
    result2 = discover_mcp_servers(roots)
    assert result2.sources_hash != result1.sources_hash

    # Manifest rename refreshes sources_hash and runtime server ID
    (ws_plugin_a / ".antigravity-plugin" / "plugin.json").write_text(
        json.dumps({"name": "renamed_plugin"}),
        encoding="utf-8",
    )
    result3 = discover_mcp_servers(roots)
    assert result3.sources_hash != result2.sources_hash
    assert "renamed_plugin_tool_a" in result3.server_ids
    assert "high_prio_name_tool_a" not in result3.server_ids


def test_discover_mcp_servers_handles_malformed_json_gracefully(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    global_cfg = tmp_path / "global_cfg"
    global_cfg.mkdir()

    (ws / ".agents" / "mcp_config.json").write_text("{not valid json", encoding="utf-8")
    (global_cfg / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"good_server": {}}}),
        encoding="utf-8",
    )

    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=global_cfg,
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "settings.json",
    )
    with caplog.at_level(logging.WARNING):
        result = discover_mcp_servers(roots)

    assert result.server_ids == frozenset({"good_server"})
    assert result.sources_hash
    assert any("mcp_config.json" in rec.message for rec in caplog.records)


def test_audit_global_settings_warns_on_broad_allow_rules(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings_path = tmp_path / "settings.json"
    assert audit_global_settings(settings_path) == []

    settings_path.write_text(
        json.dumps({"permissions": {"allow": ["mcp(*)", "read_file(*)"]}}),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        warnings = audit_global_settings(settings_path)

    assert len(warnings) == 2
    assert any("mcp(*)" in w for w in warnings)
    assert any("read_file(*)" in w for w in warnings)
    assert len(caplog.records) >= 2


def test_build_settings_dict_outside_temp_and_valid_actions(tmp_path: Path) -> None:
    ws = tmp_path / "isolated_ws"
    temp_dir = tmp_path / "system_temp"
    init_workspace(ws)

    settings = build_settings_dict(
        workspace_dir=ws,
        enable_url_read=True,
        disable_slash_commands=True,
        enabled_mcp_servers=(),
        discovered_mcp_ids=frozenset({"google_lens", "plugin_x_srv"}),
        temp_dir=temp_dir,
    )

    assert settings["agentMode"] == ""
    assert settings["toolPermission"] == "request-review"
    assert settings["allowNonWorkspaceAccess"] is False
    assert settings["disableSlashCommands"] is True
    assert settings["trustedWorkspaces"] == [ws.resolve().as_posix()]

    deny = settings["permissions"]["deny"]
    allow = settings["permissions"]["allow"]

    # Validate ONLY the 6 official agy 1.5.22 action names appear
    for rule in [*deny, *allow]:
        assert _extract_action_name(rule) in VALID_PERMISSION_ACTIONS
        assert "GEMINI.md" not in rule
        assert "AGENTS.md" not in rule

    abs_agents = (ws / ".agents").resolve().as_posix()
    abs_media = (ws / ".media_cache").resolve().as_posix()
    abs_temp = temp_dir.resolve().as_posix()

    assert "command(*)" in deny
    assert "write_file(*)" in deny
    assert "execute_url(*)" in deny
    assert f"read_file({abs_agents})" in deny
    assert f"write_file({abs_agents})" in deny
    assert f"read_file({abs_temp})" in deny
    assert f"write_file({abs_temp})" in deny
    assert "mcp(*)" in deny

    assert f"read_file({abs_media})" in allow
    assert "read_url(*)" in allow
    assert "read_url(*)" not in deny


def test_build_settings_dict_inside_temp_url_disabled_and_mcp_allowlist(tmp_path: Path) -> None:
    temp_dir = tmp_path / "system_temp"
    ws = temp_dir / "nested_ws"
    init_workspace(ws)

    settings = build_settings_dict(
        workspace_dir=ws,
        enable_url_read=False,
        disable_slash_commands=False,
        enabled_mcp_servers=("google_lens", "high_prio_tool_a"),
        discovered_mcp_ids=frozenset({"google_lens", "memewiki", "high_prio_tool_a"}),
        temp_dir=temp_dir,
    )

    deny = settings["permissions"]["deny"]
    allow = settings["permissions"]["allow"]
    abs_temp = temp_dir.resolve().as_posix()

    assert settings["disableSlashCommands"] is False
    # Workspace is inside temp_dir -> must NOT blanket-deny temp_dir (would block .media_cache)
    assert f"read_file({abs_temp})" not in deny
    assert f"write_file({abs_temp})" not in deny

    assert "read_url(*)" in deny
    assert "read_url(*)" not in allow

    assert "mcp(*)" not in deny
    assert "mcp(memewiki/*)" in deny
    assert "mcp(google_lens/*)" in allow
    assert "mcp(high_prio_tool_a/*)" in allow


def test_write_settings_file_atomic_and_rejects_inside_workspace(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    settings = build_settings_dict(workspace_dir=ws, temp_dir=tmp_path / "temp")

    # Inside workspace must be rejected
    with pytest.raises(AgyProviderError, match="outside workspace"):
        write_settings_file(ws / ".agents", ws, settings)
    with pytest.raises(AgyProviderError, match="outside workspace"):
        write_settings_file(ws, ws, settings)

    # Outside workspace writes atomically with deterministic sha256
    settings_dir = tmp_path / "plugin_data" / "settings"
    path1, hash1 = write_settings_file(settings_dir, ws, settings)
    path2, hash2 = write_settings_file(settings_dir, ws, settings)

    assert path1.is_file()
    assert path1 == path2
    assert hash1 == hash2
    assert path1.name == f"settings_{hash1[:16]}.json"
    assert json.loads(path1.read_text(encoding="utf-8")) == settings
    # Ensure no stray temp files left behind
    assert [p.name for p in settings_dir.iterdir()] == [path1.name]


def test_write_settings_file_skips_identical_rewrite_and_handles_replace_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agy_provider.security as sec_mod

    ws = tmp_path / "ws"
    init_workspace(ws)
    settings = build_settings_dict(workspace_dir=ws, temp_dir=tmp_path / "temp")
    settings_dir = tmp_path / "settings"

    writes = 0
    orig_atomic = sec_mod.atomic_write_bytes

    def counting_atomic(target: Path, payload: bytes) -> None:
        nonlocal writes
        writes += 1
        orig_atomic(target, payload)

    monkeypatch.setattr(sec_mod, "atomic_write_bytes", counting_atomic)

    p1, h1 = sec_mod.write_settings_file(settings_dir, ws, settings)
    p2, h2 = sec_mod.write_settings_file(settings_dir, ws, settings)
    assert p1 == p2 and h1 == h2
    assert writes == 1  # second call reused identical content-addressed file without rewriting

    # Simulate concurrent Windows os.replace PermissionError where winner already wrote same bytes
    def racing_atomic(target: Path, payload: bytes) -> None:
        orig_atomic(target, payload)
        raise PermissionError("WinError 5 simulated concurrent replace")

    monkeypatch.setattr(sec_mod, "atomic_write_bytes", racing_atomic)
    p1.unlink()
    p3, h3 = sec_mod.write_settings_file(settings_dir, ws, settings)
    assert p3 == p1 and h3 == h1
    assert p3.is_file()


def test_validate_clean_workspace_rejects_junction_and_build_settings_filters_bad_mcp_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)

    # Simulate Windows NTFS junction (is_symlink() == False, is_junction() == True)
    orig_is_junction = getattr(Path, "is_junction", None)
    media_resolved = (ws / ".media_cache").resolve()

    def fake_is_junction(self: Path) -> bool:
        if self.resolve() == media_resolved:
            return True
        return bool(orig_is_junction(self)) if callable(orig_is_junction) else False

    monkeypatch.setattr(Path, "is_junction", fake_is_junction, raising=False)
    with pytest.raises(AgyProviderError, match="must be a real directory"):
        validate_clean_workspace(ws)

    monkeypatch.undo()
    settings = build_settings_dict(
        workspace_dir=ws,
        enabled_mcp_servers=("memewiki", "google_lens/*", "bad(id)", "*"),
        discovered_mcp_ids=frozenset({"memewiki", "google_lens"}),
        temp_dir=tmp_path / "temp",
    )
    assert "mcp(memewiki/*)" in settings["permissions"]["allow"]
    assert "mcp(google_lens/*)" in settings["permissions"]["deny"]
    assert all("bad(id)" not in r and "/*/*" not in r for r in settings["permissions"]["allow"])


def test_discover_and_audit_accept_utf8_bom_and_empty_optional_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    global_cfg = tmp_path / "global_cfg"
    global_cfg.mkdir()

    # Windows PowerShell/Notepad UTF-8 BOM in workspace mcp_config.json
    (ws / ".agents" / "mcp_config.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"mcpServers": {"bom_server": {}}}).encode("utf-8")
    )
    # 0-byte empty global mcp_config.json (as observed on Windows host)
    (global_cfg / "mcp_config.json").write_bytes(b"")

    settings_path = tmp_path / "settings.json"
    settings_path.write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"permissions": {"allow": ["mcp(*)"]}}).encode("utf-8")
    )

    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=global_cfg,
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=settings_path,
    )
    with caplog.at_level(logging.WARNING):
        result = discover_mcp_servers(roots)

    assert result.server_ids == frozenset({"bom_server"})
    assert not any("Malformed JSON" in rec.message for rec in caplog.records)

    warnings = audit_global_settings(settings_path)
    assert len(warnings) == 1
    assert "mcp(*)" in warnings[0]


def test_prune_settings_files_evicts_stale_and_excess_while_preserving_protected(
    tmp_path: Path,
) -> None:
    import os

    from agy_provider.security import prune_settings_files

    settings_dir = tmp_path / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)

    f_protected_old = settings_dir / "settings_0000000000000001.json"
    f_stale = settings_dir / "settings_0000000000000002.json"
    f_mid = settings_dir / "settings_0000000000000003.json"
    f_newest = settings_dir / "settings_0000000000000004.json"
    f_other = settings_dir / "notes.txt"
    for p in (f_protected_old, f_stale, f_mid, f_newest, f_other):
        p.write_text("{}", encoding="utf-8")

    now = 100_000.0
    os.utime(f_protected_old, (now - 5000.0, now - 5000.0))
    os.utime(f_stale, (now - 5000.0, now - 5000.0))
    os.utime(f_mid, (now - 100.0, now - 100.0))
    os.utime(f_newest, (now - 10.0, now - 10.0))

    removed = prune_settings_files(
        settings_dir,
        protected_paths=(f_protected_old,),
        max_files=2,
        max_age_seconds=3600.0,
        now=now,
    )
    assert removed == 2
    assert f_protected_old.is_file()
    assert not f_stale.exists()
    assert not f_mid.exists()
    assert f_newest.is_file()
    assert f_other.is_file()


def test_discover_mcp_servers_tracks_workspace_server_ids_separately(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    global_cfg = tmp_path / "global_cfg"
    global_cfg.mkdir()

    (ws / ".agents" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"memewiki": {}}}),
        encoding="utf-8",
    )
    ws_plugin = ws / ".agents" / "plugins" / "local_plug"
    ws_plugin.mkdir(parents=True)
    (ws_plugin / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"helper": {}}}),
        encoding="utf-8",
    )
    (global_cfg / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"global_only": {}}}),
        encoding="utf-8",
    )

    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=global_cfg,
        builtin_plugins_dir=tmp_path / "builtin_plugins",
        global_settings_path=tmp_path / "settings.json",
    )
    result = discover_mcp_servers(roots)

    assert result.server_ids == frozenset({"memewiki", "local_plug_helper", "global_only"})
    assert result.workspace_server_ids == frozenset({"memewiki", "local_plug_helper"})


def test_bridge_workspace_snapshot_filter_reuse_and_prune(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agy_provider.security import ensure_bridge_workspace, prune_bridge_workspaces

    ws = init_workspace(tmp_path / "source")
    data = tmp_path / "data"
    original = json.dumps(
        {"mcpServers": {k: {"command": k} for k in ("foo", "bar", "astrbot_bridge")}}
    )
    ws.mcp_config_path.write_text(original, encoding="utf8")
    plugin = ws.agents_dir / "plugins" / "diskname"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name":"actual"}', encoding="utf8")
    (plugin / "mcp_config.json").write_text(
        '{"mcpServers":{"allowed":{},"other":{}}}', encoding="utf8"
    )
    script = plugin / "server.py"
    script.write_bytes(b"one")
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(
            lambda names: ensure_bridge_workspace(ws.workspace_dir, data, names),
            [("foo", "actual_allowed"), ("bar",)],
        )
    assert a.workspace_dir != b.workspace_dir
    assert set(json.loads(a.mcp_config_path.read_bytes())["mcpServers"]) == {
        "foo",
        "astrbot_bridge",
    }
    assert set(json.loads(b.mcp_config_path.read_bytes())["mcpServers"]) == {
        "bar",
        "astrbot_bridge",
    }
    assert ws.mcp_config_path.read_text(encoding="utf8") == original
    copied = a.agents_dir / "plugins" / "diskname"
    assert (copied / script.name).read_bytes() == b"one"
    assert set(json.loads((copied / "mcp_config.json").read_bytes())["mcpServers"]) == {"allowed"}
    assert not (b.agents_dir / "plugins" / "diskname").exists()
    original_read = Path.read_bytes

    def checked_read(path):
        assert path != script, "warm snapshot reread plugin script"
        return original_read(path)

    with monkeypatch.context() as ctx:
        ctx.setattr(Path, "read_bytes", checked_read)
        assert ensure_bridge_workspace(ws.workspace_dir, data, ("actual_allowed", "foo")) == a
    script.write_bytes(b"two!")
    updated = ensure_bridge_workspace(ws.workspace_dir, data, ("foo", "actual_allowed"))
    assert updated.workspace_dir != a.workspace_dir
    assert (copied / script.name).read_bytes() == b"one"
    assert (
        prune_bridge_workspaces(data, (a.workspace_dir, updated.workspace_dir), min_age_seconds=0)
        == 1
    )
    assert a.workspace_dir.exists() and not b.workspace_dir.exists()
