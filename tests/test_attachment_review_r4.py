"""Regressions from the fourth attachment review."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_provider.attachment_sources import (
    acquire_attachment_sources,
    bind_attachment_sources,
    clear_attachment_sources,
)
from agy_provider.attachments import TurnAttachmentManager
from agy_provider.config import AgyProviderError, PluginRuntimeConfig
from agy_provider.context_sync import _rewrite_attachment_notices
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_auxiliary_call_cannot_claim_sources_before_main_request(tmp_path, streaming):
    source = tmp_path / "notes.txt"
    source.write_text("contents")
    extras = [{"type": "text", "text": f"[File Attachment: name notes.txt, path {source}]"}]
    request = SimpleNamespace(
        session_id="session",
        prompt="main",
        conversation=SimpleNamespace(cid="c"),
        extra_user_content_parts=extras,
    )
    event = SimpleNamespace(
        session_id="session", _agy_attachment_capture=([("File", str(source))], [])
    )
    bind_attachment_sources(event, request)
    prompts = []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        for item in _success_events("done"):
            proc.emit_stdout_event(item)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)

    async def call(**kwargs):
        if streaming:
            return [response async for response in provider.text_chat_stream(**kwargs)]
        return await provider.text_chat(**kwargs)

    try:
        await asyncio.create_task(
            call(
                prompt="helper",
                session_id="session",
                conversation_id="c",
                extra_user_content_parts=extras,
            )
        )
        assert "read_file" not in prompts[-1]
        await asyncio.create_task(
            call(
                contexts=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "helper"},
                            *extras,
                        ],
                    }
                ],
                session_id="session",
                conversation_id="c",
                extra_user_content_parts=extras,
            )
        )
        assert "read_file" not in prompts[-1]
        await asyncio.create_task(
            call(
                prompt="main",
                session_id="session",
                conversation_id="other",
                extra_user_content_parts=extras,
            )
        )
        assert "read_file" not in prompts[-1]
        await asyncio.create_task(
            call(
                prompt="main",
                session_id="session",
                conversation_id="c",
                extra_user_content_parts=[*extras],
            )
        )
        assert "read_file" not in prompts[-1]
        await asyncio.create_task(
            call(
                prompt="main",
                session_id="session",
                conversation_id="c",
                extra_user_content_parts=extras,
            )
        )
        assert "read_file" in prompts[-1]
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.parametrize("media,placeholder", [("image_urls", "[图片]"), ("audio_urls", "[音频]")])
def test_source_owner_survives_current_media_placeholders(media, placeholder):
    extras = [{"type": "text", "text": "[File Attachment: name x.txt, path C:/temp/x.txt]"}]
    request = SimpleNamespace(
        session_id="session",
        prompt="  ",
        extra_user_content_parts=extras,
        **{media: ["media-reference"]},
    )
    bind_attachment_sources(
        SimpleNamespace(
            session_id="session", _agy_attachment_capture=([("File", "C:/temp/x.txt")], [])
        ),
        request,
    )
    try:
        for first in (placeholder, extras[0]["text"]):
            assert (
                acquire_attachment_sources(
                    "session",
                    conversation_id=None,
                    prompt=None,
                    contexts=[
                        {"role": "user", "content": [{"type": "text", "text": first}, *extras]}
                    ],
                    extra_user_content_parts=extras,
                )
                is not None
            )
    finally:
        clear_attachment_sources()


@pytest.mark.asyncio
async def test_first_header_read_runs_off_loop_and_loop_remains_responsive(tmp_path, monkeypatch):
    source = tmp_path / "notes.txt"
    source.write_text("contents")
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=tmp_path,
    )
    entered = asyncio.Event()
    release = threading.Event()
    background_reads = []
    loop = asyncio.get_running_loop()
    original_open = Path.open

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def fileno(self):
            return self.stream.fileno()

        def read(self, count):
            background = threading.current_thread() is not threading.main_thread()
            background_reads.append(background)
            loop.call_soon_threadsafe(entered.set)
            if background:
                release.wait(2)
            return self.stream.read(count)

    def open_path(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        return Reader(stream) if path == source and args == ("rb",) else stream

    monkeypatch.setattr(Path, "open", open_path)
    task = asyncio.create_task(manager.render("File", str(source)))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert background_reads[0] is True
        callback = loop.create_future()
        loop.call_soon(callback.set_result, True)
        assert await asyncio.wait_for(callback, 1)
        assert not task.done()
        release.set()
        assert "read_file" in await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        manager.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "meeting, ref [final].txt",
        "meeting, path [final].txt",
        "meeting, ref ]final.txt",
        "meeting, ref [final.txt",
    ],
)
async def test_embedded_notices_scrub_paths_with_brackets_and_delimiters(tmp_path, name):
    source = tmp_path / name
    source.write_text("contents")
    text = f"prefix [File Attachment: name {name}, path {source}] suffix"
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=tmp_path,
    )
    for current in (False, True):
        for sources in ((), (("File", str(source)),)):
            result = await _rewrite_attachment_notices(
                text, manager, current=current, sources=sources
            )
            assert str(source) not in result
            assert str(tmp_path) not in result
            assert "read_file" not in result
            assert not manager.turn_dir.exists()
            assert result.startswith("prefix ")
            if "[final]" in name:
                assert result.endswith(" suffix")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel", "abort", "timeout"])
async def test_slow_first_header_read_releases_request_without_copying(tmp_path, monkeypatch, mode):
    source = tmp_path / "notes.txt"
    source.write_text("contents")
    extras = [{"type": "text", "text": f"[File Attachment: name notes.txt, path {source}]"}]
    bind_attachment_sources(
        SimpleNamespace(
            session_id="session", _agy_attachment_capture=([("File", str(source))], [])
        ),
        SimpleNamespace(session_id="session", prompt="read", extra_user_content_parts=extras),
    )

    async def factory(*args, **kwargs):
        return FakeAgyProcess(scripted_turns=[_success_events("done")])

    provider = _provider(tmp_path, factory, timeout=0.1 if mode == "timeout" else 2)
    entered = asyncio.Event()
    release = threading.Event()
    exited = asyncio.Event()
    abort = asyncio.Event()
    loop = asyncio.get_running_loop()
    original_open = Path.open

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()
            loop.call_soon_threadsafe(exited.set)

        def read(self, count):
            loop.call_soon_threadsafe(entered.set)
            release.wait(2)
            return self.stream.read(count)

    def open_path(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        return Reader(stream) if path == source and args == ("rb",) else stream

    monkeypatch.setattr(Path, "open", open_path)
    task = asyncio.create_task(
        provider.text_chat(
            prompt="read", session_id="session", extra_user_content_parts=extras, abort_signal=abort
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if mode == "cancel":
            task.cancel()
        elif mode == "abort":
            abort.set()
        with pytest.raises(asyncio.CancelledError if mode == "cancel" else AgyProviderError):
            await asyncio.wait_for(asyncio.shield(task), 0.6)
        assert (
            not exited.is_set()
        )  # Request cleanup did not wait for this blocked, read-only worker.
        assert provider.pool._active_requests == 0
        assert not any(lock.locked() for lock in provider.pool._session_locks.values())
        release.set()
        await asyncio.wait_for(exited.wait(), 1)
        assert not list((tmp_path / "data").rglob("turn_*"))
        assert (
            await provider.text_chat(prompt="next", session_id="session")
        ).completion_text == "done"
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
async def test_embedded_multiline_notice_removes_the_entire_path():
    # POSIX names can contain newlines; redaction must not end before the path field.
    name = "meeting, ref ]draft\nfinal.txt"
    path = f"/host/temp/{name}"
    result = await _rewrite_attachment_notices(
        f"prefix [File Attachment: name {name}, path {path}] suffix", None, current=True
    )
    assert "/host/temp" not in result
