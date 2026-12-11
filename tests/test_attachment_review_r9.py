"""R9: capture independent host notice blocks before later text concatenation."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from agy_provider.attachment_notices import NoticeIndex, capture_notice_blocks
from agy_provider.attachment_sources import bind_attachment_sources, clear_attachment_sources
from agy_provider.context_sync import (
    _rewrite_attachment_notices,
    build_sync_payload,
    plan_context_sync,
    render_prompt_for_agy,
)
from agy_provider.media import MediaCacheManager
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events

CASES = [
    (
        "[Video Attachment in quoted message: name clip.mp4, ref "
        "https://example.invalid/clip.mp4?label=].draft&format=preview]",
        " Please summarize.",
    ),
    (
        "[Video Attachment in quoted message: name clip.mp4, ref "
        "https://example.invalid/clip.mp4?page=1]",
        "Please summarize.",
    ),
    ("[Audio Attachment: path /host/temp/voice.wav]", "请转写。"),
    ("[File Attachment: name original.txt, path /host/temp/cache.txt]", "请总结。"),
    ("[Audio Attachment: path /host/temp/recording]", " Please summarize."),
    (
        "[Video Attachment in quoted message: name clip.mp4, ref clip.mp4]",
        " Please explain this, path /docs.",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("tail", ["", " [正文保留]"])
@pytest.mark.parametrize("notice,suffix", CASES)
async def test_bound_notice_survives_current_and_collapsed_history_render(
    tmp_path, streaming, notice, suffix, tail
):
    suffix += tail
    extras = [{"type": "text", "text": notice}]
    req = SimpleNamespace(
        session_id="session",
        prompt="read",
        conversation=SimpleNamespace(cid="conversation"),
        extra_user_content_parts=extras,
    )
    # Snapshot while the host still has the independent original block.
    bind_attachment_sources(SimpleNamespace(session_id="session"), req)
    delivered = []

    def stdin(proc, line):
        delivered.append(json.loads(line)["message"]["content"])
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)

    async def call(**kwargs):
        if streaming:
            return [r async for r in provider.text_chat_stream(**kwargs)]
        return await provider.text_chat(**kwargs)

    try:
        # A later hook concatenates user text without changing the source extras.
        current = {
            "role": "user",
            "content": [
                {"type": "text", "text": "read"},
                {"type": "text", "text": notice + suffix},
            ],
        }
        await asyncio.create_task(
            call(
                contexts=[current],
                session_id="session",
                conversation_id="conversation",
                extra_user_content_parts=extras,
            )
        )
        # Cold replay with just a collapsed history string, no current grant/extras.
        await provider.pool.close_all()
        history = [
            {"role": "user", "content": "read\n" + notice + suffix},
            {"role": "assistant", "content": "done"},
        ]
        await asyncio.create_task(
            call(
                prompt="next",
                contexts=history,
                session_id="session",
                conversation_id="conversation",
            )
        )
        for text in delivered:
            assert suffix in text
            assert "format=preview" not in text
            assert "example.invalid" not in text
            assert "/host/temp" not in text
            assert "clip.mp4" not in text
            assert "read_file" not in text  # Boundary metadata does not grant access.
        assert "历史轮次" in delivered[-1]
        assert not list((tmp_path / "data").rglob("att_*"))
    finally:
        clear_attachment_sources()
        await provider.terminate()


def test_boundary_metadata_does_not_change_fingerprints():
    notice = CASES[0][0]
    contexts = [{"role": "user", "content": "read\n" + notice + "Please summarize."}]
    plain = build_sync_payload(contexts=contexts)
    recorded = build_sync_payload(contexts=contexts, attachment_notices=(notice,))
    assert plain.incoming_fps == recorded.incoming_fps
    assert plain.messages[0].parts == recorded.messages[0].parts
    assert recorded.messages[0].attachment_notices == (notice,)
    assert recorded.messages[0].attachment_sources == ()


def test_boundary_index_is_bounded_scoped_and_clearable():
    index = NoticeIndex(max_entries=2, max_chars=120)
    first = "[Audio Attachment: path /temp/first.wav]"
    second = "[Audio Attachment: path /temp/second.wav]"
    third = "[Audio Attachment: path /temp/third.wav]"
    assert index.remember(("session", "a"), (first,)) == (first,)
    assert index.remember(("other", "a"), ()) == ()
    assert index.remember(("session", "b"), ()) == ()
    index.remember(("session", "a"), (second, third))
    assert index.remember(("session", "a"), ()) == (second, third)
    index.remember(("session", "a"), ("x" * 121,))
    assert index.remember(("session", "a"), ()) == (second, third)
    chars = NoticeIndex(max_entries=10, max_chars=len(second) + len(third) - 1)
    assert chars.remember(("session", "a"), (second, third)) == (third,)
    index.clear()
    assert index.remember(("session", "a"), ()) == ()


def test_capture_keeps_exact_independent_block_not_a_parsed_prefix():
    notice = CASES[0][0]
    assert capture_notice_blocks([{"type": "text", "text": notice}]) == (notice,)
    assert capture_notice_blocks([{"type": "text", "text": notice + "Please summarize."}]) == ()


def test_collapsed_history_is_not_recaptured_as_an_independent_notice():
    notice = CASES[0][0]
    payload = build_sync_payload(
        contexts=[{"role": "user", "content": notice + "Please summarize [this]"}]
    )
    assert payload.messages[0].attachment_notices == ()


@pytest.mark.asyncio
async def test_unknown_legacy_query_degrades_without_leaking_its_tail():
    notice, suffix = CASES[0]
    text = await _rewrite_attachment_notices(notice + suffix, None, current=False)
    assert "format=preview" not in text
    assert "example.invalid" not in text


@pytest.mark.asyncio
async def test_notice_metadata_does_not_authorize_an_existing_temp_file(tmp_path):
    source = tmp_path / "private.txt"
    source.write_text("private contents")
    notice = f"[File Attachment: name private.txt, path {source}]"
    extras = [{"type": "text", "text": notice}]
    request = SimpleNamespace(session_id="session", prompt="read", extra_user_content_parts=extras)
    bind_attachment_sources(SimpleNamespace(session_id="session"), request)
    prompts = []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    try:
        await provider.text_chat(
            prompt="read", session_id="session", extra_user_content_parts=extras
        )
        assert source.read_text() == "private contents"
        assert "read_file" not in prompts[-1]
        assert str(source) not in prompts[-1]
        assert not list((tmp_path / "data").rglob("att_*"))
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
async def test_original_boundary_and_component_grant_keep_attachment_readable_after_join(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("contents")
    notice = f"[File Attachment: name notes.txt, path {source}]"
    extras = [{"type": "text", "text": notice}]
    request = SimpleNamespace(session_id="session", prompt="read", extra_user_content_parts=extras)
    bind_attachment_sources(
        SimpleNamespace(
            session_id="session", _agy_attachment_capture=([("File", str(source))], [])
        ),
        request,
    )

    def stdin(proc, line):
        text = json.loads(line)["message"]["content"]
        assert "read_file" in text
        assert "请总结。" in text
        assert str(source) not in text
        assert len(list((tmp_path / "data").rglob("att_*"))) == 1
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    try:
        response = await provider.text_chat(
            session_id="session",
            extra_user_content_parts=extras,
            contexts=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "read"},
                        {"type": "text", "text": notice + "请总结。"},
                    ],
                }
            ],
        )
        assert response.completion_text == "done"
        assert not list((tmp_path / "data").rglob("turn_*"))
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("notice,suffix", CASES)
async def test_independent_history_blocks_recover_boundaries_without_memory(
    tmp_path, notice, suffix
):
    payload = build_sync_payload(
        contexts=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "read"},
                    {"type": "text", "text": notice},
                    {"type": "text", "text": suffix},
                ],
            },
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "next"},
        ]
    )
    plan = plan_context_sync(
        payload,
        session_id="s",
        conversation_id=None,
        current_config_sig="c",
        max_turns_per_session=80,
        warm_session=None,
    )
    text = await render_prompt_for_agy(plan, MediaCacheManager(tmp_path / "images"))
    assert suffix.strip() in text
    assert notice not in text
    assert "format=preview" not in text
    assert "example.invalid" not in text
    assert "历史轮次" in text
