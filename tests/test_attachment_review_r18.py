"""R18 regression tests for warm/tool image buffering, progress privacy, JSON \\/, and CSV."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, ImageContent
from PIL import Image

from agy_provider.bridge_executor import _consume
from agy_provider.bridge_service import ActiveTurnBinding
from agy_provider.config import AgyProviderError
from agy_provider.media import MediaCacheManager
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
    Image.new("RGB", (4, 4), color=(15, 25, 35)).save(path)
    return path


def _make_png_b64() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(40, 50, 60)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _extract_prompt_read_path(prompt: str) -> str:
    match = re.search(r'read_file\("([^"\n]+)"\)', prompt)
    assert match is not None, f"expected read_file hint in prompt: {prompt!r}"
    return match.group(1)


# ---------------------------------------------------------------------------
# R18-01: Warm-session image carry-over & mid-turn bridge-tool ImageContent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r18_01_warm_session_followup_buffers_prior_turn_image_path(tmp_path: Path) -> None:
    root = tmp_path / "warm_img_root"
    root.mkdir()
    img = _make_png(root / "pic.png")
    spawned: list[FakeAgyProcess] = []
    cached_paths: list[str] = []

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        if not cached_paths:
            cached_paths.append(_extract_prompt_read_path(prompt))
            for event in _success_events("turn1 ok", num_turns=1):
                proc.emit_stdout_event(event)
        else:
            # Turn 2 echoes Turn 1's cached image path split across two streaming deltas.
            response = f"file {cached_paths[0]} end"
            cut = response.index("media_sessions") + 6
            for event in _success_events(
                response, chunks=[response[:cut], response[cut:]], num_turns=2
            ):
                proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        proc = FakeAgyProcess(on_stdin_line=stdin)
        spawned.append(proc)
        return proc

    provider = _provider(root, factory)
    try:
        r1 = await provider.text_chat(
            prompt="look at this",
            session_id="s_warm",
            conversation_id="c1",
            image_urls=[str(img)],
        )
        assert r1.completion_text == "turn1 ok"
        assert len(spawned) == 1

        # Turn 2: warm hit on the SAME process with plain-text follow-up.
        chunks = [
            res
            async for res in provider.text_chat_stream(
                prompt="what is in the top-left corner?",
                session_id="s_warm",
                conversation_id="c1",
                contexts=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "look at this"},
                            {"type": "image_url", "image_url": {"url": str(img)}},
                        ],
                    },
                    {"role": "assistant", "content": "turn1 ok"},
                ],
            )
        ]
        assert len(spawned) == 1, "expected warm-session reuse on Turn 2"
        deltas = [r.completion_text for r in chunks if r.is_chunk and r.completion_text]
        all_texts = [r.completion_text for r in chunks if r.completion_text]
        for text in (*deltas, "".join(deltas), *all_texts):
            assert "media_sessions" not in text.lower()
            assert "warm_img_root" not in text
            assert "img_" not in text
        assert chunks[-1].is_chunk is False
        assert chunks[-1].completion_text == "file end"
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_r18_01_mid_turn_bridge_tool_image_enables_streaming_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tool_img_root"
    root.mkdir()
    captured_caches: list[MediaCacheManager] = []
    orig_init = MediaCacheManager.__init__

    def spy_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        captured_caches.append(self)

    monkeypatch.setattr(MediaCacheManager, "__init__", spy_init)

    async def fake_tool_handler(_event):
        return CallToolResult(
            content=[ImageContent(type="image", data=_make_png_b64(), mimeType="image/png")]
        )

    fake_tool = SimpleNamespace(name="capture_screen", handler=fake_tool_handler)

    def stdin(proc, _line):
        async def run_tool_and_reply() -> None:
            cache = captured_caches[-1]
            assert cache.ingested_count == 0
            event = SimpleNamespace()
            binding = ActiveTurnBinding(
                turn_id="t1",
                session_id="s_tool",
                event=event,
                run_context=SimpleNamespace(context=SimpleNamespace(event=event)),
                host_tools_by_name={"capture_screen": fake_tool},
                deadline=10**9,
                cancel_event=asyncio.Event(),
                media_cache_dir=cache.media_cache_dir,
                media_cache=cache,
                content_safety_response_enabled=False,
                principal=("test", "s_tool", "u1"),
                group_origin=None,
            )
            tool_res = await _consume(binding, fake_tool, {}, lambda: None)
            tool_text = tool_res["content"][0]["text"]
            tool_img_path = _extract_prompt_read_path(tool_text)
            assert cache.ingested_count == 1

            response = f"captured {tool_img_path} done"
            cut = response.index("media_sessions") + 6
            for event in _success_events(response, chunks=[response[:cut], response[cut:]]):
                proc.emit_stdout_event(event)

        asyncio.get_running_loop().create_task(run_tool_and_reply())

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(root, factory)
    try:
        chunks = [
            res
            async for res in provider.text_chat_stream(
                prompt="take a screenshot",
                session_id="s_tool",
            )
        ]
        deltas = [r.completion_text for r in chunks if r.is_chunk and r.completion_text]
        all_texts = [r.completion_text for r in chunks if r.completion_text]
        for text in (*deltas, "".join(deltas), *all_texts):
            assert "media_sessions" not in text.lower()
            assert "tool_img_root" not in text
            assert "img_" not in text
        assert chunks[-1].is_chunk is False
        assert chunks[-1].completion_text == "captured done"
    finally:
        await provider.terminate()


# ---------------------------------------------------------------------------
# R18-02: Non-streaming pre-tool progress must not leak split image paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r18_02_image_turn_progress_does_not_leak_split_path_while_plain_keeps_progress(
    tmp_path: Path,
) -> None:
    root = tmp_path / "prog_img_root"
    root.mkdir()
    img = _make_png(root / "pic.png")

    def stdin_img(proc, line):
        prompt = json.loads(line)["message"]["content"]
        cached = _extract_prompt_read_path(prompt)
        cut = cached.index("media_sessions") + 6
        proc.emit_stdout_event({"event": "init", "conversation_id": "c-img"})
        proc.emit_stdout_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_id": "s1",
                    "step_type": "planner_response",
                    "text": f"checking {cached[:cut]}",
                },
            }
        )
        proc.emit_stdout_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_id": "s2",
                    "step_type": "planner_response",
                    "text": cached[cut:],
                },
            }
        )
        proc.emit_stdout_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_id": "t1",
                    "step_type": "tool",
                    "state": "RUNNING",
                    "tool_name": "read_file",
                },
            }
        )
        proc.emit_stdout_event(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "conversation_id": "c-img",
                    "response": "done",
                    "num_turns": 1,
                },
            }
        )

    def stdin_plain(proc, _line):
        proc.emit_stdout_event({"event": "init", "conversation_id": "c-plain"})
        proc.emit_stdout_event({"event": "assistant", "delta": "我先检查一下。"})
        proc.emit_stdout_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_id": "t1",
                    "step_type": "tool",
                    "state": "RUNNING",
                    "tool_name": "search",
                },
            }
        )
        proc.emit_stdout_event(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "conversation_id": "c-plain",
                    "response": "我先检查一下。\ndone",
                    "num_turns": 1,
                },
            }
        )

    async def factory_img(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin_img)

    async def factory_plain(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin_plain)

    provider_img = _provider(root, factory_img)
    provider_plain = _provider(tmp_path / "plain_root", factory_plain)
    sent_img: list[str] = []
    sent_plain: list[str] = []

    async def cb_img(text: str) -> bool:
        sent_img.append(text)
        return True

    async def cb_plain(text: str) -> bool:
        sent_plain.append(text)
        return True

    try:
        resp_img = await provider_img.pool.run_turn(
            provider_id="p",
            provider_config=provider_img.provider_config,
            prompt="look",
            session_id="s_img_prog",
            image_urls=[str(img)],
            on_progress_text=cb_img,
        )
        assert resp_img.completion_text == "done"
        joined = "".join(sent_img).replace("\n", "")
        assert "prog_img_root" not in joined
        assert "media_sessions" not in joined.lower()
        assert "img_" not in joined
        assert sent_img == []

        resp_plain = await provider_plain.pool.run_turn(
            provider_id="p",
            provider_config=provider_plain.provider_config,
            prompt="plain check",
            session_id="s_plain_prog",
            on_progress_text=cb_plain,
        )
        assert resp_plain.completion_text == "done"
        assert sent_plain == ["我先检查一下。"]
    finally:
        await provider_img.terminate()
        await provider_plain.terminate()


# ---------------------------------------------------------------------------
# R18-03: JSON-escaped forward slash (`\/`) across all four exits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("dir_name", ["plain_dir", "团队，资料"])
@pytest.mark.parametrize("mode", ["nonstream", "stream", "nonstream_error", "stream_error"])
async def test_r18_03_json_escaped_forward_slashes_sanitized(
    tmp_path: Path, dir_name: str, mode: str
) -> None:
    root = tmp_path / dir_name
    root.mkdir()
    audio = _make_wav(root / "voice.wav")
    ext_url = "https://example.org/media_sessions/s_pub/img_12345678.png"

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        staged_posix = _extract_prompt_read_path(prompt)
        payload = json.dumps(
            {
                "path": staged_posix,
                "ok": True,
                "url": ext_url,
                "url_escaped": ext_url,
            },
            ensure_ascii=False,
        )
        # Convert `/` to legal RFC 8259 JSON escape `\/` in `path` and `url_escaped`.
        payload = payload.replace(staged_posix, staged_posix.replace("/", r"\/"))
        payload = payload.replace(
            f'"url_escaped": "{ext_url}"',
            f'"url_escaped": "{ext_url.replace("/", r"\/")}"',
        )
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
        kwargs = dict(prompt="json slash", session_id="s", audio_urls=[str(audio)])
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
                    assert dir_name not in (chunk.completion_text or "")
            actual = str(exc_info.value)

        parsed = json.loads(actual)
        assert parsed == {
            "path": "",
            "ok": True,
            "url": ext_url,
            "url_escaped": ext_url,
        }
        assert dir_name not in actual
        assert "att_1_" not in actual
    finally:
        await provider.terminate()


def test_r18_03_stateless_json_escaped_forward_slashes() -> None:
    raw = (
        r'{"path":"C:\/data\/media_sessions\/s_test\/turn_1\/'
        r'att_1_0123456789abcdef.wav","ok":true}'
    )
    cleaned = sanitize_internal_media_paths(raw)
    assert json.loads(cleaned) == {"path": "", "ok": True}


# ---------------------------------------------------------------------------
# R18-04: CSV with query-param URL + known POSIX root vs URL query lists
# ---------------------------------------------------------------------------


def test_r18_04_csv_query_url_with_posix_known_root_vs_external_query_lists() -> None:
    known_posix_root = Path("/srv/astrbot/data/media_sessions")
    local_posix = f"/srv/astrbot/data/{_REL}"

    csv_with_header = f"name,url,file\nitem,https://example.org/view?id=1,{local_posix}"
    expected_csv = "name,url,file\nitem,https://example.org/view?id=1,"
    # Both with known_media_roots and stateless must strip column 3 cleanly.
    assert (
        sanitize_internal_media_paths(csv_with_header, known_media_roots=(known_posix_root,))
        == expected_csv
    )
    assert sanitize_internal_media_paths(csv_with_header) == expected_csv

    # CSV where URL itself has a `/`-prefixed query list AND column 3 is the known POSIX root.
    csv_list_url = f"row1,https://cdn.example.org/render?layers=/a,/b,{local_posix}"
    assert (
        sanitize_internal_media_paths(csv_list_url, known_media_roots=(known_posix_root,))
        == "row1,https://cdn.example.org/render?layers=/a,/b,"
    )

    # Quoted CSV fields preserve quotes while clearing column 3.
    quoted_csv = f'item,"https://example.org/view?id=1","{local_posix}"'
    assert (
        sanitize_internal_media_paths(quoted_csv, known_media_roots=(known_posix_root,))
        == 'item,"https://example.org/view?id=1",""'
    )

    # Structured Markdown/quoted URLs with query-list `,/` stay verbatim;
    # unquoted bare text strips `,/<internal_path>` per privacy-first contract.
    md_link = f"[viewer](https://cdn.example.org/render?layers=/preview,/{_REL})"
    quoted_link = f'"https://cdn.example.org/render?layers=/preview,/{_REL}"'
    bare_link = f"https://cdn.example.org/render?layers=/preview,/{_REL}"
    query_posix_param = f"https://example.org/view?path={local_posix}"
    assert sanitize_internal_media_paths(md_link, known_media_roots=(known_posix_root,)) == md_link
    assert (
        sanitize_internal_media_paths(quoted_link, known_media_roots=(known_posix_root,))
        == quoted_link
    )
    assert (
        sanitize_internal_media_paths(bare_link, known_media_roots=(known_posix_root,))
        == "https://cdn.example.org/render?layers=/preview,"
    )
    assert (
        sanitize_internal_media_paths(query_posix_param, known_media_roots=(known_posix_root,))
        == query_posix_param
    )


@pytest.mark.parametrize("initial", ["image", "audio"])
@pytest.mark.parametrize("success", [True, False])
async def test_safe_media_progress_and_warm_followup(tmp_path, initial, success):
    phrase = "我再顺手搜一下这个翻书地面的分镜有没有对应的原动画出处。"
    sent = []
    calls = []

    async def push(text):
        sent.append(text)
        return success

    def stdin(proc, line):
        calls.append(proc)
        if len(calls) == 1:
            _extract_prompt_read_path(json.loads(line)["message"]["content"])
        for part in (phrase[:5], phrase[5:]):
            proc.emit_stdout_event({"event": "assistant", "delta": part})
        proc.emit_stdout_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_id": "1",
                    "step_type": "tool",
                    "tool_name": "search_web",
                    "state": "RUNNING",
                },
            }
        )
        proc.emit_stdout_event(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": phrase + "\ndone",
                    "num_turns": len(calls),
                },
            }
        )

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    try:
        opts = dict(
            provider_id="p",
            provider_config=provider.provider_config,
            session_id="s",
            on_progress_text=push,
        )
        if initial == "image":
            path = str(_make_png(tmp_path / "pic.png"))
            extra = dict(image_urls=[path])
        else:
            extra = dict(audio_urls=[str(_make_wav(tmp_path / "voice.wav"))])
        result = await provider.pool.run_turn(**opts, prompt="look", **extra)
        expected = "done" if success else phrase + "\ndone"
        assert result.completion_text == expected
        assert sent == [phrase]
        if initial == "image":
            history = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "look"},
                        {"type": "image_url", "image_url": {"url": path}},
                    ],
                },
                {"role": "assistant", "content": expected},
            ]
            result = await provider.pool.run_turn(**opts, prompt="continue", contexts=history)
            assert calls[0] is calls[1] and result.completion_text == expected
            assert sent == [phrase, phrase]
    finally:
        await provider.terminate()


@pytest.mark.parametrize(
    "parts",
    [
        ["Checking C:/Users/Admin/me", "dia_sessions/s_x/img_12345678.png."],
        ["file:\\/\\/\\/private/secret."],
        ["img_12345678.png."],
        ["查看文件中"],
        ["checking /tmp/test."],
        ["read_file."],
        ["abc%2Fdef."],
        ["检查一下。", "D:\\files."],
    ],
)
def test_ambiguous_media_progress_stays_buffered(parts):
    from agy_provider.turn_stream import _safe_media_progress

    assert not _safe_media_progress(parts, ())
