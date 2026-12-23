"""Local transport checks for proactive attachment downloads."""

import asyncio
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from agy_provider.attachments import ProactiveAttachment, TurnAttachmentManager
from agy_provider.config import PluginRuntimeConfig
from agy_provider.media import (
    AttachmentTooLarge,
    _AttachmentResolver,
    _BlockedTargetError,
    download_attachment,
)


@pytest.fixture
async def media_server():
    async def serve(request):
        match request.match_info["case"]:
            case "ok":
                return web.Response(body=b"1234")
            case "clip.mp4" | "get_video.php" | "item.bin" | "download.do":
                return web.Response(body=b"\x00\x00\x00\x18ftypisom" + bytes(12))
            case "clip.webm":
                return web.Response(body=b"\x1a\x45\xdf\xa3" + bytes(12))
            case "credentials":
                return web.Response(
                    status=302, headers={"Location": f"http://:test@{request.host}/ok"}
                )
            case "chunked":
                response = web.StreamResponse()
                await response.prepare(request)
                await response.write(b"123")
                await response.write(b"45")
                return response
            case "redirect":
                raise web.HTTPFound("/ok")
            case "loop":
                raise web.HTTPFound("/loop")
            case "cancel":
                response = web.StreamResponse()
                await response.prepare(request)
                await response.write(b"123")
                waiting.set()
                await finish.wait()
                return response
            case _:
                raise web.HTTPFound("http://127.0.0.1:1/other")

    waiting = asyncio.Event()
    finish = asyncio.Event()
    app = web.Application()
    app.router.add_get("/{case}", serve)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        yield f"http://127.0.0.1:{runner.addresses[0][1]}", waiting
    finally:
        finish.set()
        await runner.cleanup()


async def test_remote_limit_and_redirects(media_server, tmp_path: Path):
    base, _ = media_server
    target = tmp_path / "file"
    with pytest.raises(AttachmentTooLarge):
        await download_attachment(base + "/ok", target, 3)
    assert not target.exists()
    with pytest.raises(AttachmentTooLarge):
        await download_attachment(base + "/chunked", tmp_path / "chunked", 4)
    assert (tmp_path / "chunked").stat().st_size <= 4
    with pytest.raises(ValueError, match="Too many"):
        await download_attachment(base + "/loop", target, 4)
    with pytest.raises(_BlockedTargetError):
        await download_attachment(base + "/other", target, 4)
    await download_attachment(base + "/redirect", target, 4)
    assert target.read_bytes() == b"1234"


@pytest.mark.parametrize("userinfo", ["user", ":test", "user:test", None])
async def test_rejects_url_credentials_even_on_redirect(media_server, tmp_path, userinfo):
    base, _ = media_server
    url = (
        base + "/credentials"
        if userinfo is None
        else base.replace("://", f"://{userinfo}@") + "/ok"
    )
    target = tmp_path / "file"
    with pytest.raises(ValueError, match="Invalid attachment target"):
        await download_attachment(url, target, 4)
    assert not target.exists()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("clip.mp4", ".mp4"),
        ("get_video.php?id=1", ".mp4"),
        ("item.bin", ".mp4"),
        ("download.do", ".mp4"),
        ("clip.webm", ".webm"),
        ("ok", None),
    ],
)
async def test_video_download_preserves_supported_suffix_and_checks_content(
    media_server, tmp_path, name, expected
):
    base, _ = media_server
    root = tmp_path / "data" / "temp"
    if name != "clip.mp4":
        root.mkdir(parents=True)
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig(enable_video_read=True, max_video_seconds=0).attachment_config(),
        allowed_root=root,
    )
    try:
        hint = await manager.render_proactive(
            ProactiveAttachment("Video", f"{base}/{name}", "", True)
        )
        if expected:
            assert "read_file(" in hint
            assert [p.suffix for p in manager.turn_dir.iterdir()] == [expected]
        else:
            assert "内容校验失败" in hint
            assert not manager.turn_dir.exists()
        assert not list(root.iterdir())
    finally:
        manager.cleanup()


@pytest.mark.parametrize("check", ["is_symlink", "is_junction"])
async def test_linked_temp_root_stops_before_download(monkeypatch, tmp_path, check):
    from unittest.mock import AsyncMock

    root = tmp_path / "temp"
    root.mkdir()
    fetch = AsyncMock()
    monkeypatch.setattr("agy_provider.attachments.download_attachment", fetch)
    monkeypatch.setattr(Path, check, lambda path: path == root)
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig(enable_video_read=True).attachment_config(),
        allowed_root=root,
    )
    try:
        item = ProactiveAttachment("Video", "https://example.invalid/clip.mp4", "", False)
        assert "read_file(" not in await manager.render_proactive(item)
        fetch.assert_not_awaited()
        assert not list(root.iterdir())
    finally:
        manager.cleanup()


async def test_remote_dns_checks_redirects_and_adapter(monkeypatch):
    from yarl import URL

    async def local(*args, **kwargs):
        return [{"host": "127.0.0.1"}]

    monkeypatch.setattr(aiohttp.DefaultResolver, "resolve", local)
    resolver = _AttachmentResolver(URL("http://media.invalid:80"))
    try:
        assert await resolver.resolve("media.invalid", 80)
        with pytest.raises(_BlockedTargetError):
            await resolver.resolve("other.invalid", 80)
    finally:
        await resolver.close()


async def test_cancelled_download_reclaims_partial_file(media_server, tmp_path: Path):
    base, waiting = media_server
    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        config=PluginRuntimeConfig(enable_video_read=True).attachment_config(),
        allowed_root=tmp_path,
    )
    try:
        item = ProactiveAttachment("Video", base + "/cancel", "", False)
        task = asyncio.create_task(manager.render_proactive(item))
        await asyncio.wait_for(waiting.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not list(tmp_path.glob("agy_media_*"))
    finally:
        manager.cleanup()
