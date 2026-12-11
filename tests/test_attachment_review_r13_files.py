"""R13 regressions for damaged WAVs, output paths and extension configuration."""

import json
import wave
from dataclasses import replace

import pytest

from agy_provider.config import PluginRuntimeConfig
from agy_provider.protocol import sanitize_internal_media_paths
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["half-data", "header-only", "missing-data-chunk"])
@pytest.mark.parametrize("max_seconds", [0, 600])
async def test_damaged_wav_is_rejected_without_losing_body(tmp_path, damage, max_seconds):
    source = tmp_path / "voice.wav"
    with wave.open(str(source), "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        writer.writeframes(bytes(16000))
    original = source.read_bytes()
    if damage == "half-data":
        damaged = original[: 44 + 8000]
    elif damage == "header-only":
        damaged = original[:44]
    else:
        # Keep a complete fmt chunk and an accurate RIFF size, but no data chunk.
        damaged = original[:36]
        damaged = damaged[:4] + (len(damaged) - 8).to_bytes(4, "little") + damaged[8:]
    source.write_bytes(damaged)
    prompts, copies = [], []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        copies.append(list((tmp_path / "data").rglob("att_*")))
        for event in _success_events("body still completed"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    provider._config_store.update(
        replace(provider._config_store.get(), max_audio_seconds=max_seconds)
    )
    try:
        result = await provider.text_chat(
            prompt="Please process the normal body too",
            session_id="session",
            audio_urls=[str(source)],
        )
        assert result.completion_text == "body still completed"
        assert "Please process the normal body too" in prompts[-1]
        assert "read_file" not in prompts[-1]
        assert str(source) not in prompts[-1]
        assert copies[-1] == []
        assert not list((tmp_path / "data").rglob("turn_*"))
    finally:
        await provider.terminate()


_RELATIVE = "media_sessions/s_test/turn_123abc/att_1_0123456789abcdef.pdf"
_LOCAL_PATHS = (
    _RELATIVE,
    "C:/private (archive)/plugin/" + _RELATIVE,
    "C:/private [archive]/plugin/" + _RELATIVE,
    "/private (archive)/plugin/" + _RELATIVE,
    "/private [archive]/plugin/" + _RELATIVE,
)


@pytest.mark.parametrize("path", _LOCAL_PATHS)
def test_local_attachment_path_removal_includes_relative_and_bracketed_roots(path):
    external = "https://example.invalid/public/" + _RELATIVE
    text = f"before {path} after; external {external}"
    assert sanitize_internal_media_paths(text) == f"before after; external {external}"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("path", _LOCAL_PATHS)
async def test_provider_does_not_expose_relative_or_special_directory_paths(
    tmp_path, streaming, path
):
    audio = tmp_path / "voice.wav"
    with wave.open(str(audio), "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        writer.writeframes(bytes(160))
    external = "https://example.invalid/public/" + _RELATIVE
    response = f"before {path} after; external {external}"

    def stdin(proc, _line):
        cut = response.index("media_sessions") + 5
        for piece in (response[:cut], response[cut:]):
            proc.emit_stdout_event({"event": "assistant", "delta": piece})
        for event in _success_events(response):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    try:
        kwargs = dict(prompt="listen", session_id="session", audio_urls=[str(audio)])
        if streaming:
            results = [result async for result in provider.text_chat_stream(**kwargs)]
            assert results
            for result in results:
                if result.completion_text:
                    assert result.completion_text == f"before after; external {external}"
        else:
            result = await provider.text_chat(**kwargs)
            assert result.completion_text == f"before after; external {external}"
    finally:
        await provider.terminate()


@pytest.mark.parametrize("raw", [["txt,md"], [".TXT, md", "pdf"], '["txt,md"]'])
def test_webui_extension_list_accepts_comma_separated_entries(raw):
    expected = ("txt", "md", "pdf") if isinstance(raw, list) and len(raw) == 2 else ("txt", "md")
    cfg = PluginRuntimeConfig.from_mapping({"allowed_file_extensions": raw})
    assert cfg.allowed_file_extensions == expected
