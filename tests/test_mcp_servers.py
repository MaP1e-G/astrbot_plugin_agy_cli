from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest
from PIL import Image


def _make_png_bytes(
    width: int = 32, height: int = 32, color: tuple[int, int, int] = (200, 30, 30)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_oversized_png_bytes(min_bytes: int = 520_000) -> bytes:
    """Create a valid high-entropy RGBA PNG guaranteed to exceed 500 KB before compression."""
    width, height = 900, 900
    raw_pixels = os.urandom(width * height * 4)
    img = Image.frombytes("RGBA", (width, height), raw_pixels)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    assert len(data) > min_bytes
    return data


def _make_small_bmp_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (48, 48), color=(0, 128, 255)).save(buf, format="BMP")
    return buf.getvalue()


def _make_small_animated_gif_bytes() -> bytes:
    f1 = Image.new("RGBA", (40, 40), color=(255, 0, 0, 128))
    f2 = Image.new("RGBA", (40, 40), color=(0, 0, 255, 255))
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], loop=0, duration=100)
    return buf.getvalue()


class _FakeSerpApiTransport:
    def __init__(
        self,
        *,
        upload_responses: list[tuple[int, dict[str, Any]]] | None = None,
        search_responses: list[tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.upload_calls: list[tuple[str, bytes]] = []
        self.search_calls: list[dict[str, str]] = []
        self._upload_responses = list(upload_responses or [])
        self._search_responses = list(search_responses or [])

    async def upload_image(self, api_key: str, image_bytes: bytes) -> tuple[int, dict[str, Any]]:
        self.upload_calls.append((api_key, image_bytes))
        if self._upload_responses:
            return self._upload_responses.pop(0)
        return 200, {"image_id": "img_id_123"}

    async def search_lens(self, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        self.search_calls.append(dict(params))
        if self._search_responses:
            return self._search_responses.pop(0)
        return 200, {
            "visual_matches": [
                {
                    "title": "Sample Artwork",
                    "link": "https://example.com/art/1",
                    "source": "ExampleSite",
                    "thumbnail": "https://example.com/thumb/1.jpg",
                }
            ]
        }


async def test_google_lens_relative_path_inside_media_cache_and_structured_results(
    tmp_path: Path,
) -> None:
    from mcp_servers.google_lens_server import run_google_lens_search

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)
    png_bytes = _make_png_bytes()
    (cache_dir / "img_ok.png").write_bytes(png_bytes)

    transport = _FakeSerpApiTransport(
        upload_responses=[(200, {"image_id": "id_abc"})],
        search_responses=[
            (
                200,
                {
                    "visual_matches": [
                        {
                            "title": "No Link Should Skip",
                            "link": "",
                            "source": "Skip",
                        },
                        {
                            "title": "Valid Match 1",
                            "link": "https://example.com/1",
                            "source": "Pixiv",
                            "thumbnail": "https://example.com/t1.jpg",
                            "price": {"value": "$10"},
                        },
                        {
                            "title": "Valid Match 2",
                            "link": "https://example.com/2",
                            "source": "Twitter",
                            "thumbnail": "https://example.com/t2.jpg",
                        },
                    ]
                },
            )
        ],
    )

    result = await run_google_lens_search(
        ".media_cache/img_ok.png",
        search_type="all",
        language="zh-cn",
        max_results=1,
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )

    assert result["ok"] is True
    assert result["total_results"] == 1
    assert len(result["results"]) == 1
    assert result["results"][0]["title"] == "Valid Match 1"
    assert result["results"][0]["link"] == "https://example.com/1"
    assert result["results"][0]["source"] == "Pixiv"

    assert len(transport.upload_calls) == 1
    assert transport.upload_calls[0] == ("serp_secret_key_1", png_bytes)
    assert len(transport.search_calls) == 1
    assert transport.search_calls[0]["image_id"] == "id_abc"
    assert transport.search_calls[0]["engine"] == "google_lens"
    assert transport.search_calls[0]["hl"] == "zh-cn"


@pytest.mark.parametrize(
    "bad_ref",
    [
        "../outside.png",
        ".media_cache/../outside.png",
        r".media_cache\..\..\outside.png",
        "/etc/passwd",
        r"C:\Windows\System32\drivers\etc\hosts",
        "file:///C:/secret.png",
    ],
)
async def test_google_lens_rejects_traversal_and_absolute_paths(
    tmp_path: Path, bad_ref: str
) -> None:
    from mcp_servers.google_lens_server import run_google_lens_search

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)
    (tmp_path / "ws" / "outside.png").write_bytes(_make_png_bytes())

    transport = _FakeSerpApiTransport()
    result = await run_google_lens_search(
        bad_ref,
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )

    assert result["ok"] is False
    assert result["error_code"] == "path_denied"
    assert len(transport.upload_calls) == 0
    assert len(transport.search_calls) == 0


async def test_google_lens_file_not_found(tmp_path: Path) -> None:
    from mcp_servers.google_lens_server import run_google_lens_search

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)

    transport = _FakeSerpApiTransport()
    missing = await run_google_lens_search(
        "does_not_exist.png",
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert missing["ok"] is False
    assert missing["error_code"] == "file_not_found"
    assert len(transport.upload_calls) == 0


async def test_google_lens_symlink_escape_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_servers.google_lens_server import run_google_lens_search

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)
    outside = tmp_path / "secret.png"
    outside.write_bytes(_make_png_bytes())

    escape_link = cache_dir / "link.png"
    try:
        escape_link.symlink_to(outside)
    except OSError:
        # Unprivileged Windows cannot create file symlinks; simulate target escaping cache_root.
        escape_link.write_bytes(_make_png_bytes())
        orig_resolve = Path.resolve

        def _fake_resolve(self: Path, strict: bool = False) -> Path:
            if self.name == "link.png":
                return outside
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", _fake_resolve)

    transport = _FakeSerpApiTransport()
    denied = await run_google_lens_search(
        "link.png",
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert denied["ok"] is False
    assert denied["error_code"] == "path_denied"
    assert len(transport.upload_calls) == 0


async def test_google_lens_compresses_oversized_png_and_small_unsupported_raster_to_jpeg(
    tmp_path: Path,
) -> None:
    from mcp_servers.google_lens_server import SERPAPI_MAX_UPLOAD_BYTES, run_google_lens_search

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)

    oversized_png = _make_oversized_png_bytes()
    small_bmp = _make_small_bmp_bytes()
    small_gif = _make_small_animated_gif_bytes()
    assert len(small_bmp) < SERPAPI_MAX_UPLOAD_BYTES
    assert len(small_gif) < SERPAPI_MAX_UPLOAD_BYTES

    (cache_dir / "big.png").write_bytes(oversized_png)
    (cache_dir / "small.bmp").write_bytes(small_bmp)
    (cache_dir / "anim.gif").write_bytes(small_gif)

    transport = _FakeSerpApiTransport()
    for fname in ("big.png", "small.bmp", "anim.gif"):
        res = await run_google_lens_search(
            fname,
            cache_dir=cache_dir,
            api_keys=["serp_secret_key_1"],
            transport=transport,
        )
        assert res["ok"] is True

    assert len(transport.upload_calls) == 3
    for _, uploaded in transport.upload_calls:
        assert len(uploaded) <= SERPAPI_MAX_UPLOAD_BYTES
        assert uploaded.startswith(b"\xff\xd8\xff")
        with Image.open(io.BytesIO(uploaded)) as img:
            assert img.format == "JPEG"


async def test_google_lens_rejects_svg_without_upload_and_handles_image_too_large(
    tmp_path: Path,
) -> None:
    from mcp_servers.google_lens_server import run_google_lens_search

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)
    svg_bytes = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
        b'<rect width="100" height="100" fill="red"/></svg>'
    )
    (cache_dir / "vector.svg").write_bytes(svg_bytes)
    (cache_dir / "valid.png").write_bytes(_make_png_bytes(width=300, height=300))

    transport = _FakeSerpApiTransport()

    svg_res = await run_google_lens_search(
        ".media_cache/vector.svg",
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert svg_res["ok"] is False
    assert svg_res["error_code"] == "unsupported_image_format"
    assert len(transport.upload_calls) == 0

    too_large_res = await run_google_lens_search(
        "valid.png",
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
        max_upload_bytes=10,
    )
    assert too_large_res["ok"] is False
    assert too_large_res["error_code"] == "image_too_large"
    assert len(transport.upload_calls) == 0


async def test_google_lens_missing_api_key_and_multi_key_rotation_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_servers.google_lens_server import run_google_lens_search, search_image_by_lens

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "img.png").write_bytes(_make_png_bytes())

    monkeypatch.setenv("AGY_MEDIA_CACHE_DIR", str(cache_dir))
    monkeypatch.delenv("SERPAPI_API_KEYS", raising=False)

    missing_json = await search_image_by_lens(".media_cache/img.png")
    missing_data = json.loads(missing_json)
    assert missing_data["ok"] is False
    assert missing_data["error_code"] == "missing_api_key"

    # Key 1 hits 429 on search, Key 2 succeeds
    secret1 = "super_secret_serp_key_one_1234"
    secret2 = "super_secret_serp_key_two_5678"
    rotate_transport = _FakeSerpApiTransport(
        upload_responses=[
            (200, {"image_id": "up_1"}),
            (200, {"image_id": "up_2"}),
        ],
        search_responses=[
            (429, {"error": f"Rate limit exceeded for {secret1}"}),
            (
                200,
                {
                    "exact_matches": [
                        {
                            "title": "Exact Match Hit",
                            "link": "https://example.com/exact",
                            "source": "Zerochan",
                        }
                    ]
                },
            ),
        ],
    )

    ok_res = await run_google_lens_search(
        "img.png",
        search_type="exact_matches",
        cache_dir=cache_dir,
        api_keys=[secret1, secret2],
        transport=rotate_transport,
    )
    assert ok_res["ok"] is True
    assert ok_res["results"][0]["title"] == "Exact Match Hit"
    assert [k for k, _ in rotate_transport.upload_calls] == [secret1, secret2]

    # http(s) URL skips upload, goes straight to search_lens; upstream error is redacted
    url_error_transport = _FakeSerpApiTransport(
        search_responses=[(500, {"error": f"bad gateway api_key={secret1}"})]
    )
    url_err_res = await run_google_lens_search(
        "https://example.com/public.jpg",
        cache_dir=cache_dir,
        api_keys=[secret1, secret2],
        transport=url_error_transport,
    )
    assert url_err_res["ok"] is False
    assert url_err_res["error_code"] == "upstream_error"
    assert secret1 not in url_err_res["message"]
    assert len(url_error_transport.upload_calls) == 0
    assert len(url_error_transport.search_calls) == 1

    exhausted_local_transport = _FakeSerpApiTransport(
        upload_responses=[
            (429, {"error": f"quota error {secret1}"}),
            (403, {"error": f"forbidden {secret2}"}),
        ]
    )
    exhausted_local = await run_google_lens_search(
        "img.png",
        cache_dir=cache_dir,
        api_keys=[secret1, secret2],
        transport=exhausted_local_transport,
    )
    assert exhausted_local["ok"] is False
    assert exhausted_local["error_code"] == "quota_exhausted"
    assert secret1 not in exhausted_local["message"]
    assert secret2 not in exhausted_local["message"]


async def test_google_lens_http_url_bypasses_local_read_and_no_results_is_ok(
    tmp_path: Path,
) -> None:
    from mcp_servers.google_lens_server import run_google_lens_search

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)

    transport = _FakeSerpApiTransport(
        search_responses=[
            (200, {"error": "Google Lens hasn't returned any results for this query."})
        ]
    )
    res = await run_google_lens_search(
        "https://cdn.example.com/pic.png",
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert res["ok"] is True
    assert res["total_results"] == 0
    assert res["results"] == []
    assert len(transport.upload_calls) == 0
    assert transport.search_calls[0]["url"] == "https://cdn.example.com/pic.png"
    assert "image_id" not in transport.search_calls[0]


async def test_google_lens_rejects_nul_byte_and_catches_decompression_bomb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    import mcp_servers.google_lens_server as lens_mod
    from mcp_servers.google_lens_server import run_google_lens_search

    cache_dir = tmp_path / "ws" / ".media_cache"
    cache_dir.mkdir(parents=True)
    sample = cache_dir / "huge_bomb.bmp"
    sample.write_bytes(b"BM" + b"\x00" * 64)

    transport = _FakeSerpApiTransport()

    # NUL byte in image_ref must cleanly return path_denied (not unhandled ValueError)
    nul_res = await run_google_lens_search(
        "huge_bomb.bmp\x00.png",
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert nul_res["ok"] is False
    assert nul_res["error_code"] == "path_denied"
    assert len(transport.upload_calls) == 0

    # DecompressionBombError (inherits Exception, not OSError) maps cleanly to image_too_large
    def raise_bomb(*_args: Any, **_kwargs: Any) -> Any:
        raise Image.DecompressionBombError("Image size exceeds limit")

    monkeypatch.setattr(lens_mod.Image, "open", raise_bomb)
    bomb_res = await run_google_lens_search(
        "huge_bomb.bmp",
        cache_dir=cache_dir,
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert bomb_res["ok"] is False
    assert bomb_res["error_code"] == "image_too_large"
    assert len(transport.upload_calls) == 0


async def test_google_lens_enforces_per_session_media_dir_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_servers.google_lens_server import run_google_lens_search

    shared_cache = tmp_path / "ws" / ".media_cache"
    shared_cache.mkdir(parents=True)
    (shared_cache / "shared_other.png").write_bytes(_make_png_bytes(16, 16))

    sessions_root = tmp_path / "data" / "media_sessions"
    sess_a = sessions_root / "s_aaaa"
    sess_b = sessions_root / "s_bbbb"
    sess_a.mkdir(parents=True)
    sess_b.mkdir(parents=True)
    (sess_a / "a.png").write_bytes(_make_png_bytes(16, 16))
    (sess_b / "b_secret.png").write_bytes(_make_png_bytes(16, 16))

    monkeypatch.setenv("AGY_MEDIA_CACHE_DIR", str(shared_cache))
    monkeypatch.setenv("AGY_MEDIA_SESSION_DIR", str(sess_a))

    transport = _FakeSerpApiTransport(
        upload_responses=[(200, {"image_id": "img_a"})],
        search_responses=[
            (200, {"visual_matches": [{"title": "Session A Hit", "link": "https://a.example"}]})
        ],
    )

    # Session A can read its own image
    ok_res = await run_google_lens_search(
        "a.png",
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert ok_res["ok"] is True
    assert ok_res["results"][0]["title"] == "Session A Hit"

    # Session A CANNOT read Session B's image or shared root image
    cross_res = await run_google_lens_search(
        "../s_bbbb/b_secret.png",
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert cross_res["ok"] is False
    assert cross_res["error_code"] == "path_denied"

    other_res = await run_google_lens_search(
        "b_secret.png",
        api_keys=["serp_secret_key_1"],
        transport=transport,
    )
    assert other_res["ok"] is False
    assert other_res["error_code"] == "file_not_found"


def _create_sample_memes_db(db_path: Path) -> None:
    import sqlite3

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE memes ("
            "title TEXT PRIMARY KEY, "
            "slug TEXT, "
            "tags TEXT, "
            "usage TEXT, "
            "origin TEXT, "
            "other TEXT, "
            "summary TEXT)"
        )
        conn.executemany(
            "INSERT INTO memes (title, slug, tags, usage, origin, other, summary) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "遥遥领先",
                    "yaoyao-lingxian",
                    "数码、发布会",
                    "用于调侃某事物明显超越同类。",
                    "源自手机发布会高频金句。",
                    "",
                    "形容大幅领先。",
                ),
                (
                    "你是什么冠军",
                    "ni-shi-shenme-guanjun",
                    "游戏、弹幕",
                    "用于反问或整活接梗。",
                    "源自电竞比赛弹幕名场面。",
                    "",
                    "调侃语气提问对方战绩。",
                ),
                (
                    "电子榨菜",
                    "dianzi-zhacai",
                    "日常、下饭",
                    "指吃饭时必看的下饭视频或剧集。",
                    "网络日常高频用语。",
                    "",
                    "下饭视频的比喻。",
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()


async def test_memewiki_local_sqlite_exact_and_fuzzy_hits_with_special_path_and_zero_lock(
    tmp_path: Path,
) -> None:
    from mcp_servers.memewiki_server import run_meme_query

    special_dir = tmp_path / "cache folder #1"
    db_path = special_dir / "memes #test.db"
    replacement_path = special_dir / "memes_new.db"
    _create_sample_memes_db(db_path)
    _create_sample_memes_db(replacement_path)

    api_calls: list[tuple[str, int, float]] = []

    async def _unexpected_api(term: str, limit: int, timeout: float) -> tuple[int, dict[str, Any]]:
        api_calls.append((term, limit, timeout))
        return 200, {"items": []}

    exact = await run_meme_query(
        "遥遥领先",
        limit=5,
        db_path=db_path,
        api_fetcher=_unexpected_api,
    )
    assert exact["ok"] is True
    assert exact["source"] == "local_sqlite"
    assert exact["total_results"] == 1
    assert exact["results"][0]["title"] == "遥遥领先"
    assert exact["results"][0]["slug"] == "yaoyao-lingxian"
    assert exact["results"][0]["tags"] == ["数码", "发布会"]
    assert "发布" in exact["results"][0]["origin"]
    assert api_calls == []

    # Fuzzy / instr hit when full title appears inside query, plus LIKE on tags/summary
    fuzzy_sentence = await run_meme_query(
        "请问你是什么冠军啊",
        limit=3,
        db_path=db_path,
        api_fetcher=_unexpected_api,
    )
    assert fuzzy_sentence["ok"] is True
    assert fuzzy_sentence["source"] == "local_sqlite"
    assert fuzzy_sentence["results"][0]["title"] == "你是什么冠军"

    fuzzy_like = await run_meme_query(
        "下饭",
        limit=3,
        db_path=db_path,
        api_fetcher=_unexpected_api,
    )
    assert fuzzy_like["ok"] is True
    assert fuzzy_like["source"] == "local_sqlite"
    assert fuzzy_like["results"][0]["title"] == "电子榨菜"
    assert api_calls == []

    # Immediately replacing/renaming the DB file on Windows MUST succeed (no persistent handle lock)
    replacement_path.replace(db_path)
    assert db_path.exists()
    assert not replacement_path.exists()


async def test_memewiki_local_miss_and_missing_db_fallback_to_public_api(
    tmp_path: Path,
) -> None:
    from mcp_servers.memewiki_server import run_meme_query

    db_path = tmp_path / "memes.db"
    _create_sample_memes_db(db_path)

    captured: list[tuple[str, int, float]] = []

    async def _fake_api(term: str, limit: int, timeout: float) -> tuple[int, dict[str, Any]]:
        captured.append((term, limit, timeout))
        return 200, {
            "items": [
                {
                    "title": "草",
                    "slug": "cao",
                    "tags": ["日语", "弹幕"],
                    "summary": "表示大笑。",
                    "usage": "觉得好笑时直接发一个「草」。",
                    "origin": "日语 w（笑）像草。",
                }
            ]
        }

    # 1. Local miss falls back to cnmeme.wiki API with 3.0s timeout
    hit = await run_meme_query(
        "草",
        limit=5,
        db_path=db_path,
        api_fetcher=_fake_api,
    )
    assert hit["ok"] is True
    assert hit["source"] == "cnmeme_api"
    assert hit["total_results"] == 1
    assert hit["results"][0]["title"] == "草"
    assert hit["results"][0]["tags"] == ["日语", "弹幕"]
    assert captured == [("草", 5, 3.0)]

    # 2. Missing DB path falls back to API seamlessly
    missing_db = tmp_path / "nonexistent.db"
    hit2 = await run_meme_query(
        "草",
        limit=2,
        db_path=missing_db,
        api_fetcher=_fake_api,
    )
    assert hit2["ok"] is True
    assert hit2["source"] == "cnmeme_api"
    assert captured[-1] == ("草", 2, 3.0)


async def test_memewiki_api_miss_timeout_and_upstream_error_degrade_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_servers.memewiki_server import query_meme, run_meme_query

    missing_db = tmp_path / "absent.db"

    async def _empty_api(term: str, limit: int, timeout: float) -> tuple[int, dict[str, Any]]:
        del term, limit, timeout
        return 200, {"items": []}

    miss = await run_meme_query("不存在的神秘词汇", db_path=missing_db, api_fetcher=_empty_api)
    assert miss["ok"] is True
    assert miss["results"] == []
    assert miss["total_results"] == 0

    async def _timeout_api(term: str, limit: int, timeout: float) -> tuple[int, dict[str, Any]]:
        del term, limit, timeout
        raise TimeoutError("request timed out")

    timed_out = await run_meme_query("热梗", db_path=missing_db, api_fetcher=_timeout_api)
    assert timed_out["ok"] is False
    assert timed_out["error_code"] == "timeout"

    async def _broken_api(term: str, limit: int, timeout: float) -> tuple[int, dict[str, Any]]:
        del term, limit, timeout
        return 503, {"error": "service unavailable"}

    upstream_err = await run_meme_query("热梗", db_path=missing_db, api_fetcher=_broken_api)
    assert upstream_err["ok"] is False
    assert upstream_err["error_code"] == "upstream_error"

    # Tool entrypoint must handle invalid/empty terms cleanly without raising
    monkeypatch.setenv("MEMEWIKI_DB_PATH", str(missing_db))
    empty_json = await query_meme("   ")
    empty_parsed = json.loads(empty_json)
    assert empty_parsed["ok"] is True
    assert empty_parsed["results"] == []


def test_v1b_hot_attach_discovery_and_settings_policy(tmp_path: Path) -> None:
    from agy_provider.security import (
        McpDiscoveryRoots,
        build_settings_dict,
        discover_mcp_servers,
        init_workspace,
        validate_clean_workspace,
    )

    ws = tmp_path / "ws"
    ws_paths = init_workspace(ws)
    validate_clean_workspace(ws)

    repo_root = Path(__file__).resolve().parent.parent
    lens_script = repo_root / "mcp_servers" / "google_lens_server.py"
    meme_script = repo_root / "mcp_servers" / "memewiki_server.py"
    assert lens_script.is_file()
    assert meme_script.is_file()

    ws_paths.mcp_config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "google_lens": {
                        "command": "python",
                        "args": [str(lens_script)],
                        "env": {
                            "AGY_MEDIA_CACHE_DIR": str(ws_paths.media_cache_dir),
                            "SERPAPI_API_KEYS": "",
                        },
                    },
                    "memewiki": {
                        "command": "python",
                        "args": [str(meme_script)],
                        "env": {"MEMEWIKI_DB_PATH": str(tmp_path / "memes.db")},
                    },
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    roots = McpDiscoveryRoots(
        workspace_dir=ws,
        global_config_dir=tmp_path / "isolated_global_cfg",
        builtin_plugins_dir=tmp_path / "isolated_builtin_plugins",
        global_settings_path=tmp_path / "isolated_global_settings.json",
    )
    discovered = discover_mcp_servers(roots)
    assert discovered.server_ids == frozenset({"google_lens", "memewiki"})

    # 1. Default safe mode: enabled_mcp_servers == () -> deny mcp(*)
    s_none = build_settings_dict(
        workspace_dir=ws,
        enabled_mcp_servers=(),
        discovered_mcp_ids=discovered.server_ids,
    )
    assert "mcp(*)" in s_none["permissions"]["deny"]
    assert not any(rule.startswith("mcp(") for rule in s_none["permissions"]["allow"])

    # 2. Allow google_lens only -> memewiki explicitly denied
    s_lens = build_settings_dict(
        workspace_dir=ws,
        enabled_mcp_servers=("google_lens",),
        discovered_mcp_ids=discovered.server_ids,
    )
    assert "mcp(google_lens/*)" in s_lens["permissions"]["allow"]
    assert "mcp(memewiki/*)" in s_lens["permissions"]["deny"]

    # 3. Allow both -> both allowed, neither denied
    s_both = build_settings_dict(
        workspace_dir=ws,
        enabled_mcp_servers=("google_lens", "memewiki"),
        discovered_mcp_ids=discovered.server_ids,
    )
    assert "mcp(google_lens/*)" in s_both["permissions"]["allow"]
    assert "mcp(memewiki/*)" in s_both["permissions"]["allow"]
    assert "mcp(google_lens/*)" not in s_both["permissions"]["deny"]
    assert "mcp(memewiki/*)" not in s_both["permissions"]["deny"]
    assert "mcp(*)" not in s_both["permissions"]["deny"]

    # Mutating workspace mcp_config.json changes sources_hash for hot-reload detection
    ws_paths.mcp_config_path.write_text('{"mcpServers": {"memewiki": {"command": "python"}}}\n')
    discovered_after = discover_mcp_servers(roots)
    assert discovered_after.sources_hash != discovered.sources_hash
