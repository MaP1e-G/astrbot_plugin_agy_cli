"""Contract tests against a real loopback server and an isolated SQLite database."""

import aiohttp
import pytest

from agy_provider.call_log_store import CallLogStore
from agy_provider.call_log_web import CallLogWebServer
from tests.test_session_events import event

REF = "1" * 32
TIMELINE = f"/api/sessions/{REF}/events"


@pytest.fixture
async def api(tmp_path):
    store = CallLogStore(tmp_path / "test.db")
    store.append_session_event(event(1, kind="warm_hit", reason=None, call_id="first"))
    store.append_session_event(event(2))
    store.append_session_event(event(1, provider_id="old", session_ref="2" * 32))
    store.append_session_event(
        event(3, kind="prewarmed", generation="c" * 32, reason=None, call_id="next")
    )
    web = CallLogWebServer(store=store, port=0, config_getter=dict, providers_getter=list)
    try:
        assert await web.start()
        async with aiohttp.ClientSession(base_url=web.url.rstrip("/")) as client:
            yield client, store
    finally:
        await web.stop()
        store.close()


async def test_index(api):
    client, store = api
    response = await client.get("/api/sessions", params={"limit": 1, "q": "456"})
    assert response.status == 200
    data = await response.json()
    assert data["total"] == 2 and len(data["items"]) == 1
    assert data["items"][0]["latest"]["seq"] == 4
    assert data["items"][0]["session_ref"] == REF
    assert data["filters"]["providers"] == ["agy-chat", "old"]
    data = await (await client.get("/api/sessions?offset=1&limit=300")).json()
    assert data["limit"] == 200 and data["items"][0]["provider_id"] == "old"
    data = await (await client.get("/api/sessions?provider_id=old")).json()
    assert data["total"] == 1 and data["items"][0]["latest"]["seq"] == 3
    assert store.list_sessions(q=REF)["total"] == 1
    for q in ("%", "_", "\\", "' OR 1=1 --"):
        assert store.list_sessions(q=q)["total"] == 0


async def test_keyset_pagination_and_optional_call(api):
    client, store = api
    data = await (await client.get(TIMELINE + "?limit=2")).json()
    assert data["session"]["session_ref"] == REF
    assert [e["seq"] for e in data["items"]] == [4, 2]
    assert data["next_before_seq"] == 2
    assert data["items"][0]["call"] is None
    assert set(data["items"][0]) == {
        "seq",
        "created_at",
        "kind",
        "generation",
        "pid",
        "turns",
        "idle_seconds",
        "reason",
        "warm_reason",
        "standby",
        "call",
    }
    store.append_session_event(event(4))
    store.append({"id": "first", "provider_id": "agy-chat", "session_id": "private"})
    data = await (await client.get(TIMELINE + "?before_seq=2")).json()
    assert [e["seq"] for e in data["items"]] == [1]
    assert data["items"][0]["call"] == {"id": "first", "seq": 1, "status": "success"}
    assert "private" not in str(data)
    assert data["next_before_seq"] is None
    data = await (await client.get(TIMELINE + "?at_seq=3&limit=1")).json()
    assert data["items"][0]["seq"] == 2
    assert (await (await client.get(TIMELINE + "?before_seq=1")).json())["items"] == []


async def test_validation_and_read_only(api):
    client, _ = api
    for query in (
        "at_seq=0",
        "before_seq=-2",
        "at_seq=abc",
        "at_seq=",
        "before_seq=1&at_seq=2",
        "at_seq=1&at_seq=2",
        f"before_seq={2**63}",
    ):
        response = await client.get(TIMELINE + "?" + query)
        assert response.status == 400
        assert await response.json() == {"error": "invalid_cursor"}
    for ref in ("abc", "9" * 32):
        assert (await client.get(f"/api/sessions/{ref}/events")).status == 404
    for path in ("/api/sessions", TIMELINE):
        assert (await client.post(path)).status == 405
        assert (await client.get(path, headers={"Host": "not-local.test"})).status == 403
        head = await client.head(path)
        assert head.status == 200 and head.headers["Cache-Control"] == "no-store"
        assert head.headers["Content-Security-Policy"] == "default-src 'none'"


@pytest.mark.parametrize(
    "change",
    [
        {"session_order": 4},
        {"generation": "a" * 32},
        {"pool_epoch_ref": "9" * 32},
        {"kind": "warm_hit"},
    ],
)
def test_no_false_previous_retirement(tmp_path, change):
    from dataclasses import replace

    store = CallLogStore(tmp_path / "test.db")
    try:
        store.append({"id": "use", "provider_id": "agy-chat", "session_id": "s"})
        store.append_session_event(event(1, pid=101))
        use = event(2, pid=101, generation="c" * 32, kind="cold_start", reason=None, call_id="use")
        store.append_session_event(replace(use, **change))
        store.append_session_event(event(5))
        trace = store.get_call("use")["session_trace"]
        assert trace["event_seq"] == 2 and trace["previous_retirement"] is None
    finally:
        store.close()


async def test_pruning_each_direction_and_retry_anchor(api):
    client, store = api
    store.append({"id": "next", "provider_id": "agy-chat", "session_id": "s"})
    detail = await (await client.get("/api/calls/next")).json()
    trace = detail["item"]["session_trace"]
    assert trace["previous_retirement"]["seq"] == 2 and trace["event_seq"] == 4
    store.update_retention(max_records=1, retention_days=0)
    store.append_session_event(event(4, call_id="next", reason="effort_retry"))
    store.append_session_event(event(5, kind="cold_start", call_id="next", initial_use=False))
    store.prune()
    assert "session_trace" not in store.get_call("next")
    assert store.session_events(REF)["items"][0]["call"]["id"] == "next"
    store.append({"id": "other"})
    store.prune()
    assert store.get_call("next") is None
    assert all(e["call"] is None for e in store.session_events(REF)["items"])


@pytest.mark.parametrize("flags", [{"is_stateless": True}, {"status": "blocked"}])
async def test_ineligible_call_hidden_both_directions(api, flags):
    _, store = api
    store.append({"id": "next", "provider_id": "agy-chat", "session_id": "s", **flags})
    assert "session_trace" not in store.get_call("next")
    assert store.session_events(REF)["items"][0]["call"] is None
