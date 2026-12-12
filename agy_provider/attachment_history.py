"""Restore recorded notice ranges across host render and persistence views."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from .attachment_notices import NoticeMatch, NoticeObservation, notice_block_digest

if TYPE_CHECKING:
    from .context_sync import NormalizedMessage


def restore_message_spans(
    messages: Sequence[NormalizedMessage],
    records: Mapping[str, tuple[NoticeObservation, ...]],
    skip_current: bool,
) -> dict[tuple[int, int], tuple[NoticeMatch, ...]]:
    occurrences = []
    parents: dict[str, str] = {}

    def root(identity: str) -> str:
        parents.setdefault(identity, identity)
        while parents[identity] != identity:
            parents[identity] = parents[parents[identity]]
            identity = parents[identity]
        return identity

    for index, msg in enumerate(messages):
        if msg.role != "user" or (skip_current and index == len(messages) - 1):
            continue
        texts, layout = [], []
        offset = 0
        for part_index, part in enumerate(msg.parts):
            if part.kind == "text" and part.text:
                if texts:
                    offset += 1
                texts.append(part.text)
                layout.append((part_index, offset, offset + len(part.text)))
                offset += len(part.text)
        text = "\n".join(texts)
        choices = records.get(notice_block_digest(text), ())
        if not choices:
            continue
        representative = root(choices[0].identity)
        for choice in choices[1:]:
            parents[root(choice.identity)] = representative
        occurrences.append((index, text, layout, choices))

    groups = {}
    for occurrence in occurrences:
        groups.setdefault(root(occurrence[3][0].identity), []).append(occurrence)
    restored = {}
    for group in groups.values():
        # Shared identities connect different serialization aliases. Unique
        # monotone placement handles mixed views without reusing an observation
        # after partial eviction or guessing which duplicate a truncation kept.
        earliest, cursor = [], -1
        for _, _, _, choices in group:
            match = next((c for c in choices if c.ordinal > cursor), None)
            if match is None:
                break
            earliest.append(match)
            cursor = match.ordinal
        if len(earliest) != len(group):
            continue
        latest, cursor = [], float("inf")
        for _, _, _, choices in reversed(group):
            match = next((c for c in reversed(choices) if c.ordinal < cursor), None)
            if match is None:
                break
            latest.append(match)
            cursor = match.ordinal
        if earliest != list(reversed(latest)):
            continue
        for (message_index, text, layout, _), observation in zip(group, earliest, strict=True):
            parts: dict[tuple[int, int], list[NoticeMatch]] = {}
            for span in observation.spans:
                target = next(
                    (
                        (p, start)
                        for p, start, end in layout
                        if start <= span.start and span.end <= end
                    ),
                    None,
                )
                if target is None or text[span.start : span.end] != span.text:
                    break
                part_index, start = target
                parts.setdefault((message_index, part_index), []).append(
                    NoticeMatch(span.start - start, span.end - start, span.text)
                )
            else:
                restored.update({key: tuple(value) for key, value in parts.items()})
    return restored
