"""Linux process ownership, tree cleanup and snapshot permission regression tests."""

import asyncio
import json
import os
import signal
import stat
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from agy_provider import search_guard
from agy_provider.cli_exec import kill_process_tree, spawn_managed_process
from agy_provider.security import prune_bridge_workspaces
from tests.test_process_lifecycle import (
    _CHAT,
    _WORKER,
    CASES,
    _check_neighbor,
    _exercise,
    _probe,
    _resources_free,
    _until,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux process groups and flock")


@pytest.fixture(autouse=True)
def protect_host(monkeypatch):
    """Reject accidental signals to the test runner's group, even if errors are suppressed."""
    kill, killpg = os.kill, os.killpg
    rejected = []

    def check(group):
        if group <= 1 or group == os.getpgrp():
            rejected.append(group)
            raise AssertionError("attempted to signal the host process group")

    def guarded_group(group, sig):
        check(group)
        return killpg(group, sig)

    def guarded_kill(pid, sig):
        if pid <= 0:
            check(-pid)
        return kill(pid, sig)

    monkeypatch.setattr(os, "killpg", guarded_group)
    monkeypatch.setattr(os, "kill", guarded_kill)
    yield
    assert not rejected, "attempted to signal the host process group"


async def _verify_release(root):
    info = json.loads((root / "ready").read_bytes())
    shared = info["pgid"] == os.getpgrp()
    try:
        await _until(lambda: _resources_free(root), timeout=2)
    except TimeoutError:
        pytest.fail(f"descendant retained loopback port or file lock (shared host group={shared})")
    assert not shared, "worker shared the host process group"


@pytest.mark.parametrize("case", CASES)
async def test_descendant_cleanup(tmp_path, monkeypatch, case):
    async with _probe(tmp_path, monkeypatch, "tree") as args:
        await _exercise(*args, case)
        await _verify_release(args[2])


@pytest.mark.parametrize(
    ("size", "exit_code", "expected"), [(127, 0, b"v" * 127), (128, 0, b""), (12, 1, b"")]
)
async def test_version_probe_fragmented_output(monkeypatch, size, exit_code, expected):
    async def launch(command, flag, **kwargs):
        assert flag == "--version"
        script = (
            "import os,sys,time;os.write(1,b'v'*6);time.sleep(0.04);"
            f"os.write(1,b'v'*{size - 6});sys.exit({exit_code})"
        )
        return await spawn_managed_process(command, "-I", "-c", script, **kwargs)

    monkeypatch.setattr(search_guard, "spawn_managed_process", launch)
    assert await search_guard._linux_version(sys.executable, os.environ.copy()) == expected


def test_version_probe_update_policy_and_advisory_timeout(tmp_path, monkeypatch, caplog):
    binary = tmp_path / "agy"
    binary.write_bytes(b"\x7fELFstub")
    binary.chmod(0o700)
    key = "AGY_CLI_DISABLE_AUTO_UPDATE"
    monkeypatch.delenv(key, raising=False)
    probes = []

    async def probe(command, env):
        assert command == str(binary)
        probes.append(env.get(key))
        if key not in env:
            raise TimeoutError
        return search_guard.LINUX_TESTED_VERSION.encode() + b"\n"

    monkeypatch.setattr(search_guard, "_linux_version", probe)
    for disabled in (True, True, False, False):
        assert search_guard.verified_executable(str(binary), disable_auto_update=disabled) == str(
            binary
        )
    assert probes == ["true", None]
    assert key not in os.environ
    assert len(caplog.records) == 1 and "未知" in caplog.text


async def test_version_probe_timeout_releases_descendants(tmp_path, monkeypatch):
    async def launch(command, flag, **kwargs):
        assert flag == "--version"
        return await spawn_managed_process(
            command, "-I", str(_WORKER), str(tmp_path), "tree", flag, **kwargs
        )

    monkeypatch.setattr(search_guard, "spawn_managed_process", launch)
    try:
        with pytest.raises(TimeoutError):
            await search_guard._linux_version(sys.executable, os.environ.copy(), timeout=1)
        assert (tmp_path / "started").exists()
        await _verify_release(tmp_path)
    finally:
        (tmp_path / "stop").touch()


async def test_neighbor_tree_survives(tmp_path, monkeypatch):
    async with _probe(tmp_path, monkeypatch, "tree") as (pool, procs, root, _):
        await _check_neighbor(pool, procs)
        other = root.with_name("1")
        assert not _resources_free(other), "neighbor lost its worker"
        await _verify_release(root)
        await pool.close_all(shutdown=True)
        await _verify_release(other)


@pytest.mark.parametrize("fallback", [False, True])
async def test_silent_exit_reclaims_group_without_pool_activity(tmp_path, monkeypatch, fallback):
    if fallback:

        def unavailable(*args):
            raise PermissionError("pidfd unavailable")

        monkeypatch.setattr(os, "pidfd_open", unavailable, raising=False)
    async with _probe(tmp_path, monkeypatch, "tree") as (pool, procs, root, _):
        await pool.run_turn(**_CHAT, session_id="silent")
        proc = procs[0]
        (root / "exit").touch()
        await _verify_release(root)
        await _until(lambda: proc.returncode is not None)
        assert await proc.wait() == 0
        with pytest.raises(ChildProcessError):
            os.waitpid(proc.pid, os.WNOHANG)
        # Even a later close or explicit kill may not signal a historical group.
        spy = Mock()
        monkeypatch.setattr(os, "killpg", spy)
        await pool.close_all(shutdown=True)
        await kill_process_tree(proc)
        spy.assert_not_called()


async def test_no_group_signal_without_ownership(monkeypatch):
    group = Mock()
    direct = Mock()
    monkeypatch.setattr(os, "killpg", group)
    monkeypatch.setattr(os, "kill", direct)
    proc = Mock(pid=os.getpid(), returncode=None, wait=AsyncMock(return_value=0))
    await asyncio.wait_for(kill_process_tree(proc), 3)
    proc.kill.assert_called_once()
    group.assert_not_called()
    direct.assert_not_called()


async def test_wait_cancel_and_concurrent_cleanup(monkeypatch):
    proc = await spawn_managed_process(sys.executable, "-I", "-c", "import time;time.sleep(30)")
    send = Mock(wraps=os.killpg)
    monkeypatch.setattr(os, "killpg", send)
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(proc.wait(), 0.01)
        assert proc.returncode is None
        async with asyncio.timeout(3):
            await asyncio.gather(*(kill_process_tree(proc) for _ in range(4)))
        assert proc.returncode < 0
        assert all(call.args[0] == proc.pid for call in send.call_args_list)
        assert 1 <= send.call_count <= 2
    finally:
        proc.kill()
        await proc.wait()


async def test_lost_ownership_never_signals_reaped_pid(monkeypatch):
    # Simulate a host reaper consuming the leader before the event loop callback.
    proc = await spawn_managed_process(sys.executable, "-I", "-c", "pass")
    os.waitpid(proc.pid, 0)
    send = Mock()
    monkeypatch.setattr(os, "killpg", send)
    await asyncio.wait_for(kill_process_tree(proc), 2)
    assert proc.returncode is not None
    send.assert_not_called()


@pytest.mark.parametrize("cancel", [False, True])
async def test_stop_closes_inherited_read_pipes_even_when_cancelled(tmp_path, cancel):
    proc = await spawn_managed_process(
        sys.executable,
        "-I",
        str(_WORKER),
        str(tmp_path),
        "detached",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await _until((tmp_path / "ready").exists)
        pipes = [transport.get_extra_info("pipe") for transport in proc._readers]
        assert len(pipes) == 2 and all(not pipe.closed for pipe in pipes)
        stop = asyncio.create_task(kill_process_tree(proc))
        if cancel:
            await asyncio.sleep(0)
            stop.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stop
        else:
            await asyncio.wait_for(stop, 3)
        await asyncio.sleep(0)
        assert not _resources_free(tmp_path)
        assert all(pipe.closed for pipe in pipes)
    finally:
        (tmp_path / "stop").touch()
        proc.close_pipes()
        proc.kill()
        await asyncio.wait_for(proc.wait(), 3)
        if (tmp_path / "ready").exists():
            await _until(lambda: _resources_free(tmp_path))


async def test_denied_group_signals_still_reap_exited_leader(monkeypatch):
    proc = await spawn_managed_process(sys.executable, "-I", "-c", "pass")
    send = Mock(side_effect=PermissionError())
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "killpg", send)
            assert await asyncio.wait_for(proc.wait(), 1) == 0
        assert [call.args for call in send.call_args_list] == [
            (proc.pid, signal.SIGTERM),
            (proc.pid, signal.SIGKILL),
        ]
        with pytest.raises(ChildProcessError):
            os.waitpid(proc.pid, os.WNOHANG)
    finally:
        proc.kill()
        await asyncio.wait_for(proc.wait(), 2)


async def test_denied_group_signals_bound_cleanup_but_keep_watching_live_child(
    monkeypatch, tmp_path
):
    proc = await spawn_managed_process(sys.executable, "-I", str(_WORKER), str(tmp_path), "single")
    try:
        await _until((tmp_path / "started").exists)
        with monkeypatch.context() as patch:
            send = Mock(side_effect=PermissionError())
            patch.setattr(os, "killpg", send)
            await asyncio.wait_for(kill_process_tree(proc), 3)
            assert send.call_count == 2
            assert proc.returncode is None
        (tmp_path / "exit").touch()
        assert await asyncio.wait_for(proc.wait(), 2) == 0
        with pytest.raises(ChildProcessError):
            os.waitpid(proc.pid, os.WNOHANG)
    finally:
        (tmp_path / "stop").touch()
        await asyncio.wait_for(proc.wait(), 2)


async def test_nonzero_exit_preserves_large_stdout_and_stderr():
    proc = await spawn_managed_process(
        sys.executable,
        "-I",
        "-c",
        "import sys;sys.stdout.write('a'*256000);sys.stderr.write('b'*128000);sys.exit(7)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(5):
        out, err = await proc.communicate()
    assert (out, err) == (b"a" * 256000, b"b" * 128000)
    assert await proc.wait() == proc.returncode == 7


def test_readonly_snapshot_and_protected_neighbor(tmp_path):
    root = tmp_path / "workspace_bridges"
    expired, active = (root / ("wb_" + name * 16) for name in "ab")
    for path in (expired, active):
        path.mkdir(parents=True)
        (path / "settings").write_text("test")
        (path / "settings").chmod(0o400)
    assert prune_bridge_workspaces(tmp_path, [active], min_age_seconds=0) == 1
    assert not expired.exists()
    assert (active / "settings").read_text() == "test"


@pytest.mark.parametrize("mode", [0o500, 0o000])
def test_permission_failure_never_strips_directory_access(tmp_path, mode):
    if os.geteuid() == 0:
        pytest.skip("requires ordinary user permissions")
    snapshot = tmp_path / "workspace_bridges" / ("wb_" + "c" * 16)
    snapshot.mkdir(parents=True)
    external = tmp_path / "outside"
    external.write_text("control")
    external.chmod(0o600)
    (snapshot / "reference").symlink_to(external)
    (snapshot / "file").write_text("test")
    snapshot.chmod(mode)
    try:
        count = prune_bridge_workspaces(tmp_path, [], min_age_seconds=0)
        assert external.read_text() == "control"
        assert stat.S_IMODE(external.stat().st_mode) == 0o600
        assert count == 0
        assert stat.S_IMODE(snapshot.stat().st_mode) == mode
    finally:
        if snapshot.exists():
            snapshot.chmod(0o700)
