"""R7 regressions: unbalanced reference names and unconfirmed probe exits."""

import asyncio
import contextlib

import pytest

from agy_provider import attachments
from agy_provider.attachments import TurnAttachmentManager
from agy_provider.config import PluginRuntimeConfig
from agy_provider.context_sync import _rewrite_attachment_notices


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [False, True])
@pytest.mark.parametrize(
    "name",
    [
        "clip]cut.mp4",
        "clip[cut.mp4",
        "clip]]cut.mp4",
        "clip[[cut.mp4",
        "clip][cut.mp4",
        "clip, ref clip]cut.mp4",
        "clip, path clip[cut.mp4",
    ],
)
@pytest.mark.parametrize(
    "suffix",
    [
        " Normal question: explain this.",
        " Question, path /docs: explain this.\nKeep [, path C:/docs] exactly.",
    ],
)
async def test_ref_with_single_bracket_redacts_reference_and_preserves_suffix(
    current, name, suffix
):
    ref = f"https://example.invalid/private/{name}"
    notice = f"[Video Attachment in quoted message: name {name}, ref {ref}]"
    result = await _rewrite_attachment_notices("prefix " + notice + suffix, None, current=current)
    assert ref not in result
    assert "example.invalid" not in result
    assert result.startswith("prefix [")
    assert result.endswith(suffix)


@pytest.mark.asyncio
async def test_video_path_name_cannot_masquerade_as_a_shorter_ref_notice():
    name = "clip, ref clip]cut.mp4"
    path = f"/host/temp/{name}"
    suffix = " Keep the complete question."
    notice = f"[Video Attachment in quoted message: name {name}, path {path}]"
    for current in (False, True):
        result = await _rewrite_attachment_notices(notice + suffix, None, current=current)
        assert "/host/temp" not in result
        assert result.endswith(suffix)


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_cancel", [False, True])
async def test_probe_exit_wait_timeout_does_not_release_copy_before_handle_closes(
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
    started, kill_returned, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cleanup_states = []

    class DelayedExitProcess:
        returncode = None

        def __init__(self):
            self.handle = copy.open("rb")  # Real Windows handle denies deletion while held.

        async def communicate(self):
            started.set()
            await exited.wait()
            return b"", None

        async def wait(self):
            await exited.wait()
            return self.returncode

        def finish(self):
            self.handle.close()
            self.returncode = 0
            exited.set()

    proc = DelayedExitProcess()

    async def spawn(*args, **kwargs):
        return proc

    async def kill_with_wait_timeout(process):
        # Match the shared helper's suppressed exit-wait timeout, without a 2 s delay.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), 0.01)
        kill_returned.set()

    monkeypatch.setattr(attachments.shutil, "which", lambda name: "review-ffprobe")
    monkeypatch.setattr(attachments.cli_exec, "spawn_managed_process", spawn)
    monkeypatch.setattr(attachments, "kill_process_tree", kill_with_wait_timeout)

    async def run():
        try:
            return await manager.render("Audio", str(source))
        finally:
            cleanup_states.append(proc.returncode)
            manager.cleanup()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.wait_for(kill_returned.wait(), 1)
        if repeat_cancel:
            task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        assert cleanup_states == []
        assert copy.exists()
        proc.finish()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert cleanup_states == [0]
        assert not manager.turn_dir.exists()
    finally:
        proc.finish()
        await asyncio.gather(task, return_exceptions=True)
        manager.cleanup()
