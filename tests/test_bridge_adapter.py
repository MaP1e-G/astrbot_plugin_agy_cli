import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from agy_provider.bridge_service import BridgeService
from tests.test_bridge_service import binding


@pytest.mark.asyncio
async def test_adapter_stdio_cancel_during_active_call():
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def execute(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    svc = BridgeService(execute, lambda *_: [{"name": "hello"}])
    assert await svc.start()
    proc = None
    try:
        slot = svc.allocate_process_slot("agy", "group", ("hello",), None)
        assert svc.bind_turn(slot.slot_id, binding())
        script = Path(__file__).resolve().parents[1] / "mcp_servers" / "astrbot_bridge_adapter.py"
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            str(script),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env={
                **os.environ,
                "AGY_BRIDGE_URL": svc.url,
                "AGY_BRIDGE_BOOTSTRAP_TOKEN": slot.bootstrap_token,
            },
        )

        async def send(method, rid=None, **params):
            req = {"jsonrpc": "2.0", "method": method, "params": params}
            if rid is not None:
                req["id"] = rid
            proc.stdin.write(json.dumps(req).encode() + b"\n")
            await proc.stdin.drain()

        async def receive():
            return json.loads(await asyncio.wait_for(proc.stdout.readline(), 5))

        await send("initialize", 1, protocolVersion="2024-11-05")
        assert (await receive())["result"]["protocolVersion"] == "2024-11-05"
        await send("tools/list", 2)
        assert (await receive())["result"]["tools"] == [{"name": "hello"}]
        await send("tools/call", "long", name="hello")
        await asyncio.wait_for(started.wait(), 5)
        await send("notifications/cancelled", requestId="long")
        assert (await receive())["result"]["isError"]
        await asyncio.wait_for(stopped.wait(), 2)
        assert not await svc.close_turn(slot.slot_id, "first")
        proc.stdin.close()
        assert await asyncio.wait_for(proc.wait(), 2) == 0
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()
        await svc.stop()
