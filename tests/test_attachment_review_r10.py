"""R10: distinguish current snapshots, independent blocks and historical candidates."""

import gc
import json
import weakref
from itertools import product
from types import SimpleNamespace

import pytest

from agy_provider.attachment_notices import NoticeIndex, notice_pattern
from agy_provider.attachment_sources import bind_attachment_sources, clear_attachment_sources
from agy_provider.context_sync import build_sync_payload
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events

OLD = "[Audio Attachment: path /host/temp/audio.wav]"
NEW = "[Audio Attachment: path /host/temp/audio.wav]alternate.wav]"


def _bind(prompt, conversation, extras):
    bind_attachment_sources(
        SimpleNamespace(session_id="session"),
        SimpleNamespace(
            session_id="session",
            prompt=prompt,
            conversation=SimpleNamespace(cid=conversation),
            extra_user_content_parts=extras,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [False, True])
async def test_historical_short_prefix_cannot_veto_independent_long_notice(tmp_path, history):
    prompts = []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    extras = [{"type": "text", "text": OLD}]
    _bind("read", "c", extras)
    try:
        await provider.text_chat(
            prompt="read",
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        await provider.pool.close_all()
        contexts = [
            {
                "role": "user",
                "content": [{"type": "text", "text": "read"}, {"type": "text", "text": NEW}],
            }
        ]
        arguments = dict(session_id="session", conversation_id="c", contexts=contexts)
        if history:
            contexts.append({"role": "assistant", "content": "done"})
            arguments["prompt"] = "next"
        await provider.text_chat(**arguments)
        assert "alternate.wav" not in prompts[-1]
        assert "/host/temp" not in prompts[-1]
        assert "附件" in prompts[-1]
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
async def test_historical_index_does_not_buffer_a_plain_text_stream(tmp_path):
    async def factory(*args, **kwargs):
        return FakeAgyProcess(scripted_turns=[_success_events("one two", chunks=["one", " two"])])

    provider = _provider(tmp_path, factory)
    extras = [{"type": "text", "text": OLD}]
    _bind("read", "c", extras)
    try:
        await provider.text_chat(
            prompt="read",
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        await provider.pool.close_all()
        responses = [
            r
            async for r in provider.text_chat_stream(
                prompt="plain", session_id="session", conversation_id="c"
            )
        ]
        assert [r.completion_text for r in responses if r.is_chunk] == ["one", " two"]
        assert responses[-1].completion_text == "one two"
        assert provider.pool._attachment_notice_index.remember(("session", "c"), ()) == (OLD,)
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_legacy_host_separates_a_b_and_recovers_a_cold_replay(tmp_path, streaming):
    notice = "[Video Attachment in quoted message: name clip.mp4, ref clip.mp4]"
    suffix = "Please summarize [this]"
    prompts = []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        for event in _success_events("one two", chunks=["one", " two"]):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)

    async def call(**kwargs):
        if streaming:
            return [r async for r in provider.text_chat_stream(**kwargs)]
        return await provider.text_chat(**kwargs)

    try:
        extras_a = [{"type": "text", "text": notice}]
        _bind("read", "A", extras_a)
        await call(prompt="read", session_id="session", extra_user_content_parts=extras_a)
        assert provider.pool._attachment_notice_index.remember(("session", "A"), ()) == (notice,)
        await provider.pool.close_all()
        extras_b = []
        _bind("plain B", "B", extras_b)
        responses = [
            r
            async for r in provider.text_chat_stream(
                prompt="plain B", session_id="session", extra_user_content_parts=extras_b
            )
        ]
        assert [r.completion_text for r in responses if r.is_chunk] == ["one", " two"]
        assert provider.pool._attachment_notice_index.remember(("session", "B"), ()) == ()
        assert provider.pool._attachment_notice_index.remember(("session", ""), ()) == ()
        await provider.pool.close_all()
        extras_a2 = []
        _bind("next", "A", extras_a2)
        await call(
            session_id="session",
            extra_user_content_parts=extras_a2,
            contexts=[
                {"role": "user", "content": "read\n" + notice + suffix},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "next"},
            ],
        )
        assert suffix in prompts[-1]
        assert "clip.mp4" not in prompts[-1]
        assert "历史轮次" in prompts[-1]
    finally:
        clear_attachment_sources()
        await provider.terminate()


def test_matcher_snapshots_are_collectable_without_touching_shared_regex_cache():
    index = NoticeIndex(max_entries=1)
    refs = []
    for number in range(4):
        notice = f"[Video Attachment: name clip{number}.mp4, ref https://example.invalid/{number}?nonce=R10]"
        snapshot = notice_pattern(index.remember(("s", "c"), (notice,)))
        refs.append(weakref.ref(snapshot))
        del snapshot
    index.clear()
    gc.collect()
    assert all(reference() is None for reference in refs)


@pytest.mark.asyncio
async def test_pure_text_progress_is_not_disabled_by_an_unused_notice_index(tmp_path):
    def stdin(proc, line):
        proc.emit_stdout_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "planner_response",
                    "response": "我先检查一下。",
                },
            }
        )
        proc.emit_stdout_event(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool_call",
                    "tool_name": "read_file",
                    "state": "RUNNING",
                },
            }
        )
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    extras = [{"type": "text", "text": OLD}]
    _bind("read", "c", extras)
    sent = []

    async def progress(text):
        sent.append(text)
        return True

    try:
        await provider.text_chat(
            prompt="read",
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        await provider.pool.close_all()
        response = await provider.pool.run_turn(
            provider_id="review",
            provider_config=provider.provider_config,
            prompt="plain",
            session_id="session",
            conversation_id="c",
            on_progress_text=progress,
        )
        assert response.completion_text == "done"
        assert sent == ["我先检查一下。"]
    finally:
        clear_attachment_sources()
        await provider.terminate()


def test_literal_matching_keeps_earliest_longest_nonoverlapping_occurrences():
    # Compare against a small literal oracle, including overlaps and repeated prefixes.
    for tokens in (("a", "ab", "aba"), ("aa", "a"), (OLD, NEW)):
        matcher = notice_pattern(tokens)
        assert matcher is not None
        texts = [" ".join(tokens), "".join(reversed(tokens)), "".join(tokens) * 3]
        texts += ["".join(chars) for chars in product("ab", repeat=5)]
        for text in texts:
            expected = []
            cursor = 0
            while cursor < len(text):
                matching = [token for token in tokens if text.startswith(token, cursor)]
                if matching:
                    token = max(matching, key=len)
                    expected.append((cursor, cursor + len(token), token))
                    cursor += len(token)
                else:
                    cursor += 1
            actual = [(match.start, match.end, match.text) for match in matcher.finditer(text)]
            assert actual == expected


def test_current_snapshot_does_not_veto_an_independent_historical_block():
    suffix = "Please summarize [this]"
    payload = build_sync_payload(
        attachment_notices=(OLD,),
        contexts=[
            {"role": "user", "content": [{"type": "text", "text": NEW}]},
            {"role": "assistant", "content": "done"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "read"},
                    {"type": "text", "text": OLD + suffix},
                ],
            },
        ],
    )
    assert NEW in payload.messages[0].attachment_notices
    assert OLD + suffix not in payload.messages[-1].attachment_notices


def test_attachment_presence_comes_from_content_not_index_records():
    plain = build_sync_payload(prompt="plain", attachment_notice_history=(OLD,))
    actual = build_sync_payload(
        prompt="read", contexts=[{"role": "user", "content": OLD}], attachment_notice_history=(OLD,)
    )
    assert not plain.has_attachments
    assert actual.has_attachments


def test_observed_block_records_are_scoped_bounded_and_release_evicted_texts():
    index = NoticeIndex(max_entries=1)
    scope = ("session", "A")
    joined = OLD + "Please summarize [this]"
    index.remember(scope, (OLD,))
    index.remember_block(scope, joined, (OLD,))
    assert tuple(index.block_boundaries(scope).values()) == ((OLD,),)
    assert joined not in index.block_boundaries(scope)
    assert index.block_boundaries(("session", "B")) == {}
    index.remember(scope, (NEW,))
    assert index.block_boundaries(scope) == {}  # Eviction invalidates the whole record.
    index.remember_block(scope, NEW, (NEW,))
    assert tuple(index.block_boundaries(scope).values()) == ((NEW,),)
    index.clear()
    assert index.block_boundaries(scope) == {}


@pytest.mark.asyncio
async def test_previously_joined_structured_history_keeps_its_recorded_boundary(tmp_path):
    prompts = []

    def stdin(proc, line):
        prompts.append(json.loads(line)["message"]["content"])
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    provider = _provider(tmp_path, factory)
    extras = [{"type": "text", "text": OLD}]
    _bind("read", "c", extras)
    suffix = "Please summarize [this]"
    message = {
        "role": "user",
        "content": [{"type": "text", "text": "read"}, {"type": "text", "text": OLD + suffix}],
    }
    try:
        await provider.text_chat(
            contexts=[message],
            session_id="session",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        await provider.pool.close_all()
        await provider.text_chat(
            prompt="next",
            session_id="session",
            conversation_id="c",
            contexts=[message, {"role": "assistant", "content": "done"}],
        )
        assert all(suffix in text for text in prompts)
        assert all("/host/temp" not in text for text in prompts)
    finally:
        clear_attachment_sources()
        await provider.terminate()
