import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from agy_provider import permission_source as src


@pytest.mark.parametrize(
    "active,other,expected", [(True, False, "club"), (False, False, None), (True, True, None)]
)
def test_host_scope(monkeypatch, active, other, expected):
    manager = Mock()
    manager.get_conf_info.return_value = {"id": "club"}
    host = NS(astrbot_config_mgr=manager)
    scope = NS(active=active, umo="original", context=NS(plugin_manager=NS(context=host)))
    event = NS(_execution_active=True, unified_msg_origin="wrong" if other else "original")
    monkeypatch.setattr(src, "_host_values", lambda: (scope, event))
    assert src.config_id(host) == expected
    assert src.config_id(NS(astrbot_config_mgr=Mock())) is None


async def test_legacy_binding_does_not_escape_task(monkeypatch):
    monkeypatch.setattr(src, "_host_values", lambda: (None, None))
    manager = Mock()
    manager.get_conf_info.return_value = {"id": "private"}
    host = NS(astrbot_config_mgr=manager)
    src.bind_event(host, NS(unified_msg_origin="umo"))
    try:
        assert src.config_id(host) == "private"

        async def child():
            return src.config_id(host)

        assert await asyncio.create_task(child()) is None
    finally:
        src.clear_event()
    assert src.config_id(host) is None


async def test_concurrent_tool_routes_are_revocable_and_host_specific(monkeypatch):
    monkeypatch.setattr(src, "_host_values", lambda: (None, None))
    host = NS(astrbot_config_mgr=NS(get_conf_info=lambda umo: {"id": umo}))
    barrier = asyncio.Barrier(2)

    async def invoke(umo, cancel_turn):
        event = NS(_execution_active=True, unified_msg_origin=umo)
        turn, rpc = asyncio.Event(), asyncio.Event()
        with src.tool_route(host, event, turn, rpc, time.monotonic() + 5):
            await barrier.wait()
            assert src.config_id(host) == umo
            assert src.config_id(NS(astrbot_config_mgr=host.astrbot_config_mgr)) is None
            event.unified_msg_origin = "changed"
            assert src.config_id(host) is None
            event.unified_msg_origin = umo
            (turn if cancel_turn else rpc).set()
            assert src.config_id(host) is None
        assert src.config_id(host) is None

    await asyncio.gather(invoke("group-a", True), invoke("group-b", False))
