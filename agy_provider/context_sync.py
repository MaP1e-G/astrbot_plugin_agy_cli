"""Context normalization, extra-part alignment, dual-view rendering, and warm-hit planning."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from astrbot.api import logger

from .media import (
    CachedMedia,
    MediaCacheManager,
    compute_image_ref_digest,
    format_media_prompt_hint,
)
from .protocol import sanitize_internal_media_paths

try:
    from astrbot.core.agent.message import (
        is_checkpoint_message as _astrbot_is_checkpoint_message,
    )
except (ImportError, AttributeError):
    _astrbot_is_checkpoint_message = None


def _is_checkpoint_message(message: object) -> bool:
    """Detect internal checkpoint messages across AstrBot 4.24–4.29 and 4.30+."""
    if _astrbot_is_checkpoint_message is not None:
        try:
            if _astrbot_is_checkpoint_message(message):
                return True
        except Exception:
            pass
    role = message.get("role") if isinstance(message, Mapping) else getattr(message, "role", None)
    return isinstance(role, str) and role.strip().lower() == "checkpoint"


_CURRENT_DATETIME_LINE_RE = re.compile(r"(?im)^[ \t]*current datetime:.*(?:\r?\n)?")
_FAISS_MEMORY_BLOCK_RE = re.compile(
    r"<RAG-Faiss-Memory>.*?</RAG-Faiss-Memory>",
    flags=re.DOTALL,
)
MAX_FORWARD_IMAGES_PER_TURN = 8
_ASTRBOT_NOTICE_STATUS_GROUP = (
    r"(?:animation converted .+|skipped: .+|sent to image-captioning.+|not included .+)"
)
_ASTRBOT_IMAGE_ORIGINAL_PATH_RE = re.compile(
    rf"^\[Image\s+(\d+)(?:\s+in quoted message)?:\s+original path\s+(.+?)"
    rf"(?:;\s+({_ASTRBOT_NOTICE_STATUS_GROUP}))?\]$"
)
_ASTRBOT_IMAGE_NOTICE_RE = re.compile(
    rf"^\[(Image(?:\s+\d+|\s+Attachment)(?:\s+in quoted message)?):"
    rf"\s+original path\s+(.+?)(?:;\s+({_ASTRBOT_NOTICE_STATUS_GROUP}))?\]$"
)
_QQ_FORWARD_IMAGE_ATTACH_RE = re.compile(
    r"\[附件\d+\]\s*类型:(?:图片|动图)\b[^\r\n]*?\bURL:(https?://[^\s\)\]>\"']+)"
)
_QQ_FORWARD_MEDIA_SUFFIXES: tuple[str, ...] = (
    "multimedia.nt.qq.com.cn",
    "multimedia.nt.qq.com",
    "qpic.cn",
)


def _is_allowed_qq_forward_image_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return any(
        host == suffix or host.endswith(f".{suffix}") for suffix in _QQ_FORWARD_MEDIA_SUFFIXES
    )


def _qq_forward_image_dedup_key(url: str) -> str:
    stripped = (url or "").strip()
    parsed = urlparse(stripped)
    qs = parse_qs(parsed.query)
    fileids = qs.get("fileid")
    if fileids and fileids[0].strip():
        host = (parsed.hostname or "").lower().rstrip(".")
        return f"{host}{parsed.path}?fileid={fileids[0].strip()}"
    return stripped


@dataclass(frozen=True, slots=True)
class NormalizedPart:
    """Normalized content part preserved in Render View and used for Fingerprint View."""

    kind: str  # "text" | "image" | "think" | "other"
    text: str = ""
    image_url: str = ""
    image_id: str | None = None
    no_save: bool = False


@dataclass(frozen=True, slots=True)
class NormalizedMessage:
    """Normalized non-system message with indices of ephemeral parts to strip for fingerprints."""

    role: str
    parts: tuple[NormalizedPart, ...]
    stripped_indices: frozenset[int] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class ContextSyncPayload:
    """Normalized conversation snapshot ready for warm-hit planning and rendering."""

    system_text: str
    system_hash: str
    messages: tuple[NormalizedMessage, ...]
    incoming_fps: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WarmSessionSnapshot:
    """Read-only snapshot of an active warm agy CLI process for context planning."""

    pid: int
    agy_conversation_id: str
    astrbot_conversation_id: str | None
    config_sig: str
    system_hash: str
    committed_fps: tuple[str, ...]
    num_turns: int
    alive: bool = True


@dataclass(frozen=True, slots=True)
class ContextSyncPlan:
    """Decision on whether to reuse warm process incrementally or cold-start/rebuild."""

    warm_hit: bool
    is_stateless: bool
    system_text: str
    system_hash: str
    messages_to_send: tuple[NormalizedMessage, ...]
    incoming_fps: tuple[str, ...]
    cold_reason: str = ""


def normalize_system_text(system_text: str) -> str:
    """Strip volatile 'Current datetime:' lines before hashing system instructions."""
    cleaned = _CURRENT_DATETIME_LINE_RE.sub("", system_text or "")
    return cleaned.strip()


def compute_turn_fp(role: str, persistent_text: str, image_digests: Sequence[str]) -> str:
    """Compute canonical SHA-256 fingerprint for one conversation turn."""
    encoded = json.dumps(
        [role, persistent_text.strip(), list(image_digests)],
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_assistant_turn_fp(final_text: str) -> str:
    """Compute the committed assistant turn fingerprint after a successful reply."""
    cleaned = _FAISS_MEMORY_BLOCK_RE.sub("", final_text or "").strip()
    return compute_turn_fp("assistant", cleaned, ())


def _normalize_single_part(raw_part: object) -> NormalizedPart | None:
    if isinstance(raw_part, str):
        return NormalizedPart(kind="text", text=raw_part)

    if isinstance(raw_part, Mapping):
        ptype = str(raw_part.get("type") or "").strip().lower()
        no_save = bool(raw_part.get("_no_save", False))
        if ptype == "text":
            return NormalizedPart(
                kind="text",
                text=str(raw_part.get("text") or ""),
                no_save=no_save,
            )
        if ptype == "think":
            return NormalizedPart(
                kind="think",
                text=str(raw_part.get("think") or ""),
                no_save=no_save,
            )
        if ptype in ("image_url", "image"):
            raw_img = raw_part.get("image_url")
            if isinstance(raw_img, Mapping):
                url = str(raw_img.get("url") or "")
                img_id_val = raw_img.get("id")
                img_id = str(img_id_val) if img_id_val is not None else None
            else:
                url = str(raw_img or "")
                img_id = None
            return NormalizedPart(
                kind="image",
                image_url=url,
                image_id=img_id,
                no_save=no_save,
            )
        return NormalizedPart(kind="other", no_save=no_save)

    ptype = str(getattr(raw_part, "type", "") or "").strip().lower()
    no_save = bool(getattr(raw_part, "_no_save", False))
    if ptype == "text":
        return NormalizedPart(
            kind="text",
            text=str(getattr(raw_part, "text", "") or ""),
            no_save=no_save,
        )
    if ptype == "think":
        return NormalizedPart(
            kind="think",
            text=str(getattr(raw_part, "think", "") or ""),
            no_save=no_save,
        )
    if ptype in ("image_url", "image"):
        img_obj = getattr(raw_part, "image_url", None)
        if isinstance(img_obj, Mapping):
            url = str(img_obj.get("url") or "")
            img_id_val = img_obj.get("id")
            img_id = str(img_id_val) if img_id_val is not None else None
        elif img_obj is not None:
            url = str(getattr(img_obj, "url", "") or "")
            img_id_val = getattr(img_obj, "id", None)
            img_id = str(img_id_val) if img_id_val is not None else None
        else:
            url = ""
            img_id = None
        return NormalizedPart(
            kind="image",
            image_url=url,
            image_id=img_id,
            no_save=no_save,
        )
    if ptype:
        return NormalizedPart(kind="other", no_save=no_save)
    return None


def _normalize_message_content(content: object) -> tuple[NormalizedPart, ...]:
    if isinstance(content, str):
        return (NormalizedPart(kind="text", text=content),) if content else ()
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        parts: list[NormalizedPart] = []
        for item in content:
            norm = _normalize_single_part(item)
            if norm is not None:
                parts.append(norm)
        return tuple(parts)
    return ()


def _message_text_only(parts: Sequence[NormalizedPart]) -> str:
    return "\n".join(p.text for p in parts if p.kind == "text" and p.text)


def _extra_image_matches_part(extra_img: NormalizedPart, part_img: NormalizedPart) -> bool:
    if extra_img.image_id and part_img.image_id and extra_img.image_id == part_img.image_id:
        return True
    ex_url = (extra_img.image_url or "").strip()
    pt_url = (part_img.image_url or "").strip()
    if not ex_url or not pt_url:
        return False
    if ex_url == pt_url:
        return True
    if ex_url.lower().startswith(("data:", "base64://")) and pt_url.lower().startswith(
        ("data:", "base64://")
    ):
        return compute_image_ref_digest(ex_url) == compute_image_ref_digest(pt_url)
    return False


def _match_images_by_identity(
    extra_imgs: Sequence[NormalizedPart],
    part_img_indices: Sequence[int],
    parts: Sequence[NormalizedPart],
    strip_set: set[int],
) -> tuple[list[NormalizedPart], list[int]]:
    remaining_part_indices = list(part_img_indices)
    unmatched_extras: list[NormalizedPart] = []
    for ex_img in extra_imgs:
        matches = [
            p_i for p_i in remaining_part_indices if _extra_image_matches_part(ex_img, parts[p_i])
        ]
        if len(matches) == 1:
            matched_idx = matches[0]
            remaining_part_indices.remove(matched_idx)
            if ex_img.no_save:
                strip_set.add(matched_idx)
        else:
            unmatched_extras.append(ex_img)
    return unmatched_extras, remaining_part_indices


def _try_align_from(
    parts: Sequence[NormalizedPart],
    extras: Sequence[NormalizedPart],
    start_idx: int,
) -> set[int] | None:
    p_pos = start_idx
    seg_extra_imgs: list[NormalizedPart] = []
    strip_set: set[int] = set()

    for ex in extras:
        if ex.kind == "image":
            seg_extra_imgs.append(ex)
            continue

        seg_part_imgs: list[int] = []
        while p_pos < len(parts) and parts[p_pos].kind == "image":
            seg_part_imgs.append(p_pos)
            p_pos += 1

        if p_pos >= len(parts):
            return None

        candidate = parts[p_pos]
        if ex.kind == "text":
            if candidate.kind != "text" or candidate.text != ex.text:
                return None
        elif candidate.kind != ex.kind:
            return None

        if ex.no_save:
            strip_set.add(p_pos)

        # Bounded segment before a matched non-image anchor: no persistent image_urls here.
        unmatched_ex, unmatched_pt = _match_images_by_identity(
            seg_extra_imgs, seg_part_imgs, parts, strip_set
        )
        if len(unmatched_ex) == len(unmatched_pt):
            for ex_img, p_i in zip(unmatched_ex, unmatched_pt, strict=True):
                if ex_img.no_save:
                    strip_set.add(p_i)

        seg_extra_imgs.clear()
        p_pos += 1

    # Unbounded trailing segment: persistent image_urls live here too, so match by ID/data only.
    if seg_extra_imgs:
        trailing_part_imgs = [i for i in range(p_pos, len(parts)) if parts[i].kind == "image"]
        _match_images_by_identity(seg_extra_imgs, trailing_part_imgs, parts, strip_set)

    return strip_set


def _compute_strip_indices(
    parts: Sequence[NormalizedPart],
    extras: Sequence[NormalizedPart],
) -> frozenset[int]:
    direct = {idx for idx, part in enumerate(parts) if part.no_save}
    if not extras or not parts:
        return frozenset(direct)

    has_non_image_extra = any(ex.kind != "image" for ex in extras)
    if not has_non_image_extra and parts[0].kind == "image":
        candidates = (0, 1)
    else:
        candidates = (1, 0)

    for start_idx in candidates:
        if start_idx > len(parts):
            continue
        matched = _try_align_from(parts, extras, start_idx)
        if matched is not None:
            return frozenset(direct | matched)

    return frozenset(direct)


def _compute_message_fp(msg: NormalizedMessage) -> str:
    text_chunks: list[str] = []
    image_digests: list[str] = []
    for idx, part in enumerate(msg.parts):
        if idx in msg.stripped_indices or part.kind == "think":
            continue
        if part.kind == "text":
            cleaned = _FAISS_MEMORY_BLOCK_RE.sub("", part.text)
            if cleaned:
                text_chunks.append(cleaned)
        elif part.kind == "image":
            image_digests.append(compute_image_ref_digest(part.image_url))

    persistent_text = "\n".join(text_chunks).strip()
    return compute_turn_fp(msg.role, persistent_text, image_digests)


def build_sync_payload(
    *,
    prompt: str | None = None,
    image_urls: Iterable[str] | None = None,
    contexts: Sequence[Any] | None = None,
    system_prompt: str | None = None,
    extra_user_content_parts: Sequence[Any] | None = None,
) -> ContextSyncPayload:
    """Normalize inputs into Render View messages and Fingerprint View turn hashes."""
    image_list = [u for u in (image_urls or []) if isinstance(u, str) and u.strip()]
    raw_extras = list(extra_user_content_parts or [])
    norm_extras = [
        norm for item in raw_extras if (norm := _normalize_single_part(item)) is not None
    ]

    system_chunks: list[str] = []
    non_system_msgs: list[NormalizedMessage] = []
    reading_leading_system = True

    for raw_msg in contexts or ():
        if _is_checkpoint_message(raw_msg):
            continue

        if isinstance(raw_msg, Mapping):
            role = str(raw_msg.get("role") or "").strip().lower()
            content = raw_msg.get("content")
        else:
            role = str(getattr(raw_msg, "role", "") or "").strip().lower()
            content = getattr(raw_msg, "content", None)

        if not role:
            continue

        parts = _normalize_message_content(content)
        if role == "system" and reading_leading_system:
            sys_txt = _message_text_only(parts).strip()
            if sys_txt:
                system_chunks.append(sys_txt)
            continue

        reading_leading_system = False
        direct_strip = frozenset(idx for idx, pt in enumerate(parts) if pt.no_save)
        non_system_msgs.append(
            NormalizedMessage(role=role, parts=parts, stripped_indices=direct_strip)
        )

    if system_prompt and system_prompt.strip():
        system_chunks.append(system_prompt.strip())

    system_text = "\n\n".join(system_chunks).strip()
    system_hash = hashlib.sha256(normalize_system_text(system_text).encode("utf-8")).hexdigest()

    append_new_turn = (
        (prompt is not None) or bool(image_list) or (not non_system_msgs and bool(norm_extras))
    )

    if append_new_turn:
        new_parts: list[NormalizedPart] = []
        if prompt is not None and prompt.strip():
            new_parts.append(NormalizedPart(kind="text", text=prompt))
        elif image_list:
            new_parts.append(NormalizedPart(kind="text", text="[图片]"))
        elif prompt is not None and not norm_extras:
            new_parts.append(NormalizedPart(kind="text", text=prompt))

        new_parts.extend(norm_extras)
        for img_url in image_list:
            new_parts.append(NormalizedPart(kind="image", image_url=img_url, no_save=False))

        direct_strip = frozenset(idx for idx, pt in enumerate(new_parts) if pt.no_save)
        non_system_msgs.append(
            NormalizedMessage(
                role="user",
                parts=tuple(new_parts),
                stripped_indices=direct_strip,
            )
        )
    elif non_system_msgs and non_system_msgs[-1].role == "user" and norm_extras:
        # Main-Agent pre-assembled path: NEVER re-append extra_user_content_parts.
        last_msg = non_system_msgs[-1]
        stripped = _compute_strip_indices(last_msg.parts, norm_extras)
        non_system_msgs[-1] = NormalizedMessage(
            role=last_msg.role,
            parts=last_msg.parts,
            stripped_indices=stripped,
        )

    incoming_fps = tuple(_compute_message_fp(msg) for msg in non_system_msgs)
    return ContextSyncPayload(
        system_text=system_text,
        system_hash=system_hash,
        messages=tuple(non_system_msgs),
        incoming_fps=incoming_fps,
    )


def plan_context_sync(
    payload: ContextSyncPayload,
    *,
    session_id: str | None,
    conversation_id: str | None,
    current_config_sig: str,
    max_turns_per_session: int,
    warm_session: WarmSessionSnapshot | None,
    persist: bool = True,
) -> ContextSyncPlan:
    """Decide warm incremental reuse vs cold start/rebuild per SPEC §3.3."""
    is_stateless = (not session_id) or (persist is False)

    warm_hit = False
    cold_reason = ""
    if is_stateless:
        cold_reason = "stateless"
    elif warm_session is None:
        cold_reason = "no_warm_session"
    elif not warm_session.alive:
        cold_reason = "process_dead"
    elif warm_session.num_turns >= max_turns_per_session:
        cold_reason = "max_turns_reached"
    elif warm_session.config_sig != current_config_sig:
        cold_reason = "config_changed"
    else:
        conv_ok = conversation_id is None or warm_session.astrbot_conversation_id == conversation_id
        if not conv_ok:
            cold_reason = "conversation_changed"
        elif warm_session.system_hash != payload.system_hash:
            cold_reason = "system_prompt_changed"
        else:
            committed_len = len(warm_session.committed_fps)
            prefix_ok = (
                len(payload.incoming_fps) > committed_len
                and payload.incoming_fps[:committed_len] == warm_session.committed_fps
            )
            if not prefix_ok:
                cold_reason = "prefix_mismatch"
            else:
                warm_hit = True

    messages_to_send = (
        payload.messages[len(warm_session.committed_fps) :]
        if warm_hit and warm_session is not None
        else payload.messages
    )

    return ContextSyncPlan(
        warm_hit=warm_hit,
        is_stateless=is_stateless,
        system_text=payload.system_text,
        system_hash=payload.system_hash,
        messages_to_send=messages_to_send,
        incoming_fps=payload.incoming_fps,
        cold_reason=cold_reason,
    )


async def _annotate_qq_forward_images(
    text: str,
    media_cache: MediaCacheManager,
    *,
    proxy: str,
    img_idx_box: list[int],
    forward_seen: dict[str, tuple[int, CachedMedia | None]],
    first_announced: set[str],
    max_forward_images: int,
) -> str:
    """Download unique QQ forward image/GIF URLs (capped & deduped) and annotate inline."""
    matched_items: list[tuple[re.Match[str], str]] = []
    for m in _QQ_FORWARD_IMAGE_ATTACH_RE.finditer(text):
        unescaped_url = html.unescape(m.group(1)).strip()
        if _is_allowed_qq_forward_image_url(unescaped_url):
            matched_items.append((m, unescaped_url))
    if not matched_items:
        return text

    to_fetch: list[tuple[str, str]] = []
    queued_keys: set[str] = set()
    for _match, url in matched_items:
        key = _qq_forward_image_dedup_key(url)
        if key in forward_seen or key in queued_keys:
            continue
        if len(forward_seen) + len(to_fetch) >= max_forward_images:
            continue
        queued_keys.add(key)
        to_fetch.append((key, url))

    if to_fetch:
        sem = asyncio.Semaphore(4)

        async def _ingest_one(target_url: str) -> CachedMedia | None:
            async with sem:
                return await media_cache.ingest(target_url, proxy=proxy)

        fetched = await asyncio.gather(
            *(_ingest_one(url) for _, url in to_fetch),
            return_exceptions=True,
        )
        for (key, _), result in zip(to_fetch, fetched, strict=True):
            img_idx_box[0] += 1
            if isinstance(result, BaseException):
                logger.warning("Failed to ingest QQ forward image (%s): %s", key, result)
                cached: CachedMedia | None = None
            else:
                cached = result
            forward_seen[key] = (img_idx_box[0], cached)

    out_parts: list[str] = []
    cursor = 0

    for match, url in matched_items:
        key = _qq_forward_image_dedup_key(url)
        out_parts.append(text[cursor : match.end()])
        cursor = match.end()

        entry = forward_seen.get(key)
        if entry is None:
            out_parts.append(f"\n  -> [转发图片已达本轮上限 {max_forward_images} 张，未自动下载]")
            continue

        assigned_idx, cached = entry
        if key not in first_announced:
            first_announced.add(key)
            if cached is not None:
                hint = format_media_prompt_hint(
                    assigned_idx,
                    cached.relative_path,
                    read_path=cached.read_path or None,
                )
            else:
                hint = f"[附图 {assigned_idx}: 图片加载失败]"
            out_parts.append(f"\n  -> {hint}")
        else:
            if cached is not None:
                out_parts.append(f"\n  -> [同附图 {assigned_idx}: {cached.filename}]")
            else:
                out_parts.append(f"\n  -> [同附图 {assigned_idx}: 图片加载失败]")

    out_parts.append(text[cursor:])
    return "".join(out_parts)


def get_default_astrbot_temp_dir() -> Path | None:
    """Return AstrBot's temp directory when AstrBot 4.30+ image_input is active, else None."""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
        from astrbot.core.utils.image_input import prepare_request_images  # noqa: F401

        raw = get_astrbot_temp_path()
        if raw:
            return Path(raw)
    except Exception:
        return None
    return None


def _extract_astrbot_original_image_paths(
    parts: Sequence[NormalizedPart],
) -> dict[int, str | None]:
    """Parse AstrBot's standalone `[Image N: original path ...]` notices by 1-based image order.

    Skips parts[0] (user prompt / placeholder) so user-authored text can never forge a host
    temp-path notice on non-Main-Agent calls. Scanning trailing parts in order lets genuine
    AstrBot notices override earlier entries; entries with a status suffix (such as
    `animation converted to a 3x3 frame montage`) map to None so the prepared preview is kept.
    """
    result: dict[int, str | None] = {}
    for idx, part in enumerate(parts):
        if idx == 0 or part.kind != "text" or not part.text:
            continue
        match = _ASTRBOT_IMAGE_ORIGINAL_PATH_RE.match(part.text.strip())
        if not match:
            continue
        try:
            img_ord = int(match.group(1))
        except ValueError:
            continue
        if img_ord < 1:
            continue
        raw_path = match.group(2).strip()
        status = (match.group(3) or "").strip()
        result[img_ord] = None if status else (raw_path or None)
    return result


def _resolve_safe_temp_original_path(raw_path: str, allowed_root: Path | None) -> str | None:
    """Return canonical path iff raw_path is a non-symlink file strictly inside allowed_root."""
    if allowed_root is None or not raw_path:
        return None
    # Reject UNC shares (\\host\share, //host/share) and Win32 device namespaces (\\?\, \\.\)
    # before any filesystem syscall so Windows never initiates blocking SMB/NTLM lookups.
    if raw_path.startswith(("\\\\", "//")):
        return None
    lowered = raw_path.lower()
    if lowered.startswith(("http://", "https://", "data:", "base64://", "file://")):
        return None
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        return None
    try:
        root_resolved = allowed_root.resolve(strict=False)
        if root_resolved.drive and candidate.drive.lower() != root_resolved.drive.lower():
            return None
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(root_resolved):
        return None
    if not resolved.is_file():
        return None
    return str(resolved)


def _rewrite_astrbot_image_notice(text: str) -> str | None:
    """Strip unreachable host `original path ...` notices so agy stays inside its sandbox.

    Called only for trailing parts (part_idx > 0), never on the user's primary prompt.
    Returns:
        None to omit a static-image path notice (whether images are attached via
            media_sessions or downgraded to `[Image]` placeholders on text-only providers),
        a sanitized status-only notice when a status suffix exists (e.g. montage/skipped),
        or the original text untouched if it is not an AstrBot image notice.
    """
    match = _ASTRBOT_IMAGE_NOTICE_RE.match(text.strip())
    if not match:
        return text
    label_prefix = match.group(1).strip()
    status = (match.group(3) or "").strip()
    if status:
        return f"[{label_prefix}: {status}]"
    return None


async def _render_message_text(
    msg: NormalizedMessage,
    media_cache: MediaCacheManager,
    *,
    proxy: str = "",
    extract_forward_images: bool = False,
    max_forward_images: int = MAX_FORWARD_IMAGES_PER_TURN,
    allowed_original_image_dir: Path | None = None,
) -> str:
    pieces: list[str] = []
    img_idx_box = [0]
    part_img_ord = 0
    forward_seen: dict[str, tuple[int, CachedMedia | None]] = {}
    first_announced: set[str] = set()
    image_part_count = sum(1 for p in msg.parts if p.kind == "image")
    orig_paths_by_ord = (
        _extract_astrbot_original_image_paths(msg.parts)
        if allowed_original_image_dir is not None and msg.role == "user" and image_part_count > 0
        else {}
    )
    if orig_paths_by_ord and set(orig_paths_by_ord.keys()) != set(range(1, image_part_count + 1)):
        # Ephemeral images stripped on history save can leave gapped notice numbers (e.g. 2, 3);
        # fall back to each remaining image's own preview rather than mismatching originals.
        orig_paths_by_ord = {}
    for part_idx, part in enumerate(msg.parts):
        if part.kind == "think":
            continue
        if part.kind == "text":
            if part.text:
                rendered_text: str | None = part.text
                if msg.role == "user" and part_idx > 0:
                    rendered_text = _rewrite_astrbot_image_notice(part.text)
                    if rendered_text is None:
                        continue
                rendered_text = sanitize_internal_media_paths(rendered_text)
                if extract_forward_images and msg.role == "user" and max_forward_images > 0:
                    rendered_text = await _annotate_qq_forward_images(
                        rendered_text,
                        media_cache,
                        proxy=proxy,
                        img_idx_box=img_idx_box,
                        forward_seen=forward_seen,
                        first_announced=first_announced,
                        max_forward_images=max_forward_images,
                    )
                pieces.append(rendered_text)
        elif part.kind == "image":
            img_idx_box[0] += 1
            part_img_ord += 1
            cached: CachedMedia | None = None
            orig_raw = orig_paths_by_ord.get(part_img_ord)
            if orig_raw:
                safe_orig = await asyncio.to_thread(
                    _resolve_safe_temp_original_path, orig_raw, allowed_original_image_dir
                )
                if safe_orig is not None:
                    cached = await media_cache.ingest(safe_orig, proxy=proxy)
                    if cached is not None:
                        logger.debug(
                            "Restored uncompressed original image #%d from AstrBot temp: %s",
                            part_img_ord,
                            Path(safe_orig).name,
                        )
            if cached is None:
                cached = await media_cache.ingest(part.image_url, proxy=proxy)
            if cached is not None:
                pieces.append(
                    format_media_prompt_hint(
                        img_idx_box[0],
                        cached.relative_path,
                        read_path=cached.read_path or None,
                    )
                )
            else:
                pieces.append(f"[附图 {img_idx_box[0]}: 图片加载失败]")
    return "\n".join(pieces).strip()


def _role_label(role: str) -> str:
    if role == "user":
        return "User"
    if role == "assistant":
        return "Assistant"
    return role.capitalize()


async def render_prompt_for_agy(
    plan: ContextSyncPlan,
    media_cache: MediaCacheManager,
    *,
    proxy: str = "",
    max_forward_images: int = MAX_FORWARD_IMAGES_PER_TURN,
    allowed_original_image_dir: Path | None = None,
) -> str:
    """Render messages_to_send into agy stdin prompt text, ingesting images only for sent turns."""
    rendered_turns: list[tuple[str, str]] = []
    last_idx = len(plan.messages_to_send) - 1
    for idx, msg in enumerate(plan.messages_to_send):
        is_current_user_turn = idx == last_idx and msg.role == "user"
        body = await _render_message_text(
            msg,
            media_cache,
            proxy=proxy,
            extract_forward_images=is_current_user_turn,
            max_forward_images=max_forward_images,
            allowed_original_image_dir=(allowed_original_image_dir if msg.role == "user" else None),
        )
        if body:
            rendered_turns.append((msg.role, body))

    if plan.warm_hit:
        if len(rendered_turns) == 1:
            return rendered_turns[0][1]
        return "\n\n".join(f"{_role_label(role)}: {body}" for role, body in rendered_turns)

    sections: list[str] = []
    if plan.system_text.strip():
        sections.append(f"[System Instructions]\n{plan.system_text.strip()}")

    if len(rendered_turns) > 1:
        history_lines = [f"{_role_label(role)}: {body}" for role, body in rendered_turns[:-1]]
        sections.append("[Conversation History]\n" + "\n\n".join(history_lines))
        sections.append(f"[Current Message]\n{rendered_turns[-1][1]}")
    elif len(rendered_turns) == 1:
        if sections:
            sections.append(f"[Current Message]\n{rendered_turns[0][1]}")
        else:
            return rendered_turns[0][1]

    return "\n\n".join(sections)
