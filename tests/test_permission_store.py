import concurrent.futures
from pathlib import Path

import pytest

from agy_provider import permission_store as ps
from agy_provider.permissions import PermissionSet, decode_profiles
from tests.test_permissions import document


def save(store, **kwargs):
    import json

    data = document({"enable_image_read": False})
    data["revision"] = store.state.policies.revision
    return store.save(decode_profiles(json.dumps(data)), **kwargs)


def test_first_load_backup_clear_and_conflict(tmp_path):
    store = ps.PermissionStore(tmp_path)
    assert store.state.status == "new" and not list(tmp_path.iterdir())
    stale = ps.PermissionStore(tmp_path)
    first = save(store)
    assert first.revision == 1
    with pytest.raises(ps.Conflict):
        save(stale)
    store.path.unlink()
    recovered = ps.PermissionStore(tmp_path)
    assert recovered.state.status == "backup"
    assert recovered.state.policies == first
    recovered.save(PermissionSet(revision=1))
    assert ps.PermissionStore(tmp_path).state.policies == PermissionSet(revision=2)
    recovered.path.write_bytes(b"invalid")
    recovered.backup(2).unlink()
    broken = ps.PermissionStore(tmp_path)
    assert broken.state.status == "blocked"
    assert broken.state.policies.revision == 2
    with pytest.raises(ps.Conflict):
        save(broken)
    save(broken, repair_token=broken.state.repair_token)
    assert ps.PermissionStore(tmp_path).state.status == "ok"


@pytest.mark.parametrize("failure", [1, 2, 3])
def test_commit_interrupted(tmp_path, monkeypatch, failure):
    store = ps.PermissionStore(tmp_path)
    first = save(store)
    original = ps.atomic_write_bytes
    calls = []

    def write(path: Path, data: bytes):
        calls.append(path)
        if len(calls) == failure:
            raise OSError("disk")
        original(path, data)

    monkeypatch.setattr(ps, "atomic_write_bytes", write)
    with pytest.raises(OSError):
        store.save(PermissionSet(revision=1))
    assert store.state.policies == first
    assert ps.PermissionStore(tmp_path).state.policies == first


def test_concurrent_and_stopped(tmp_path):
    store = ps.PermissionStore(tmp_path)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(store.save, PermissionSet()) for _ in range(2)]
    assert sum(isinstance(f.exception(), ps.Conflict) for f in futures) == 1
    store.close()
    with pytest.raises(ps.Conflict):
        save(store)


def test_missing_commit_marker_and_missing_data_directory(tmp_path):
    store = ps.PermissionStore(tmp_path)
    save(store)
    original = store.marker.read_bytes()
    store.marker.unlink()
    assert ps.PermissionStore(tmp_path).state.status == "blocked"
    store.marker.write_bytes(original)
    store.path.parent.rename(tmp_path / "lost")
    assert ps.PermissionStore(tmp_path).state.status == "blocked"


def test_corrupted_stage_does_not_publish_and_retry_recovers(tmp_path, monkeypatch):
    store = ps.PermissionStore(tmp_path)
    old = save(store)
    original = ps.atomic_write_bytes

    def corrupt(path, data):
        original(path, b"bad" if path == store.backup(2) else data)

    with monkeypatch.context() as patch:
        patch.setattr(ps, "atomic_write_bytes", corrupt)
        with pytest.raises(OSError):
            store.save(PermissionSet(revision=1))
    assert store.state.policies == old == ps.PermissionStore(tmp_path).state.policies
    assert store.save(PermissionSet(revision=1)).revision == 2
    assert ps.PermissionStore(tmp_path).state.policies == PermissionSet(revision=2)


def test_first_commit_failure_requires_explicit_repair(tmp_path, monkeypatch):
    store = ps.PermissionStore(tmp_path)
    original = ps.atomic_write_bytes

    def fail_marker(path, data):
        if path == store.marker:
            raise OSError("marker unavailable")
        original(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(ps, "atomic_write_bytes", fail_marker)
        with pytest.raises(OSError):
            save(store)
    assert store.state.policies == PermissionSet()
    after = ps.PermissionStore(tmp_path)
    assert after.state.status == "blocked"
    with pytest.raises(ps.Conflict):
        save(after)
    save(after, repair_token=after.state.repair_token)
    assert ps.PermissionStore(tmp_path).state.status == "ok"


def test_inaccessible_plugin_data_does_not_fall_back_to_blank_directory(monkeypatch):
    from astrbot.api.star import StarTools

    import main

    def inaccessible(_):
        raise PermissionError("data directory unavailable")

    monkeypatch.setattr(StarTools, "get_data_dir", inaccessible)
    with pytest.raises(PermissionError):
        main._resolve_plugin_data_dir()
