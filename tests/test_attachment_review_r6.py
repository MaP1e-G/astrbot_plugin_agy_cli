"""Regressions for R6: every notice kind and cancellation between probe stages."""

import asyncio
import sys
import threading

import pytest

from agy_provider import attachments
from agy_provider.attachments import TurnAttachmentManager
from agy_provider.config import PluginRuntimeConfig
from agy_provider.context_sync import _rewrite_attachment_notices


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [False, True])
@pytest.mark.parametrize(
    "notice",
    [
        "[File Attachment: name notes.txt, path /host/temp/notes.txt]",
        "[File Attachment in quoted message: name notes.txt, path /host/temp/notes.txt]",
        "[Video Attachment: name clip.mp4, path /host/temp/clip.mp4]",
        "[Video Attachment in quoted message: name clip.mp4, path /host/temp/clip.mp4]",
        "[Audio Attachment: path /host/temp/voice.wav]",
        "[Audio Attachment in quoted message: path /host/temp/voice.wav]",
        "[Video Attachment in quoted message: name clip.mp4, ref https://example.invalid/clip.mp4]",
    ],
)
async def test_all_seven_notice_kinds_preserve_complete_suffix(notice, current):
    suffix = " Question, path /docs: explain this.\nKeep [, path C:/docs] exactly."
    result = await _rewrite_attachment_notices("prefix " + notice + suffix, None, current=current)
    assert result.startswith("prefix [")
    assert result.endswith(suffix)
    assert "/host/temp" not in result
    assert "https://example.invalid" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["meeting, ref draft.mp4", "clip[final].mp4", ", ref clip.mp4"])
async def test_ref_name_delimiters_and_brackets_do_not_consume_following_prose(name):
    ref = f"https://example.invalid/{name}?query=, ref more"
    notice = f"[Video Attachment in quoted message: name {name}, ref {ref}]"
    suffix = " Keep this, path /docs: how do I read it?"
    for current in (False, True):
        result = await _rewrite_attachment_notices(notice + suffix, None, current=current)
        assert result.endswith(suffix)
        assert ref not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_cancel", [False, True])
async def test_cancel_native_copy_probe_closes_handle_without_starting_ffprobe(
    tmp_path, monkeypatch, repeat_cancel
):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"\x1a\x45\xdf\xa3")
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig(max_video_seconds=0).attachment_config(),
        allowed_root=tmp_path,
    )
    assert "read_file" in await manager.render("Video", str(source))
    copy = next(manager.turn_dir.glob("att_*"))
    entered, closed = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    external_probes = []

    def native_probe(path, ext):
        assert path == copy
        with path.open("rb") as stream:
            loop.call_soon_threadsafe(entered.set)
            release.wait(2)
            stream.read(65536)
        loop.call_soon_threadsafe(closed.set)
        return None

    async def ffprobe(path):
        external_probes.append(path)
        await asyncio.sleep(0.15)
        return None

    monkeypatch.setattr(attachments, "_probe_duration", native_probe)
    monkeypatch.setattr(attachments, "_ffprobe_duration", ffprobe)

    async def run():
        try:
            return await manager.render("Audio", str(source))
        finally:
            manager.cleanup()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0.02)
        if repeat_cancel:
            task.cancel()
            await asyncio.sleep(0.02)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert closed.is_set()
        assert not manager.turn_dir.exists()
        assert external_probes == []
    finally:
        release.set()
        await asyncio.wait_for(closed.wait(), 1)
        await asyncio.gather(task, return_exceptions=True)
        manager.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["spawn", "running"])
@pytest.mark.parametrize("repeat_cancel", [False, True])
async def test_cancel_running_ffprobe_terminates_and_waits_for_process(
    tmp_path, monkeypatch, phase, repeat_cancel
):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"\x1a\x45\xdf\xa3")
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig(max_video_seconds=0).attachment_config(),
        allowed_root=tmp_path,
    )
    assert "read_file" in await manager.render("Video", str(source))
    started = asyncio.Event()
    communicating = asyncio.Event()
    release_spawn = asyncio.Event()
    closing = asyncio.Event()
    release_close = asyncio.Event()
    processes = []
    original_spawn = attachments.cli_exec.spawn_managed_process
    original_kill = attachments.kill_process_tree
    monkeypatch.setattr(attachments.shutil, "which", lambda name: "review-ffprobe")

    async def spawn(command, *args, **kwargs):
        if command != "review-ffprobe":
            return await original_spawn(command, *args, **kwargs)
        proc = await original_spawn(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
        processes.append(proc)
        started.set()
        if phase == "spawn":
            await release_spawn.wait()
        communicate = proc.communicate

        async def communicate_probe():
            communicating.set()
            return await communicate()

        proc.communicate = communicate_probe
        return proc

    async def kill(proc):
        closing.set()
        await release_close.wait()
        await original_kill(proc)

    monkeypatch.setattr(attachments.cli_exec, "spawn_managed_process", spawn)
    monkeypatch.setattr(attachments, "kill_process_tree", kill)

    async def run():
        try:
            return await manager.render("Audio", str(source))
        finally:
            manager.cleanup()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for((started if phase == "spawn" else communicating).wait(), 2)
        task.cancel()
        release_spawn.set()
        await asyncio.wait_for(closing.wait(), 1)
        if repeat_cancel:
            task.cancel()
            await asyncio.sleep(0.02)
        assert not task.done()
        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert processes[0].returncode is not None
        assert not manager.turn_dir.exists()
    finally:
        release_spawn.set()
        release_close.set()
        if not task.done():
            task.cancel()
        for proc in processes:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        await asyncio.gather(task, return_exceptions=True)
        manager.cleanup()
