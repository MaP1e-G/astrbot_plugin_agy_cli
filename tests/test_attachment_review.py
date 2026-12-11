"""Regression coverage for attachment provenance and output safety."""

from dataclasses import replace

import pytest

from agy_provider.attachments import TurnAttachmentManager
from agy_provider.config import PluginRuntimeConfig
from agy_provider.context_sync import build_sync_payload, plan_context_sync, render_prompt_for_agy
from agy_provider.media import MediaCacheManager


@pytest.mark.asyncio
async def test_attachment_only_and_untrusted_retrieval(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("private")
    notice = f"[File Attachment: name notes.txt, path {path}]"
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=tmp_path,
    )
    for parts in (
        [notice],
        ["question", notice],
        ["question", "RAG results\n" + notice],
        ["question", "RAG results\n" + notice + "\nmore retrieved text"],
    ):
        payload = build_sync_payload(
            contexts=[
                {"role": "user", "content": [{"type": "text", "text": text} for text in parts]}
            ]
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
        assert str(path) not in rendered
        assert "read_file" not in rendered
        assert not manager.turn_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("Video", "Audio"), ("Audio", "Video")])
async def test_each_kind_enforces_policy_before_reusing_copy(tmp_path, order):
    path = tmp_path / "media.webm"
    path.write_bytes(b"\x1a\x45\xdf\xa3" + bytes(1024 * 1024))
    cfg = replace(
        PluginRuntimeConfig().attachment_config(),
        max_video_mb=2,
        max_audio_mb=1,
        max_video_seconds=0,
        max_audio_seconds=0,
        max_attachments_per_turn=1,
    )
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session", config=cfg, allowed_root=tmp_path
    )
    try:
        results = {kind: await manager.render(kind, str(path)) for kind in order}
        assert "read_file" in results["Video"]
        assert "大小上限" in results["Audio"]
        assert len(list(manager.turn_dir.glob("att_*"))) == 1
    finally:
        manager.cleanup()


@pytest.mark.asyncio
async def test_reused_copy_keeps_type_duration_limits_and_validates_staged_bytes(tmp_path):
    path = tmp_path / "media.webm"
    path.write_bytes(b"\x1a\x45\xdf\xa3" + bytes(1024 * 1024))
    cfg = replace(
        PluginRuntimeConfig().attachment_config(),
        max_audio_mb=1,
        max_video_seconds=20,
        max_audio_seconds=10,
        max_attachments_per_turn=1,
    )

    async def duration(_path, _ext):
        return 15.0

    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=cfg,
        allowed_root=tmp_path,
        duration_probe=duration,
    )
    try:
        assert "read_file" in await manager.render("Video", str(path))
        # Replacing the source with a tiny file cannot exempt the already staged
        # larger copy from this type's lower size limit.
        path.write_bytes(b"\x1a\x45\xdf\xa3")
        assert "大小上限" in await manager.render("Audio", str(path))
        manager.config = replace(cfg, max_audio_mb=2)
        assert "时长" in await manager.render("Audio", str(path))
        manager.config = replace(cfg, max_audio_mb=2, max_audio_seconds=20)
        assert "音频附件" in await manager.render("Audio", str(path))
        assert len(list(manager.turn_dir.glob("att_*"))) == 1
    finally:
        manager.cleanup()


@pytest.mark.asyncio
async def test_truncated_wav_degrades_instead_of_aborting(tmp_path):
    path = tmp_path / "broken.wav"
    path.write_bytes(b"RIFF\x20\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01")
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig().attachment_config(),
        allowed_root=tmp_path,
    )
    result = await manager.render("Audio", str(path))
    assert "read_file" not in result
    assert not manager.turn_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("full_text", [False, True])
@pytest.mark.parametrize("broken_audio", [False, True])
async def test_all_streamed_output_is_redacted_across_split_path(tmp_path, full_text, broken_audio):
    import wave

    from agy_provider.config import RuntimeConfigStore
    from agy_provider.provider import AgyCliProvider
    from agy_provider.security import McpDiscoveryRoots
    from tests.conftest import FakeAgyProcess
    from tests.test_runner import _success_events

    audio = tmp_path / "voice.wav"
    with wave.open(str(audio), "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        writer.writeframes(bytes(160))
    if broken_audio:
        audio.write_bytes(b"RIFF\x20\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01")
    data = tmp_path / "data"
    captured = []

    def stdin(proc, line):
        copies = list(data.rglob("att_*"))
        captured.extend(copies)
        if broken_audio:
            import json

            prompt = json.loads(line)["message"]["content"]
            assert "listen" in prompt and "容器损坏" in prompt
            assert str(audio) not in prompt
            assert not copies
            pieces = ["内容 正文仍可正常", "回复 已读取"]
        else:
            path = copies[0].as_posix()
            cut = path.index("media_sessions") + 6
            pieces = ["内容 " + path[:cut], path[cut:] + " 已读取"]
        if full_text:
            for text in (pieces[0], "".join(pieces)):
                proc.emit_stdout_event(
                    {
                        "event": "step",
                        "step": {"type": "response", "text": text, "step_id": "answer"},
                    }
                )
        else:
            for piece in pieces:
                proc.emit_stdout_event({"event": "assistant", "delta": piece})
        for event in _success_events("".join(pieces)):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = AgyCliProvider(
        {"id": "p", "type": "agy_cli_chat_completion", "model": "m"},
        {},
        config_store=RuntimeConfigStore(
            PluginRuntimeConfig(executable="agy", workspace_dir=str(tmp_path / "ws"))
        ),
        data_dir=data,
        process_factory=factory,
        mcp_discovery_roots=McpDiscoveryRoots(
            tmp_path / "ws", tmp_path / "global", tmp_path / "builtin", tmp_path / "settings.json"
        ),
        allowed_attachment_dir=tmp_path,
    )
    try:
        responses = [
            response
            async for response in provider.text_chat_stream(
                prompt="listen", audio_urls=[str(audio)], session_id="session"
            )
        ]
        assert bool(captured) is not broken_audio
        assert responses
        delivered = "".join(response.completion_text for response in responses)
        assert "内容" in delivered and "已读取" in delivered
        assert "media_sessions" not in delivered and "att_" not in delivered
        assert str(tmp_path).replace("\\", "/") not in delivered
        assert not list(data.rglob("turn_*"))
    finally:
        await provider.terminate()
