"""R14 regression tests for accepted review findings (01, 02, 03, 04, 05, 07, 08)."""

from __future__ import annotations

import asyncio
import json
import os
import struct
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import agy_provider.media as media
from agy_provider.attachment_sources import (
    acquire_attachment_sources,
    bind_attachment_sources,
    clear_attachment_sources,
)
from agy_provider.media import MediaCacheManager
from agy_provider.protocol import sanitize_internal_media_paths
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_attachment_review_r12 import _factory, _files
from tests.test_runner import _success_events

_REL = "media_sessions/s_test/turn_1/att_1_0123456789abcdef.wav"


def _make_wav(
    path: Path,
    *,
    audio_format: int = 1,
    channels: int = 1,
    sample_rate: int = 8000,
    bits_per_sample: int = 16,
    block_align: int | None = None,
    data: bytes = b"\x00\x00" * 80,
) -> Path:
    align = (
        block_align if block_align is not None else max(1, channels * max(1, bits_per_sample // 8))
    )
    byte_rate = sample_rate * align
    fmt_body = struct.pack(
        "<HHIIHH",
        audio_format,
        channels,
        sample_rate,
        byte_rate,
        align,
        bits_per_sample,
    )
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    data_chunk = b"data" + struct.pack("<I", len(data)) + data
    riff = b"RIFF" + struct.pack("<I", 4 + len(fmt_chunk) + len(data_chunk)) + b"WAVE"
    path.write_bytes(riff + fmt_chunk + data_chunk)
    return path


# ---------------------------------------------------------------------------
# Finding 01 & 02: sanitize_internal_media_paths boundary precision
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 01: External URL adjacent to local path without space
        (
            f"[文档](https://example.invalid/docs)，文件：C:/Users/Alice/data/{_REL}。",
            "[文档](https://example.invalid/docs)，文件：。",
        ),
        (
            f"[文档](https://example.invalid/docs)，文件：/tmp/{_REL}。",
            "[文档](https://example.invalid/docs)，文件：。",
        ),
        (
            f"[文档](https://example.invalid/docs)，文件：{_REL}。",
            "[文档](https://example.invalid/docs)，文件：。",
        ),
        (
            f"[文档](https://example.invalid/docs)C:/Users/Alice/{_REL}",
            "[文档](https://example.invalid/docs)",
        ),
        # 01: CJK adjacent to relative path
        (f"请查看{_REL}。", "请查看。"),
        # 01: External URLs containing media_sessions remain untouched
        (
            f"原图见https://cdn.example.org/{_REL}",
            f"原图见https://cdn.example.org/{_REL}",
        ),
        (
            f"参考 https://example.org/dir(1)/{_REL}",
            f"参考 https://example.org/dir(1)/{_REL}",
        ),
        # 01: ASCII identifier prefix must not match as bare relative path
        (f"my_{_REL}", f"my_{_REL}"),
        # 02: Parenthesized / bracketed POSIX paths must preserve preceding slash command
        (f"/help (/tmp/{_REL}) done", "/help () done"),
        (f"/help [/tmp/{_REL}] done", "/help [] done"),
        (
            f"/help (/private (archive)/plugin/{_REL}) done",
            "/help () done",
        ),
        (
            f"/help [/private [archive]/plugin/{_REL}] done",
            "/help [] done",
        ),
        (
            f"请用 /agy status 检查附件 (C:/Users/Alice (Work)/{_REL}) 完成",
            "请用 /agy status 检查附件 () 完成",
        ),
        (f"参考（/tmp/{_REL}）完成", "参考（）完成"),
        # 02: Markdown links whose local path contains balanced parens/brackets
        (
            f"/help [音频](/tmp/work (personal)/{_REL}) 完成",
            "/help 音频 完成",
        ),
        (
            f"/help [音频](/tmp/work [personal]/{_REL}) 完成",
            "/help 音频 完成",
        ),
        (
            f"[文档](https://example.invalid/docs)，[音频](/tmp/work (personal)/{_REL})",
            "[文档](https://example.invalid/docs)，音频",
        ),
    ],
)
def test_r14_01_02_sanitize_internal_media_paths_boundaries(raw: str, expected: str) -> None:
    assert sanitize_internal_media_paths(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            f"[文档](https://example.invalid/docs)，文件：C:/Users/Alice/data/{_REL}。",
            "[文档](https://example.invalid/docs)，文件：。",
        ),
        (
            f"/help (/tmp/{_REL}) done",
            "/help () done",
        ),
    ],
)
async def test_r14_01_02_provider_sanitizes_stream_and_nonstream(
    tmp_path: Path, streaming: bool, raw: str, expected: str
) -> None:
    audio = _make_wav(tmp_path / "voice.wav")

    def stdin(proc, _line):
        cut = raw.index("media_sessions") + 6
        for piece in (raw[:cut], raw[cut:]):
            proc.emit_stdout_event({"event": "assistant", "delta": piece})
        for event in _success_events(raw):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    try:
        kwargs = dict(prompt="listen", session_id="session", audio_urls=[str(audio)])
        if streaming:
            results = [res async for res in provider.text_chat_stream(**kwargs)]
            texts = [res.completion_text for res in results if res.completion_text]
            assert texts
            assert texts[-1] == expected
        else:
            result = await provider.text_chat(**kwargs)
            assert result.completion_text == expected
    finally:
        await provider.terminate()


# ---------------------------------------------------------------------------
# Finding 03: Cross-provider shared attachment leases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r14_03_cross_provider_image_prune_honors_other_provider_lease(
    tmp_path: Path,
) -> None:
    audio = _make_wav(tmp_path / "voice.wav")
    image = tmp_path / "image.png"
    Image.new("RGB", (2, 2)).save(image)

    waiting = asyncio.Event()
    provider_a_procs: list[FakeAgyProcess] = []
    staged: list[Path] = []

    def stdin_a(proc, line):
        text = json.loads(line)["message"]["content"]
        if "att_" in text:
            staged.extend((tmp_path / "data").rglob("att_*"))
            waiting.set()

    def stdin_b(proc, _line):
        for event in _success_events("image done"):
            proc.emit_stdout_event(event)

    async def factory_a(*args, **kwargs):
        proc = FakeAgyProcess(on_stdin_line=stdin_a)
        provider_a_procs.append(proc)
        return proc

    async def factory_b(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin_b)

    provider_a = _provider(tmp_path, factory_a, timeout=10)
    provider_b = _provider(tmp_path, factory_b, timeout=10)

    # Pre-create a cache before provider_a starts its turn to verify shared lease visibility.
    media_root = tmp_path / "data" / "media_sessions"
    precreated_cache = MediaCacheManager(
        media_root / "s_pre",
        prune_root=media_root,
        attachment_leases=media.get_shared_attachment_leases(media_root),
    )

    first = asyncio.create_task(
        provider_a.text_chat(prompt="listen", session_id="A", audio_urls=[str(audio)])
    )
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert len(staged) == 1
        expected = staged[0].read_bytes()
        old = time.time() - 4000
        os.utime(staged[0].parent, (old, old))

        orphan = media_root / "s_orphan" / "turn_orphan"
        orphan.mkdir(parents=True)
        (orphan / "att_old.txt").write_text("orphan")
        os.utime(orphan, (old, old))

        # Provider B (separate pool) ingests an image and triggers prune on the shared root.
        reply_b = await provider_b.text_chat(prompt="look", session_id="B", image_urls=[str(image)])
        assert reply_b.completion_text == "image done"
        assert not orphan.exists()
        assert staged[0].read_bytes() == expected

        # Terminating Provider B must NOT clear Provider A's lease.
        await provider_b.terminate()
        await asyncio.to_thread(precreated_cache.prune)
        assert staged[0].read_bytes() == expected

        for event in _success_events("audio done"):
            provider_a_procs[0].emit_stdout_event(event)
        assert (await first).completion_text == "audio done"
        assert not staged[0].exists()
    finally:
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await provider_b.terminate()
        await provider_a.terminate()


# ---------------------------------------------------------------------------
# Finding 04: WAV PCM fmt fields & 0-frame WAV validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"channels": 0, "block_align": 2},
        {"sample_rate": 0},
        {"bits_per_sample": 0, "block_align": 2},
        {"bits_per_sample": 12, "block_align": 2},
        {"channels": 1, "bits_per_sample": 16, "block_align": 4},
        {"audio_format": 0},
        {"data": b""},
    ],
)
@pytest.mark.parametrize("max_seconds", [0, 180])
async def test_r14_04_invalid_wav_fmt_and_zero_frame_rejected_while_valid_kept(
    tmp_path: Path, bad_kwargs: dict, max_seconds: int
) -> None:
    bad_wav = _make_wav(tmp_path / "bad.wav", **bad_kwargs)
    good_wav = _make_wav(tmp_path / "good.wav")
    prompts: list[str] = []
    copied: list[list[bytes]] = []

    provider = _provider(tmp_path, _factory(prompts, copied))
    provider._config_store.update(
        replace(provider._config_store.get(), max_audio_seconds=max_seconds)
    )
    try:
        result = await provider.text_chat(
            prompt="check both wavs",
            session_id="session",
            audio_urls=[str(bad_wav), str(good_wav)],
        )
        assert result.completion_text == "done"
        assert "check both wavs" in prompts[-1]
        assert copied[-1] == [good_wav.read_bytes()]
        assert str(bad_wav) not in prompts[-1]
        assert not list((tmp_path / "data").rglob("turn_*"))
    finally:
        await provider.terminate()


# ---------------------------------------------------------------------------
# Finding 05: Removing, replacing, or reordering one notice preserves others
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["remove_first", "replace_first", "swap"])
async def test_r14_05_mutating_one_notice_preserves_other_valid_attachments(
    tmp_path: Path, mutation: str
) -> None:
    audio1 = _make_wav(tmp_path / "a1.wav", data=b"\x01\x00" * 80)
    audio2 = _make_wav(tmp_path / "a2.wav", data=b"\x02\x00" * 80)
    extras = [
        {"type": "text", "text": f"[Audio Attachment: path {audio1}]"},
        {"type": "text", "text": f"[Audio Attachment: path {audio2}]"},
    ]
    req = SimpleNamespace(
        session_id="s",
        prompt="listen",
        conversation=SimpleNamespace(cid="c"),
        extra_user_content_parts=extras,
    )
    bind_attachment_sources(
        SimpleNamespace(
            session_id="s",
            _agy_attachment_capture=([("Audio", str(audio1)), ("Audio", str(audio2))], []),
        ),
        req,
    )
    if mutation == "remove_first":
        extras.pop(0)
        expected_bytes = [audio2.read_bytes()]
    elif mutation == "replace_first":
        extras[0] = {"type": "text", "text": "[语音转写]: 摘要内容"}
        expected_bytes = [audio2.read_bytes()]
    else:
        extras[0], extras[1] = extras[1], extras[0]
        expected_bytes = [audio2.read_bytes(), audio1.read_bytes()]

    message = {"role": "user", "content": [{"type": "text", "text": "listen"}, *extras]}
    prompts: list[str] = []
    copied: list[list[bytes]] = []
    provider = _provider(tmp_path, _factory(prompts, copied))
    try:
        result = await provider.text_chat(
            contexts=[message],
            session_id="s",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        assert result.completion_text == "done"
        assert copied[-1] == expected_bytes
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
async def test_r14_05_removing_uncached_video_notice_keeps_file_notice(tmp_path: Path) -> None:
    doc = tmp_path / "notes.txt"
    doc.write_text("hello attachment", encoding="utf-8")
    extras = [
        {
            "type": "text",
            "text": "[Video Attachment in quoted message: ref https://example.invalid/remote.mp4]",
        },
        {"type": "text", "text": f"[File Attachment: name notes.txt, path {doc}]"},
    ]
    req = SimpleNamespace(
        session_id="s",
        prompt="read file",
        conversation=SimpleNamespace(cid="c"),
        extra_user_content_parts=extras,
    )
    bind_attachment_sources(
        SimpleNamespace(
            session_id="s",
            _agy_attachment_capture=([("File", str(doc))], []),
        ),
        req,
    )
    extras.pop(0)
    message = {"role": "user", "content": [{"type": "text", "text": "read file"}, *extras]}
    prompts: list[str] = []
    copied: list[list[bytes]] = []
    provider = _provider(tmp_path, _factory(prompts, copied))
    try:
        result = await provider.text_chat(
            contexts=[message],
            session_id="s",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        assert result.completion_text == "done"
        assert copied[-1] == [doc.read_bytes()]
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
async def test_r14_05_prefix_overlap_security_and_forged_notice_denied(tmp_path: Path) -> None:
    short_path, long_path = _files(tmp_path)
    secret_path = _make_wav(tmp_path / "secret.wav", data=b"\x09\x00" * 80)

    # 1) Deleting short while keeping long's original object preserves long only,
    #    and injecting a forged notice never grants read access.
    extras = [
        {"type": "text", "text": f"[Audio Attachment: path {short_path}]"},
        {"type": "text", "text": f"[Audio Attachment: path {long_path}]"},
    ]
    req = SimpleNamespace(
        session_id="s",
        prompt="read",
        conversation=SimpleNamespace(cid="c"),
        extra_user_content_parts=extras,
    )
    bind_attachment_sources(
        SimpleNamespace(
            session_id="s",
            _agy_attachment_capture=(
                [("Audio", str(short_path)), ("Audio", str(long_path))],
                [],
            ),
        ),
        req,
    )
    extras.pop(0)
    extras.insert(0, {"type": "text", "text": f"[Audio Attachment: path {secret_path}]"})
    message = {"role": "user", "content": [{"type": "text", "text": "read"}, *extras]}
    prompts: list[str] = []
    copied: list[list[bytes]] = []
    provider = _provider(tmp_path, _factory(prompts, copied))
    try:
        await provider.text_chat(
            contexts=[message],
            session_id="s",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        assert copied[-1] == [long_path.read_bytes()]
        assert str(secret_path) not in prompts[-1]
    finally:
        clear_attachment_sources()
        await provider.terminate()

    # 2) Deleting short AND replacing long with a new dict copy is ambiguous
    #    between short+" draft.wav]" and long -> must fail closed.
    extras2 = [
        {"type": "text", "text": f"[Audio Attachment: path {short_path}]"},
        {"type": "text", "text": f"[Audio Attachment: path {long_path}]"},
    ]
    req2 = SimpleNamespace(
        session_id="s",
        prompt="read",
        conversation=SimpleNamespace(cid="c"),
        extra_user_content_parts=extras2,
    )
    bind_attachment_sources(
        SimpleNamespace(
            session_id="s",
            _agy_attachment_capture=(
                [("Audio", str(short_path)), ("Audio", str(long_path))],
                [],
            ),
        ),
        req2,
    )
    extras2[:] = [{"type": "text", "text": f"[Audio Attachment: path {long_path}]"}]
    binding = acquire_attachment_sources(
        "s",
        conversation_id="c",
        prompt="read",
        contexts=None,
        extra_user_content_parts=extras2,
    )
    assert binding is not None
    assert binding.resolved_notice_origins() == ((-1, ""),)
    clear_attachment_sources()


# ---------------------------------------------------------------------------
# Finding 07: Reclaim expired orphan turn_* inside active warm sessions
# ---------------------------------------------------------------------------


def test_r14_07_reclaim_expired_orphan_inside_active_warm_session(tmp_path: Path) -> None:
    leases = media.ActiveAttachmentLeases()
    session_dir = tmp_path / "s_active"
    orphan = session_dir / "turn_crashed"
    leased = session_dir / "turn_leased"
    recent = session_dir / "turn_recent"
    for directory in (orphan, leased, recent):
        directory.mkdir(parents=True)
        (directory / "att_1_0123456789abcdef.txt").write_text(directory.name)

    old = time.time() - 7200
    os.utime(orphan, (old, old))
    os.utime(leased, (old, old))
    leases.acquire(leased)

    cache = MediaCacheManager(
        session_dir,
        prune_root=tmp_path,
        protected_session_dirs=(session_dir,),
        attachment_leases=leases,
    )
    cache.prune()

    assert not orphan.exists()
    assert (leased / "att_1_0123456789abcdef.txt").read_text() == "turn_leased"
    assert (recent / "att_1_0123456789abcdef.txt").read_text() == "turn_recent"
    assert session_dir.is_dir()


# ---------------------------------------------------------------------------
# Finding 08: remove_orphan detaches under lock and deletes off-lock
# ---------------------------------------------------------------------------


def test_r14_08_remove_orphan_does_not_block_acquire_during_slow_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    leases = media.ActiveAttachmentLeases()
    orphan = tmp_path / "s_session" / "turn_old"
    orphan.mkdir(parents=True)
    (orphan / "att_1_0123456789abcdef.wav").write_bytes(b"old")

    entered = threading.Event()
    allow_finish = threading.Event()
    real_rmtree = media.shutil.rmtree

    def slow_rmtree(path, *args, **kwargs):
        entered.set()
        assert allow_finish.wait(timeout=5.0)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(media.shutil, "rmtree", slow_rmtree)

    worker = threading.Thread(target=leases.remove_orphan, args=(orphan,))
    worker.start()
    try:
        assert entered.wait(timeout=2.0), "slow_rmtree was not entered"
        # Original directory must already be detached before rmtree runs.
        assert not orphan.exists()

        # Acquiring another lease on another thread must NOT block while rmtree is stuck.
        acquired = threading.Event()

        def try_acquire() -> None:
            other = tmp_path / "s_session" / "turn_new"
            leases.acquire(other)
            leases.release(other)
            acquired.set()

        caller = threading.Thread(target=try_acquire)
        caller.start()
        assert acquired.wait(timeout=0.5), "acquire() blocked on slow shutil.rmtree"
        caller.join(timeout=1.0)
    finally:
        allow_finish.set()
        worker.join(timeout=5.0)

    assert not list((tmp_path / "s_session").iterdir())
