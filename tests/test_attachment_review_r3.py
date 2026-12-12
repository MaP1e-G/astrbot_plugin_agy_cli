"""Regressions from the third attachment review."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_provider.attachment_sources import bind_attachment_sources, clear_attachment_sources
from agy_provider.attachments import TurnAttachmentManager
from agy_provider.config import AgyProviderError, PluginRuntimeConfig
from agy_provider.context_sync import _rewrite_attachment_notices
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["meeting, ref draft.txt", "meeting, path draft.txt", "meeting, path a, ref b.txt"]
)
async def test_delimiter_words_in_filename_use_bound_tail(tmp_path, name):
    source = tmp_path / name
    source.write_text("contents")
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=tmp_path,
    )
    try:
        result = await _rewrite_attachment_notices(
            f"[File Attachment: name {name}, path {source}]",
            manager,
            current=True,
            sources=(("File", str(source)),),
        )
        assert "read_file" in result
        assert name in result
        assert len(list(manager.turn_dir.glob("att_*"))) == 1
    finally:
        manager.cleanup()


@pytest.mark.asyncio
async def test_fallback_reuses_sources_but_other_requests_cannot(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("contents")
    event = SimpleNamespace(
        session_id="session", _agy_attachment_capture=([("File", str(source))], [])
    )
    requests = []

    def failed(proc, line):
        requests.append(json.loads(line)["message"]["content"])
        proc.emit_stdout_event(
            {"event": "result", "result": {"status": "ERROR", "error": "candidate failed"}}
        )

    def succeeded(proc, line):
        requests.append(json.loads(line)["message"]["content"])
        for item in _success_events("done"):
            proc.emit_stdout_event(item)

    async def first_factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=failed)

    async def fallback_factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=succeeded)

    primary = _provider(tmp_path / "primary", first_factory)
    fallback = _provider(tmp_path / "fallback", fallback_factory)
    primary.pool._allowed_attachment_dir = tmp_path
    fallback.pool._allowed_attachment_dir = tmp_path
    arguments = dict(
        session_id="session",
        extra_user_content_parts=[
            {"type": "text", "text": f"[File Attachment: name notes.txt, path {source}]"}
        ],
        contexts=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"[File Attachment: name notes.txt, path {source}]"}
                ],
            }
        ],
    )
    bind_attachment_sources(event, SimpleNamespace(**arguments, prompt=""))
    try:
        with pytest.raises(AgyProviderError):
            await asyncio.create_task(primary.text_chat(**arguments))
        other = {**arguments, "prompt": "different request"}
        await asyncio.create_task(fallback.text_chat(**other))
        assert "read_file" not in requests[-1]
        await asyncio.create_task(
            fallback.text_chat(**arguments, conversation_id="other-conversation")
        )
        assert "read_file" not in requests[-1]
        assert (
            await asyncio.create_task(fallback.text_chat(**arguments))
        ).completion_text == "done"
        assert "read_file" in requests[0] and "read_file" in requests[-1]
        await asyncio.create_task(fallback.text_chat(**arguments))
        assert "read_file" not in requests[-1]
        assert not list(tmp_path.rglob("turn_*"))
    finally:
        clear_attachment_sources()
        await primary.terminate()
        await fallback.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel", "abort", "timeout"])
async def test_cancel_copy_stops_between_blocks_before_publication(tmp_path, monkeypatch, mode):
    source = tmp_path / "notes.txt"
    source.write_bytes(b"x" * (65536 * 8))

    async def factory(*args, **kwargs):
        return FakeAgyProcess(scripted_turns=[_success_events("done")])

    provider = _provider(tmp_path, factory, timeout=0.1 if mode == "timeout" else 2)
    event = SimpleNamespace(
        session_id="session", _agy_attachment_capture=([("File", str(source))], [])
    )
    extra_parts = [{"type": "text", "text": f"[File Attachment: name notes.txt, path {source}]"}]
    bind_attachment_sources(
        event,
        SimpleNamespace(session_id="session", prompt="", extra_user_content_parts=extra_parts),
    )
    abort = asyncio.Event()
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    reads = []
    original_open = Path.open
    source_opens = 0

    class SlowReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def fileno(self):
            return self.stream.fileno()

        def read(self, count):
            loop.call_soon_threadsafe(started.set)
            release.wait(2)
            block = self.stream.read(count)
            reads.append(len(block))
            return block

    def open_path(path, *args, **kwargs):
        nonlocal source_opens
        stream = original_open(path, *args, **kwargs)
        if (
            path == source
            and args == ("rb",)
            and threading.current_thread() is not threading.main_thread()
        ):
            source_opens += 1
            if source_opens == 2:  # First open is the preflight header, second is the copy.
                return SlowReader(stream)
        return stream

    monkeypatch.setattr(Path, "open", open_path)
    task = asyncio.create_task(
        provider.text_chat(
            session_id="session",
            extra_user_content_parts=extra_parts,
            abort_signal=abort,
            contexts=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"[File Attachment: name notes.txt, path {source}]",
                        }
                    ],
                }
            ],
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        if mode == "cancel":
            task.cancel()
        elif mode == "abort":
            abort.set()
        await asyncio.sleep(0.15 if mode == "timeout" else 0.02)
        release.set()
        with pytest.raises(asyncio.CancelledError if mode == "cancel" else AgyProviderError):
            await asyncio.wait_for(task, 1)
        assert sum(reads) <= 65536
        assert not list((tmp_path / "data").rglob("*.tmp"))
        assert not list((tmp_path / "data").rglob("att_*"))
        assert provider.pool._active_requests == 0
        assert not any(lock.locked() for lock in provider.pool._session_locks.values())
        assert (
            await provider.text_chat(prompt="next", session_id="session")
        ).completion_text == "done"
    finally:
        release.set()
        clear_attachment_sources()
        await provider.terminate()
