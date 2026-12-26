"""Portable controls for the Linux lifecycle probes. No live CLI or model."""

import asyncio
import json
import os
import socket
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import pytest

from agy_provider import attachments, cli_exec, provider
from agy_provider.cli_exec import windows_no_window_kwargs
from tests.test_runner import _make_pool

_WORKER = Path(__file__).with_name("lifecycle_worker.py")
_FAKE = "agy-test-lifecycle"
_CHAT = dict(provider_id="p", provider_config={"id": "p"}, prompt="one")


async def _until(predicate, timeout=5):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.025)


def _resources_free(root):
    # The child never accepts connections, so there is no TCP TIME_WAIT.
    info = json.loads((root / "ready").read_bytes())
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", info["port"]))
        except OSError:
            return False
    if sys.platform == "linux":
        import fcntl

        with (root / "held").open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
    return True


@asynccontextmanager
async def _probe(tmp_path, monkeypatch, mode):
    """Keep production spawn options, substituting only a local Python command."""
    root = tmp_path / "CLI 联调"
    root.mkdir()
    real_spawn = cli_exec.spawn_managed_process
    processes = []
    now = [100.0]
    pool, _ = _make_pool(
        tmp_path,
        None,
        runtime_overrides={"executable": _FAKE, "idle_ttl_seconds": 60},
        clock_fn=lambda: now[0],
    )

    async def spawn(command, *args, **kwargs):
        assert command == _FAKE
        child_dir = root / str(len(processes))
        child_dir.mkdir()
        proc = await real_spawn(
            sys.executable, "-I", "-B", str(_WORKER), str(child_dir), mode, *args, **kwargs
        )
        processes.append(proc)
        return proc

    monkeypatch.setattr(cli_exec, "spawn_managed_process", spawn)
    original_which = attachments.shutil.which
    monkeypatch.setattr(
        attachments.shutil,
        "which",
        lambda name, *a, **kw: _FAKE if name == "ffprobe" else original_which(name, *a, **kw),
    )
    try:
        async with asyncio.timeout(16):
            yield pool, processes, root / "0", now
    finally:
        # No PID-based cleanup. A marker and an independent watchdog also cover orphans.
        directories = [p for p in root.iterdir() if p.is_dir()]
        for child_dir in directories:
            (child_dir / "stop").touch()
        await pool.close_all(shutdown=True)
        for proc in processes:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            await asyncio.wait_for(proc.wait(), 3)
        for child_dir in directories:
            if (child_dir / "ready").exists():
                await _until(lambda path=child_dir: _resources_free(path))


async def _cancel_after_ready(coro, root):
    task = asyncio.create_task(coro)
    try:
        await _until(lambda: task.done() or (root / "started").exists())
        if task.done():
            pytest.fail(f"process finished before cancellation: {task.result()!r}")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _exercise(pool, procs, root, now, case):
    if case in ("models", "models_timeout"):
        # Like the provider, inherit the OS runtime environment (e.g. Windows SystemRoot).
        timeout = 3 if case == "models_timeout" else 10
        command = provider._default_models_runner([_FAKE, "models"], os.environ.copy(), timeout)
        if case == "models_timeout":
            with pytest.raises(TimeoutError):
                await command
            assert (root / "started").exists(), "timeout before fake CLI started"
        else:
            await _cancel_after_ready(command, root)
    elif case == "probe":
        await _cancel_after_ready(attachments._ffprobe_duration(root / "test.ogg"), root)
    elif case == "cancel":
        (root.parent / "block").touch()
        await _cancel_after_ready(pool.run_turn(**_CHAT, session_id="a"), root)
    else:
        await pool.run_turn(**_CHAT, session_id="a")
        assert pool.get_status()["warm_count"] == 1
        if case == "shutdown":
            await pool.close_all(shutdown=True)
        elif case == "idle":
            now[0] += 61
            await pool._evict_idle_and_excess(pool._config_store.get())
        elif case == "parent_exit":
            (root / "exit").touch()
            await _until(lambda: procs[0].returncode is not None)
            await pool.close_all(shutdown=True)
        else:
            raise AssertionError(case)
    assert len(procs) == 1
    await _until(lambda: procs[0].returncode is not None)
    assert not pool._warm_pool and not pool._active_handles


CASES = ("idle", "shutdown", "cancel", "parent_exit", "models", "models_timeout", "probe")


@pytest.mark.parametrize("case", CASES)
async def test_direct_child_closed(tmp_path, monkeypatch, case):
    async with _probe(tmp_path, monkeypatch, "single") as args:
        await _exercise(*args, case)


async def _check_neighbor(pool, procs):
    for sid in ("a", "b"):
        await pool.run_turn(**_CHAT, session_id=sid)
    assert len(procs) == 2
    await pool._discard_warm_session(("p", "a"), force=True)
    await _until(lambda: procs[0].returncode is not None)
    history = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "ok"}]
    result = await pool.run_turn(**_CHAT, session_id="b", contexts=history)
    assert result.completion_text == "ok"
    assert len(procs) == 2 and procs[1].returncode is None


async def test_cancel_does_not_replace_neighbor(tmp_path, monkeypatch):
    async with _probe(tmp_path, monkeypatch, "single") as (pool, procs, _, _):
        await _check_neighbor(pool, procs)


async def test_orphan_detector_control(tmp_path):
    """The negative control must still see the worker after its parent exits."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        str(_WORKER),
        str(tmp_path),
        "orphan",
        **windows_no_window_kwargs(),
    )
    try:
        assert await asyncio.wait_for(proc.wait(), 5) == 0
        assert not _resources_free(tmp_path)
    finally:
        (tmp_path / "stop").touch()
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await asyncio.wait_for(proc.wait(), 3)
    await _until(lambda: _resources_free(tmp_path))
