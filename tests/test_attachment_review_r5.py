"""Regressions from the fifth attachment review."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_provider.attachment_sources import bind_attachment_sources, clear_attachment_sources
from agy_provider.attachments import TurnAttachmentManager
from agy_provider.config import PluginRuntimeConfig
from agy_provider.context_sync import _rewrite_attachment_notices
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_legacy_host_omits_conversation_id_but_preserves_request_identity(
    tmp_path, streaming
):
    source = tmp_path / "notes.txt"
    source.write_text("contents")
    extras = [{"type": "text", "text": f"[File Attachment: name notes.txt, path {source}]"}]
    request = SimpleNamespace(
        session_id="session",
        prompt="read",
        extra_user_content_parts=extras,
        conversation=SimpleNamespace(cid="persisted-conversation"),
    )
    bind_attachment_sources(
        SimpleNamespace(
            session_id="session", _agy_attachment_capture=([("File", str(source))], [])
        ),
        request,
    )
    prompts = []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        for item in _success_events("done"):
            proc.emit_stdout_event(item)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    arguments = dict(
        session_id="session",
        extra_user_content_parts=extras,
        contexts=[{"role": "user", "content": [{"type": "text", "text": "read"}, *extras]}],
    )

    async def call(**kwargs):
        if streaming:
            return [r async for r in provider.text_chat_stream(**kwargs)]
        return await provider.text_chat(**kwargs)

    try:
        # Explicit mismatches, including null, must not borrow or revoke this grant.
        for conversation in ("other", None):
            await asyncio.create_task(call(**arguments, conversation_id=conversation))
            assert "read_file" not in prompts[-1]
        await asyncio.create_task(call(**{**arguments, "extra_user_content_parts": [*extras]}))
        assert "read_file" not in prompts[-1]
        # AstrBot 4.24 runner sends neither conversation nor conversation_id.
        await asyncio.create_task(call(**arguments))
        assert "read_file" in prompts[-1]
        assert str(source) not in prompts[-1]
        assert not list((tmp_path / "data").rglob("turn_*"))
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_cancel", [False, True])
@pytest.mark.parametrize("stage", ["inspect", "duration"])
async def test_cancel_copy_reinspection_closes_handle_before_cleanup(
    tmp_path, monkeypatch, repeat_cancel, stage
):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"\x1a\x45\xdf\xa3")
    probe_calls = []

    def duration_probe(path, ext):
        probe_calls.append(path)
        with path.open("rb") as stream:
            return 1.0 if stream.read(65536) else None

    monkeypatch.setattr("agy_provider.attachments._probe_duration", duration_probe)

    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig(max_video_seconds=0).attachment_config(),
        allowed_root=tmp_path,
    )
    assert "read_file" in await manager.render("Video", str(source))
    copy = next(manager.turn_dir.glob("att_*"))
    entered = asyncio.Event()
    closed = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original_open = Path.open
    cleanup_states = []
    opens = 0

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()
            loop.call_soon_threadsafe(closed.set)

        def read(self, count):
            loop.call_soon_threadsafe(entered.set)
            release.wait(2)
            return self.stream.read(count)

    def open_path(path, *args, **kwargs):
        nonlocal opens
        stream = original_open(path, *args, **kwargs)
        if path == copy and args == ("rb",):
            opens += 1
            if opens == (1 if stage == "inspect" else 2):
                return Reader(stream)
        return stream

    monkeypatch.setattr(Path, "open", open_path)

    async def run():
        try:
            return await manager.render("Audio", str(source))
        finally:
            cleanup_states.append(closed.is_set())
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
        assert not cleanup_states
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert closed.is_set()
        assert cleanup_states == [True]
        assert not manager.turn_dir.exists()
        assert len(probe_calls) == (stage == "duration")
    finally:
        release.set()
        await asyncio.wait_for(closed.wait(), 1)
        await asyncio.gather(task, return_exceptions=True)
        manager.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,name", [("File", "notes.txt"), ("Video", "video.mp4"), ("Audio", "")]
)
async def test_closed_notice_preserves_suffix_containing_path_fields(kind, name):
    name_field = f"name {name}, " if name else ""
    notice = f"[{kind} Attachment: {name_field}path /host/temp/{name or 'voice.wav'}]"
    suffix = (
        "\nKeep this explanation, path /docs and question: what does it mean?\n, path C:/docs/end"
    )
    for current in (False, True):
        result = await _rewrite_attachment_notices(
            "prefix " + notice + suffix, None, current=current
        )
        assert result.startswith("prefix [")
        assert "/host/temp" not in result
        assert result.endswith(suffix)
