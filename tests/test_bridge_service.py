import asyncio
import time

import pytest
from aiohttp import ClientSession

from agy_provider.bridge_service import ActiveTurnBinding, BridgeService


def binding(who="alice", turn="first"):
    return ActiveTurnBinding(
        turn_id=turn,
        session_id="group",
        principal=("qq", "group", who),
        event=object(),
        run_context=object(),
        host_tools_by_name={"hello": object()},
        deadline=time.monotonic() + 60,
        cancel_event=asyncio.Event(),
        media_cache_dir=None,
        content_safety_response_enabled=False,
    )


@pytest.mark.asyncio
async def test_auth_and_turn_lifetime():
    calls = []

    async def execute(slot, bound, name, arguments, cancelled):
        calls.append(bound.turn_id)
        return {"content": []}

    svc = BridgeService(execute, lambda *_: [])
    assert await svc.start()
    try:
        slot = svc.allocate_process_slot("agy", "group", ("hello",), None)
        async with ClientSession(base_url=svc.url) as client:
            bootstrap = {"bootstrap_token": slot.bootstrap_token}
            response = await client.post("/bridge/handshake", json=bootstrap)
            auth = {"Authorization": "Bearer " + (await response.json())["process_token"]}
            assert (await client.post("/bridge/handshake", json=bootstrap)).status == 401
            req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "future"},
            }
            assert (await client.post("/bridge/mcp", json=req)).status == 401
            assert (
                await client.post("/bridge/mcp", json=req, headers={**auth, "Host": "evil"})
            ).status == 403

            async def rpc(request):
                response = await client.post("/bridge/mcp", headers=auth, json=request)
                return await response.json()

            init_result = (await rpc(req))["result"]
            assert init_result["protocolVersion"] == "2025-11-25"
            assert isinstance(init_result.get("instructions"), str) and init_result["instructions"]
            assert svc.bind_turn(slot.slot_id, binding())
            call = {**req, "method": "tools/call", "params": {"name": "hello", "arguments": {}}}
            assert not (await rpc(call))["result"].get("isError")
            assert await svc.close_turn(slot.slot_id, "first")
            assert not svc.bind_turn(slot.slot_id, binding("bob", "second"))
            assert (await rpc(call))["result"]["isError"]
            assert not svc.bind_turn(slot.slot_id, binding())
            assert calls == ["first"]
            await svc.revoke_process_slot(slot.slot_id)
            assert (await client.post("/bridge/mcp", json=req, headers=auth)).status == 401

            idle = svc.allocate_process_slot("agy", "group", ("hello",), None)
            response = await client.post(
                "/bridge/handshake", json={"bootstrap_token": idle.bootstrap_token}
            )
            auth = {"Authorization": "Bearer " + (await response.json())["process_token"]}
            assert svc.bind_turn(idle.slot_id, binding())
            assert await svc.close_turn(idle.slot_id, "first")
            assert (await rpc(call))["result"]["isError"]
            assert idle.tainted and not svc.bind_turn(idle.slot_id, binding(turn="next"))
            assert calls == ["first"]
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_turn_revocation_bootstrap_expiry_and_early_cancel():
    invoked = []
    running = asyncio.Event()

    async def execute(slot, active, name, arguments, cancelled):
        invoked.append(name)
        running.set()
        await asyncio.Event().wait()

    svc = BridgeService(execute, lambda *_: [])
    assert await svc.start()
    try:
        async with ClientSession(base_url=svc.url) as client:
            expired = svc.allocate_process_slot("agy", "group", (), None)
            expired.bootstrap_expires = time.monotonic() - 1
            handshake = await client.post(
                "/bridge/handshake", json={"bootstrap_token": expired.bootstrap_token}
            )
            assert handshake.status == 401
            assert handshake.headers["Cache-Control"] == "no-store"
            assert (await client.get("/bridge/mcp")).status == 405
            assert (await client.post("/unknown")).status == 404
            assert (
                await client.post("/bridge/mcp", data=b"x" * (2 * 1024 * 1024 + 1))
            ).status == 413

            slot = svc.allocate_process_slot("agy", "group", ("hello",), None)
            res = await client.post(
                "/bridge/handshake", json={"bootstrap_token": slot.bootstrap_token}
            )
            headers = {"Authorization": "Bearer " + (await res.json())["process_token"]}

            async def rpc(method, params, rid=None):
                data = {"jsonrpc": "2.0", "method": method, "params": params}
                if rid is not None:
                    data["id"] = rid
                resp = await client.post("/bridge/mcp", json=data, headers=headers)
                return await resp.json() if resp.status != 204 else None

            assert svc.bind_turn(slot.slot_id, binding())
            assert await svc.close_turn(slot.slot_id, "first")
            await rpc("tools/list", {}, 1)
            await rpc("ping", {}, 2)
            assert svc.bind_turn(slot.slot_id, binding(turn="second"))
            # The independent cancellation connection can arrive before its tool call.
            await rpc("notifications/cancelled", {"requestId": "late"})
            late = await asyncio.wait_for(rpc("tools/call", {"name": "hello"}, "late"), 2)
            assert late["result"]["isError"]
            assert invoked == []
            pending = asyncio.create_task(rpc("tools/call", {"name": "hello"}, 4))
            await asyncio.wait_for(running.wait(), 2)
            assert not await svc.close_turn(slot.slot_id, "second")
            assert (await pending)["result"]["isError"]
            assert not svc.bind_turn(slot.slot_id, binding(turn="third"))
            assert invoked == ["hello"]
    finally:
        await svc.stop()
