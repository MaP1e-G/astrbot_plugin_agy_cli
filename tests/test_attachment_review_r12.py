"""R12: original block lineage and message-specific history boundaries."""

import json
import re
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_provider.attachment_notices import NoticeIndex, NoticeMatch, notice_block_digest
from agy_provider.attachment_sources import bind_attachment_sources, clear_attachment_sources
from tests.conftest import FakeAgyProcess
from tests.test_attachment_review_r2 import _provider
from tests.test_runner import _success_events


def _files(tmp_path):
    paths = [tmp_path / "clip.wav", tmp_path / "clip.wav] draft.wav"]
    for n, path in enumerate(paths, 1):
        with wave.open(str(path), "wb") as writer:
            writer.setparams((1, 2, 8000, 0, "NONE", "NONE"))
            writer.writeframes(bytes([n]) * 160)
    return paths


def _request(label, paths, suffix=""):
    extras = [{"type": "text", "text": f"[Audio Attachment: path {path}]"} for path in paths]
    request = SimpleNamespace(
        session_id="s",
        prompt=label,
        conversation=SimpleNamespace(cid="c"),
        extra_user_content_parts=extras,
    )
    bind_attachment_sources(
        SimpleNamespace(
            session_id="s", _agy_attachment_capture=([("Audio", str(path)) for path in paths], [])
        ),
        request,
    )
    extras[0] = {"type": "text", "text": extras[0]["text"] + suffix}
    message = {"role": "user", "content": [{"type": "text", "text": label}, *extras]}
    return extras, message


def _factory(prompts, copied):
    def stdin(proc, line):
        text = json.loads(line)["message"]["content"]
        prompts.append(text)
        paths = re.findall(r'read_file\("([^"\n]+)"\)', text)
        copied.append([Path(path).read_bytes() for path in paths])
        for event in _success_events("done"):
            proc.emit_stdout_event(event)

    async def factory(*args, **kwargs):
        return FakeAgyProcess(on_stdin_line=stdin)

    return factory


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("suffix", [" draft.wav] keep both", " draft.wav]"])
async def test_two_current_blocks_keep_their_own_authorized_wav(tmp_path, streaming, suffix):
    paths = _files(tmp_path)
    prompts, copied = [], []
    provider = _provider(tmp_path, _factory(prompts, copied))
    extras, message = _request("read pair", paths, suffix)
    try:
        kwargs = dict(
            contexts=[message], session_id="s", conversation_id="c", extra_user_content_parts=extras
        )
        if streaming:
            responses = [r async for r in provider.text_chat_stream(**kwargs)]
            assert responses[-1].completion_text == "done"
        else:
            assert (await provider.text_chat(**kwargs)).completion_text == "done"
        assert copied[-1] == [path.read_bytes() for path in paths]
        assert suffix in prompts[-1]
        assert not list((tmp_path / "data").rglob("turn_*"))
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["structured", "collapsed", "escaped"])
async def test_cold_replay_restores_the_same_boundary_in_both_history_forms(tmp_path, form):
    paths = _files(tmp_path)
    prompts, copied = [], []
    provider = _provider(tmp_path, _factory(prompts, copied))
    suffix = " draft.wav] keep this"
    try:
        extras, message = _request("original long", paths[1:])
        await provider.text_chat(
            contexts=[message], session_id="s", conversation_id="c", extra_user_content_parts=extras
        )
        await provider.pool.close_all()
        extras, message = _request("original short", paths[:1], suffix)
        await provider.text_chat(
            contexts=[message], session_id="s", conversation_id="c", extra_user_content_parts=extras
        )
        assert suffix in prompts[-1]
        await provider.pool.close_all()
        if form != "structured":
            message = {
                "role": "user",
                "content": ("\n" if form == "collapsed" else "\\n").join(
                    part["text"] for part in message["content"]
                ),
            }
        await provider.text_chat(
            prompt="follow up",
            contexts=[message, {"role": "assistant", "content": "done"}],
            session_id="s",
            conversation_id="c",
        )
        assert suffix in prompts[-1]
        assert copied[-1] == []
        assert not list((tmp_path / "data").rglob("att_*"))
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["structured", "collapsed", "escaped"])
@pytest.mark.parametrize("same_label", [False, True])
async def test_identical_blocks_in_different_messages_do_not_overwrite_boundaries(
    tmp_path, form, same_label
):
    paths = _files(tmp_path)
    prompts, copied = [], []
    provider = _provider(tmp_path, _factory(prompts, copied))
    suffix = " draft.wav]"
    try:
        extras, long_message = _request("read" if same_label else "original long", paths[1:])
        await provider.text_chat(
            contexts=[long_message],
            session_id="s",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        await provider.pool.close_all()
        extras, short_message = _request(
            "read" if same_label else "original short", paths[:1], suffix
        )
        await provider.text_chat(
            contexts=[short_message],
            session_id="s",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        assert long_message["content"][1]["text"] == short_message["content"][1]["text"]
        await provider.pool.close_all()
        if form != "structured":
            long_message, short_message = [
                {
                    "role": "user",
                    "content": ("\n" if form == "collapsed" else "\\n").join(
                        part["text"] for part in message["content"]
                    ),
                }
                for message in (long_message, short_message)
            ]
        await provider.text_chat(
            prompt="again",
            session_id="s",
            conversation_id="c",
            contexts=[
                long_message,
                {"role": "assistant", "content": "done"},
                short_message,
                {"role": "assistant", "content": "done"},
            ],
        )
        assert prompts[-1].count(suffix) == 1
        assert copied[-1] == []
    finally:
        clear_attachment_sources()
        await provider.terminate()


def test_message_records_keep_observation_order_on_retry():
    index = NoticeIndex()
    scope = ("s", "c")
    short = "[Audio Attachment: path /temp/clip.wav]"
    long = short + " draft.wav]"
    index.remember(scope, (short, long))
    first = ((long, (NoticeMatch(0, len(long), long),)),)
    second = ((long, (NoticeMatch(0, len(short), short),)),)
    index.remember_message(scope, "first", first)
    index.remember_message(scope, "second", second)
    index.remember_message(scope, "first", first)
    assert index.message_boundaries(scope)[notice_block_digest(long)] == (first[0][1], second[0][1])


def test_message_records_are_bounded_scoped_and_removed_with_any_notice():
    index = NoticeIndex(max_entries=2)
    scope = ("s", "c")
    a, b = (f"[Audio Attachment: path /temp/{n}.wav]" for n in ("a", "b"))
    index.remember(scope, (a, b))
    parts = (
        (a + " private prose", (NoticeMatch(0, len(a), a),)),
        (b, (NoticeMatch(0, len(b), b),)),
    )
    for n in range(3):
        index.remember_message(scope, str(n), parts)
    assert len(index._messages) == 2
    assert (scope, "0") not in index._messages
    assert "private prose" not in repr(index._messages)
    assert index.message_boundaries(("s", "other")) == {}
    assert index.message_boundaries(scope)
    index.remember(scope, ("[Audio Attachment: path /temp/c.wav]",))
    assert index.message_boundaries(scope) == {}
    assert index._messages == {}
    index.remember_message(scope, "partial", parts)
    assert index._messages == {}
    index.remember_message(scope, "valid", ((b, (NoticeMatch(0, len(b), b),)),))
    assert index._messages
    index.clear()
    assert index.message_boundaries(scope) == {}
    assert not index._messages


def test_repeated_notices_cannot_create_unbounded_message_coordinates():
    index = NoticeIndex(max_entries=2)
    scope = ("s", "c")
    notice = "[Audio Attachment: path /temp/a.wav]"
    index.remember(scope, (notice,))
    part = (notice, (NoticeMatch(0, len(notice), notice),))
    index.remember_message(scope, "large", (part,) * 3)
    assert not index.message_boundaries(scope)
