"""R15 regression tests for sanitize_internal_media_paths (R15-01 through R15-04)."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from agy_provider.protocol import sanitize_internal_media_paths
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events

_REL = "media_sessions/s_test/turn_1/att_1_0123456789abcdef.wav"
_REL_WIN = _REL.replace("/", "\\")


def _make_wav(path: Path) -> Path:
    data = b"\x00\x00" * 80
    fmt_body = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    data_chunk = b"data" + struct.pack("<I", len(data)) + data
    riff = b"RIFF" + struct.pack("<I", 4 + len(fmt_chunk) + len(data_chunk)) + b"WAVE"
    path.write_bytes(riff + fmt_chunk + data_chunk)
    return path


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # R15-01: Markdown table cell boundaries (no space, spaced, inline code, URL w/ anchor)
        (
            f"|https://example.org/doc|C:/data/{_REL}|",
            "|https://example.org/doc||",
        ),
        (
            f"| https://example.org/doc | C:/data/{_REL} |",
            "| https://example.org/doc | |",
        ),
        (
            f"|https://example.org/doc|`C:/data/{_REL}`|",
            "|https://example.org/doc||",
        ),
        (
            f"|https://example.org/doc|/tmp/{_REL}|",
            "|https://example.org/doc||",
        ),
        (
            f"|https://example.org/{_REL}|C:/data/{_REL}|",
            f"|https://example.org/{_REL}||",
        ),
        # R15-02: Single quote inside directory names (POSIX, Win slash, Win backslash, quoted)
        (f"结果 C:/Users/O'Connor/data/{_REL} 完成", "结果 完成"),
        (f"结果 C:\\Users\\O'Connor\\data\\{_REL_WIN} 完成", "结果 完成"),
        (f"结果 'C:/Users/O'Connor/data/{_REL}' 完成", "结果 '' 完成"),
        (f"结果 'C:\\Users\\O'Connor\\data\\{_REL_WIN}' 完成", "结果 '' 完成"),
        (f'结果 "C:/Users/O\'Connor/data/{_REL}" 完成', '结果 "" 完成'),
        (f"请用 /help '/tmp/O'Connor/data/{_REL}' 完成", "请用 /help '' 完成"),
        (f"结果 /home/O'Connor/data/{_REL} 完成", "结果 完成"),
        (f"结果 C:/Users/Bob's Docs/data/{_REL} 完成", "结果 完成"),
        (f"结果 file:///C:/Users/O'Connor/data/{_REL} 完成", "结果 完成"),
        # R15-03: CJK glued to POSIX path with earlier slash command (with/without space)
        (
            f"请用 /agy status 检查附件在/tmp/{_REL}，然后重试。",
            "请用 /agy status 检查附件在，然后重试。",
        ),
        (
            f"请用 /agy status 检查附件在 /tmp/{_REL}，然后重试。",
            "请用 /agy status 检查附件在，然后重试。",
        ),
        (
            f"请用 /agy status 检查附件在/Users/Alice Smith/data/{_REL}，然后重试。",
            "请用 /agy status 检查附件在，然后重试。",
        ),
        (
            f"请用 /agy status 检查附件 /Users/张三/data/{_REL}，然后重试。",
            "请用 /agy status 检查附件，然后重试。",
        ),
        # R15-04: IPv6 HTTP(S) external URLs preserved while sibling local paths are stripped
        (
            f"[原图](https://[2001:db8::1]/{_REL})",
            f"[原图](https://[2001:db8::1]/{_REL})",
        ),
        (
            f"参考 https://[2001:db8::1]:8443/{_REL} 即可",
            f"参考 https://[2001:db8::1]:8443/{_REL} 即可",
        ),
        (
            f"[原图](https://[2001:db8::1]/{_REL})，本地：C:/data/{_REL}。",
            f"[原图](https://[2001:db8::1]/{_REL})，本地：。",
        ),
        (
            f"|https://[2001:db8::1]/{_REL}|C:/data/{_REL}|",
            f"|https://[2001:db8::1]/{_REL}||",
        ),
        (
            f"[原图](https://[2001:db8::1]/docs)/tmp/{_REL}",
            "[原图](https://[2001:db8::1]/docs)",
        ),
    ],
)
def test_r15_sanitize_internal_media_paths(raw: str, expected: str) -> None:
    assert sanitize_internal_media_paths(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("layout", ["table", "posix_slash", "win_backslash", "quoted", "ipv6"])
async def test_r15_provider_sanitizes_real_oconnor_copy_and_r15_layouts(
    tmp_path: Path, streaming: bool, layout: str
) -> None:
    root = tmp_path / "O'Connor"
    root.mkdir(parents=True)
    audio = _make_wav(root / "voice.wav")

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        # Extract the real staged attachment path created under O'Connor/data/media_sessions/...
        start = prompt.index('read_file("') + len('read_file("')
        staged_posix = prompt[start : prompt.index('")', start)]
        staged_win = staged_posix.replace("/", "\\")
        if layout == "table":
            response = f"|https://example.org/doc|{staged_posix}|"
        elif layout == "posix_slash":
            response = f"读取完成 {staged_posix} 结束"
        elif layout == "win_backslash":
            response = f"读取完成 {staged_win} 结束"
        elif layout == "quoted":
            response = f"读取完成 '{staged_win}' 结束"
        else:
            response = (
                f"[原图](https://[2001:db8::1]/{_REL})，本地：{staged_posix}；"
                f"请用 /agy status 检查附件在/tmp/{_REL}，然后重试。"
            )
        cut = response.index("media_sessions") + 6
        for piece in (response[:cut], response[cut:]):
            proc.emit_stdout_event({"event": "assistant", "delta": piece})
        for event in _success_events(response):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(root, factory)
    try:
        kwargs = dict(prompt="listen", session_id="session", audio_urls=[str(audio)])
        if streaming:
            results = [res async for res in provider.text_chat_stream(**kwargs)]
            texts = [res.completion_text for res in results if res.completion_text]
            assert texts
            for piece in texts:
                assert "O'Connor" not in piece
                assert str(root) not in piece
            assert len(texts) == 1
            actual = texts[0]
        else:
            actual = (await provider.text_chat(**kwargs)).completion_text

        if layout == "table":
            assert actual == "|https://example.org/doc||"
        elif layout in ("posix_slash", "win_backslash"):
            assert actual == "读取完成 结束"
        elif layout == "quoted":
            assert actual == "读取完成 '' 结束"
        else:
            assert actual == (
                f"[原图](https://[2001:db8::1]/{_REL})，本地：；"
                "请用 /agy status 检查附件在，然后重试。"
            )
        assert "O'Connor" not in actual
        assert str(root) not in actual
        assert "att_1_" not in actual or layout == "ipv6"
    finally:
        await provider.terminate()
