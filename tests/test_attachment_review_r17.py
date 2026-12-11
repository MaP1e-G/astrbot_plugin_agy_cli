"""R17 regression tests for image streaming buffering, case-insensitivity, JSON paths, and URLs."""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path

import pytest
from PIL import Image

from agy_provider.config import AgyProviderError
from agy_provider.protocol import sanitize_internal_media_paths
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events

_REL = "media_sessions/s_test/turn_1/att_1_0123456789abcdef.wav"


def _make_wav(path: Path) -> Path:
    data = b"\x00\x00" * 80
    fmt_body = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    data_chunk = b"data" + struct.pack("<I", len(data)) + data
    riff = b"RIFF" + struct.pack("<I", 4 + len(fmt_chunk) + len(data_chunk)) + b"WAVE"
    path.write_bytes(riff + fmt_chunk + data_chunk)
    return path


def _make_png(path: Path) -> Path:
    Image.new("RGB", (4, 4), color=(10, 20, 30)).save(path)
    return path


def _extract_prompt_read_path(prompt: str) -> str:
    match = re.search(r'read_file\("([^"\n]+)"\)', prompt)
    assert match is not None, f"expected read_file hint in prompt: {prompt!r}"
    return match.group(1)


# ---------------------------------------------------------------------------
# R17-01: Pure image streaming turns must not leak cached path in is_chunk deltas
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("split_path", [False, True])
async def test_r17_01_pure_image_streaming_buffers_and_hides_cached_path(
    tmp_path: Path, split_path: bool
) -> None:
    root = tmp_path / "img_root"
    root.mkdir()
    img = _make_png(root / "pic.png")

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        cached_path = _extract_prompt_read_path(prompt)
        response = f"before {cached_path} after"
        if split_path:
            cut = response.index("media_sessions") + 6
            chunks = [response[:cut], response[cut:]]
        else:
            chunks = [response]
        for event in _success_events(response, chunks=chunks):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(root, factory)
    try:
        chunks = [
            res
            async for res in provider.text_chat_stream(
                prompt="describe",
                session_id="s_img",
                image_urls=[str(img)],
            )
        ]
        streamed_deltas = [r.completion_text for r in chunks if r.is_chunk and r.completion_text]
        all_texts = [r.completion_text for r in chunks if r.completion_text]
        assert all_texts
        for text in (*streamed_deltas, "".join(streamed_deltas), *all_texts):
            assert "media_sessions" not in text.lower()
            assert "img_" not in text
            assert "img_root" not in text
            assert str(root) not in text
        assert chunks[-1].is_chunk is False
        assert chunks[-1].completion_text == "before after"
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_r17_01_plain_text_turn_still_streams_incrementally(tmp_path: Path) -> None:
    async def factory(*args, **kwargs):
        return FakeAgyProcess(scripted_turns=[_success_events("one two", chunks=["one", " two"])])

    provider = _provider(tmp_path, factory)
    try:
        chunks = [
            res async for res in provider.text_chat_stream(prompt="hello", session_id="s_plain")
        ]
        assert [r.completion_text for r in chunks if r.is_chunk] == ["one", " two"]
        assert chunks[-1].is_chunk is False
        assert chunks[-1].completion_text == "one two"
    finally:
        await provider.terminate()


# ---------------------------------------------------------------------------
# R17-02: Case-insensitive fast path (`Media_Sessions`) for images & WAVs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("media_kind", ["wav", "png"])
@pytest.mark.parametrize("mode", ["nonstream", "stream", "nonstream_error", "stream_error"])
async def test_r17_02_mixed_case_media_sessions_sanitized_across_all_exits(
    tmp_path: Path, media_kind: str, mode: str
) -> None:
    root = tmp_path / "Case_Root"
    root.mkdir()
    media_file = _make_wav(root / "voice.wav") if media_kind == "wav" else _make_png(root / "p.png")

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        staged = _extract_prompt_read_path(prompt)
        mixed = staged.replace("media_sessions", "Media_Sessions", 1)
        payload = f"before {mixed} after"
        if mode.endswith("_error"):
            proc.emit_stdout_event(
                {"event": "result", "result": {"status": "ERROR", "error": f"err: {payload}"}}
            )
            return
        cut = payload.index("Media_Sessions") + 6
        for event in _success_events(payload, chunks=[payload[:cut], payload[cut:]]):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(root, factory)
    try:
        kwargs = (
            dict(prompt="listen", session_id="s", audio_urls=[str(media_file)])
            if media_kind == "wav"
            else dict(prompt="look", session_id="s", image_urls=[str(media_file)])
        )
        if mode == "nonstream":
            actual = (await provider.text_chat(**kwargs)).completion_text
            assert actual == "before after"
        elif mode == "stream":
            chunks = [r async for r in provider.text_chat_stream(**kwargs)]
            texts = [r.completion_text for r in chunks if r.completion_text]
            assert texts == ["before after"]
        elif mode == "nonstream_error":
            with pytest.raises(AgyProviderError) as exc_info:
                await provider.text_chat(**kwargs)
            detail = str(exc_info.value)
            assert detail == "err: before after"
        else:
            with pytest.raises(AgyProviderError) as exc_info:
                async for chunk in provider.text_chat_stream(**kwargs):
                    assert "Case_Root" not in (chunk.completion_text or "")
            detail = str(exc_info.value)
            assert detail == "err: before after"
    finally:
        await provider.terminate()


# ---------------------------------------------------------------------------
# R17-03: JSON-escaped Windows double-backslash paths across all exits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("dir_name", ["plain_dir", "O'Connor", "团队，资料"])
@pytest.mark.parametrize("json_variant", ["ensure_ascii", "utf8", "posix"])
@pytest.mark.parametrize("mode", ["nonstream", "stream", "nonstream_error", "stream_error"])
async def test_r17_03_json_escaped_windows_paths_sanitized(
    tmp_path: Path, dir_name: str, json_variant: str, mode: str
) -> None:
    root = tmp_path / dir_name
    root.mkdir()
    audio = _make_wav(root / "voice.wav")

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        staged_posix = _extract_prompt_read_path(prompt)
        staged_win = staged_posix.replace("/", "\\")
        if json_variant == "ensure_ascii":
            payload = json.dumps({"path": staged_win, "ok": True}, ensure_ascii=True)
        elif json_variant == "utf8":
            payload = json.dumps({"path": staged_win, "ok": True}, ensure_ascii=False)
        else:
            payload = json.dumps({"path": staged_posix, "ok": True}, ensure_ascii=True)

        if mode.endswith("_error"):
            proc.emit_stdout_event(
                {"event": "result", "result": {"status": "ERROR", "error": payload}}
            )
            return
        cut = payload.index("media_sessions") + 6
        for event in _success_events(payload, chunks=[payload[:cut], payload[cut:]]):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(root, factory)
    try:
        kwargs = dict(prompt="json", session_id="s", audio_urls=[str(audio)])
        if mode == "nonstream":
            actual = (await provider.text_chat(**kwargs)).completion_text
        elif mode == "stream":
            chunks = [r async for r in provider.text_chat_stream(**kwargs)]
            texts = [r.completion_text for r in chunks if r.completion_text]
            assert len(texts) == 1
            actual = texts[0]
        elif mode == "nonstream_error":
            with pytest.raises(AgyProviderError) as exc_info:
                await provider.text_chat(**kwargs)
            actual = str(exc_info.value)
        else:
            with pytest.raises(AgyProviderError) as exc_info:
                async for chunk in provider.text_chat_stream(**kwargs):
                    assert "media_sessions" not in (chunk.completion_text or "").lower()
            actual = str(exc_info.value)

        parsed = json.loads(actual)
        assert parsed == {"path": "", "ok": True}
        assert dir_name not in actual
        assert "media_sessions" not in actual.lower()
        assert "att_1_" not in actual
    finally:
        await provider.terminate()


def test_r17_03_stateless_json_escaped_windows_path() -> None:
    raw = (
        '{"path": "C:\\\\data\\\\media_sessions\\\\s_test\\\\turn_1\\\\'
        'att_1_0123456789abcdef.wav", "n": 1}'
    )
    cleaned = sanitize_internal_media_paths(raw)
    assert json.loads(cleaned) == {"path": "", "n": 1}


# ---------------------------------------------------------------------------
# R17-04: External URLs with comma query lists and `?path=C:/...` preserved
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            f"[viewer](https://cdn.example.org/render?layers=/preview,/{_REL})",
            f"[viewer](https://cdn.example.org/render?layers=/preview,/{_REL})",
        ),
        (
            f'"https://cdn.example.org/render?layers=/preview,/{_REL}"',
            f'"https://cdn.example.org/render?layers=/preview,/{_REL}"',
        ),
        # Unquoted bare text prioritizes privacy at `,/` before internal media paths.
        (
            f"https://cdn.example.org/render?layers=/preview,/{_REL}",
            "https://cdn.example.org/render?layers=/preview,",
        ),
        (
            f"https://cdn.example.org/w_800,h_600/{_REL}",
            f"https://cdn.example.org/w_800,h_600/{_REL}",
        ),
        (
            f"[viewer](https://cdn.example.org/render?layers=/preview,/{_REL}),C:/data/{_REL}",
            f"[viewer](https://cdn.example.org/render?layers=/preview,/{_REL}),",
        ),
        (
            f"file,https://example.org/doc?a=1,C:/data/{_REL}",
            "file,https://example.org/doc?a=1,",
        ),
        (
            f"file,https://example.org/doc,/tmp/{_REL}",
            "file,https://example.org/doc,",
        ),
    ],
)
def test_r17_04_stateless_url_query_commas_vs_csv(raw: str, expected: str) -> None:
    assert sanitize_internal_media_paths(raw) == expected


def test_r17_04_known_windows_root_inside_external_url_query_preserved() -> None:
    known_root = Path("C:/Users/Alice/data/media_sessions")
    local_path = f"C:/Users/Alice/data/{_REL}"
    ext_bare = f"https://cdn.example.org/view?path={local_path}"
    ext_md = f"[viewer](https://cdn.example.org/view?path={local_path})"
    assert sanitize_internal_media_paths(ext_bare, known_media_roots=(known_root,)) == ext_bare
    assert sanitize_internal_media_paths(ext_md, known_media_roots=(known_root,)) == ext_md
    csv_line = f"file,{ext_bare},{local_path}"
    assert (
        sanitize_internal_media_paths(csv_line, known_media_roots=(known_root,))
        == f"file,{ext_bare},"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["nonstream", "stream", "nonstream_error", "stream_error"])
async def test_r17_04_provider_preserves_query_commas_and_query_win_path_while_stripping_csv(
    tmp_path: Path, mode: str
) -> None:
    audio = _make_wav(tmp_path / "voice.wav")

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        staged = _extract_prompt_read_path(prompt)
        md_layers = f"[viewer](https://cdn.example.org/render?layers=/preview,/{_REL})"
        query_win = f"https://cdn.example.org/view?path={staged}"
        payload = f"{md_layers}\n{query_win}\nfile,https://example.org/doc,{staged}"
        if mode.endswith("_error"):
            proc.emit_stdout_event(
                {"event": "result", "result": {"status": "ERROR", "error": payload}}
            )
            return
        cut = payload.rindex("media_sessions") + 6
        for event in _success_events(payload, chunks=[payload[:cut], payload[cut:]]):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    try:
        kwargs = dict(prompt="urls", session_id="s", audio_urls=[str(audio)])
        if mode == "nonstream":
            actual = (await provider.text_chat(**kwargs)).completion_text
        elif mode == "stream":
            chunks = [r async for r in provider.text_chat_stream(**kwargs)]
            texts = [r.completion_text for r in chunks if r.completion_text]
            assert len(texts) == 1
            actual = texts[0]
        elif mode == "nonstream_error":
            with pytest.raises(AgyProviderError) as exc_info:
                await provider.text_chat(**kwargs)
            actual = str(exc_info.value)
        else:
            with pytest.raises(AgyProviderError) as exc_info:
                async for _ in provider.text_chat_stream(**kwargs):
                    pass
            actual = str(exc_info.value)

        lines = actual.splitlines()
        assert len(lines) == 3
        assert lines[0] == f"[viewer](https://cdn.example.org/render?layers=/preview,/{_REL})"
        assert lines[1].startswith("https://cdn.example.org/view?path=")
        assert "media_sessions" in lines[1]
        assert lines[2] == "file,https://example.org/doc,"
    finally:
        await provider.terminate()
