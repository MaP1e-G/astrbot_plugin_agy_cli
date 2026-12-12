r"""Structured sanitization of internal media_sessions/.media_cache paths from model output.

Pipeline layers (in order):
1. Valid JSON double-quoted string literals (`json.loads` -> sanitize -> `json.dumps`):
   unifies `\\`, `\/`, `\uXXXX`, and escaped `file:\/\/\/` automatically, and preserves
   standalone quoted HTTP(S) URLs verbatim.
2. Complete Markdown links (`[label](target)` / `![label](target)`):
   protects complete external HTTP(S) Markdown links verbatim and strips local media links.
3. Unquoted bare text:
   prefers exact known `media_sessions` roots, falls back to balanced-bracket/apostrophe
   local path scanning, and enforces the Spec privacy-first rule at unquoted comma field
   boundaries (`file,https://...,<local_or_relative_path>`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import quote

_INTERNAL_IMG_FILE_PATTERN = (
    r"(?:img_[0-9a-f]{8,}\.[a-z0-9]{2,5}|att_[0-9]+_[0-9a-f]{8,}\.[a-z0-9]+)"
)
_MD_LINK_TARGET_CHAR = r"(?:[^()\r\n]|\([^()\r\n]*\))"
_JSON_STRING_RE = re.compile(r'"(?:[^"\\\r\n]|\\.)*"')
_EXTERNAL_MD_LINK_RE = re.compile(
    rf"!?\[[^\[\]\r\n]*\]\(https?://{_MD_LINK_TARGET_CHAR}+\)",
    re.IGNORECASE,
)
_INTERNAL_MEDIA_MD_LINK_RE = re.compile(
    rf"([ \t]*)!?\[([^\[\]\r\n]*)\]\((?!https?://)(?:file:///)?{_MD_LINK_TARGET_CHAR}*?"
    r"(?:media_sessions[/\\](?:e_|s_)[A-Za-z0-9_-]+|\.media_cache)"
    rf"(?:[/\\]{_MD_LINK_TARGET_CHAR}+)?\)([ \t]*)",
    re.IGNORECASE,
)
_INTERNAL_MEDIA_ANCHOR_RE = re.compile(
    r"media_sessions[/\\](?:e_|s_)[A-Za-z0-9_-]+"
    rf"(?:[/\\]turn_[A-Za-z0-9_-]+)?(?:[/\\]{_INTERNAL_IMG_FILE_PATTERN})?",
    re.IGNORECASE,
)
_WIN_DRIVE_ROOT_RE = re.compile(
    r"(?:file:///)?(?<![A-Za-z0-9_])[A-Za-z]:[/\\]",
    re.IGNORECASE,
)
_FILE_URI_POSIX_RE = re.compile(r"file:///", re.IGNORECASE)
_HTTP_SCHEME_RE = re.compile(r"(?<![A-Za-z0-9_])https?://", re.IGNORECASE)
_IPV6_HOST_RE = re.compile(r"^[0-9A-Fa-f:.]+$")
_CSV_WIN_OR_FILE_BOUNDARY_RE = re.compile(r",(?:[A-Za-z]:[/\\]|file:///)", re.IGNORECASE)
_CSV_LOCAL_PATH_BOUNDARY_RE = re.compile(r",(?:[A-Za-z]:[/\\]|file:///|/)", re.IGNORECASE)
_POSIX_SPACED_ROOT_RE = re.compile(r"(?:^|(?<=[ \t]))(?:\.[/\\]|/)")
_LOWER_SLASH_CMD_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_-]*[ \t]+")
_URL_SCAN_STOP_CHARS: frozenset[str] = frozenset("\r\n\"'<>`|[]{}，。！？；：、（）【】")
_BARE_PATH_STOP_CHARS: frozenset[str] = frozenset("\r\n\"'<>`|，。！？；：、")
_BARE_PATH_CLOSE_TO_OPEN: dict[str, str] = {")": "(", "]": "[", "）": "（", "】": "【"}
_BARE_PATH_OPEN_BRACKETS: frozenset[str] = frozenset(_BARE_PATH_CLOSE_TO_OPEN.values())
_INTERNAL_IMG_BASENAME_RE = re.compile(rf"^{_INTERNAL_IMG_FILE_PATTERN}$", re.IGNORECASE)


def _join_removed_span(before: str, after: str) -> str:
    return " " if (before and after) else ""


def _has_internal_marker(text: str) -> bool:
    lower = text.lower()
    return "media_sessions" in lower or ".media_cache" in lower


def _normalize_known_media_root_prefixes(
    known_media_roots: Iterable[str | Path],
) -> tuple[tuple[str, bool], ...]:
    """Build normalized `(parent_prefix_posix, is_win_drive)` tuples sorted longest-first."""
    prefixes: dict[tuple[str, bool], None] = {}
    for raw_root in known_media_roots:
        if not raw_root:
            continue
        raw_path = Path(raw_root)
        candidates = [raw_path]
        try:
            resolved = raw_path.resolve()
        except OSError:
            resolved = None
        if resolved is not None and resolved != raw_path:
            candidates.append(resolved)
        for cand in candidates:
            if cand.name.lower() != "media_sessions":
                continue
            parent_posix = cand.parent.as_posix()
            if not parent_posix.endswith("/"):
                parent_posix += "/"
            is_win_drive = (
                len(parent_posix) >= 3
                and parent_posix[0].isascii()
                and parent_posix[0].isalpha()
                and parent_posix[1:3] == ":/"
            )
            prefixes[(parent_posix, is_win_drive)] = None
            encoded = quote(parent_posix, safe="/:")
            if encoded != parent_posix:
                prefixes[(encoded, is_win_drive)] = None
    return tuple(sorted(prefixes, key=lambda item: len(item[0]), reverse=True))


def _is_standalone_http_url(value: str) -> bool:
    """Return True if a decoded JSON/quoted string value is a single external HTTP(S) URL."""
    stripped = value.strip()
    if not stripped or not stripped.lower().startswith(("http://", "https://")):
        return False
    if "\\" in stripped or any(ch.isspace() or ch in '<>"|' for ch in stripped):
        return False
    if _CSV_WIN_OR_FILE_BOUNDARY_RE.search(stripped):
        return False
    paren_depth = 0
    for ch in stripped:
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            if paren_depth == 0:
                return False
            paren_depth -= 1
    return paren_depth == 0


def _is_inner_path_apostrophe(
    text: str,
    quote_idx: int,
    *,
    allow_space_right: bool = True,
) -> bool:
    """Distinguish directory/URL apostrophes (`O'Connor`, `James' Files`) from outer quotes."""
    if quote_idx <= 0 or quote_idx + 1 >= len(text):
        return False
    left = text[quote_idx - 1]
    right = text[quote_idx + 1]
    if right in _BARE_PATH_STOP_CHARS:
        return False
    if right.isspace() and (not allow_space_right or right not in (" ", "\t")):
        return False
    return (left.isascii() and (left.isalnum() or left in "_.-")) or (
        left.isalnum() and right not in ("/", "\\")
    )


def _is_inside_bare_http_url(text: str, anchor_start: int) -> bool:
    """Return True when anchor_start lies inside the same bare HTTP(S) URL token.

    Enforces the Spec unquoted bare-text privacy-first contract: commas followed by a
    local root or internal `media_sessions` anchor terminate bare URL protection.
    """
    url_scan = anchor_start
    while url_scan > 0:
        idx = url_scan - 1
        ch = text[idx]
        if ch == "'" and _is_inner_path_apostrophe(text, idx, allow_space_right=False):
            url_scan -= 1
            continue
        if ch == "]":
            open_idx = text.rfind("[", 0, idx)
            if open_idx >= 7 and _IPV6_HOST_RE.fullmatch(text[open_idx + 1 : idx]):
                scheme_window = text[max(0, open_idx - 9) : open_idx]
                scheme_match = _HTTP_SCHEME_RE.search(scheme_window)
                if scheme_match is not None and scheme_match.end() == len(scheme_window):
                    url_scan = open_idx
                    continue
            break
        if ch.isspace() or ch in _URL_SCAN_STOP_CHARS:
            break
        url_scan -= 1
    token_head = text[url_scan:anchor_start]
    matches = list(_HTTP_SCHEME_RE.finditer(token_head))
    if not matches:
        return False
    between = token_head[matches[-1].end() :]
    if "\\" in between:
        return False
    paren_depth = 0
    for ch in between:
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            if paren_depth == 0:
                return False
            paren_depth -= 1
    if _CSV_LOCAL_PATH_BOUNDARY_RE.search(between) or between.endswith(","):
        return False
    return True


def _match_known_root_prefix(
    text: str,
    anchor_start: int,
    known_root_prefixes: tuple[tuple[str, bool], ...],
) -> int | None:
    """Match an exact known local media_sessions root prefix directly before anchor_start."""
    for prefix, is_win_drive in known_root_prefixes:
        plen = len(prefix)
        if anchor_start < plen:
            continue
        start = anchor_start - plen
        comparable = text[start:anchor_start].replace("\\", "/")
        if is_win_drive:
            if comparable.lower() != prefix.lower():
                continue
        elif comparable != prefix:
            continue

        has_file_uri = False
        if start >= 8 and text[start - 8 : start].lower() == "file:///":
            start -= 8
            has_file_uri = True
        elif start >= 7 and prefix.startswith("/") and text[start - 7 : start].lower() == "file://":
            start -= 7
            has_file_uri = True

        if has_file_uri:
            return start

        prev = text[start - 1] if start > 0 else ""
        if is_win_drive:
            if prev and prev.isascii() and (prev.isalnum() or prev == "_"):
                continue
            if _is_inside_bare_http_url(text, min(anchor_start, start + 3)):
                continue
            return start

        if _is_inside_bare_http_url(text, start + 1):
            continue
        return start
    return None


def _find_bare_media_path_start(
    text: str,
    anchor_start: int,
    *,
    known_root_prefixes: tuple[tuple[str, bool], ...] = (),
) -> int | None:
    """Locate the start index of a local path immediately preceding an internal media anchor."""
    if known_root_prefixes:
        known_start = _match_known_root_prefix(text, anchor_start, known_root_prefixes)
        if known_start is not None:
            return known_start

    if _is_inside_bare_http_url(text, anchor_start):
        return None

    if anchor_start == 0 or text[anchor_start - 1] not in ("/", "\\"):
        if anchor_start == 0:
            return 0
        prev = text[anchor_start - 1]
        if prev.isascii() and (prev.isalnum() or prev == "_"):
            return None
        return anchor_start

    window_start = anchor_start
    bracket_stack: list[tuple[str, int]] = []
    # Allow balanced brackets inside directory names (e.g. `/private (archive)/`),
    # while stopping at unmatched enclosing prose brackets (e.g. `/help (/tmp/...)`).
    while window_start > 0:
        idx = window_start - 1
        ch = text[idx]
        if ch == "'" and _is_inner_path_apostrophe(text, idx, allow_space_right=True):
            window_start -= 1
            continue
        if ch in _BARE_PATH_STOP_CHARS:
            break
        expected_open = _BARE_PATH_CLOSE_TO_OPEN.get(ch)
        if expected_open is not None:
            bracket_stack.append((expected_open, idx))
        elif ch in _BARE_PATH_OPEN_BRACKETS:
            if bracket_stack and bracket_stack[-1][0] == ch:
                bracket_stack.pop()
            else:
                break
        window_start -= 1
    if bracket_stack:
        window_start = max(window_start, bracket_stack[0][1] + 1)
    prefix = text[window_start:anchor_start]

    win_matches = list(_WIN_DRIVE_ROOT_RE.finditer(prefix))
    if win_matches:
        return window_start + win_matches[-1].start()

    uri_matches = list(_FILE_URI_POSIX_RE.finditer(prefix))
    if uri_matches:
        return window_start + uri_matches[-1].start()

    posix_matches = list(_POSIX_SPACED_ROOT_RE.finditer(prefix))
    if posix_matches:
        posix_start = posix_matches[-1].start()
        first_slash = prefix.find("/", posix_matches[-1].end())
        if first_slash != -1:
            first_seg = prefix[posix_matches[-1].end() : first_slash]
            if _LOWER_SLASH_CMD_PREFIX_RE.match(first_seg):
                # A preceding slash command + CJK prose (e.g. `/agy status 检查附件在/tmp/`)
                # must not swallow the command when the actual POSIX root is glued to CJK.
                if (
                    first_slash >= 2
                    and prefix[first_slash - 1] == "."
                    and not prefix[first_slash - 2].isascii()
                ):
                    posix_start = first_slash - 1
                elif not prefix[first_slash - 1].isascii():
                    posix_start = first_slash
        return window_start + posix_start

    fallback_start = 0
    for http_match in _HTTP_SCHEME_RE.finditer(prefix):
        end = http_match.end()
        if end < len(prefix) and prefix[end] == "[":
            close = prefix.find("]", end + 1)
            if close != -1 and _IPV6_HOST_RE.fullmatch(prefix[end + 1 : close]):
                end = close + 1
        depth = 0
        while end < len(prefix):
            ch = prefix[end]
            if ch == "'" and _is_inner_path_apostrophe(prefix, end, allow_space_right=False):
                end += 1
                continue
            if ch == "," and _CSV_LOCAL_PATH_BOUNDARY_RE.match(prefix, end):
                end += 1
                break
            if ch.isspace() or ch in _URL_SCAN_STOP_CHARS:
                break
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    end += 1
                    break
                depth -= 1
            end += 1
        fallback_start = max(fallback_start, end)
    slash_candidates = [
        pos for sep in ("/", "\\") if (pos := prefix.find(sep, fallback_start)) != -1
    ]
    if slash_candidates:
        return window_start + min(slash_candidates)
    return None


def _strip_bare_internal_media_paths(
    text: str,
    *,
    known_root_prefixes: tuple[tuple[str, bool], ...] = (),
    protected_spans: tuple[tuple[int, int], ...] = (),
) -> str:
    """Strip bare local media_sessions paths outside protected structured spans."""
    out: list[str] = []
    cursor = 0

    for match in _INTERNAL_MEDIA_ANCHOR_RE.finditer(text):
        anchor_start, path_end = match.span()
        if any(p_start <= anchor_start < p_end for p_start, p_end in protected_spans):
            continue
        path_start = _find_bare_media_path_start(
            text, anchor_start, known_root_prefixes=known_root_prefixes
        )
        if path_start is None or path_start < cursor:
            continue

        if (
            path_start > cursor
            and text[path_start - 1] == "`"
            and path_end < len(text)
            and text[path_end] == "`"
        ):
            path_start -= 1
            path_end += 1

        before_start = path_start
        while before_start > cursor and text[before_start - 1] in (" ", "\t"):
            before_start -= 1
        after_end = path_end
        while after_end < len(text) and text[after_end] in (" ", "\t"):
            after_end += 1

        before = text[before_start:path_start]
        after = text[path_end:after_end]
        out.append(text[cursor:before_start])
        out.append(_join_removed_span(before, after))
        cursor = after_end

    if cursor == 0:
        return text
    out.append(text[cursor:])
    return "".join(out)


def _sanitize_plain_text(
    text: str,
    known_root_prefixes: tuple[tuple[str, bool], ...],
) -> str:
    """Apply Markdown link pass followed by bare-path pass on decoded plain text."""
    if not text or not _has_internal_marker(text):
        return text

    def _replace_md_link(match: re.Match[str]) -> str:
        before = match.group(1) or ""
        label = (match.group(2) or "").strip()
        after = match.group(3) or ""
        lower_label = label.lower()
        if (
            not label
            or _INTERNAL_IMG_BASENAME_RE.match(label)
            or "media_sessions" in lower_label
            or ".media_cache" in lower_label
        ):
            return _join_removed_span(before, after)
        return f"{before}{label}{after}"

    cleaned = _INTERNAL_MEDIA_MD_LINK_RE.sub(_replace_md_link, text)
    protected_md_urls = tuple(m.span() for m in _EXTERNAL_MD_LINK_RE.finditer(cleaned))
    return _strip_bare_internal_media_paths(
        cleaned,
        known_root_prefixes=known_root_prefixes,
        protected_spans=protected_md_urls,
    )


def sanitize_internal_media_paths(
    text: str,
    *,
    known_media_roots: Iterable[str | Path] = (),
) -> str:
    """Strip internal media_sessions/.media_cache links and paths from model output."""
    if not text or not _has_internal_marker(text):
        return text

    known_root_prefixes = _normalize_known_media_root_prefixes(known_media_roots)
    if '"' not in text:
        return _sanitize_plain_text(text, known_root_prefixes)

    # Layer 1: isolate valid JSON double-quoted string literals so `\\`, `\/`, and `\uXXXX`
    # are decoded and sanitized uniformly without colliding with unquoted text rules.
    pieces: list[str] = []
    cursor = 0
    for match in _JSON_STRING_RE.finditer(text):
        raw_lit = match.group(0)
        if not _has_internal_marker(raw_lit):
            continue
        try:
            decoded = json.loads(raw_lit)
        except json.JSONDecodeError:
            # Raw single-backslash Windows paths inside prose quotes fail JSON decoding
            # (e.g. `\m` in `\media_sessions`) and are handled by Layer 2/3 below.
            continue
        if not isinstance(decoded, str):
            continue

        start, end = match.span()
        if start > cursor:
            pieces.append(_sanitize_plain_text(text[cursor:start], known_root_prefixes))
        if _is_standalone_http_url(decoded):
            pieces.append(raw_lit)
        else:
            cleaned_val = _sanitize_plain_text(decoded, known_root_prefixes)
            if cleaned_val == decoded:
                pieces.append(raw_lit)
            else:
                pieces.append(json.dumps(cleaned_val, ensure_ascii=raw_lit.isascii()))
        cursor = end

    if cursor == 0:
        return _sanitize_plain_text(text, known_root_prefixes)
    if cursor < len(text):
        pieces.append(_sanitize_plain_text(text[cursor:], known_root_prefixes))
    return "".join(pieces)
