"""R8 regressions assert complete output and linear notice-boundary work."""

from unittest.mock import patch

import pytest

from agy_provider import context_sync
from agy_provider.context_sync import build_sync_payload, plan_context_sync, render_prompt_for_agy
from agy_provider.media import MediaCacheManager


async def _render_notice(notice, history, cache):
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "read"},
                {"type": "text", "text": notice},
            ],
        }
    ]
    if history:
        messages += [{"role": "assistant", "content": "done"}, {"role": "user", "content": "next"}]
    plan = plan_context_sync(
        build_sync_payload(contexts=messages),
        session_id="s",
        conversation_id=None,
        current_config_sig="c",
        max_turns_per_session=80,
        warm_session=None,
    )
    return await render_prompt_for_agy(plan, cache)


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [False, True])
@pytest.mark.parametrize(
    "query",
    [
        "?labels[]=draft&format=preview",
        "?filter[labels][]=draft&format=preview",
        "?labels=[draft]&format=preview",
        "?labels%5B%5D=draft&format=preview",
        "?labels=]draft&format=preview",
    ],
)
async def test_complete_query_removed_and_suffix_preserved_in_render(tmp_path, history, query):
    cache = MediaCacheManager(tmp_path / "images")
    ref = "https://example.invalid/clip.mp4"
    suffix = " Please explain the clip, path /docs. Keep [this] exactly."
    base = f"[Video Attachment in quoted message: name clip.mp4, ref {ref}]"
    candidate = f"[Video Attachment in quoted message: name clip.mp4, ref {ref}{query}]"
    expected = await _render_notice(base + suffix, history, cache)
    actual = await _render_notice(candidate + suffix, history, cache)
    assert actual == expected
    assert "format=preview" not in actual
    assert "example.invalid" not in actual
    assert suffix in actual


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [False, True])
@pytest.mark.parametrize(
    "kind,quoted", [("File", False), ("File", True), ("Audio", False), ("Audio", True)]
)
@pytest.mark.parametrize(
    "name", ["summary[final", "summary]final", "summary.txt]final", "summary] final"]
)
async def test_file_and_audio_brackets_leave_no_residue_or_missing_prose(
    tmp_path, history, kind, quoted, name
):
    cache = MediaCacheManager(tmp_path / "images")
    ext = "txt" if kind == "File" else "wav"
    header = f"[{kind} Attachment{' in quoted message' if quoted else ''}: "
    suffix = " Please explain this attachment, path /docs. Keep [this] exactly."

    def notice(basename):
        display = f"name {basename}.{ext}, " if kind == "File" else ""
        return f"{header}{display}path /host/temp/{basename}.{ext}]"

    expected = await _render_notice(notice("summary") + suffix, history, cache)
    actual = await _render_notice(notice(name) + suffix, history, cache)
    assert actual == expected
    assert "/host/temp" not in actual
    assert name not in actual
    assert suffix in actual


@pytest.mark.parametrize("count", [4, 8, 16, 64])
def test_long_prose_is_not_rescanned_for_notice_candidates(count):
    notice = "[Video Attachment: name clip.mp4, path /host/clip.mp4]"
    suffix = " " + " ".join(f"Read [section {n}], path /docs/{n}." for n in range(count))

    class MeasuredText(str):
        copied = 0

        def __getitem__(self, key):
            value = super().__getitem__(key)
            if isinstance(key, slice):
                self.copied += len(value)
            return value

    text = MeasuredText(notice + suffix)
    with patch.object(context_sync, "Path", wraps=context_sync.Path) as paths:
        assert list(context_sync._attachment_notice_spans(text)) == [(0, len(notice), "Video")]
    assert paths.call_count <= 4
    assert text.copied <= 8 * len(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [False, True])
async def test_display_name_alias_cannot_match_a_file_mentioned_in_following_prose(
    tmp_path, history
):
    suffix = " Read /docs/original.txt] and keep this question."
    notice = "[File Attachment: name original.txt, path /host/temp/cache.txt]"
    cache = MediaCacheManager(tmp_path / "images")
    expected = await _render_notice(
        "[File Attachment: name cache.txt, path /host/temp/cache.txt]" + suffix, history, cache
    )
    actual = await _render_notice(notice + suffix, history, cache)
    assert actual == expected
    assert suffix in actual
