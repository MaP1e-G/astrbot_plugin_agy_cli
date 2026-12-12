"""R13: image pruning must preserve attachments leased by another active turn."""

import asyncio
import json
import os
import time
import wave

import pytest
from PIL import Image

from agy_provider.media import MediaCacheManager
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events


@pytest.mark.asyncio
async def test_cache_created_before_a_turn_still_honors_its_later_lease(tmp_path):
    """A worker may begin pruning after another turn registered its directory."""
    import agy_provider.media as media

    leases = media.ActiveAttachmentLeases()
    cache = MediaCacheManager(tmp_path / "s_image", prune_root=tmp_path, attachment_leases=leases)
    turn = tmp_path / "s_audio" / "turn_later"
    leases.acquire(turn)
    turn.mkdir(parents=True)
    audio = turn / "att_1_0123456789abcdef.wav"
    audio.write_bytes(b"leased")
    os.utime(turn, (0, 0))
    await asyncio.to_thread(cache.prune)
    assert audio.read_bytes() == b"leased"
    leases.release(turn)
    await asyncio.to_thread(cache.prune)
    assert not turn.exists()


def test_orphan_pruning_respects_other_protected_sessions(tmp_path):
    active = tmp_path / "s_active" / "turn_live"
    orphan = tmp_path / "s_orphan" / "turn_old"
    for directory in (active, orphan):
        directory.mkdir(parents=True)
        (directory / "att_1_0123456789abcdef.txt").write_text("contents")
        os.utime(directory, (0, 0))
    cache = MediaCacheManager(
        tmp_path / "s_current",
        max_files=1,
        max_bytes_mb=1,
        prune_root=tmp_path,
        protected_session_dirs=(active.parent,),
    )
    cache.prune()
    assert (active / "att_1_0123456789abcdef.txt").read_text() == "contents"
    assert not orphan.exists()


@pytest.mark.asyncio
async def test_concurrent_image_ingest_cannot_delete_waiting_turn_attachment(tmp_path):
    source = tmp_path / "voice.wav"
    with wave.open(str(source), "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        writer.writeframes(bytes(160))
    image = tmp_path / "image.png"
    Image.new("RGB", (2, 2)).save(image)
    waiting = asyncio.Event()
    processes = []
    staged = []

    def stdin(proc, line):
        text = json.loads(line)["message"]["content"]
        if "att_" in text:
            staged.extend((tmp_path / "data").rglob("att_*"))
            waiting.set()
        else:
            for event in _success_events("image done"):
                proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        proc = FakeAgyProcess(on_stdin_line=stdin)
        processes.append(proc)
        return proc

    provider = _provider(tmp_path, factory, timeout=10)
    first = asyncio.create_task(
        provider.text_chat(prompt="listen", session_id="A", audio_urls=[str(source)])
    )
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert len(staged) == 1
        expected = staged[0].read_bytes()
        old = time.time() - 4000
        os.utime(staged[0].parent, (old, old))
        orphan = staged[0].parent.parent.parent / "s_orphan" / "turn_orphan"
        orphan.mkdir(parents=True)
        (orphan / "att_old.txt").write_text("orphan")
        os.utime(orphan, (old, old))

        reply = await provider.text_chat(prompt="look", session_id="B", image_urls=[str(image)])
        assert reply.completion_text == "image done"
        assert not orphan.exists(), "image ingestion must actually trigger orphan pruning"
        assert staged[0].read_bytes() == expected
        assert not first.done()
        for event in _success_events("audio done"):
            processes[0].emit_stdout_event(event)
        assert (await first).completion_text == "audio done"
        assert not staged[0].exists()
        assert not list((tmp_path / "data").rglob("turn_*"))
    finally:
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await provider.terminate()
