"""TDD tests for unified turn output delivery and structured media_sanitizer pipeline."""

from __future__ import annotations

import asyncio
import base64
import csv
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
from agy_provider.context_sync import ContextSyncPayload
from agy_provider.media import MediaCacheManager
from agy_provider.protocol import sanitize_internal_media_paths
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events

_REL = "media_sessions/s_demo/turn_1/att_1_0123456789abcdef.wav"


def _make_wav(path: Path) -> Path:
    data = b"\x00\x00" * 80
    fmt_body = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    data_chunk = b"data" + struct.pack("<I", len(data)) + data
    riff = b"RIFF" + struct.pack("<I", 4 + len(fmt_chunk) + len(data_chunk)) + b"WAVE"
    path.write_bytes(riff + fmt_chunk + data_chunk)
    return path


def _make_png_b64() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(20, 60, 100)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _extract_prompt_read_path(prompt: str) -> str:
    match = re.search(r'read_file\("([^"\n]+)"\)', prompt)
    assert match is not None, f"expected read_file hint in prompt: {prompt!r}"
    return match.group(1)


# ---------------------------------------------------------------------------
# Delivery Boundary (R19-01 + mid-turn progress + cached has_attachments)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("emit_post_deltas", [True, False])
async def test_mid_turn_buffer_switch_delivers_remaining_safe_suffix_as_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emit_post_deltas: bool
) -> None:
    """When text was already emitted before a mid-turn image ingest, catch-up chunk must deliver."""
    root = tmp_path / "mid_switch_root"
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

    fake_tool = SimpleNamespace(name="capture", handler=fake_tool_handler)
    first_chunk_received = asyncio.Event()

    def stdin(proc, _line):
        async def drive() -> None:
            proc.emit_stdout_event({"event": "init", "conversation_id": "c-mid"})
            # 1. Emit plain opening delta BEFORE any media exists.
            proc.emit_stdout_event({"event": "assistant", "delta": "Checking. "})
            await asyncio.wait_for(first_chunk_received.wait(), timeout=2.0)

            # 2. Mid-turn bridge tool ingests a real PNG into this turn's MediaCacheManager.
            cache = captured_caches[-1]
            event = SimpleNamespace()
            binding = ActiveTurnBinding(
                turn_id="t1",
                session_id="s_mid",
                event=event,
                run_context=SimpleNamespace(context=SimpleNamespace(event=event)),
                host_tools_by_name={"capture": fake_tool},
                deadline=10**9,
                cancel_event=asyncio.Event(),
                media_cache_dir=cache.media_cache_dir,
                media_cache=cache,
                content_safety_response_enabled=False,
                principal=("test", "s_mid", "u1"),
                group_origin=None,
            )
            tool_res = await _consume(binding, fake_tool, {}, lambda: None)
            cached_path = _extract_prompt_read_path(tool_res["content"][0]["text"])
            assert cache.ingested_count == 1

            # 3. Model replies with cached path in answer (either streamed deltas or direct RESULT).
            post_text = f"Answer: {cached_path} done"
            if emit_post_deltas:
                cut = post_text.index("media_sessions") + 6
                proc.emit_stdout_event({"event": "assistant", "delta": post_text[:cut]})
                proc.emit_stdout_event({"event": "assistant", "delta": post_text[cut:]})
            proc.emit_stdout_event(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "conversation_id": "c-mid",
                        "response": f"Checking. {post_text}",
                        "num_turns": 1,
                    },
                }
            )

        asyncio.get_running_loop().create_task(drive())

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(root, factory)
    try:
        chunks = []
        async for res in provider.text_chat_stream(prompt="check", session_id="s_mid"):
            chunks.append(res)
            if res.is_chunk and res.completion_text == "Checking. ":
                first_chunk_received.set()

        delta_texts = [r.completion_text for r in chunks if r.is_chunk and r.completion_text]
        final_texts = [r.completion_text for r in chunks if not r.is_chunk]

        for text in (*delta_texts, "".join(delta_texts), *final_texts):
            assert "media_sessions" not in text.lower()
            assert "mid_switch_root" not in text
            assert "img_" not in text

        # Streamed deltas must sum to the complete safe answer (delivered once),
        # and final non-chunk response must carry the complete safe answer for history.
        assert delta_texts == ["Checking. ", "Answer: done"]
        assert "".join(delta_texts) == "Checking. Answer: done"
        assert final_texts == ["Checking. Answer: done"]
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_plain_text_stream_caches_has_attachments_once_per_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    orig_prop = ContextSyncPayload.has_attachments.fget
    assert orig_prop is not None

    def counting_has_attachments(self: ContextSyncPayload) -> bool:
        nonlocal calls
        calls += 1
        return orig_prop(self)

    monkeypatch.setattr(ContextSyncPayload, "has_attachments", property(counting_has_attachments))

    pieces = [f"w{i} " for i in range(40)]

    async def factory(*args, **kwargs):
        return FakeAgyProcess(scripted_turns=[_success_events("".join(pieces), chunks=pieces)])

    provider = _provider(tmp_path, factory)
    try:
        chunks = [
            r
            async for r in provider.text_chat_stream(
                prompt="plain",
                session_id="s_perf",
                contexts=[
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello"},
                ],
            )
        ]
        assert len([r for r in chunks if r.is_chunk]) == 40
        # Should be checked O(1) times per turn, NOT O(num_deltas).
        assert calls <= 3
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_nonstream_mid_turn_progress_joins_post_progress_chunks_before_sanitizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After pre-tool progress is sent and a tool ingests an image, post-progress text is safe."""
    root = tmp_path / "prog_mid_root"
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

    fake_tool = SimpleNamespace(name="capture", handler=fake_tool_handler)
    progress_sent: list[str] = []
    first_progress_done = asyncio.Event()

    async def on_progress(text: str) -> bool:
        progress_sent.append(text)
        first_progress_done.set()
        return True

    def stdin(proc, _line):
        async def drive() -> None:
            proc.emit_stdout_event({"event": "init", "conversation_id": "c-prog"})
            proc.emit_stdout_event({"event": "assistant", "delta": "Checking."})
            proc.emit_stdout_event(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_id": "t1",
                        "step_type": "tool",
                        "state": "RUNNING",
                        "tool_name": "capture",
                    },
                }
            )
            await asyncio.wait_for(first_progress_done.wait(), timeout=2.0)

            cache = captured_caches[-1]
            event = SimpleNamespace()
            binding = ActiveTurnBinding(
                turn_id="t1",
                session_id="s_pm",
                event=event,
                run_context=SimpleNamespace(context=SimpleNamespace(event=event)),
                host_tools_by_name={"capture": fake_tool},
                deadline=10**9,
                cancel_event=asyncio.Event(),
                media_cache_dir=cache.media_cache_dir,
                media_cache=cache,
                content_safety_response_enabled=False,
                principal=("test", "s_pm", "u1"),
                group_origin=None,
            )
            tool_res = await _consume(binding, fake_tool, {}, lambda: None)
            cached = _extract_prompt_read_path(tool_res["content"][0]["text"])
            cut = cached.index("media_sessions") + 6
            # Split cached path across two deltas before a second tool call!
            proc.emit_stdout_event({"event": "assistant", "delta": f"Found {cached[:cut]}"})
            proc.emit_stdout_event({"event": "assistant", "delta": f"{cached[cut:]} ok"})
            proc.emit_stdout_event(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_id": "t2",
                        "step_type": "tool",
                        "state": "RUNNING",
                        "tool_name": "noop",
                    },
                }
            )
            proc.emit_stdout_event(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "conversation_id": "c-prog",
                        "response": "Checking.",
                        "num_turns": 1,
                    },
                }
            )

        asyncio.get_running_loop().create_task(drive())

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(root, factory)
    try:
        resp = await provider.pool.run_turn(
            provider_id="p",
            provider_config=provider.provider_config,
            prompt="check",
            session_id="s_pm",
            on_progress_text=on_progress,
        )
        # Only the safe pre-image progress should have been sent; second step was suppressed.
        assert progress_sent == ["Checking."]
        # Fallback post_progress_chunks must have been joined BEFORE sanitizing!
        assert resp.completion_text == "Found ok"
        assert "prog_mid_root" not in resp.completion_text
        assert "media_sessions" not in resp.completion_text.lower()
    finally:
        await provider.terminate()


# ---------------------------------------------------------------------------
# Structured Sanitizer Boundary (R19-02 CSV + Contract, R19-03 JSON Equivalence)
# ---------------------------------------------------------------------------


def test_r19_02_csv_query_url_with_relative_and_absolute_paths_and_structured_url_fidelity() -> (
    None
):
    known_root = Path("/srv/astrbot/data/media_sessions")
    abs_posix = f"/srv/astrbot/data/{_REL}"
    abs_win = f"C:/data/{_REL}"

    # 1. Unquoted CSV rows: URL with query params intact, col 3 cleared (relative/POSIX/Win)
    for col3 in (_REL, abs_posix, abs_win):
        raw_csv = f"name,url,file\nf,https://example.org/view?id=1,{col3}"
        cleaned = sanitize_internal_media_paths(raw_csv, known_media_roots=(known_root,))
        rows = list(csv.reader(cleaned.splitlines()))
        assert rows == [["name", "url", "file"], ["f", "https://example.org/view?id=1", ""]]

    # 2. Structured syntax preserves URLs containing comma query lists verbatim
    md_alpha = f"[viewer](https://cdn.example.org/render?layers=preview,/{_REL})"
    md_slash = f"[viewer](https://cdn.example.org/render?layers=/preview,/{_REL})"
    quoted_alpha = f'"https://cdn.example.org/render?layers=preview,/{_REL}"'
    quoted_slash = f'"https://cdn.example.org/render?layers=/preview,/{_REL}"'
    bare_cloudinary = f"https://cdn.example.org/w_800,h_600/{_REL}"

    for expected in (md_alpha, md_slash, quoted_alpha, quoted_slash, bare_cloudinary):
        assert sanitize_internal_media_paths(expected, known_media_roots=(known_root,)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["nonstream", "stream", "nonstream_error", "stream_error"])
async def test_r19_02_provider_csv_relative_path_cleared_across_all_exits(
    tmp_path: Path, mode: str
) -> None:
    audio = _make_wav(tmp_path / "voice.wav")

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        staged = _extract_prompt_read_path(prompt)
        rel = staged[staged.index("media_sessions") :]
        payload = f"name,url,file\nf,https://example.org/view?id=1,{rel}"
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

    provider = _provider(tmp_path, factory)
    try:
        kwargs = dict(prompt="csv", session_id="s", audio_urls=[str(audio)])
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

        rows = list(csv.reader(actual.splitlines()))
        assert rows == [["name", "url", "file"], ["f", "https://example.org/view?id=1", ""]]
        assert "media_sessions" not in actual.lower()
    finally:
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["nonstream", "stream", "nonstream_error", "stream_error"])
async def test_r19_03_equivalent_json_representations_produce_identical_decoded_semantics(
    tmp_path: Path, mode: str
) -> None:
    audio = _make_wav(tmp_path / "voice.wav")
    expected_ext_urls: list[str] = []

    def stdin(proc, line):
        prompt = json.loads(line)["message"]["content"]
        staged_posix = _extract_prompt_read_path(prompt)
        staged_win = staged_posix.replace("/", "\\")
        file_uri = f"file:///{staged_posix.lstrip('/')}"
        ext_url = f"https://example.org/view?path={staged_posix}"
        expected_ext_urls.append(ext_url)

        plain_obj = {
            "path_posix": staged_posix,
            "path_win": staged_win,
            "file_uri": file_uri,
            "ext_url": ext_url,
            "ok": True,
        }
        plain_json = json.dumps(plain_obj, ensure_ascii=False)
        escaped_json = plain_json.replace("/", r"\/")
        assert json.loads(plain_json) == json.loads(escaped_json)

        payload = f"{plain_json}\n{escaped_json}"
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

    provider = _provider(tmp_path, factory)
    try:
        kwargs = dict(prompt="json eq", session_id="s", audio_urls=[str(audio)])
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

        line_plain, line_escaped = actual.splitlines()
        decoded_plain = json.loads(line_plain)
        decoded_escaped = json.loads(line_escaped)
        expected_decoded = {
            "path_posix": "",
            "path_win": "",
            "file_uri": "",
            "ext_url": expected_ext_urls[-1],
            "ok": True,
        }
        assert decoded_plain == expected_decoded
        assert decoded_escaped == expected_decoded
    finally:
        await provider.terminate()
