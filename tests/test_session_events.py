"""Persistence and overload behavior for warm-session events."""

import sqlite3
import time
from dataclasses import replace

from agy_provider.call_log_service import CallLogService
from agy_provider.call_log_store import CallLogStore, SessionEvent
from agy_provider.config import PluginRuntimeConfig


def event(order, **changes):
    return replace(
        SessionEvent(
            created_at=time.time(),
            provider_id="agy-chat",
            session_ref="1" * 32,
            session_tail="***123456",
            generation="a" * 32,
            pool_epoch_ref="b" * 32,
            session_order=order,
            kind="retired",
            reason="idle_timeout",
        ),
        **changes,
    )


def orders(path):
    conn = sqlite3.connect(path)
    try:
        return [r[0] for r in conn.execute("SELECT session_order FROM session_events ORDER BY seq")]
    finally:
        conn.close()


def test_upgrade_and_independent_retention(tmp_path):
    path = tmp_path / "test.db"
    store = CallLogStore(path)
    store.append({"id": "legacy"})
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE session_events")
    conn.close()

    store = CallLogStore(path, max_records=2, retention_days=0, prune_every=1)
    try:
        for i in range(6):
            store.append_session_event(event(i, created_at=float(i)))
        assert orders(path) == [2, 3, 4, 5]
        assert store.list_calls()["total"] == 1
        assert store.get_call("legacy")["id"] == "legacy"
        store.update_retention(max_records=2, retention_days=1)
        assert store.prune(now=86404) == 0
        assert orders(path) == [4, 5]
    finally:
        store.close()


async def test_service_event_only_restart_and_queue_priority(tmp_path):
    svc = CallLogService(queue_maxsize=2)
    cfg = PluginRuntimeConfig(call_log_enabled=True, call_log_port=0)
    path = tmp_path / "logs" / "call_logs.db"
    try:
        await svc.start(cfg, data_dir=tmp_path, providers_getter=list)
        svc.record_session_event(event(1))
        await svc.stop()
        assert orders(path) == [1]
        svc.record_session_event(event(2))
        await svc.start(cfg, data_dir=tmp_path, providers_getter=list)
        assert svc.store.list_calls()["total"] == 0
        svc.enqueue({"id": "first"})
        svc.record_session_event(event(3))
        svc.enqueue({"id": "second"})
        svc.record_session_event(event(4))
        await svc.flush()
        assert svc.dropped_session_events == 2
        assert {c["id"] for c in svc.store.list_calls()["items"]} == {"first", "second"}
        assert orders(path) == [1]
        svc.record_session_event(event(5, created_at=1))
        await svc.start(cfg, data_dir=tmp_path, providers_getter=list)
        assert orders(path) == [1]
    finally:
        await svc.stop()


async def test_failed_event_write_does_not_stop_writer(tmp_path, monkeypatch):
    svc = CallLogService()
    cfg = PluginRuntimeConfig(call_log_enabled=True, call_log_port=0)
    try:
        await svc.start(cfg, data_dir=tmp_path, providers_getter=list)

        def fail(_event):
            raise sqlite3.OperationalError("database locked")

        monkeypatch.setattr(svc.store, "append_session_event", fail)
        svc.record_session_event(event(1))
        svc.enqueue({"id": "survived"})
        await svc.flush()
        assert svc.store.get_call("survived")["id"] == "survived"
    finally:
        await svc.stop()
