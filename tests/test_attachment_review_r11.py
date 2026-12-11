"""R11: confirmed block boundaries outrank historical candidates; evictions invalidate records."""

import json
import wave
from types import SimpleNamespace

import pytest

from agy_provider.attachment_notices import NoticeIndex
from agy_provider.attachment_sources import bind_attachment_sources, clear_attachment_sources
from agy_provider.context_sync import build_sync_payload, plan_context_sync, render_prompt_for_agy
from agy_provider.media import MediaCacheManager
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("remainder", ["", " and keep the rest."])
async def test_current_short_notice_outweighs_historical_long_candidate(
    tmp_path, streaming, remainder
):
    source = tmp_path / "audio.wav"
    with wave.open(str(source), "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        writer.writeframes(bytes(160))
    short = f"[Audio Attachment: path {source}]"
    prefix = "Please transcribe [prefix]"
    long = short + prefix
    prompts, copies = [], []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        copies.append(len(list((tmp_path / "data").rglob("att_*"))))
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)

    def bind(notice, sources):
        extras = [{"type": "text", "text": notice}]
        bind_attachment_sources(
            SimpleNamespace(session_id="session", _agy_attachment_capture=(sources, [])),
            SimpleNamespace(
                session_id="session",
                prompt="read",
                conversation=SimpleNamespace(cid="c"),
                extra_user_content_parts=extras,
            ),
        )
        return extras

    try:
        extras = bind(long, [])
        await provider.text_chat(
            prompt="read",
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        await provider.pool.close_all()
        extras = bind(short, [("Audio", str(source))])
        kwargs = dict(
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=extras,
            contexts=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "read"},
                        {"type": "text", "text": short + prefix + remainder},
                    ],
                }
            ],
        )
        if streaming:
            responses = [r async for r in provider.text_chat_stream(**kwargs)]
            response = responses[-1]
        else:
            response = await provider.text_chat(**kwargs)
        assert response.completion_text == "done"
        assert "read_file" in prompts[-1]
        assert prefix + remainder in prompts[-1]
        assert str(source) not in prompts[-1]
        assert copies == [0, 1]
        assert not list((tmp_path / "data").rglob("turn_*"))
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_default_capacity_eviction_does_not_block_independent_history_recapture(
    tmp_path, partial
):
    scope = ("session", "c")
    short = "[Audio Attachment: path /host/temp/audio.wav]"
    full = "[Audio Attachment: path /host/temp/audio.wav]final.wav]"
    index = NoticeIndex()  # Exercise the production default of 256 entries.
    index.remember(scope, (full, short))
    index.remember_block(scope, full, (full, short) if partial else (full,))
    fillers = [f"[Audio Attachment: path /host/temp/padding_{n}.wav]" for n in range(255)]
    index.remember(scope, (*fillers, short))
    assert full not in index.remember(scope, ())

    async def render(source_index):
        payload = build_sync_payload(
            attachment_notice_history=source_index.remember(scope, ()),
            attachment_notice_blocks=source_index.block_boundaries(scope),
            contexts=[
                {"role": "user", "content": [{"type": "text", "text": full}]},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "next"},
            ],
        )
        plan = plan_context_sync(
            payload,
            session_id="session",
            conversation_id="c",
            current_config_sig="cfg",
            max_turns_per_session=80,
            warm_session=None,
        )
        return await render_prompt_for_agy(plan, MediaCacheManager(tmp_path / "images"))

    actual = await render(index)
    expected = await render(NoticeIndex())
    assert actual == expected
    assert "final.wav" not in actual
    assert "历史轮次" in actual
    assert index.block_boundaries(scope) == {}


@pytest.mark.parametrize("partial", [False, True])
def test_missing_notice_ids_do_not_create_empty_block_records(partial):
    index = NoticeIndex()
    scope = ("s", "c")
    present = "[Audio Attachment: path /host/temp/present.wav]"
    index.remember(scope, (present,))
    index.remember_block(
        scope,
        "unrestorable joined block",
        (present, "absent notice") if partial else ("absent notice",),
    )
    assert index.block_boundaries(scope) == {}


@pytest.mark.asyncio
async def test_full_index_keeps_a_newly_observed_current_boundary(tmp_path):
    prompts = []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    scope = ("session", "c")
    old = tuple(f"[Audio Attachment: path /host/temp/old_{n}.wav]" for n in range(256))
    provider.pool._attachment_notice_index.remember(scope, old)
    fresh = "[Audio Attachment: path /host/temp/fresh.wav]"
    suffix = "Please transcribe [this]"
    extras = [{"type": "text", "text": fresh}]
    bind_attachment_sources(
        SimpleNamespace(session_id="session"),
        SimpleNamespace(
            session_id="session",
            prompt="read",
            conversation=SimpleNamespace(cid="c"),
            extra_user_content_parts=extras,
        ),
    )
    try:
        await provider.text_chat(
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=extras,
            contexts=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "read"},
                        {"type": "text", "text": fresh + suffix},
                    ],
                }
            ],
        )
        assert fresh in provider.pool._attachment_notice_index.remember(scope, ())
        await provider.pool.close_all()
        await provider.text_chat(
            prompt="next",
            session_id="session",
            conversation_id="c",
            contexts=[
                {"role": "user", "content": "read\n" + fresh + suffix},
                {"role": "assistant", "content": "done"},
            ],
        )
        assert suffix in prompts[-1]
        assert "/host/temp" not in prompts[-1]
    finally:
        clear_attachment_sources()
        await provider.terminate()
