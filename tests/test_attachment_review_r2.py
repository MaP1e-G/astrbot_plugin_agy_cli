"""Regressions from the second attachment review."""

import asyncio
import subprocess
import sys
import types

import pytest

from agy_provider.attachments import TurnAttachmentManager
from agy_provider.config import AgyProviderError, PluginRuntimeConfig, RuntimeConfigStore
from agy_provider.context_sync import get_astrbot_attachment_temp_dir
from agy_provider.provider import AgyCliProvider
from agy_provider.security import McpDiscoveryRoots
from tests.conftest import FakeAgyProcess
from tests.test_runner import _success_events


def _provider(tmp_path, factory, timeout=2):
    return AgyCliProvider(
        {"id": "review", "type": "agy_cli_chat_completion", "model": "m", "timeout": timeout},
        {},
        config_store=RuntimeConfigStore(
            PluginRuntimeConfig(executable="agy", workspace_dir=str(tmp_path / "ws"))
        ),
        data_dir=tmp_path / "data",
        process_factory=factory,
        allowed_attachment_dir=tmp_path,
        mcp_discovery_roots=McpDiscoveryRoots(
            tmp_path / "ws", tmp_path / "global", tmp_path / "builtin", tmp_path / "settings.json"
        ),
        graceful_close_timeout=0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["error", "eof"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_provider_failure_exit_redacts_paths(tmp_path, mode, streaming):
    path = tmp_path / "media_sessions/s_1234/turn_abcd/att_1_abcdef12.wav"
    detail = f"read failed for {path.as_posix()}"

    def stdin(proc, _line):
        if mode == "error":
            proc.emit_stdout_event(
                {"event": "result", "result": {"status": "ERROR", "error": detail}}
            )
        else:
            proc.emit_stderr_line(detail)
            proc.finish(1)

    async def factory(*_args, **_kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    try:
        with pytest.raises(AgyProviderError) as failure:
            if streaming:
                async for _ in provider.text_chat_stream(prompt="hello"):
                    pass
            else:
                await provider.text_chat(prompt="hello")
        assert "read failed" in str(failure.value)
        assert "media_sessions" not in str(failure.value)
        assert str(tmp_path).replace("\\", "/") not in str(failure.value)
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_rejected_durations_have_a_probe_limit(tmp_path):
    calls = []

    async def probe(path, _ext):
        calls.append(path)
        return 999

    cfg = PluginRuntimeConfig(max_attachments_per_turn=1).attachment_config()
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=cfg,
        allowed_root=tmp_path,
        duration_probe=probe,
    )
    try:
        for index in range(3):
            path = tmp_path / f"video{index}.webm"
            path.write_bytes(b"\x1a\x45\xdf\xa3")
            assert "read_file" not in await manager.render("Video", str(path))
        assert len(calls) == 1
    finally:
        manager.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["abort", "timeout"])
async def test_probe_uses_turn_budget_and_releases_slot(tmp_path, monkeypatch, mode):
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    calls = []

    async def slow_probe(path):
        calls.append(path)
        entered.set()
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    monkeypatch.setattr("agy_provider.attachments._ffprobe_duration", slow_probe)

    async def factory(*_args, **_kwargs):
        return FakeAgyProcess(scripted_turns=[_success_events("done")])

    provider = _provider(tmp_path, factory, timeout=0.1 if mode == "timeout" else 2)
    sources = []
    for index in range(2):
        path = tmp_path / f"audio{index}.webm"
        path.write_bytes(b"\x1a\x45\xdf\xa3")
        sources.append(str(path))
    abort = asyncio.Event()
    try:
        task = asyncio.create_task(
            provider.text_chat(
                prompt="listen", session_id="session", audio_urls=sources, abort_signal=abort
            )
        )
        await asyncio.wait_for(entered.wait(), 1)
        if mode == "abort":
            abort.set()
        with pytest.raises(AgyProviderError):
            await asyncio.wait_for(task, 1)
        assert cancelled.is_set()
        assert len(calls) == 1
        assert provider.pool._active_requests == 0
        assert not any(lock.locked() for lock in provider.pool._session_locks.values())
        assert (
            await provider.text_chat(prompt="next", session_id="session")
        ).completion_text == "done"
    finally:
        await provider.terminate()


def test_production_temp_helper_rejects_root_junction(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    root = data / "temp"
    root.mkdir()
    module = types.ModuleType("astrbot.core.utils.astrbot_path")
    module.get_astrbot_data_path = lambda: str(data)
    module.get_astrbot_temp_path = lambda: str(root.resolve())
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert get_astrbot_attachment_temp_dir() == root
    root.rmdir()
    target = tmp_path / "outside"
    target.mkdir()
    if sys.platform == "win32":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(root), str(target)], capture_output=True, check=False
        )
        assert result.returncode == 0, result.stderr
    else:
        root.symlink_to(target, target_is_directory=True)
    assert get_astrbot_attachment_temp_dir() is None
