"""Exact redaction boundaries captured before host content blocks are concatenated.

These records never confer filesystem authority. The bounded in-memory index is
only for replaying a previously observed notice in collapsed conversation text.
"""

from __future__ import annotations

import hashlib
import heapq
import re
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

NOTICE_HEADER_RE = re.compile(r"\[(Video|Audio|File) Attachment(?: in quoted message)?: ")


def notice_block_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def capture_notice_blocks(parts: Iterable[Any], *, known: Iterable[str] = ()) -> tuple[str, ...]:
    originals = tuple(known)
    notices = []
    for part in parts:
        text = part.get("text") if isinstance(part, Mapping) else getattr(part, "text", None)
        if isinstance(text, str) and NOTICE_HEADER_RE.match(text) and text.endswith("]"):
            if any(text != original and text.startswith(original) for original in originals):
                # A later hook may append bracket-ending prose to a known block.
                # Its original boundary must win over recapturing the joined text.
                continue
            notices.append(text)
    return tuple(dict.fromkeys(notices))


@dataclass(frozen=True, slots=True)
class NoticeMatch:
    start: int
    end: int
    text: str


@dataclass(frozen=True, slots=True)
class NoticeObservation:
    identity: str
    ordinal: int
    spans: tuple[NoticeMatch, ...]


class NoticeMatcher:
    """Render-owned literal matcher; no notice snapshots enter Python's re cache."""

    def __init__(self, notices: Iterable[str], *, spans: tuple[NoticeMatch, ...] | None = None):
        self.notices = tuple(notices)
        self.spans = spans

    def finditer(self, text: str) -> Iterator[NoticeMatch]:
        if self.spans is not None:
            for span in self.spans:
                if text[span.start : span.end] == span.text:
                    yield span
            return
        pending = []
        for notice in self.notices:
            position = text.find(notice)
            if position >= 0:
                heapq.heappush(pending, (position, -len(notice), notice))
        cursor = 0
        while pending:
            position, _, notice = heapq.heappop(pending)
            if position >= cursor:
                cursor = position + len(notice)
                yield NoticeMatch(position, cursor, notice)
            # Each literal only advances, and equal-start matches prefer the
            # complete longest block over an indexed shorter prefix.
            position = text.find(notice, max(cursor, position + 1))
            if position >= 0:
                heapq.heappush(pending, (position, -len(notice), notice))


def notice_pattern(notices: Iterable[str]) -> NoticeMatcher | None:
    texts = sorted(set(notices), key=len, reverse=True)
    return NoticeMatcher(texts) if texts else None


class NoticeIndex:
    """Bounded, scope-isolated redaction history; never saved to disk."""

    def __init__(self, *, max_entries: int = 256, max_chars: int = 262144):
        self.max_entries = max_entries
        self.max_chars = max_chars
        self._entries: OrderedDict[tuple[tuple[str, str], str], int] = OrderedDict()
        self._texts: dict[int, str] = {}
        self._blocks: OrderedDict[tuple[tuple[str, str], str], tuple[int, ...]] = OrderedDict()
        self._messages: OrderedDict[
            tuple[tuple[str, str], str], dict[str, tuple[tuple[int, int, int], ...]]
        ] = OrderedDict()
        self._next_id = 0
        self._chars = 0

    def remember(self, scope: tuple[str, str], notices: Iterable[str]) -> tuple[str, ...]:
        for text in notices:
            if len(text) > self.max_chars:
                continue
            key = (scope, text)
            if key not in self._entries:
                self._chars += len(text)
                self._next_id += 1
                self._entries[key] = self._next_id
                self._texts[self._next_id] = text
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries or self._chars > self.max_chars:
                (_, old), identifier = self._entries.popitem(last=False)
                self._texts.pop(identifier)
                self._chars -= len(old)
                for block_key, identifiers in list(self._blocks.items()):
                    if identifier in identifiers:
                        self._blocks.pop(block_key)
                for message_key, views in list(self._messages.items()):
                    if any(row[2] == identifier for rows in views.values() for row in rows):
                        self._messages.pop(message_key)
        return tuple(text for (key_scope, text) in self._entries if key_scope == scope)

    def remember_block(self, scope: tuple[str, str], text: str, notices: Iterable[str]) -> None:
        """Remember an observed joined block without retaining the user's prose."""
        required = tuple(dict.fromkeys(notices))
        key = (scope, notice_block_digest(text))
        if not required or any((scope, notice) not in self._entries for notice in required):
            self._blocks.pop(key, None)
            return
        identifiers = tuple(self._entries[scope, notice] for notice in required)
        self._blocks[key] = identifiers
        self._blocks.move_to_end(key)
        while len(self._blocks) > self.max_entries:
            self._blocks.popitem(last=False)

    def block_boundaries(self, scope: tuple[str, str]) -> dict[str, tuple[str, ...]]:
        return {
            digest: tuple(self._texts[number] for number in identifiers)
            for (key_scope, digest), identifiers in self._blocks.items()
            if key_scope == scope
            and identifiers
            and all(number in self._texts for number in identifiers)
        }

    def remember_message(
        self,
        scope: tuple[str, str],
        identity: str,
        parts: Iterable[tuple[str, tuple[NoticeMatch, ...]]],
        *,
        persistent_parts: Iterable[tuple[str, tuple[NoticeMatch, ...]]] | None = None,
    ) -> None:
        """Keep positional boundaries per observed message, not per repeated block text."""
        blocks = tuple((text, spans) for text, spans in parts if text)
        persisted = (
            tuple((text, spans) for text, spans in persistent_parts if text)
            if persistent_parts is not None
            else blocks
        )
        # Repeating one notice must not bypass the distinct-notice memory cap.
        if sum(len(spans) for _, spans in blocks) > self.max_entries:
            self._messages.pop((scope, identity), None)
            return
        views = {}
        for view_blocks, separator in (
            (view, sep) for view in (blocks, persisted) for sep in ("\n", "\\n")
        ):
            offset = 0
            rows = []
            for index, (text, spans) in enumerate(view_blocks):
                if index:
                    offset += len(separator)
                for span in spans:
                    identifier = self._entries.get((scope, span.text))
                    if identifier is None or text[span.start : span.end] != span.text:
                        self._messages.pop((scope, identity), None)
                        return
                    rows.append((offset + span.start, offset + span.end, identifier))
                offset += len(text)
            if rows:
                views[notice_block_digest(separator.join(text for text, _ in view_blocks))] = tuple(
                    rows
                )
        if not views:
            return
        key = (scope, identity)
        self._messages[key] = views
        # A retry updates the same observation; it must not reorder two
        # byte-identical messages whose original notice boundaries differ.
        while len(self._messages) > self.max_entries:
            self._messages.popitem(last=False)

    def message_boundaries(
        self, scope: tuple[str, str]
    ) -> dict[str, tuple[tuple[NoticeMatch, ...], ...]]:
        snapshots: dict[str, list[tuple[NoticeMatch, ...]]] = {}
        for (key_scope, _), views in self._messages.items():
            if key_scope != scope:
                continue
            for digest, rows in views.items():
                if all(identifier in self._texts for _, _, identifier in rows):
                    snapshots.setdefault(digest, []).append(
                        tuple(
                            NoticeMatch(start, end, self._texts[identifier])
                            for start, end, identifier in rows
                        )
                    )
        return {digest: tuple(records) for digest, records in snapshots.items()}

    def message_observations(
        self, scope: tuple[str, str]
    ) -> dict[str, tuple[NoticeObservation, ...]]:
        """Share observation identity across render and persistence representations."""
        snapshots = {}
        for ordinal, ((key_scope, identity), views) in enumerate(self._messages.items()):
            if key_scope != scope:
                continue
            for digest, rows in views.items():
                if all(identifier in self._texts for _, _, identifier in rows):
                    spans = tuple(
                        NoticeMatch(start, end, self._texts[identifier])
                        for start, end, identifier in rows
                    )
                    snapshots.setdefault(digest, []).append(
                        NoticeObservation(identity, ordinal, spans)
                    )
        return {digest: tuple(records) for digest, records in snapshots.items()}

    def clear(self) -> None:
        self._entries.clear()
        self._texts.clear()
        self._blocks.clear()
        self._messages.clear()
        self._chars = 0
