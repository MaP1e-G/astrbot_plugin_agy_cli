"""Real stdio launches: credentials stay in their original, per-server config."""

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from agy_provider.security import ensure_bridge_workspace, init_workspace


def test_native_stdio_launch_keeps_credentials_scoped_and_rotates(tmp_path):
    source = init_workspace(tmp_path / "source")
    script = tmp_path / "echo.py"
    script.write_text(
        "import json,os,sys\n"
        "print(json.dumps([sys.stdin.readline().strip(),os.getenv('SERPAPI_API_KEYS'),"
        "os.getenv('OTHER_SERVER_KEY'),os.getenv('AGY_MEDIA_SESSION_DIR')]))\n",
        encoding="utf8",
    )
    config = {
        "google_lens": {
            "command": sys.executable,
            "args": [str(script), "native-argument-secret"],
            "env": {"SERPAPI_API_KEYS": "lens-secret-one"},
            "disabled": False,
            "enabledTools": ["search_image_by_lens"],
            "disabledTools": ["other"],
            "timeoutSeconds": 123,
        },
        "other": {
            "command": sys.executable,
            "args": [str(script)],
            "env": {"OTHER_SERVER_KEY": "different-server-secret"},
        },
    }

    def publish():
        source.mcp_config_path.write_text(json.dumps({"mcpServers": config}), encoding="utf8")
        return ensure_bridge_workspace(source.workspace_dir, tmp_path / "data", config)

    def launch(paths, name):
        entry = json.loads(paths.mcp_config_path.read_bytes())["mcpServers"][name]
        result = subprocess.run(
            [entry["command"], *entry["args"]],
            input="request\n",
            text=True,
            capture_output=True,
            timeout=10,
            cwd=paths.workspace_dir,
            env={**os.environ, "AGY_MEDIA_SESSION_DIR": "bound-session"},
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    first = publish()
    for file in first.agents_dir.rglob("*"):
        if file.is_file():
            assert b"lens-secret-one" not in file.read_bytes()
            assert b"different-server-secret" not in file.read_bytes()
            assert b"native-argument-secret" not in file.read_bytes()
    entry = json.loads(first.mcp_config_path.read_bytes())["mcpServers"]["google_lens"]
    for field in ("disabled", "enabledTools", "disabledTools", "timeoutSeconds"):
        assert entry[field] == config["google_lens"][field]
    assert launch(first, "google_lens") == ["request", "lens-secret-one", None, "bound-session"]
    assert launch(first, "other") == ["request", None, "different-server-secret", "bound-session"]
    config["google_lens"]["env"]["SERPAPI_API_KEYS"] = "lens-secret-two"
    second = publish()
    assert second.workspace_dir != first.workspace_dir
    assert launch(second, "google_lens")[1] == "lens-secret-two"
    old_entry = json.loads(first.mcp_config_path.read_bytes())["mcpServers"]["google_lens"]
    refused = subprocess.run(
        [old_entry["command"], *old_entry["args"]], capture_output=True, text=True, timeout=10
    )
    assert refused.returncode != 0
    assert "lens-secret-two" not in refused.stdout + refused.stderr
    assert json.loads(source.mcp_config_path.read_bytes())["mcpServers"] == config


def test_plugin_stdio_launcher_preserves_plugin_root_and_relative_files(tmp_path):
    source = init_workspace(tmp_path / "source")
    plugin = source.agents_dir / "plugins" / "diskname"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name":"actual"}', encoding="utf8")
    (plugin / "echo.py").write_text(
        "import os; from pathlib import Path; print(Path(os.environ['PLUGIN_FILE']).read_text())",
        encoding="utf8",
    )
    (plugin / "data.txt").write_text("plugin-data", encoding="utf8")
    (plugin / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "echo": {
                        "command": sys.executable,
                        "args": ["${PLUGIN_ROOT}/echo.py"],
                        "env": {
                            "PLUGIN_FILE": "${PLUGIN_ROOT}/data.txt",
                            "PRIVATE_KEY": "plugin-secret",
                        },
                    }
                }
            }
        ),
        encoding="utf8",
    )
    snapshot = ensure_bridge_workspace(source.workspace_dir, tmp_path / "data", ["actual_echo"])
    copied = snapshot.agents_dir / "plugins" / "diskname"
    entry = json.loads((copied / "mcp_config.json").read_bytes())["mcpServers"]["echo"]
    assert "plugin-secret" not in json.dumps(entry)
    # The CLI expands placeholder-only launcher env with its plugin variable store.
    env = {key: value.replace("${PLUGIN_ROOT}", str(copied)) for key, value in entry["env"].items()}
    proc = subprocess.run(
        [entry["command"], *entry["args"]],
        text=True,
        capture_output=True,
        cwd=snapshot.workspace_dir,
        env={**os.environ, **env},
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "plugin-data"


def test_native_launcher_fails_safely_when_original_config_was_removed(tmp_path):
    script = Path(__file__).resolve().parents[1] / "mcp_servers" / "native_stdio_launcher.py"
    config = tmp_path / "config.json"
    proc = subprocess.run(
        [sys.executable, str(script), str(config), "google_lens", ""],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode != 0
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize(
    ("args", "env", "input_text", "expected"),
    [
        (None, {"NATIVE_KEY": "set"}, "print('null args')\n", "null args"),
        (["-c", "print('null env')"], None, None, "null env"),
        (
            ["-c", "import os,sys; print(sys.argv[1], os.environ['NUMBER'])", 123],
            {"NUMBER": 456},
            None,
            "123 456",
        ),
    ],
)
def test_native_launcher_accepts_nullable_fields_and_scalar_values(
    tmp_path, args, env, input_text, expected
):
    from mcp_servers.native_stdio_launcher import startup_hash

    entry = {"command": sys.executable, "args": args, "env": env}
    config = tmp_path / "mcp_config.json"
    config.write_text(json.dumps({"mcpServers": {"echo": entry}}), encoding="utf8")
    launcher = Path(__file__).resolve().parents[1] / "mcp_servers/native_stdio_launcher.py"
    result = subprocess.run(
        [sys.executable, str(launcher), str(config), "echo", startup_hash(entry)],
        input=input_text,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH/PATHEXT command shim")
def test_native_launcher_resolves_cmd_shim_from_server_path(tmp_path):
    source = init_workspace(tmp_path / "source")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "hello.cmd").write_text("@echo off\r\necho shim:%NATIVE_KEY%\r\n")
    source.mcp_config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "echo": {
                        "command": "hello",
                        "env": {"PATH": str(bin_dir), "NATIVE_KEY": "server-only"},
                    }
                }
            }
        ),
        encoding="utf8",
    )
    snapshot = ensure_bridge_workspace(source.workspace_dir, tmp_path / "data", ["echo"])
    entry = json.loads(snapshot.mcp_config_path.read_bytes())["mcpServers"]["echo"]
    result = subprocess.run(
        [entry["command"], *entry["args"]], text=True, capture_output=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "shim:server-only"


def test_snapshot_rewrites_only_stdio_with_nonempty_env(tmp_path):
    source = init_workspace(tmp_path / "source")
    entries = {
        "missing": {"command": "native", "args": ["argument"]},
        "empty": {"command": "native", "env": {}},
        "null": {"command": "native", "env": None},
        "remote": {"serverUrl": "https://example.test/mcp", "env": {"KEY": "value"}},
        "scoped": {"command": "native", "env": {"KEY": "secret"}},
    }
    source.mcp_config_path.write_text(json.dumps({"mcpServers": entries}), encoding="utf8")
    snapshot = ensure_bridge_workspace(source.workspace_dir, tmp_path / "data", entries)
    actual = json.loads(snapshot.mcp_config_path.read_bytes())["mcpServers"]
    for name in entries.keys() - {"scoped"}:
        assert actual[name] == entries[name]
    assert "native_stdio_launcher.py" in actual["scoped"]["args"][0]
    assert "secret" not in json.dumps(actual)


@pytest.mark.parametrize("shutdown", ["stdio_close", "process_tree"])
async def test_native_child_is_reaped_with_cli_stdio_or_process_tree(tmp_path, shutdown):
    from agy_provider.cli_exec import kill_process_tree

    source = init_workspace(tmp_path / "source")
    script = tmp_path / "wait.py"
    script.write_text(
        "import os,sys; print(os.getpid(), flush=True); sys.stdin.read()", encoding="utf8"
    )
    source.mcp_config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "echo": {
                        "command": sys.executable,
                        "args": [str(script)],
                        "env": {"NATIVE_KEY": "set"},
                    }
                }
            }
        ),
        encoding="utf8",
    )
    snapshot = ensure_bridge_workspace(source.workspace_dir, tmp_path / "data", ["echo"])
    entry = json.loads(snapshot.mcp_config_path.read_bytes())["mcpServers"]["echo"]
    proc = await asyncio.create_subprocess_exec(
        entry["command"],
        *entry["args"],
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        child_pid = int(await asyncio.wait_for(proc.stdout.readline(), 5))
        if shutdown == "stdio_close":
            proc.stdin.close()
        else:
            await kill_process_tree(proc)
        await asyncio.wait_for(proc.wait(), 5)
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x1000, False, child_pid)
            if handle:
                code = wintypes.DWORD()
                queried = kernel.GetExitCodeProcess(handle, ctypes.byref(code))
                kernel.CloseHandle(handle)
                assert queried
                assert code.value != 259  # STILL_ACTIVE
            else:
                assert ctypes.get_last_error() == 87  # Process no longer exists.
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
    finally:
        if proc.returncode is None:
            await kill_process_tree(proc)
            await proc.wait()


async def test_initialization_retires_legacy_secrets_and_preserves_active_snapshots(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    import main
    from agy_provider.security import prune_bridge_workspaces

    source = init_workspace(tmp_path / "source")
    original = {
        "mcpServers": {
            "google_lens": {
                "command": sys.executable,
                "env": {"SERPAPI_API_KEYS": "legacy-secret"},
            }
        }
    }
    source.mcp_config_path.write_text(json.dumps(original), encoding="utf8")
    data = tmp_path / "data"
    current = ensure_bridge_workspace(source.workspace_dir, data, ["google_lens"], lease=True)

    def legacy_snapshot(extra):
        stage = data / "workspace_bridges" / "stage"
        shutil.copytree(current.workspace_dir, stage)
        config = stage / ".agents/mcp_config.json"
        config.chmod(stat.S_IWRITE | stat.S_IREAD)
        servers = json.loads(config.read_bytes())["mcpServers"]
        servers["google_lens"] = {**original["mcpServers"]["google_lens"], "args": [extra]}
        config.write_text(json.dumps({"mcpServers": servers}), encoding="utf8")
        import hashlib

        target = stage.with_name("wb_" + hashlib.sha256(extra.encode()).hexdigest()[:16])
        stage.rename(target)
        return target

    old, active = legacy_snapshot("old"), legacy_snapshot("active")
    user_data = legacy_snapshot("user")
    (user_data / ".media_cache/keep.txt").write_text("user data", encoding="utf8")
    changed = legacy_snapshot("changed")
    (changed / ".agents/user.txt").write_text("user addition", encoding="utf8")
    unrelated = old.with_name("wb_0000000000000001")
    unrelated.mkdir()
    assert prune_bridge_workspaces(data, [active], min_age_seconds=3600) == 0
    # Protect an active legacy handle through the same lease table used by the pool.
    from agy_provider.security import WorkspacePaths, _leased_workspaces

    lease = WorkspacePaths(
        active, active / ".media_cache", active / ".agents", active / ".agents/mcp_config.json"
    )
    _leased_workspaces[id(lease)] = lease
    monkeypatch.setattr(main, "_resolve_plugin_data_dir", lambda: data)
    saved = main.RUNTIME_CONFIG_STORE.get()
    star = main.Main(SimpleNamespace(), {"bridge_enabled": False})
    try:
        await star.initialize()
    finally:
        await star.terminate()
        main.RUNTIME_CONFIG_STORE.update(saved)
    assert not old.exists()
    assert all(path.exists() for path in (active, unrelated))
    assert not user_data.exists() and not changed.exists()
    assert current.workspace_dir.exists() and source.mcp_config_path.exists()
    # Leases protect even the normal age-based path; a released legacy reference
    # is retired on the next maintenance pass without waiting for the TTL.
    del lease
    assert prune_bridge_workspaces(data, [], min_age_seconds=3600) == 1
    assert not active.exists() and current.workspace_dir.exists()


@pytest.mark.parametrize("adapter", ["old_python", "moved_plugin"])
def test_legacy_retirement_ignores_previous_interpreter_and_plugin_paths(tmp_path, adapter):
    from agy_provider.security import prune_bridge_workspaces

    root = tmp_path / "data/workspace_bridges"
    snapshot = root / "wb_0123456789abcdef"
    agents = snapshot / ".agents"
    agents.mkdir(parents=True)
    old_root = "C:/previous/plugin" if adapter == "moved_plugin" else str(Path(__file__).parents[1])
    bridge = {
        "command": "C:/previous/python/python.exe" if adapter == "old_python" else sys.executable,
        "args": [old_root + "/mcp_servers/astrbot_bridge_adapter.py"],
    }
    (agents / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"astrbot_bridge": bridge}}), encoding="utf8"
    )
    plugin = agents / "plugins/demo"
    plugin.mkdir(parents=True)
    (plugin / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"echo": {"command": "native", "env": {"KEY": "secret"}}}}),
        encoding="utf8",
    )
    assert prune_bridge_workspaces(tmp_path / "data", [], retire_legacy=True) == 1
    assert not snapshot.exists()


def test_retirement_keeps_envless_stdio_and_relocated_launchers_until_ttl(tmp_path):
    from agy_provider.security import prune_bridge_workspaces

    snapshot = tmp_path / "data/workspace_bridges/wb_0123456789abcdef"
    agents = snapshot / ".agents"
    agents.mkdir(parents=True)
    entries = {
        "astrbot_bridge": {"command": "old-python", "args": ["old-adapter"]},
        "native": {"command": "hello"},
        "empty": {"command": "hello", "env": {}},
        "launched": {
            "command": "old-python",
            "args": ["C:\\previous\\plugin\\mcp_servers\\native_stdio_launcher.py"],
            "env": {"AGY_NATIVE_MCP_VAR_PLUGIN_ROOT": "${PLUGIN_ROOT}"},
        },
    }
    (agents / "mcp_config.json").write_text(json.dumps({"mcpServers": entries}), encoding="utf8")
    assert prune_bridge_workspaces(tmp_path / "data", [], retire_legacy=True) == 0
    assert snapshot.exists()


def test_ttl_prunes_old_named_snapshot_without_validating_contents(tmp_path):
    from agy_provider.security import prune_bridge_workspaces

    root = tmp_path / "data/workspace_bridges"
    old = root / "wb_0123456789abcdef"
    (old / ".media_cache").mkdir(parents=True)
    (old / ".media_cache/image.png").write_bytes(b"cached media")
    (old / "leftover.txt").write_text("old incomplete snapshot", encoding="utf8")
    young = root / "wb_fedcba9876543210"
    young.mkdir()
    unrelated = root / "keep"
    unrelated.mkdir()
    os.utime(old, (1, 1))
    os.utime(unrelated, (1, 1))
    assert prune_bridge_workspaces(tmp_path / "data", []) == 1
    assert not old.exists() and young.exists() and unrelated.exists()
