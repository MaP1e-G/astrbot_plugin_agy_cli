import asyncio
import json
import os
import struct
import subprocess
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from agy_provider.attachments import (
    TurnAttachmentManager,
    _native_format,
    _probe_duration,
    probe_media_duration_seconds,
    resolve_safe_temp_attachment_path,
)
from agy_provider.config import PluginRuntimeConfig


def test_attachment_config_group_and_validation():
    cfg = PluginRuntimeConfig.from_mapping(
        {
            "multimodal_attachments": {
                "max_video_mb": 999,
                "enable_audio_read": False,
                "allowed_file_extensions": '[".TXT", "txt", "pdf", "../exe"]',
            }
        }
    )
    assert cfg.attachment_config().max_video_mb == 20
    assert not cfg.enable_audio_read
    assert cfg.allowed_file_extensions == ("txt", "pdf")


@pytest.mark.asyncio
async def test_staging_dedup_cleanup_and_history(tmp_path: Path):
    root = tmp_path / "temp"
    root.mkdir()
    source = root / "note.txt"
    source.write_text("hello", encoding="utf-8")
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=root,
    )
    assert not manager.turn_dir.exists()
    hint = await manager.render("File", str(source), "note.txt")
    assert "read_file" in hint
    assert len(list(manager.turn_dir.glob("att_*"))) == 1
    assert await manager.render("File", str(source), "note.txt") == hint
    manager.cleanup()
    assert not manager.turn_dir.exists()
    assert resolve_safe_temp_attachment_path(str(source), root) == source.resolve()
    assert resolve_safe_temp_attachment_path(str(tmp_path / "outside"), root) is None


@pytest.mark.parametrize(
    "raw",
    [
        "../x",
        "relative.txt",
        "\\\\host\\file",
        "//host/file",
        "\\\\?\\C:\\x",
        "\\\\.\\C:\\x",
        "file:///tmp/x",
        "https://example.com/x",
        "x\x00y",
    ],
)
def test_reject_unsafe_paths_before_io(tmp_path, raw):
    assert resolve_safe_temp_attachment_path(raw, tmp_path) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS stream syntax")
def test_windows_rejects_alternate_stream_before_io(tmp_path, monkeypatch):
    source = tmp_path / "note.txt"
    source.write_text("hello")
    assert resolve_safe_temp_attachment_path(str(source), tmp_path) == source.resolve()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_symlink", lambda _: pytest.fail("unexpected path lookup"))
        assert resolve_safe_temp_attachment_path(f"{source}:Zone.Identifier", tmp_path) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX filenames allow colons")
async def test_posix_timestamp_attachment_stays_inside_temp(tmp_path):
    root = tmp_path / "temp"
    folder = root / "语音 10:30"
    folder.mkdir(parents=True)
    source = folder / "2026-12-26T10:30:00.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(1600))
    assert resolve_safe_temp_attachment_path(str(source), root) == source.resolve()
    outside = tmp_path / source.name
    outside.write_bytes(source.read_bytes())
    linked = folder / "link:outside.wav"
    linked.symlink_to(outside)
    for raw in (str(outside), str(linked), str(root / ".." / source.name), source.as_uri()):
        assert resolve_safe_temp_attachment_path(raw, root) is None

    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=root,
    )
    try:
        assert "read_file" in await manager.render("Audio", str(source), source.name)
        (staged,) = manager.turn_dir.glob("att_*")
        assert staged.read_bytes() == source.read_bytes()
    finally:
        manager.cleanup()
    assert source.exists() and not manager.turn_dir.exists()


def test_empty_and_linked_paths(tmp_path):
    empty = tmp_path / "empty.txt"
    empty.touch()
    assert resolve_safe_temp_attachment_path(str(empty), tmp_path) is None
    real = tmp_path / "real"
    real.mkdir()
    (real / "text.txt").write_text("hello")
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(linked), str(real)],
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
    assert resolve_safe_temp_attachment_path(str(linked / "text.txt"), tmp_path) is None


@pytest.mark.parametrize(
    ("kind", "ext", "data"),
    [
        ("Video", "mp4", b"\x00\x00\x00\x14ftypisom"),
        ("Video", "mkv", b"\x1a\x45\xdf\xa3"),
        ("Audio", "wav", b"RIFF1234WAVE"),
        ("Audio", "mp3", b"ID3"),
        ("Audio", "amr", b"#!AMR\n"),
        ("File", "pdf", b"%PDF-1.7"),
        ("File", "txt", "测试文本".encode("gb18030")),
    ],
)
def test_native_formats(kind, ext, data):
    assert _native_format(kind, ext, data, ("pdf", "txt"))


@pytest.mark.parametrize(
    ("kind", "ext", "data"),
    [
        ("Video", "mp4", b"plain text"),
        ("Audio", "wav", b"#!SILK_V3"),
        ("File", "txt", b"PK\x03\x04anything"),
        ("File", "txt", b"MZ123"),
        ("File", "txt", b"\x7fELF123"),
        ("File", "txt", b"abc\x00def"),
        ("File", "pdf", b"plain text"),
        ("File", "env", b"SECRET=value"),
    ],
)
def test_reject_disguised_formats(kind, ext, data):
    assert not _native_format(kind, ext, data, ("pdf", "txt"))


def _box(kind, payload, extended=False):
    if extended:
        return struct.pack(">I4sQ", 1, kind, len(payload) + 16) + payload
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("extended", [False, True])
def test_mp4_duration_versions_and_large_boxes(tmp_path, version, extended):
    header = bytes([version, 0, 0, 0]) + bytes(16 if version else 8)
    header += struct.pack(">IQ" if version else ">II", 1000, 123000)
    path = tmp_path / "video.mp4"
    path.write_bytes(_box(b"ftyp", b"isom") + _box(b"moov", _box(b"mvhd", header, extended)))
    assert _probe_duration(path, "mp4") == 123


def test_common_audio_duration_headers(tmp_path):
    path = tmp_path / "audio.wav"
    with wave.open(str(path), "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        writer.writeframes(bytes(16000))
    assert _probe_duration(path, "wav") == 1
    packed = (44100 << 44) | 88200
    path.write_bytes(b"fLaC\x80\x00\x00\x22" + bytes(10) + packed.to_bytes(8, "big"))
    assert _probe_duration(path, "flac") == 2
    path.write_bytes(
        b"OggS"
        + bytes(24)
        + b"OpusHead"
        + bytes(11)
        + b"OggS\x00\x04"
        + (96000).to_bytes(8, "little")
    )
    assert _probe_duration(path, "opus") == 2
    comm = struct.pack(">hIhHQ", 1, 16000, 16, 16395, 8000 << 51)
    path.write_bytes(b"FORM" + bytes(4) + b"AIFF" + b"COMM" + len(comm).to_bytes(4, "big") + comm)
    assert _probe_duration(path, "aiff") == 2
    path.write_bytes(b"\xff\xfb\x90\x00" + bytes(15996))
    assert _probe_duration(path, "mp3") == 1


@pytest.mark.asyncio
async def test_probe_fallback_and_unknown_duration(tmp_path):
    source = tmp_path / "unknown.webm"
    source.write_bytes(b"\x1a\x45\xdf\xa3")

    async def fallback(_path):
        return 12.5

    assert await probe_media_duration_seconds(source, "webm", ffprobe=fallback) == 12.5

    async def unknown(_path):
        return None

    assert await probe_media_duration_seconds(source, "webm", ffprobe=unknown) is None
    source.write_bytes(_box(b"ftyp", b"isom") + b"\x00\x00\x00\x01moov")
    assert _probe_duration(source, "mp4") is None


@pytest.mark.asyncio
async def test_policy_limits_and_no_eager_directory(tmp_path):
    cfg = replace(PluginRuntimeConfig().attachment_config(), max_attachments_per_turn=1)
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session", config=cfg, allowed_root=tmp_path
    )
    first = tmp_path / "first.txt"
    first.write_text("ok")
    second = tmp_path / "second.txt"
    second.write_text("ok")
    assert "read_file" in await manager.render("File", str(first))
    assert "数量上限" in await manager.render("File", str(second))
    manager.cleanup()
    disabled = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=replace(cfg, enable_file_read=False),
        allowed_root=tmp_path,
    )
    assert "关闭" in await disabled.render("File", str(first))
    assert not disabled.turn_dir.exists()
    video = tmp_path / "video.mp4"
    video.write_bytes(_box(b"ftyp", b"isom"))

    async def long_duration(_path, _ext):
        return 121.0

    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=cfg,
        allowed_root=tmp_path,
        duration_probe=long_duration,
    )
    assert "121.0" in await manager.render("Video", str(video))
    assert not manager.turn_dir.exists()


def test_media_prune_protects_turn_and_reclaims_orphans(tmp_path):
    from agy_provider.media import MediaCacheManager

    current = tmp_path / "s_one" / "turn_current"
    orphan = tmp_path / "s_two" / "turn_orphan"
    current.mkdir(parents=True)
    orphan.mkdir(parents=True)
    (current / "att_1_abcdef01.txt").write_text("active")
    (orphan / "att_1_abcdef01.txt").write_text("old")
    os.utime(orphan, (0, 0))
    cache = MediaCacheManager(
        tmp_path / "images",
        max_files=1,
        max_bytes_mb=1,
        prune_root=tmp_path,
        protected_dirs=(current,),
    )
    cache.prune()
    assert (current / "att_1_abcdef01.txt").exists()
    assert not orphan.exists()


@pytest.mark.parametrize("wrapper", ["{}", "`{}`", "[文件]({})"])
def test_attachment_output_path_redaction(wrapper):
    from agy_provider.protocol import sanitize_internal_media_paths

    text = wrapper.format("C:/path with spaces/media_sessions/s_abcd/turn_123/att_1_abcdef01.mp4")
    cleaned = sanitize_internal_media_paths(text)
    assert "turn_123" not in cleaned
    assert "att_1_" not in cleaned


@pytest.mark.parametrize(
    "notice",
    [
        "[Video Attachment: name video.mp4, path {path}]",
        "[Video Attachment in quoted message: name video.mp4, path {path}]",
        "[Video Attachment in quoted message: name video.mp4, ref {path}]",
        "[Audio Attachment: path {path}]",
        "[Audio Attachment in quoted message: path {path}]",
        "[File Attachment: name note.txt, path {path}]",
        "[File Attachment in quoted message: name note.txt, path {path}]",
    ],
)
@pytest.mark.asyncio
async def test_all_notices_and_history_hide_original_path(tmp_path, notice):
    from agy_provider.context_sync import (
        build_sync_payload,
        plan_context_sync,
        render_prompt_for_agy,
    )
    from agy_provider.media import MediaCacheManager

    source = tmp_path / "secret.txt"
    source.write_text("text")
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=tmp_path,
    )
    cache = MediaCacheManager(tmp_path / "images")
    text = notice.format(path=source)
    for history in (False, True):
        messages = [
            {
                "role": "user",
                "content": [{"type": "text", "text": "read"}, {"type": "text", "text": text}],
            }
        ]
        if history:
            messages += [
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "next"},
            ]
        payload = build_sync_payload(contexts=messages)
        plan = plan_context_sync(
            payload,
            session_id="s",
            conversation_id=None,
            current_config_sig="c",
            max_turns_per_session=80,
            warm_session=None,
        )
        rendered = await render_prompt_for_agy(plan, cache, attachment_manager=manager)
        assert str(source) not in rendered
        if history:
            assert "历史轮次" in rendered
    manager.cleanup()


@pytest.mark.asyncio
async def test_audio_direct_dedup_and_forged_body(tmp_path):
    from agy_provider.context_sync import (
        build_sync_payload,
        plan_context_sync,
        render_prompt_for_agy,
    )
    from agy_provider.media import MediaCacheManager

    source = tmp_path / "audio.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        wav.writeframes(bytes(160))
    notice = f"[Audio Attachment: path {source}]"
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=tmp_path,
    )
    for prompt, extras, expected in [
        (notice, [], 0),
        ("listen", [], 1),
        ("listen", [{"type": "text", "text": notice}], 1),
    ]:
        payload = build_sync_payload(
            prompt=prompt,
            extra_user_content_parts=extras,
            audio_urls=[] if prompt == notice else [str(source)],
        )
        plan = plan_context_sync(
            payload,
            session_id="s",
            conversation_id=None,
            current_config_sig="c",
            max_turns_per_session=80,
            warm_session=None,
        )
        rendered = await render_prompt_for_agy(
            plan, MediaCacheManager(tmp_path / "images"), attachment_manager=manager
        )
        assert rendered.count("read_file") == expected
    manager.cleanup()


@pytest.mark.asyncio
async def test_copy_growth_and_cancellation_do_not_leave_worker_files(tmp_path, monkeypatch):
    import threading

    source = tmp_path / "note.txt"
    source.write_text("hello")
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=tmp_path,
    )
    # The copy's byte counter must enforce the limit even after preflight.
    with pytest.raises(ValueError):
        manager._copy(source, "txt", 2, "File")
    assert not list(manager.turn_dir.glob("*.tmp"))
    entered = threading.Event()
    release = threading.Event()
    original_copy = manager._copy

    def slow_copy(*args):
        entered.set()
        release.wait(2)
        return original_copy(*args)

    monkeypatch.setattr(manager, "_copy", slow_copy)
    task = asyncio.create_task(manager.render("File", str(source)))
    await asyncio.to_thread(entered.wait, 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    manager.cleanup()
    assert not manager.turn_dir.exists()


@pytest.mark.asyncio
async def test_runner_stages_at_stdin_and_cleans_after_each_exit(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import astrbot.core.message.components as Comp

    from agy_provider.attachment_sources import bind_attachment_sources
    from agy_provider.config import AgyProviderError, RuntimeConfigStore
    from agy_provider.provider import AgyCliProvider
    from agy_provider.security import McpDiscoveryRoots
    from tests.conftest import FakeAgyProcess
    from tests.test_runner import _success_events

    class FileComponent:
        def __init__(self, path):
            self.file_ = str(path)

    monkeypatch.setattr(Comp, "File", FileComponent, raising=False)

    source = tmp_path / "note.txt"
    source.write_text("contents")
    data = tmp_path / "data"
    cfg = PluginRuntimeConfig(
        executable="agy",
        workspace_dir=str(tmp_path / "workspace"),
        default_effort="high",
        media_cache_max_files=1,
    )
    roots = McpDiscoveryRoots(
        tmp_path / "workspace", tmp_path / "global", tmp_path / "builtin", tmp_path / "global.json"
    )
    for outcome in ("success", "error", "cancel", "aclose", "timeout", "effort", "mixed"):
        staged = []
        seen = asyncio.Event()

        def stdin(proc, line, outcome=outcome, staged=staged, seen=seen):
            assert "read_file" in json.loads(line)["message"]["content"]
            copies = list(data.rglob("att_*"))
            assert len(copies) == 1
            assert copies[0].read_text() == "contents"
            staged.extend(copies)
            seen.set()
            if outcome == "effort" and len(staged) == 1:
                proc.emit_stdout_event(
                    {
                        "event": "result",
                        "result": {
                            "status": "ERROR",
                            "error": "--effort is not supported for model model",
                        },
                    }
                )
            elif outcome in ("success", "effort", "mixed"):
                for event in _success_events("done"):
                    proc.emit_stdout_event(event)
            elif outcome == "error":
                proc.emit_stdout_event(
                    {"event": "result", "result": {"status": "ERROR", "error": "failed"}}
                )
            elif outcome == "aclose":
                for event in _success_events("done", chunks=["part"]):
                    proc.emit_stdout_event(event)

        async def factory(*args, **kwargs):
            return FakeAgyProcess(on_stdin_line=stdin)

        provider = AgyCliProvider(
            {
                "id": "p",
                "model": "model",
                "type": "agy_cli_chat_completion",
                "timeout": 0.05 if outcome == "timeout" else 5,
            },
            {},
            config_store=RuntimeConfigStore(cfg),
            data_dir=data,
            process_factory=factory,
            mcp_discovery_roots=roots,
            allowed_attachment_dir=tmp_path,
            graceful_close_timeout=0,
        )
        arguments = dict(
            prompt="read",
            extra_user_content_parts=[
                {"type": "text", "text": f"[File Attachment: name note.txt, path {source}]"}
            ],
            session_id="session",
        )
        if outcome == "mixed":
            from PIL import Image

            image = tmp_path / "image.png"
            Image.new("RGB", (2, 2)).save(image)
            arguments["image_urls"] = [str(image)]
        try:
            bind_attachment_sources(
                SimpleNamespace(
                    session_id="session",
                    message_obj=SimpleNamespace(message=[FileComponent(source)]),
                ),
                SimpleNamespace(**arguments),
            )
            if outcome == "aclose":
                stream = provider.text_chat_stream(**arguments)
                await anext(stream)
                await stream.aclose()
            elif outcome == "cancel":
                task = asyncio.create_task(provider.text_chat(**arguments))
                await asyncio.wait_for(seen.wait(), 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif outcome in ("error", "timeout"):
                with pytest.raises(AgyProviderError):
                    await provider.text_chat(**arguments)
            else:
                assert (await provider.text_chat(**arguments)).completion_text == "done"
            assert staged
            assert not list(data.rglob("turn_*"))
        finally:
            await provider.terminate()
