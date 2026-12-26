"""Explicit real CLI + local stdio MCP check. No AstrBot or real message platform."""

import asyncio
import json
import os
import sys

import pytest

from agy_provider.security import init_workspace
from tests.test_process_lifecycle import _resources_free, _until
from tests.test_runner import _make_pool

_SERVER = """
import asyncio, fcntl, json, os, secrets, socket, sys, threading, time
from pathlib import Path
from mcp.server.fastmcp import FastMCP

root = Path(sys.argv[1])
def watchdog():
    for _ in range(1800):
        if (root / "stop").exists() or not root.exists():
            break
        time.sleep(.1)
    os._exit(0)

threading.Thread(target=watchdog, daemon=True).start()
held = (root / "held").open("wb")
fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen()
info = dict(pid=os.getpid(), pgid=os.getpgrp(), port=sock.getsockname()[1])
(root / "ready").write_text(json.dumps(info))
mcp = FastMCP("local_probe")

@mcp.tool()
async def sample_value() -> str:
    '''Return a test value.'''
    value = secrets.token_hex(6)
    (root / "called").write_text(value)
    if (root / "hold").exists():
        await asyncio.sleep(60)
    return value

mcp.run(transport="stdio")
"""


@pytest.mark.live_agy
@pytest.mark.skipif(sys.platform != "linux", reason="Linux group and file lock probe")
@pytest.mark.parametrize("case", ["idle", "cancel"])
async def test_real_mcp_lifetime(tmp_path, case):
    server = tmp_path / "probe.py"
    server.write_text(_SERVER, encoding="utf8")
    now = [100.0]
    pool, ws = _make_pool(
        tmp_path,
        None,
        runtime_overrides={
            "executable": "auto",
            "enabled_mcp_servers": ["local_probe"],
            "idle_ttl_seconds": 60,
        },
        clock_fn=lambda: now[0],
    )
    pool._graceful_close_timeout = 2
    cfg = {"command": sys.executable, "args": ["-I", "-B", str(server), str(tmp_path)]}
    init_workspace(ws).mcp_config_path.write_text(
        json.dumps({"mcpServers": {"local_probe": cfg}}), encoding="utf8"
    )
    if case == "cancel":
        (tmp_path / "hold").touch()
    task = asyncio.create_task(
        pool.run_turn(
            provider_id="p",
            provider_config={"id": "p"},
            session_id="probe",
            model=os.getenv("AGY_TEST_MODEL", "gemini-4-hydrogen-low"),
            prompt="Call local_probe sample_value once. Return only its result. No other tools.",
        )
    )
    called = tmp_path / "called"
    try:
        await _until(lambda: called.exists() or task.done(), timeout=90)
        if task.done():
            task.result()
        assert called.exists(), "No verified MCP invocation"
        info = json.loads((tmp_path / "ready").read_bytes())
        (handle,) = pool._active_handles.values()
        assert os.getpgid(handle.proc.pid) == handle.proc.pid != os.getpgrp()
        print(case, "MCP shares CLI group:", info["pgid"] == handle.proc.pid)
        assert not _resources_free(tmp_path)
        if case == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)
        else:
            result = await asyncio.wait_for(task, 60)
            assert called.read_text() in result.completion_text
            assert not _resources_free(tmp_path)
            now[0] += 61
            await pool._evict_idle_and_excess(pool._config_store.get())
        await _until(lambda: _resources_free(tmp_path), timeout=3)
        assert handle.proc.returncode is not None
        if case == "cancel":
            followup = await pool.run_turn(
                provider_id="p",
                provider_config={"id": "p"},
                session_id="probe",
                model=os.getenv("AGY_TEST_MODEL", "gemini-4-hydrogen-low"),
                prompt="Reply with only the digits of 13 times 7. Do not use tools.",
            )
            assert "91" in followup.completion_text
            assert pool._warm_pool["p", "probe"].proc is not handle.proc
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        (tmp_path / "stop").touch()
        await pool.close_all(shutdown=True)
