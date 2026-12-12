"""R13: host views, insertion, observation eviction and mixed replay."""

from types import SimpleNamespace

import pytest

from agy_provider.attachment_notices import NoticeIndex, NoticeMatch
from agy_provider.attachment_sources import bind_attachment_sources, clear_attachment_sources
from agy_provider.context_sync import build_sync_payload
from tests.test_attachment_review_r2 import _provider
from tests.test_attachment_review_r12 import _factory, _files, _request


def test_mixed_current_and_persisted_aliases_share_observation_order():
    scope = ("s", "c")
    short = "[Audio Attachment: path /temp/clip.wav]"
    long = short + " draft.wav]"
    index = NoticeIndex()
    index.remember(scope, (short, long))
    caption = ("read", ())
    temp = ("temporary RAG", ())
    first = (long, (NoticeMatch(0, len(long), long),))
    second = (long, (NoticeMatch(0, len(short), short),))
    index.remember_message(
        scope, "first", (caption, temp, first), persistent_parts=(caption, first)
    )
    index.remember_message(scope, "second", (caption, second))
    payload = build_sync_payload(
        prompt="again",
        contexts=[
            {
                "role": "user",
                "content": [{"type": "text", "text": t} for t in ("read", "temporary RAG", long)],
            },
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "read\\n" + long},
            {"role": "assistant", "content": "done"},
        ],
        attachment_notice_messages=index.message_observations(scope),
        attachment_notice_history=index.remember(scope, ()),
    )
    assert payload.messages[0].parts[2].confirmed_spans == first[1]
    assert payload.messages[2].parts[0].confirmed_spans == (NoticeMatch(6, 6 + len(short), short),)


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("inserted", [False, True])
async def test_current_origins_survive_insertions_and_image_placeholder(tmp_path, image, inserted):
    paths = _files(tmp_path)
    prompts, copied = [], []
    provider = _provider(tmp_path, _factory(prompts, copied))
    notice = f"[Audio Attachment: path {paths[0]}]"
    extras = [{"type": "image_url", "image_url": {"url": "base64://x"}}] if image else []
    extras += [{"type": "text", "text": notice}]
    req = SimpleNamespace(
        session_id="s",
        prompt="read",
        conversation=SimpleNamespace(cid="c"),
        extra_user_content_parts=extras,
    )
    bind_attachment_sources(
        SimpleNamespace(session_id="s", _agy_attachment_capture=([("Audio", str(paths[0]))], [])),
        req,
    )
    if inserted:
        extras.insert(0, {"type": "text", "text": "inserted context", "_no_save": True})
    content = [
        {"type": "text", "text": "read"},
        *[
            {"type": "text", "text": "[Image]"} if part["type"] == "image_url" else part
            for part in extras
        ],
    ]
    try:
        await provider.text_chat(
            contexts=[{"role": "user", "content": content}],
            session_id="s",
            conversation_id="c",
            extra_user_content_parts=extras,
        )
        assert copied[-1] == [paths[0].read_bytes()]
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["structured", "collapsed", "escaped"])
async def test_persisted_view_excludes_temporary_rag(tmp_path, form):
    paths = _files(tmp_path)
    prompts, copied = [], []
    provider = _provider(tmp_path, _factory(prompts, copied))
    extras, message = _request("read", paths[:1], "请转写[第二段]")
    extras.insert(0, {"type": "text", "text": "temporary RAG", "_no_save": True})
    message["content"].insert(1, {"type": "text", "text": "temporary RAG", "_no_save": True})
    try:
        await provider.text_chat(
            contexts=[message], session_id="s", conversation_id="c", extra_user_content_parts=extras
        )
        before = build_sync_payload(contexts=[message], extra_user_content_parts=extras)
        message["content"] = [p for p in message["content"] if not p.get("_no_save")]
        assert before.incoming_fps == build_sync_payload(contexts=[message]).incoming_fps
        if form != "structured":
            message["content"] = ("\n" if form == "collapsed" else "\\n").join(
                p["text"] for p in message["content"]
            )
        await provider.pool.close_all()
        await provider.text_chat(
            prompt="next",
            contexts=[message, {"role": "assistant", "content": "done"}],
            session_id="s",
            conversation_id="c",
        )
        assert "请转写[第二段]" in prompts[-1]
        assert copied[-1] == []
    finally:
        clear_attachment_sources()
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("evicted", [False, True])
async def test_mixed_history_views_and_partial_observation_eviction(tmp_path, evicted):
    paths = _files(tmp_path)
    prompts, copied = [], []
    provider = _provider(tmp_path, _factory(prompts, copied))
    try:
        extras, first = _request("read", paths[1:])
        await provider.text_chat(
            contexts=[first], session_id="s", conversation_id="c", extra_user_content_parts=extras
        )
        await provider.pool.close_all()
        extras, second = _request("read", paths[:1], " draft.wav]")
        await provider.text_chat(
            contexts=[second], session_id="s", conversation_id="c", extra_user_content_parts=extras
        )
        await provider.pool.close_all()
        if evicted:
            index = provider.pool._attachment_notice_index
            other = ("other", "c")
            n = "[Audio Attachment: path /temp/other.wav]"
            index.remember(other, (n,))
            for i in range(255):
                index.remember_message(other, str(i), ((n, (NoticeMatch(0, len(n), n),)),))
        else:
            second["content"] = "\\n".join(p["text"] for p in second["content"])
        await provider.text_chat(
            prompt="again",
            contexts=[
                first,
                {"role": "assistant", "content": "done"},
                second,
                {"role": "assistant", "content": "done"},
            ],
            session_id="s",
            conversation_id="c",
        )
        assert prompts[-1].count(" draft.wav]") == (0 if evicted else 1)
        assert copied[-1] == []
    finally:
        clear_attachment_sources()
        await provider.terminate()
