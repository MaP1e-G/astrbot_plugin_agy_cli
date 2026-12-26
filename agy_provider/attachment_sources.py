"""Bind attachment provenance to the actual message and its host materialization."""

from __future__ import annotations

import contextvars
import os
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

import astrbot.core.message.components as Comp

from .attachment_notices import capture_notice_blocks
from .attachments import ProactiveAttachment

_CAPTURE_ATTR = "_agy_attachment_capture"


def _components(event: Any) -> Iterator[tuple[str, Any, int]]:
    chain = getattr(getattr(event, "message_obj", None), "message", ()) or ()
    pending = [(component, 0) for component in chain]
    seen: set[int] = set()
    while pending:
        component, depth = pending.pop(0)
        if id(component) in seen:
            continue
        seen.add(id(component))
        if isinstance(component, Comp.Reply):
            pending.extend((child, depth + 1) for child in getattr(component, "chain", ()) or ())
        for kind, cls_name in (("File", "File"), ("Video", "Video"), ("Audio", "Record")):
            if isinstance(component, getattr(Comp, cls_name, ())):
                yield kind, component, depth


def observe_attachment_materialization(event: Any) -> None:
    """Record converter results on these component instances before host input assembly.

    Wrapping is lazy. It neither downloads files nor changes converter results.
    Observing the result is necessary because remote video/audio resolvers can
    generate a fresh random temp filename for every conversion.
    """
    if getattr(event, _CAPTURE_ATTR, None) is not None:
        return
    paths: list[tuple[str, str]] = []
    restorations: list[tuple[Any, str, Any, bool]] = []
    setattr(event, _CAPTURE_ATTR, (paths, restorations))
    materialized: dict[int, str] = {}
    event._agy_materialized_paths = materialized
    for kind, component, _ in _components(event):
        method = "get_file" if kind == "File" else "convert_to_file_path"
        original = getattr(component, method, None)
        if not callable(original):
            continue

        async def record(*args, _original=original, _kind=kind, _component=component, **kwargs):
            result = await _original(*args, **kwargs)
            if isinstance(result, str):
                paths.append((_kind, result))
                materialized[id(_component)] = result
            return result

        had_override = method in getattr(component, "__dict__", {})
        try:
            object.__setattr__(component, method, record)
            restorations.append((component, method, original, had_override))
        except (AttributeError, TypeError):
            continue


@dataclass(slots=True)
class _SourceBinding:
    keys: frozenset[str]
    sources: tuple[tuple[str, str], ...]
    request: Any
    notices: tuple[str, ...] = ()
    consumed: bool = False
    notice_origins: tuple[tuple[int, str], ...] = ()
    notice_request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    original_parts: tuple[Any, ...] = ()
    proactive: tuple[ProactiveAttachment, ...] = ()
    proactive_event: Any = field(default=None, repr=False)

    def resolved_notice_origins(self) -> tuple[tuple[int, str], ...]:
        """Rebase bound blocks after insertion, removal, replacement, or reordering."""
        if not self.notice_origins:
            return ()
        parts = getattr(self.request, "extra_user_content_parts", ()) or ()

        def _part_text(part: Any) -> str:
            raw = part.get("text", "") if isinstance(part, Mapping) else getattr(part, "text", "")
            return raw if isinstance(raw, str) else ""

        resolved: list[tuple[int, str]] = []
        claimed: set[int] = set()
        unresolved: list[tuple[int, str]] = []

        # Pass 1: exact object identity survives sibling removals, replacements,
        # insertions, and reordering unambiguously.
        for original_index, text in self.notice_origins:
            original = self.original_parts[original_index]
            exact = [
                i
                for i, part in enumerate(parts)
                if i not in claimed and part is original and _part_text(part).startswith(text)
            ]
            if len(exact) == 1:
                idx = exact[0]
                claimed.add(idx)
                resolved.append((idx, text))
            else:
                unresolved.append((original_index, text))

        # Pass 2: for notices whose dict was copied/replaced, match only among
        # unclaimed indices without guessing when ambiguous.
        if unresolved:
            choices: list[list[int]] = [
                [
                    i
                    for i, part in enumerate(parts)
                    if i not in claimed and _part_text(part).startswith(text)
                ]
                for _, text in unresolved
            ]
            matched_monotone = False
            if all(choices):
                earliest: list[int] = []
                cursor = -1
                for candidates in choices:
                    cursor = next((i for i in candidates if i > cursor), -1)
                    if cursor < 0:
                        break
                    earliest.append(cursor)
                if len(earliest) == len(choices):
                    latest: list[int] = []
                    cursor = len(parts)
                    for candidates in reversed(choices):
                        cursor = next((i for i in reversed(candidates) if i < cursor), -1)
                        if cursor < 0:
                            break
                        latest.append(cursor)
                    if len(latest) == len(choices) and earliest == list(reversed(latest)):
                        for idx, (_, text) in zip(earliest, unresolved, strict=True):
                            claimed.add(idx)
                            resolved.append((idx, text))
                        matched_monotone = True

            if not matched_monotone:
                index_counts: dict[int, int] = {}
                for candidates in choices:
                    for idx in candidates:
                        index_counts[idx] = index_counts.get(idx, 0) + 1
                for candidates, (_, text) in zip(choices, unresolved, strict=True):
                    if len(candidates) == 1 and index_counts[candidates[0]] == 1:
                        idx = candidates[0]
                        claimed.add(idx)
                        resolved.append((idx, text))

        if not resolved:
            return ((-1, ""),)
        resolved.sort(key=lambda item: item[0])
        return tuple(resolved)

    @property
    def conversation_id(self) -> str | None:
        value = getattr(getattr(self.request, "conversation", None), "cid", None)
        return str(value) if value is not None else None


_SOURCES: contextvars.ContextVar[_SourceBinding | None] = contextvars.ContextVar(
    "agy_attachment_sources", default=None
)


def _is_proactive(event: Any, request: Any) -> bool:
    # StarRequest assigns the built-in plugin ID. AstrBot shallow-copies
    # that request during collection. Never infer provenance from the prompt.
    if getattr(request, "_plugin_id", None) != "astrbot team/astrbot":
        return False
    get_extra = getattr(event, "get_extra", None)
    original = get_extra("provider_request") if callable(get_extra) else None
    return (
        getattr(original, "_plugin_id", None) == request._plugin_id
        and getattr(event, "is_at_or_wake_command", None) is False
        and getattr(event, "event_kind", "message") == "message"
        and bool(getattr(event, "session_id", None))
        and getattr(original, "session_id", None) == event.session_id
    )


def _collect_components(
    event: Any, request: Any, sources: list[tuple[str, str]], notices: tuple[str, ...]
) -> tuple[ProactiveAttachment, ...]:
    """Retain local provenance and independently collect missing active-reply media."""
    proactive = _is_proactive(event, request)
    # Local components also work when another plugin explicitly triggers a
    # request without passing through normal message dispatch first.
    materialized = getattr(event, "_agy_materialized_paths", {})
    missing: dict[tuple[str, str], ProactiveAttachment] = {}
    for kind, component, depth in _components(event):
        source = materialized.get(id(component), "")
        fields = ("file_",) if kind == "File" else ("file", "url", "path")
        for attribute in fields:
            value = getattr(component, attribute, None)
            if not isinstance(value, str) or not value:
                continue
            if value.startswith("file://"):
                parsed = urlsplit(value)
                if parsed.netloc:
                    continue
                value = url2pathname(parsed.path)
            if Path(value).is_absolute():
                sources.append((kind, value))
                source = source or value
            elif kind != "File" and value.startswith(("https://", "http://")):
                source = source or value
            # Conflicting secondary fields do not confer additional authority.
            # Remote materializations are authorized by the observer above.
            break
        if not proactive or depth > 1:
            continue
        # OneBot Record/Video can carry a bare file ID alongside the download
        # URL. Never promote a secondary local path to a trusted source.
        if not source and kind in ("Audio", "Video"):
            file_id = getattr(component, "file", None)
            url = getattr(component, "url", None)
            if (
                isinstance(file_id, str)
                and file_id.strip() not in ("", ".", "..")
                and not any(char in file_id for char in ("/", "\\", ":"))
                and isinstance(url, str)
                and url.startswith(("https://", "http://"))
            ):
                source = url
        # The materialization observer above provides the actual local path
        # even for random cache names. A sibling's notice cannot cover this item.
        remote = source.startswith(("https://", "http://"))
        key = source if remote else os.path.normcase(source)
        if kind == "Audio" and source in (getattr(request, "audio_urls", None) or ()):
            continue
        if source and any(
            notice.startswith(f"[{kind} Attachment")
            and (
                notice.endswith((f"path {source}]", f"ref {source}]"))
                if remote
                else os.path.normcase(notice).endswith(f"path {key}]")
            )
            for notice in notices
        ):
            continue
        name = getattr(component, "name", "") or ""
        missing.setdefault((kind, key), ProactiveAttachment(kind, source, name, depth == 1))
    if proactive:
        # The built-in proactive request only carries top-level images. Never
        # resolve arbitrary URLs or paths from the quoted text or a nested reply.
        present = {
            os.path.normcase(ref)
            for ref in getattr(request, "image_urls", None) or ()
            if isinstance(ref, str) and Path(ref).is_absolute()
        }
        chain = getattr(getattr(event, "message_obj", None), "message", None) or ()
        for reply in chain:
            if not isinstance(reply, Comp.Reply):
                continue
            for image in getattr(reply, "chain", None) or ():
                if not isinstance(image, Comp.Image):
                    continue
                # PreProcessStage aligns all three fields after normalization.
                path = getattr(image, "path", None)
                if (
                    isinstance(path, str)
                    and path == getattr(image, "file", None) == getattr(image, "url", None)
                    and Path(path).is_absolute()
                    and os.path.normcase(path) not in present
                ):
                    missing.setdefault(
                        ("Image", os.path.normcase(path)),
                        ProactiveAttachment("Image", path, "", True),
                    )
    return tuple(missing.values())


def bind_attachment_sources(event: Any, request: Any) -> None:
    """Snapshot actual component paths, without trusting request text or retrieval output."""
    sources: list[tuple[str, str]] = []
    captured = getattr(event, _CAPTURE_ATTR, None)
    if captured is not None:
        paths, restorations = captured
        sources.extend(paths)
        for component, method, original, had_override in restorations:
            if had_override:
                object.__setattr__(component, method, original)
            else:
                object.__delattr__(component, method)
        restorations.clear()
    notices = capture_notice_blocks(getattr(request, "extra_user_content_parts", ()) or ())
    missing = _collect_components(event, request, sources, notices)
    keys = frozenset(
        str(key)
        for key in (
            getattr(request, "session_id", None),
            getattr(event, "session_id", None),
            getattr(event, "unified_msg_origin", None),
        )
        if key
    )
    _SOURCES.set(
        _SourceBinding(
            keys,
            tuple(dict.fromkeys(sources)),
            request,
            notices,
            proactive=missing,
            proactive_event=event if missing else None,
            notice_origins=tuple(
                (index, text)
                for index, part in enumerate(getattr(request, "extra_user_content_parts", ()) or ())
                for text in capture_notice_blocks((part,))
            ),
            original_parts=tuple(getattr(request, "extra_user_content_parts", ()) or ()),
        )
    )


def consume_attachment_sources(session_id: str | None) -> tuple[tuple[str, str], ...]:
    """Consume a request-scoped source set once, requiring the same session identity."""
    binding = _SOURCES.get()
    if binding is None or binding.consumed or not session_id or session_id not in binding.keys:
        return ()
    binding.consumed = True
    _SOURCES.set(None)
    return binding.sources


def acquire_attachment_sources(
    session_id: str | None,
    *,
    conversation_id: str | None,
    prompt: str | None,
    contexts: Sequence[Any] | None,
    extra_user_content_parts: Sequence[Any] | None,
    conversation_id_supplied: bool = True,
    resumed: _SourceBinding | None = None,
) -> _SourceBinding | None:
    """Match the host request before any provider candidate can claim its sources.

    The host preserves the original extra-parts list through runner reset and
    candidate modality conversion. Historical contexts are deliberately excluded:
    image-capable and text-only candidates see different versions of them.
    Completion invalidates the shared binding across inherited task contexts.
    """
    binding = resumed if resumed is not None else _SOURCES.get()
    if binding is None or binding.consumed or not session_id or session_id not in binding.keys:
        return None
    request = binding.request
    owner_parts = getattr(request, "extra_user_content_parts", None)
    if owner_parts is None or extra_user_content_parts is not owner_parts:
        return None
    owner_conversation = getattr(getattr(request, "conversation", None), "cid", None)
    # Older host runners omit conversation fields even for persisted requests.
    # Explicit mismatches still fail; omission relies on the original list identity.
    if conversation_id_supplied and conversation_id != owner_conversation:
        return None
    expected_prompt = getattr(request, "prompt", None) or ""
    if prompt is not None:
        return binding if prompt == expected_prompt else None
    # Main-agent calls carry the assembled current message in contexts instead
    # of prompt. Compare its first text with the original current input only.
    from .context_sync import _normalize_message_content

    expected = _normalize_message_content(
        expected_prompt if expected_prompt.strip() else owner_parts
    )
    expected_first = next((part.text for part in expected if part.kind == "text"), None)
    expected_starts = {expected_first} if expected_first is not None else set()
    if not expected_prompt.strip():
        if expected and expected[0].kind == "image":
            expected_starts.add("[Image]")
        # assemble_context prepends these placeholders when supported media have
        # no caption; a modality-adjusted candidate may instead start at extras.
        if getattr(request, "image_urls", None):
            expected_starts.add("[图片]")
        if getattr(request, "audio_urls", None):
            expected_starts.add("[音频]")
    for message in reversed(contexts or ()):
        role = (
            message.get("role") if isinstance(message, Mapping) else getattr(message, "role", None)
        )
        if role != "user":
            continue
        content = (
            message.get("content")
            if isinstance(message, Mapping)
            else getattr(message, "content", None)
        )
        first = next(
            (part.text for part in _normalize_message_content(content) if part.kind == "text"),
            None,
        )
        return binding if first in expected_starts else None
    return None


def release_attachment_sources(binding: _SourceBinding | None) -> None:
    """Finish this request without invalidating a newer task-local binding."""
    if binding is None:
        return
    binding.consumed = True
    if _SOURCES.get() is binding:
        _SOURCES.set(None)


def clear_attachment_sources() -> None:
    """Drop any unused request binding on completion or unload."""
    release_attachment_sources(_SOURCES.get())
