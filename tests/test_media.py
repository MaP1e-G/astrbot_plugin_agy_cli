from __future__ import annotations

import base64
import io
import logging
import os
import struct
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from agy_provider.media import (
    MAX_IMAGE_BYTES,
    MediaCacheManager,
    compute_image_ref_digest,
    detect_image_extension,
    format_media_prompt_hint,
    sanitize_jpeg,
    sanitize_png,
)


def _make_png_bytes(color: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _inject_png_ancillary_chunk(png_bytes: bytes, chunk_type: bytes, payload: bytes) -> bytes:
    iend_marker = b"\x00\x00\x00\x00IEND\xaeB`\x82"
    assert png_bytes.endswith(iend_marker)
    crc = 0x12345678
    chunk = struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)
    return png_bytes[: -len(iend_marker)] + chunk + iend_marker


def _make_jpeg_bytes(color: tuple[int, int, int] = (0, 128, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=color).save(buf, format="JPEG")
    return buf.getvalue()


def _inject_jpeg_exif_and_com(jpeg_bytes: bytes) -> bytes:
    assert jpeg_bytes.startswith(b"\xff\xd8")
    exif_payload = b"Exif\x00\x00FAKE_SECRET_CAMERA_GPS"
    app1 = b"\xff\xe1" + struct.pack(">H", len(exif_payload) + 2) + exif_payload
    com_payload = b"SECRET_COMMENT_METADATA"
    com = b"\xff\xfe" + struct.pack(">H", len(com_payload) + 2) + com_payload
    # Strip any existing APP0 to also test JFIF APP0 re-insertion
    pos = 2
    if jpeg_bytes[2:4] == b"\xff\xe0":
        app0_len = struct.unpack(">H", jpeg_bytes[4:6])[0]
        pos = 4 + app0_len
    return b"\xff\xd8" + app1 + com + jpeg_bytes[pos:]


def test_detect_image_extension_magic_bytes() -> None:
    assert detect_image_extension(_make_png_bytes()) == ".png"
    assert detect_image_extension(_make_jpeg_bytes()) == ".jpg"
    assert detect_image_extension(b"GIF89a\x01\x00\x01\x00") == ".gif"
    assert detect_image_extension(b"RIFF\x00\x00\x00\x00WEBP") == ".webp"
    assert detect_image_extension(b"BM\x00\x00") == ".bmp"
    assert detect_image_extension(b"II*\x00\x08\x00") == ".tiff"
    assert detect_image_extension(b"\x00\x00\x00\x18ftypavif\x00\x00") == ".avif"
    assert detect_image_extension(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>') == ".svg"
    assert detect_image_extension(b"not an image at all") is None


def test_sanitize_png_and_jpeg_preserve_decodability_and_strip_metadata() -> None:
    raw_png = _inject_png_ancillary_chunk(_make_png_bytes(), b"tEXt", b"Author\x00SecretDevice")
    raw_png = _inject_png_ancillary_chunk(raw_png, b"eXIf", b"GPS_LAT_LON_SECRET")
    clean_png = sanitize_png(raw_png)

    assert b"tEXt" not in clean_png
    assert b"eXIf" not in clean_png
    assert b"SecretDevice" not in clean_png
    with Image.open(io.BytesIO(clean_png)) as img:
        assert img.size == (8, 8)
        assert img.format == "PNG"

    raw_jpeg = _inject_jpeg_exif_and_com(_make_jpeg_bytes())
    clean_jpeg = sanitize_jpeg(raw_jpeg)

    assert b"FAKE_SECRET_CAMERA_GPS" not in clean_jpeg
    assert b"SECRET_COMMENT_METADATA" not in clean_jpeg
    assert clean_jpeg[:4] == b"\xff\xd8\xff\xe0"
    assert b"JFIF\x00" in clean_jpeg[:20]
    with Image.open(io.BytesIO(clean_jpeg)) as img:
        assert img.size == (8, 8)
        assert img.format == "JPEG"


async def test_media_cache_manager_ingest_all_five_source_types(tmp_path: Path) -> None:
    cache_dir = tmp_path / "ws" / ".media_cache"
    png_bytes = _make_png_bytes((10, 20, 30))
    jpeg_bytes = _make_jpeg_bytes((40, 50, 60))
    b64_png = base64.b64encode(png_bytes).decode("ascii")

    local_file = tmp_path / "local.png"
    local_file.write_bytes(png_bytes)

    uri_file = tmp_path / "uri_pic.jpg"
    uri_file.write_bytes(jpeg_bytes)

    fetch_calls: list[tuple[str, str]] = []

    async def fake_http_fetcher(url: str, proxy: str, max_bytes: int) -> bytes | None:
        fetch_calls.append((url, proxy))
        return png_bytes

    mgr = MediaCacheManager(cache_dir, http_fetcher=fake_http_fetcher)

    # 1. data URI
    r1 = await mgr.ingest(f"data:image/png;base64,{b64_png}")
    # 2. base64://
    r2 = await mgr.ingest(f"base64://{b64_png}")
    # 3. local path
    r3 = await mgr.ingest(str(local_file))
    # 4. file:// URI
    r4 = await mgr.ingest(uri_file.resolve().as_uri())
    # 5. http(s):// via injected fetcher
    r5 = await mgr.ingest("https://cdn.example.com/pic.png", proxy="http://127.0.0.1:7890")

    assert (
        r1 is not None and r2 is not None and r3 is not None and r4 is not None and r5 is not None
    )
    # Content deduplication: r1, r2, r3, r5 share identical sanitized PNG bytes
    assert r1.filename == r2.filename == r3.filename == r5.filename
    assert r1.relative_path.startswith(".media_cache/img_")
    assert r1.path.is_file()
    assert r4.ext == ".jpg"
    assert r4.path.is_file()
    assert fetch_calls == [("https://cdn.example.com/pic.png", "http://127.0.0.1:7890")]

    hint = format_media_prompt_hint(1, r1.relative_path)
    assert hint == (
        f'[附图 1: {r1.relative_path} — 请按需调用 read_file("{r1.relative_path}") 查看图片内容]'
    )


async def test_media_cache_manager_rejects_bad_magic_oversize_and_no_base64_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache_dir = tmp_path / "ws" / ".media_cache"

    async def oversized_http(url: str, proxy: str, max_bytes: int) -> bytes | None:
        assert max_bytes == MAX_IMAGE_BYTES
        return None  # simulate streaming abort when > 20 MiB

    mgr = MediaCacheManager(cache_dir, http_fetcher=oversized_http)

    bad_b64 = base64.b64encode(b"PLAIN_TEXT_NOT_AN_IMAGE_SECRET_TOKEN").decode("ascii")
    oversize_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"A" * (MAX_IMAGE_BYTES + 10)).decode(
        "ascii"
    )

    with caplog.at_level(logging.DEBUG):
        assert await mgr.ingest(f"data:image/png;base64,{bad_b64}") is None
        assert await mgr.ingest(f"base64://{oversize_b64}") is None
        assert await mgr.ingest("https://example.com/huge.png") is None

    # No base64 payload leaked into logs
    log_text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert bad_b64 not in log_text
    assert oversize_b64[:64] not in log_text
    # No stray files or .tmp files created
    assert not cache_dir.exists() or list(cache_dir.iterdir()) == []


async def test_media_cache_manager_evicts_by_max_files_and_max_bytes(tmp_path: Path) -> None:
    cache_dir = tmp_path / "ws" / ".media_cache"
    mgr = MediaCacheManager(cache_dir, max_files=2, max_bytes_mb=1)

    p1 = await mgr.ingest("base64://" + base64.b64encode(_make_png_bytes((1, 0, 0))).decode())
    assert p1 is not None
    os.utime(p1.path, (1000.0, 1000.0))

    p2 = await mgr.ingest("base64://" + base64.b64encode(_make_png_bytes((0, 1, 0))).decode())
    assert p2 is not None
    os.utime(p2.path, (2000.0, 2000.0))

    p3 = await mgr.ingest("base64://" + base64.b64encode(_make_png_bytes((0, 0, 1))).decode())
    assert p3 is not None

    remaining = {p.name for p in cache_dir.iterdir()}
    assert len(remaining) == 2
    assert p1.filename not in remaining
    assert p2.filename in remaining
    assert p3.filename in remaining

    # Eviction by byte budget
    big_dir = tmp_path / "ws_bytes" / ".media_cache"
    mgr_bytes = MediaCacheManager(big_dir, max_files=100, max_bytes_mb=1)
    big_a = big_dir / "img_old.png"
    big_b = big_dir / "img_new.png"
    big_dir.mkdir(parents=True)
    big_a.write_bytes(b"a" * (700 * 1024))
    os.utime(big_a, (1000.0, 1000.0))
    big_b.write_bytes(b"b" * (700 * 1024))
    os.utime(big_b, (2000.0, 2000.0))

    removed = mgr_bytes.prune()
    assert removed == 1
    assert not big_a.exists()
    assert big_b.exists()


def test_compute_image_ref_digest_does_not_write_to_disk(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "agy_provider.media._decode_base64_image",
        lambda ref: pytest.fail("fingerprinting should not decode images"),
    )
    png_bytes = _make_png_bytes((12, 34, 56))
    b64 = base64.b64encode(png_bytes).decode("ascii")

    d_data = compute_image_ref_digest(f"data:image/png;base64,{b64}")
    d_b64 = compute_image_ref_digest(f"base64://{b64}")
    assert d_data == d_b64
    assert len(d_data) == 64

    d_url1 = compute_image_ref_digest("https://example.com/a.png")
    d_url2 = compute_image_ref_digest("https://example.com/b.png")
    assert d_url1 != d_url2

    # Ensure zero files were created in tmp_path
    assert list(tmp_path.iterdir()) == []


async def test_default_http_fetcher_streaming_oversize_abort_and_proxy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agy_provider.media as media_mod

    png_bytes = _make_png_bytes((77, 88, 99))
    seen_proxies: list[str | None] = []

    class _FakeContent:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def iter_chunked(self, _size: int):
            for chunk in self._chunks:
                yield chunk

    class _FakeResponse:
        def __init__(self, status: int, chunks: list[bytes], headers: dict[str, str] | None = None):
            self.status = status
            self.headers = headers or {}
            self.content = _FakeContent(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url: str, *, headers=None, proxy=None, allow_redirects=True):
            seen_proxies.append(proxy)
            if "oversized" in url:
                big_chunk = b"\x89PNG\r\n\x1a\n" + b"X" * (1024 * 1024)
                return _FakeResponse(200, [big_chunk] * 21)
            if proxy is None:
                return _FakeResponse(502, [])
            return _FakeResponse(200, [png_bytes])

    monkeypatch.setattr(media_mod.aiohttp, "ClientSession", _FakeSession)

    mgr = MediaCacheManager(tmp_path / ".media_cache")
    assert await mgr.ingest("https://example.com/oversized.png") is None
    seen_proxies.clear()

    cached = await mgr.ingest("https://example.com/ok.png", proxy="http://127.0.0.1:7890")
    assert cached is not None
    assert cached.path.is_file()
    assert seen_proxies == [None, "http://127.0.0.1:7890"]


async def test_http_fetcher_ssrf_blocks_metadata_and_definitive_rejects_skip_proxy_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agy_provider.media as media_mod

    png_bytes = _make_png_bytes((11, 22, 33))
    seen_calls: list[tuple[str, str | None]] = []

    class _FakeContent:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def iter_chunked(self, _size: int):
            for chunk in self._chunks:
                yield chunk

    class _FakeResponse:
        def __init__(self, status: int, chunks: list[bytes], headers: dict[str, str] | None = None):
            self.status = status
            self.headers = headers or {}
            self.content = _FakeContent(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url: str, *, headers=None, proxy=None, allow_redirects=False):
            assert allow_redirects is False
            seen_calls.append((url, proxy))
            if "redir-meta" in url:
                return _FakeResponse(
                    302, [], {"Location": "http://169.254.169.254/latest/meta-data/"}
                )
            if "redir-file" in url:
                return _FakeResponse(302, [], {"Location": "file:///etc/passwd"})
            if "missing" in url:
                return _FakeResponse(404, [])
            if "oversize" in url:
                return _FakeResponse(200, [], {"Content-Length": str(MAX_IMAGE_BYTES + 1)})
            return _FakeResponse(200, [png_bytes])

    monkeypatch.setattr(media_mod.aiohttp, "ClientSession", _FakeSession)

    mgr = MediaCacheManager(tmp_path / ".media_cache")

    # Direct cloud metadata IP blocked before any HTTP call
    assert (
        await mgr.ingest("http://169.254.169.254/latest/meta-data/", proxy="http://127.0.0.1:7890")
        is None
    )
    assert seen_calls == []

    # Redirect to metadata IP or file:// blocked immediately without proxy retry
    assert await mgr.ingest("https://example.com/redir-meta", proxy="http://127.0.0.1:7890") is None
    assert seen_calls == [("https://example.com/redir-meta", None)]
    seen_calls.clear()

    assert await mgr.ingest("https://example.com/redir-file", proxy="http://127.0.0.1:7890") is None
    assert seen_calls == [("https://example.com/redir-file", None)]
    seen_calls.clear()

    # Definitive 404 / oversize does NOT wastefully retry via proxy
    assert (
        await mgr.ingest("https://example.com/missing.png", proxy="http://127.0.0.1:7890") is None
    )
    assert seen_calls == [("https://example.com/missing.png", None)]
    seen_calls.clear()

    assert (
        await mgr.ingest("https://example.com/oversize.png", proxy="http://127.0.0.1:7890") is None
    )
    assert seen_calls == [("https://example.com/oversize.png", None)]
    seen_calls.clear()

    # Local OneBot/NapCat HTTP endpoint (127.0.0.1) remains allowed
    local_ok = await mgr.ingest("http://127.0.0.1:8080/onebot/img.png")
    assert local_ok is not None
    assert seen_calls == [("http://127.0.0.1:8080/onebot/img.png", None)]

    # UNC file:// digest matches //server/share path
    assert compute_image_ref_digest("file://fileserver/share/pic.png") == compute_image_ref_digest(
        "//fileserver/share/pic.png"
    )


async def test_safe_resolver_blocks_ssrf_fails_closed_on_dns_and_enforces_proxy_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    import aiohttp

    import agy_provider.media as media_mod

    resolver = media_mod._SafeResolver()

    # 1. _SafeResolver blocks link-local/cloud-metadata IP resolved via DNS
    async def fake_resolve_meta(self, host: str, port: int = 0, family=socket.AF_UNSPEC):
        return [
            {
                "hostname": host,
                "host": "169.254.169.254",
                "port": port,
                "family": 2,
                "proto": 6,
                "flags": 0,
            }
        ]

    monkeypatch.setattr(aiohttp.DefaultResolver, "resolve", fake_resolve_meta)
    with pytest.raises(media_mod._BlockedTargetError, match="Blocked SSRF"):
        await resolver.resolve("evil-rebind.example", 80)

    # 2. _SafeResolver fails closed on DNS failure (never silently passes through)
    async def fake_resolve_fail(self, host: str, port: int = 0, family=socket.AF_UNSPEC):
        raise socket.gaierror("DNS lookup failed")

    monkeypatch.setattr(aiohttp.DefaultResolver, "resolve", fake_resolve_fail)
    with pytest.raises(socket.gaierror):
        await resolver.resolve("nonexistent.invalid", 80)

    # 3. _default_http_fetcher binds _SafeResolver to TCPConnector:
    #    - Without proxy: DNS failure & 0.0.0.0 fail closed.
    #    - With explicit proxy: local DNS failure / 0.0.0.0 pollution falls back to proxy,
    #      while confirmed cloud metadata (169.254.169.254) STILL hard-blocks proxy too!
    png_bytes = _make_png_bytes((22, 44, 66))
    seen_connectors: list[Any] = []
    seen_proxy_gets: list[tuple[str, str | None]] = []

    class _CheckingSession:
        def __init__(self, *args, connector=None, **kwargs) -> None:
            seen_connectors.append(connector)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url: str, *, headers=None, proxy=None, allow_redirects=False):
            seen_proxy_gets.append((url, proxy))
            if proxy is None:
                raise socket.gaierror("DNS failure")

            class _OkContent:
                async def iter_chunked(self, _size: int):
                    yield png_bytes

            class _OkResp:
                status = 200
                headers: dict[str, str] = {}
                content = _OkContent()

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

            return _OkResp()

    monkeypatch.setattr(media_mod.aiohttp, "ClientSession", _CheckingSession)

    # 3a. No proxy -> DNS failure fails closed
    mgr = MediaCacheManager(tmp_path / ".media_cache")
    assert await mgr.ingest("https://nonexistent.invalid/pic.png") is None
    assert len(seen_connectors) == 1
    assert isinstance(seen_connectors[0]._resolver, media_mod._SafeResolver)
    assert seen_proxy_gets == [("https://nonexistent.invalid/pic.png", None)]

    # 3b. With explicit proxy -> local DNS failure falls back to proxy (domestic/GFW case)
    seen_proxy_gets.clear()
    cached_via_proxy = await mgr.ingest(
        "https://overseas-cdn.example/pic.png", proxy="http://127.0.0.1:7897"
    )
    assert cached_via_proxy is not None
    assert seen_proxy_gets == [
        ("https://overseas-cdn.example/pic.png", None),
        ("https://overseas-cdn.example/pic.png", "http://127.0.0.1:7897"),
    ]

    # 3c. Local DNS polluted to 0.0.0.0 -> direct blocked, but falls back to explicit proxy
    async def fake_resolve_zero(self, host: str, port: int = 0, family=socket.AF_UNSPEC):
        return [
            {
                "hostname": host,
                "host": "0.0.0.0",
                "port": port,
                "family": 2,
                "proto": 6,
                "flags": 0,
            }
        ]

    monkeypatch.setattr(aiohttp.DefaultResolver, "resolve", fake_resolve_zero)
    with pytest.raises(media_mod._BlockedTargetError) as exc_zero:
        await resolver.resolve("polluted.example", 443)
    assert exc_zero.value.definitive is False

    seen_proxy_gets.clear()
    cached_polluted = await mgr.ingest(
        "https://polluted.example/pic.png", proxy="http://127.0.0.1:7897"
    )
    assert cached_polluted is not None
    assert seen_proxy_gets[-1] == ("https://polluted.example/pic.png", "http://127.0.0.1:7897")

    # 3d. Proxy target resolving to metadata IP -> hard-blocked BEFORE any HTTP request via proxy
    seen_proxy_gets.clear()

    class _FailDirect502Session:
        def __init__(self, *args, connector=None, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url: str, *, headers=None, proxy=None, allow_redirects=False):
            seen_proxy_gets.append((url, proxy))

            class _Resp:
                status = 502
                headers: dict[str, str] = {}

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

            return _Resp()

    monkeypatch.setattr(aiohttp.DefaultResolver, "resolve", fake_resolve_meta)
    monkeypatch.setattr(media_mod.aiohttp, "ClientSession", _FailDirect502Session)
    assert await mgr.ingest("https://rebind.example/pic.png", proxy="http://127.0.0.1:7890") is None
    # Proxy hop must NEVER execute session.get when target DNS resolves to 169.254.169.254
    assert all(p is None for _, p in seen_proxy_gets)


def test_orphan_grace_is_independent_of_warm_session_retention(tmp_path: Path) -> None:
    import os
    import time

    orphan = tmp_path / "s_old" / "turn_old"
    recent = tmp_path / "s_recent" / "turn_recent"
    empty = tmp_path / "s_empty"
    now = time.time()
    for path, age in [(orphan, 4000), (recent, 3000), (empty, 4000)]:
        path.mkdir(parents=True)
        os.utime(path, (now - age, now - age))
    MediaCacheManager(
        tmp_path / "s_current", prune_root=tmp_path, empty_dir_grace_seconds=7200
    ).prune()
    assert not orphan.exists()
    assert recent.exists()
    assert empty.exists()


def test_media_cache_prune_preserves_recent_and_protected_empty_session_dirs(
    tmp_path: Path,
) -> None:
    import os
    import time

    sessions_root = tmp_path / "media_sessions"
    sess_a = sessions_root / "s_active_a"
    sess_b_recent = sessions_root / "s_concurrent_b"
    sess_c_protected_old = sessions_root / "s_warm_c"
    sess_d_stale_empty = sessions_root / "s_stale_d"
    for d in (sess_a, sess_b_recent, sess_c_protected_old, sess_d_stale_empty):
        d.mkdir(parents=True, exist_ok=True)

    old_ts = time.time() - 7200.0
    os.utime(sess_c_protected_old, (old_ts, old_ts))
    os.utime(sess_d_stale_empty, (old_ts, old_ts))

    mgr = MediaCacheManager(
        sess_a,
        prune_root=sessions_root,
        protected_dirs=(sess_c_protected_old,),
        empty_dir_grace_seconds=3600.0,
    )
    mgr.prune()

    assert sess_a.is_dir()
    assert sess_b_recent.is_dir()
    assert sess_c_protected_old.is_dir()
    assert not sess_d_stale_empty.exists()


async def test_jpeg_exif_orientation_transposed_and_stripped_while_orientation_1_keeps_dims(
    tmp_path: Path,
) -> None:
    """Phone vertical JPEG (EXIF Orientation=6) is rotated upright before EXIF is stripped."""
    from PIL import Image

    # Landscape 40x20 pixels tagged with EXIF Orientation=6 (90 deg CW -> upright 20x40)
    raw_rotated = tmp_path / "phone_vertical.jpg"
    exif_6 = Image.Exif()
    exif_6[274] = 6
    Image.new("RGB", (40, 20), color=(12, 34, 56)).save(
        raw_rotated, format="JPEG", exif=exif_6.tobytes()
    )

    # Normal Orientation=1 JPEG stays 40x20 with EXIF stripped
    raw_normal = tmp_path / "normal.jpg"
    exif_1 = Image.Exif()
    exif_1[274] = 1
    Image.new("RGB", (40, 20), color=(90, 80, 70)).save(
        raw_normal, format="JPEG", exif=exif_1.tobytes()
    )

    mgr = MediaCacheManager(tmp_path / "cache")
    cached_rot = await mgr.ingest(str(raw_rotated))
    cached_norm = await mgr.ingest(str(raw_normal))
    assert cached_rot is not None
    assert cached_norm is not None

    with Image.open(cached_rot.path) as im_rot:
        assert im_rot.size == (20, 40)
        assert im_rot.getexif().get(274) is None

    with Image.open(cached_norm.path) as im_norm:
        assert im_norm.size == (40, 20)
        assert im_norm.getexif().get(274) is None
