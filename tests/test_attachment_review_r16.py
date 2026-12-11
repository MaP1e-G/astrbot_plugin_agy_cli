"""R16 regression tests for known-root sanitization and R16-01/02/03 edge cases."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from agy_provider.config import AgyProviderError
from agy_provider.protocol import sanitize_internal_media_paths
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events

_REL_ATT = "media_sessions/s_test/turn_1/att_1_0123456789abcdef.wav"
_REL_IMG = "media_sessions/s_test/img_0123456789abcdef.png"


def _make_wav(path: Path) -> Path:
    data = b"\x00\x00" * 80
    fmt_body = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    data_chunk = b"data" + struct.pack("<I", len(data)) + data
    riff = b"RIFF" + struct.pack("<I", 4 + len(fmt_chunk) + len(data_chunk)) + b"WAVE"
    path.write_bytes(riff + fmt_chunk + data_chunk)
    return path


# ---------------------------------------------------------------------------
# Stateless unit coverage: R16-01, R16-02, R16-03
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel", [_REL_ATT, _REL_IMG])
@pytest.mark.parametrize(
    ("template", "expected_template"),
    [
        # R16-01: Top-level and nested POSIX directories with spaces & CJK must strip cleanly
        ("before /项目 资料/data/{rel} after", "before after"),
        ("before /Project Data/data/{rel} after", "before after"),
        ("before /home/项目 资料/data/{rel} after", "before after"),
        # R15-03 control: genuine slash command + CJK glued to /tmp still preserves command
        (
            "请用 /agy status 检查附件在/tmp/{rel}，然后重试。",
            "请用 /agy status 检查附件在，然后重试。",
        ),
        # R16-01: Trailing apostrophe + space in directory name (`James' Files`)
        ("before C:/Users/James' Files/data/{rel} after", "before after"),
        ("before C:\\Users\\James' Files\\data\\{rel_win} after", "before after"),
        ("before 'C:/Users/James' Files/data/{rel}' after", "before '' after"),
        ("before '/home/James' Files/data/{rel}' after", "before '' after"),
        # R16-02: Compact, spaced, and quoted CSV with external URL + local path
        ("file,https://example.org/doc,C:/data/{rel}", "file,https://example.org/doc,"),
        ("file,https://example.org/doc, /tmp/{rel}", "file,https://example.org/doc,"),
        ("file,https://example.org/doc,/tmp/{rel}", "file,https://example.org/doc,"),
        ("file,https://example.org/doc,{rel}", "file,https://example.org/doc,"),
        ('file,https://example.org/doc,"C:/data/{rel}"', 'file,https://example.org/doc,""'),
        # R16-02 control: real HTTP(S) URLs containing commas + media_sessions stay intact
        (
            "https://cdn.example.org/w_800,h_600/{rel}",
            "https://cdn.example.org/w_800,h_600/{rel}",
        ),
        (
            "file,https://cdn.example.org/w_800,h_600/{rel},C:/data/{rel}",
            "file,https://cdn.example.org/w_800,h_600/{rel},",
        ),
        # R16-03: External HTTP(S) URLs containing apostrophes stay intact
        (
            "[link](https://example.org/O'Connor/{rel})",
            "[link](https://example.org/O'Connor/{rel})",
        ),
        ("https://example.org/O'Connor/{rel}", "https://example.org/O'Connor/{rel}"),
        (
            "[link](https://[2001:db8::1]/O'Connor/{rel})",
            "[link](https://[2001:db8::1]/O'Connor/{rel})",
        ),
        (
            "[link](https://example.org/O'Connor/{rel})，本地：C:/data/{rel}",
            "[link](https://example.org/O'Connor/{rel})，本地：",
        ),
        (
            "[link](https://example.org/O'Connor/docs)/tmp/{rel}",
            "[link](https://example.org/O'Connor/docs)",
        ),
    ],
)
def test_r16_stateless_sanitize_boundaries(rel: str, template: str, expected_template: str) -> None:
    rel_win = rel.replace("/", "\\")
    raw = template.format(rel=rel, rel_win=rel_win)
    expected = expected_template.format(rel=rel, rel_win=rel_win)
    assert sanitize_internal_media_paths(raw) == expected


def test_r16_known_media_roots_preserves_matching_external_url() -> None:
    root = Path("/tmp/team_cache/media_sessions")
    external = f"https://example.org/tmp/team_cache/{_REL_ATT}"
    local = f"/tmp/team_cache/{_REL_ATT}"
    raw = f"file,{external},{local}"
    assert sanitize_internal_media_paths(raw, known_media_roots=(root,)) == f"file,{external},"


# ---------------------------------------------------------------------------
# End-to-end Provider tests with REAL directories (`James' Files`, `团队，资料`, etc.)
# covering normal replies, streaming (every chunk checked), and ERROR exceptions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("dir_name", ["James' Files", "O'Connor", "Bob's Docs", "团队，资料"])
@pytest.mark.parametrize("layout", ["plain", "backslash", "quoted", "table", "csv"])
@pytest.mark.parametrize("mode", ["nonstream", "stream", "nonstream_error", "stream_error"])
async def test_r16_provider_real_special_dirs_all_exits(
    tmp_path: Path, dir_name: str, layout: str, mode: str
) -> None:
    root = tmp_path / dir_name
    root.mkdir(parents=True)
    audio = _make_wav(root / "voice.wav")

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        start = prompt.index('read_file("') + len('read_file("')
        staged_posix = prompt[start : prompt.index('")', start)]
        staged_win = staged_posix.replace("/", "\\")
        if layout == "plain":
            payload = f"before {staged_posix} after"
        elif layout == "backslash":
            payload = f"before {staged_win} after"
        elif layout == "quoted":
            payload = f"before '{staged_posix}' after"
        elif layout == "table":
            payload = f"|https://example.org/doc|{staged_posix}|"
        else:
            payload = f"file,https://example.org/doc,{staged_posix}"

        if mode.endswith("_error"):
            proc.emit_stdout_event(
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "error": f"read failed: {payload}",
                    },
                }
            )
            return

        cut = payload.index("media_sessions") + 6
        for piece in (payload[:cut], payload[cut:]):
            proc.emit_stdout_event({"event": "assistant", "delta": piece})
        for event in _success_events(payload):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(root, factory)
    expected_map = {
        "plain": "before after",
        "backslash": "before after",
        "quoted": "before '' after",
        "table": "|https://example.org/doc||",
        "csv": "file,https://example.org/doc,",
    }
    expected = expected_map[layout]

    try:
        kwargs = dict(prompt="listen", session_id="session", audio_urls=[str(audio)])
        if mode == "nonstream":
            actual = (await provider.text_chat(**kwargs)).completion_text
            assert actual == expected
        elif mode == "stream":
            chunks = [res async for res in provider.text_chat_stream(**kwargs)]
            texts = [res.completion_text for res in chunks if res.completion_text]
            assert texts
            for piece in texts:
                assert dir_name not in piece
                assert str(root) not in piece
                assert "media_sessions" not in piece
            assert "".join(texts) == expected or texts[-1] == expected
            # For buffered attachment turns, the emitted text itself must equal expected cleanly.
            assert texts == [expected]
        elif mode == "nonstream_error":
            with pytest.raises(AgyProviderError) as exc_info:
                await provider.text_chat(**kwargs)
            detail = str(exc_info.value)
            assert dir_name not in detail
            assert str(root) not in detail
            assert "media_sessions" not in detail
            assert expected in detail
        else:
            with pytest.raises(AgyProviderError) as exc_info:
                async for chunk in provider.text_chat_stream(**kwargs):
                    assert dir_name not in (chunk.completion_text or "")
            detail = str(exc_info.value)
            assert dir_name not in detail
            assert str(root) not in detail
            assert "media_sessions" not in detail
            assert expected in detail
    finally:
        await provider.terminate()
