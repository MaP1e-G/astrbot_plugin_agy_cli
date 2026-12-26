"""Media interception, magic-byte validation, metadata stripping, and .media_cache/ manager."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import ipaddress
import os
import re
import shutil
import socket
import struct
import threading
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import url2pathname

import aiohttp
from astrbot.api import logger
from yarl import URL

from .security import atomic_write_bytes

MAX_IMAGE_BYTES = 20 * 1024 * 1024
_ORPHAN_TURN_GRACE_SECONDS = 3600.0
_MAX_HTTP_REDIRECTS = 5
_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_DEFINITIVE_HTTP_REJECT_STATUSES: frozenset[int] = frozenset({400, 404, 410, 413, 415})
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_KEEP_CHUNKS: frozenset[bytes] = frozenset({b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"})
_STANDARD_JFIF_APP0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
_DATA_URI_RE = re.compile(r"^data:[^;]+;base64,(.+)$", re.IGNORECASE | re.DOTALL)

HttpFetcherFn = Callable[[str, str, int], Awaitable[bytes | None]]


@dataclass(frozen=True, slots=True)
class CachedMedia:
    """Metadata for an image atomically persisted into a session media cache."""

    path: Path
    filename: str
    relative_path: str
    digest: str
    ext: str
    size_bytes: int
    read_path: str = ""


def _redact_ref(ref: str) -> str:
    stripped = (ref or "").strip()
    low = stripped.lower()
    if low.startswith("data:"):
        header = stripped.split(",", 1)[0]
        return f"{header},<redacted len={len(stripped)}>"
    if low.startswith("base64://"):
        return f"base64://<redacted len={len(stripped)}>"
    return stripped[:200]


def detect_image_extension(data: bytes) -> str | None:
    """Detect normalized image extension from magic bytes, or None if not a supported image."""
    if not data or len(data) < 2:
        return None
    if data.startswith(_PNG_SIGNATURE):
        return ".png"
    if len(data) >= 3 and data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    if len(data) >= 4 and data.startswith((b"II*\x00", b"MM\x00*")):
        return ".tiff"
    if len(data) >= 12 and data[4:8] == b"ftyp" and b"avif" in data[8:16]:
        return ".avif"
    head_text = data[:256].lstrip()
    if head_text.startswith(b"<svg") or (head_text.startswith(b"<?xml") and b"<svg" in data[:512]):
        return ".svg"
    return None


def sanitize_png(data: bytes) -> bytes:
    """Keep only IHDR, PLTE, tRNS, IDAT, and IEND chunks from valid PNG bytes."""
    if not data.startswith(_PNG_SIGNATURE):
        return data

    out = bytearray(_PNG_SIGNATURE)
    pos = len(_PNG_SIGNATURE)
    total = len(data)
    has_ihdr = False
    has_idat = False
    has_iend = False

    while pos + 12 <= total:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk_end = pos + 12 + length
        if chunk_end > total:
            return data
        if ctype in _PNG_KEEP_CHUNKS:
            out.extend(data[pos:chunk_end])
            if ctype == b"IHDR":
                has_ihdr = True
            elif ctype == b"IDAT":
                has_idat = True
            elif ctype == b"IEND":
                has_iend = True
                break
        pos = chunk_end

    if has_ihdr and has_idat and has_iend:
        return bytes(out)
    return data


def sanitize_jpeg(data: bytes) -> bytes:
    """Strip APP1..APP15 and COM segments from JPEG bytes and ensure JFIF APP0 after SOI."""
    if not data.startswith(b"\xff\xd8"):
        return data

    total = len(data)
    pos = 2
    segments: list[bytes] = []
    has_app0 = False
    found_sos = False

    while pos + 1 < total:
        if data[pos] != 0xFF:
            return data
        while pos < total and data[pos] == 0xFF:
            pos += 1
        if pos >= total:
            break
        marker = data[pos]
        pos += 1

        if marker == 0xD9:  # EOI
            segments.append(b"\xff\xd9")
            break
        if marker == 0xDA:  # SOS: preserve remaining scan data untouched
            segments.append(b"\xff\xda" + data[pos:])
            found_sos = True
            break
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            segments.append(bytes([0xFF, marker]))
            continue
        if pos + 2 > total:
            return data
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > total:
            return data
        seg_bytes = bytes([0xFF, marker]) + data[pos : pos + seg_len]
        pos += seg_len

        if (0xE1 <= marker <= 0xEF) or marker == 0xFE:
            continue
        if marker == 0xE0:
            has_app0 = True
        segments.append(seg_bytes)

    if not found_sos:
        return data

    out = bytearray(b"\xff\xd8")
    if not has_app0:
        out.extend(_STANDARD_JFIF_APP0)
    for seg in segments:
        out.extend(seg)
    return bytes(out)


def _normalize_jpeg_exif_orientation(data: bytes) -> bytes:
    """Apply EXIF Orientation (2..8) rotation if present, else pass through bytes untouched."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return data

    try:
        with Image.open(io.BytesIO(data)) as img:
            orientation = img.getexif().get(274, 1)
            if orientation not in (2, 3, 4, 5, 6, 7, 8):
                return data
            transposed = ImageOps.exif_transpose(img)
            try:
                if transposed.mode not in ("RGB", "L"):
                    rgb = transposed.convert("RGB")
                    if rgb is not transposed:
                        transposed.close()
                        transposed = rgb
                buf = io.BytesIO()
                transposed.save(buf, format="JPEG", quality=95, optimize=True)
                rotated = buf.getvalue()
                if rotated and len(rotated) <= MAX_IMAGE_BYTES:
                    return rotated
            finally:
                if transposed is not img:
                    transposed.close()
    except Exception as exc:
        logger.debug("JPEG EXIF orientation transpose skipped: %s", exc)
    return data


def _sanitize_image_bytes(data: bytes, ext: str) -> bytes:
    if ext == ".png":
        return sanitize_png(data)
    if ext == ".jpg":
        return sanitize_jpeg(_normalize_jpeg_exif_orientation(data))
    return data


def _extract_base64_payload(ref: str) -> str | None:
    stripped = (ref or "").strip()
    if not stripped:
        return None
    if stripped.lower().startswith("base64://"):
        return stripped[len("base64://") :].strip()
    match = _DATA_URI_RE.match(stripped)
    if match:
        return match.group(1).strip()
    return None


def _decode_base64_image(ref: str) -> bytes | None:
    payload = _extract_base64_payload(ref)
    if not payload:
        return None
    compact = re.sub(r"\s+", "", payload)
    if len(compact) > int(MAX_IMAGE_BYTES * 1.4):
        logger.warning("Rejected oversized base64 image payload (%d chars)", len(compact))
        return None
    try:
        decoded = base64.b64decode(compact, validate=True)
    except Exception:
        logger.warning("Rejected invalid base64 image payload (%s)", _redact_ref(ref))
        return None
    if len(decoded) > MAX_IMAGE_BYTES:
        logger.warning("Rejected oversized decoded image (%d bytes)", len(decoded))
        return None
    return decoded


def _resolve_local_path(ref: str) -> Path | None:
    stripped = (ref or "").strip()
    if not stripped:
        return None
    low = stripped.lower()
    if low.startswith(("http://", "https://", "base64://", "data:")):
        return None
    if low.startswith("file://"):
        parsed = urlparse(stripped)
        local_str = url2pathname(unquote(parsed.path or ""))
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            local_str = f"//{parsed.netloc}{local_str}"
        candidate = Path(local_str)
    else:
        candidate = Path(stripped)
    try:
        if candidate.is_file():
            return candidate
    except OSError:
        return None
    return None


def _is_http_url(ref: str) -> bool:
    low = (ref or "").strip().lower()
    return low.startswith(("http://", "https://"))


def _normalize_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_hard_ssrf_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True for link-local/cloud-metadata (169.254.0.0/16, fe80::/10) and multicast."""
    norm = _normalize_ip(addr)
    return norm.is_link_local or norm.is_multicast


def _is_blocked_ssrf_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Block link-local/cloud metadata (169.254.0.0/16, fe80::/10), unspecified, and multicast."""
    norm = _normalize_ip(addr)
    return norm.is_link_local or norm.is_unspecified or norm.is_multicast


class _BlockedTargetError(OSError):
    """Raised when a host resolves to a blocked IP or fails fail-closed DNS validation."""

    def __init__(self, message: str, *, definitive: bool = True) -> None:
        super().__init__(message)
        self.definitive = definitive


class _SafeResolver(aiohttp.DefaultResolver):
    """aiohttp resolver that validates resolved IPs on the actual socket connect path."""

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_UNSPEC,
    ) -> list[Any]:
        records = await super().resolve(host, port, family)
        if not records:
            raise _BlockedTargetError(f"DNS returned no records for {host}", definitive=False)
        for rec in records:
            raw_ip = str(rec.get("host") or "").strip()
            try:
                addr = ipaddress.ip_address(raw_ip)
            except ValueError as exc:
                raise _BlockedTargetError(
                    f"Unparseable resolved IP {raw_ip!r} for {host}", definitive=True
                ) from exc
            if _is_hard_ssrf_ip(addr):
                raise _BlockedTargetError(
                    f"Blocked SSRF target IP {addr} for {host}", definitive=True
                )
            if _normalize_ip(addr).is_unspecified:
                raise _BlockedTargetError(
                    f"Blocked unspecified target IP {addr} for {host}", definitive=False
                )
        return records


def _parse_and_check_http_url(url: str) -> tuple[str, int, bool] | None:
    """Validate http/https scheme and literal IP; return (host, port, is_literal_ip) or None."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = (parsed.hostname or "").strip()
    if not host:
        return None
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        return host, port, False
    if _is_blocked_ssrf_ip(literal_ip):
        return None
    return host, port, True


def _is_definitive_ssrf_error(exc: BaseException) -> bool:
    """Return True only for confirmed SSRF targets (link-local/metadata/multicast)."""
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, _BlockedTargetError) and cur.definitive:
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


class AttachmentTooLarge(ValueError):
    """A proactive media response exceeded the configured input budget."""


class _AttachmentResolver(_SafeResolver):
    """Allow local OneBot servers only at the address supplied by the adapter."""

    def __init__(self, origin: URL) -> None:
        super().__init__()
        self._endpoint = (origin.raw_host, origin.port)

    def check_address(self, host: str, port: int, address: str) -> None:
        ip = _normalize_ip(ipaddress.ip_address(address))
        if (host, port) != self._endpoint and not ip.is_global:
            raise _BlockedTargetError("Blocked local attachment redirect")

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_UNSPEC
    ):
        records = await super().resolve(host, port, family)
        for record in records:
            self.check_address(host, port, record["host"])
        return records


async def download_attachment(url: str, target: Path, max_bytes: int) -> None:
    """Stream to a caller-owned scratch file. Never log a signed media URL."""
    current = URL(url)
    resolver = _AttachmentResolver(current)
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=resolver, force_close=True),
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=False,
            headers={"Accept-Encoding": "identity"},
            timeout=aiohttp.ClientTimeout(total=60),
        ) as session:
            for _ in range(_MAX_HTTP_REDIRECTS + 1):
                endpoint = _parse_and_check_http_url(str(current))
                if (
                    current.raw_user is not None
                    or current.raw_password is not None
                    or endpoint is None
                ):
                    raise ValueError("Invalid attachment target")
                host, port, literal = endpoint
                if literal:  # aiohttp bypasses its resolver for literal IPs.
                    resolver.check_address(host, port, host)
                async with session.get(current, allow_redirects=False) as response:
                    if response.status in _REDIRECT_STATUSES:
                        location = response.headers.get("Location")
                        if not location:
                            raise ValueError("Missing attachment redirect")
                        next_url = current.join(URL(location))
                        if current.scheme == "https" and next_url.scheme != "https":
                            raise ValueError("Insecure attachment redirect")
                        current = next_url
                        continue
                    if response.status != 200:
                        raise ValueError("Attachment unavailable")
                    if (response.content_length or 0) > max_bytes:
                        raise AttachmentTooLarge
                    remaining = max_bytes
                    with target.open("xb") as stream:
                        async for chunk in response.content.iter_chunked(65536):
                            remaining -= len(chunk)
                            if remaining < 0:
                                raise AttachmentTooLarge
                            stream.write(chunk)
                    return
            raise ValueError("Too many attachment redirects")
    finally:
        await resolver.close()


class _DefinitiveFetchRejectError(Exception):
    """Internal signal to stop retrying via proxy after a definitive rejection."""


async def _default_http_fetcher(url: str, proxy: str, max_bytes: int) -> bytes | None:
    if _parse_and_check_http_url(url) is None:
        logger.warning("Blocked unsafe image URL target (%s)", _redact_ref(url))
        return None

    timeout = aiohttp.ClientTimeout(total=60.0)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }

    async def _attempt(use_proxy: str | None) -> bytes | None:
        if use_proxy is not None and _parse_and_check_http_url(use_proxy) is None:
            logger.warning("Blocked unsafe proxy URL (%s)", _redact_ref(use_proxy))
            raise _DefinitiveFetchRejectError("blocked_proxy")

        current_url = url
        resolver = _SafeResolver()
        connector = aiohttp.TCPConnector(resolver=resolver, force_close=True)
        try:
            async with aiohttp.ClientSession(
                timeout=timeout,
                trust_env=False,
                connector=connector,
            ) as session:
                for _ in range(_MAX_HTTP_REDIRECTS + 1):
                    parsed_target = _parse_and_check_http_url(current_url)
                    if parsed_target is None:
                        logger.warning(
                            "Blocked unsafe image redirect target (%s)", _redact_ref(current_url)
                        )
                        raise _DefinitiveFetchRejectError("blocked_target")

                    target_host, target_port, is_literal_ip = parsed_target
                    # For proxy hops, aiohttp resolves the proxy host rather than the target host.
                    # Block confirmed local link-local/metadata/multicast resolutions, while
                    # letting local DNS unavailability or 0.0.0.0/:: pollution fall through to
                    # the user-configured proxy for remote resolution.
                    if use_proxy is not None and not is_literal_ip:
                        try:
                            await resolver.resolve(target_host, target_port)
                        except _BlockedTargetError as exc:
                            if exc.definitive:
                                logger.warning(
                                    "Blocked proxy image fetch after SSRF check (%s): %s",
                                    _redact_ref(current_url),
                                    exc,
                                )
                                raise _DefinitiveFetchRejectError("proxy_target_blocked") from exc
                            logger.debug(
                                "Local DNS returned non-definitive block for %s (%s); "
                                "delegating resolution to configured proxy.",
                                _redact_ref(current_url),
                                exc,
                            )
                        except OSError as exc:
                            logger.debug(
                                "Local DNS lookup failed for %s (%s); "
                                "delegating resolution to configured proxy.",
                                _redact_ref(current_url),
                                exc,
                            )

                    try:
                        resp_cm = session.get(
                            current_url,
                            headers=headers,
                            proxy=use_proxy,
                            allow_redirects=False,
                        )
                        async with resp_cm as resp:
                            if resp.status in _REDIRECT_STATUSES:
                                location = resp.headers.get("Location") or resp.headers.get(
                                    "location"
                                )
                                if not location:
                                    return None
                                current_url = urljoin(current_url, location.strip())
                                continue

                            if resp.status in _DEFINITIVE_HTTP_REJECT_STATUSES:
                                logger.debug(
                                    "Image download definitive HTTP %s for %s",
                                    resp.status,
                                    _redact_ref(current_url),
                                )
                                raise _DefinitiveFetchRejectError(f"http_{resp.status}")

                            if resp.status != 200:
                                logger.debug(
                                    "Image download HTTP %s for %s",
                                    resp.status,
                                    _redact_ref(current_url),
                                )
                                return None

                            cl = resp.headers.get("Content-Length")
                            if cl:
                                try:
                                    if int(cl) > max_bytes:
                                        logger.warning(
                                            "Rejected image with Content-Length %s > %d (%s)",
                                            cl,
                                            max_bytes,
                                            _redact_ref(current_url),
                                        )
                                        raise _DefinitiveFetchRejectError("oversize")
                                except ValueError:
                                    pass

                            buf = bytearray()
                            async for chunk in resp.content.iter_chunked(65536):
                                buf.extend(chunk)
                                if len(buf) > max_bytes:
                                    logger.warning(
                                        "Aborted streaming image download exceeding %d bytes (%s)",
                                        max_bytes,
                                        _redact_ref(current_url),
                                    )
                                    raise _DefinitiveFetchRejectError("oversize")
                            return bytes(buf) if buf else None
                    except _DefinitiveFetchRejectError:
                        raise
                    except Exception as exc:
                        if _is_definitive_ssrf_error(exc):
                            logger.warning(
                                "Blocked image fetch on SSRF validation (%s): %s",
                                _redact_ref(current_url),
                                exc,
                            )
                            raise _DefinitiveFetchRejectError("definitive_ssrf") from exc
                        raise

                logger.warning("Too many HTTP redirects for image (%s)", _redact_ref(url))
                raise _DefinitiveFetchRejectError("too_many_redirects")
        finally:
            if not connector.closed:
                await connector.close()

    attempts: list[str | None] = [None]
    cleaned_proxy = (proxy or "").strip()
    if cleaned_proxy:
        attempts.append(cleaned_proxy)

    for use_proxy in attempts:
        try:
            data = await _attempt(use_proxy)
            if data:
                return data
        except _DefinitiveFetchRejectError:
            return None
        except Exception as exc:
            logger.debug(
                "Image download failed (proxy=%s) for %s: %s",
                bool(use_proxy),
                _redact_ref(url),
                exc,
            )
    return None


def format_media_prompt_hint(
    index: int,
    relative_or_filename: str,
    *,
    read_path: str | None = None,
) -> str:
    """Format the prompt hint for an ingested image (relative or session-scoped path)."""
    filename = relative_or_filename.removeprefix(".media_cache/")
    if read_path:
        return (
            f'[附图 {index}: {filename} — 请按需调用 read_file("{read_path}") 查看图片内容；'
            f'调用搜图工具时传入 "{filename}"；'
            "回复时请直接描述画面内容，勿输出本地路径、file:// 链接或缓存文件名]"
        )
    rel = f".media_cache/{filename}"
    return f'[附图 {index}: {rel} — 请按需调用 read_file("{rel}") 查看图片内容]'


def compute_image_ref_digest(ref: str) -> str:
    """Compute a deterministic image digest without touching disk."""
    stripped = (ref or "").strip()
    payload = _extract_base64_payload(stripped)
    if payload is not None:
        # Fingerprinting precedes policy admission. Decode only when ingesting
        # accepted images, while treating both supported URI wrappers alike.
        compact = re.sub(r"\s+", "", payload)
        return hashlib.sha256(("base64:" + compact).encode("utf-8")).hexdigest()

    if stripped.lower().startswith("file://"):
        parsed = urlparse(stripped)
        local_str = url2pathname(unquote(parsed.path or ""))
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            local_str = f"//{parsed.netloc}{local_str}"
        norm = Path(local_str).as_posix() if local_str else stripped
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()

    if not _is_http_url(stripped):
        norm = Path(stripped).as_posix() if stripped else ""
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()

    return hashlib.sha256(stripped.encode("utf-8")).hexdigest()


def _read_local_image_bytes(stripped: str) -> bytes | None:
    local_path = _resolve_local_path(stripped)
    if local_path is None:
        logger.debug("Local image path not found: %s", _redact_ref(stripped))
        return None
    try:
        if local_path.stat().st_size > MAX_IMAGE_BYTES:
            logger.warning("Rejected oversized local image: %s", _redact_ref(stripped))
            return None
        return local_path.read_bytes()
    except OSError as exc:
        logger.warning("Failed to read local image %s: %s", _redact_ref(stripped), exc)
        return None


_REAPING_TURN_PREFIX = ".reaping_turn_"


class ActiveAttachmentLeases:
    """Shared live turn leases coordinated between event-loop and image-prune workers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paths: set[Path] = set()

    def acquire(self, path: Path) -> None:
        with self._lock:
            self._paths.add(path.resolve())

    def release(self, path: Path) -> None:
        with self._lock:
            self._paths.discard(path.resolve())

    def remove_orphan(self, path: Path) -> None:
        """Atomically detach an unleased orphan under lock, then delete off-lock."""
        reaping_path: Path | None = None
        with self._lock:
            if path.resolve() in self._paths:
                return
            candidate = path.parent / f"{_REAPING_TURN_PREFIX}{uuid.uuid4().hex}_{path.name}"
            try:
                os.rename(path, candidate)
                reaping_path = candidate
            except OSError:
                return
        try:
            os.utime(reaping_path, None)
        except OSError:
            pass
        shutil.rmtree(reaping_path, ignore_errors=True)


_SHARED_LEASES_LOCK = threading.Lock()
_SHARED_ATTACHMENT_LEASES: weakref.WeakValueDictionary[Path, ActiveAttachmentLeases] = (
    weakref.WeakValueDictionary()
)


def get_shared_attachment_leases(root: Path) -> ActiveAttachmentLeases:
    """Return the process-wide lease registry for a resolved media_sessions root."""
    key = root.resolve()
    with _SHARED_LEASES_LOCK:
        leases = _SHARED_ATTACHMENT_LEASES.get(key)
        if leases is None:
            leases = ActiveAttachmentLeases()
            _SHARED_ATTACHMENT_LEASES[key] = leases
        return leases


@dataclass(slots=True)
class ImageStats:
    """Outcomes for image candidates in one rendered turn. No URLs or cache paths."""

    received: int = 0
    allowed: int = 0
    blocked: int = 0
    failed: int = 0
    current: int = 0
    history: int = 0
    forward: int = 0
    bridge: int = 0

    def observe(
        self,
        source: Literal["current", "history", "forward", "bridge"],
        *,
        allowed: bool,
        failed: bool = False,
    ) -> None:
        self.received += 1
        self.allowed += int(allowed)
        self.blocked += int(not allowed)
        self.failed += int(failed)
        setattr(self, source, getattr(self, source) + 1)


class ImageBudget:
    """Admission before download, shared by the input and tool results of one turn."""

    def __init__(self, limit: int | None, *, stats: ImageStats | None = None):
        self.stats = stats
        self.limit = limit
        self.used = 0
        self.permission_denied = False
        self._inputs: set[str] = set()

    def take(self, key: str | None = None) -> bool:
        if self.limit is None:
            return True
        if key is not None and key in self._inputs:
            return True
        if self.used >= self.limit:
            self.permission_denied = True
            return False
        if key is not None:
            self._inputs.add(key)
        self.used += 1
        return True

    @property
    def notice(self) -> str:
        if self.limit == 0:
            return "[图片未读取：当前会话未开放图片理解]"
        return f"[图片未读取：本轮最多读取 {self.limit} 张图片]"


class MediaCacheManager:
    """Validates, sanitizes, and atomically persists input images in .media_cache/."""

    def __init__(
        self,
        media_cache_dir: Path,
        *,
        max_files: int = 400,
        max_bytes_mb: int = 300,
        http_fetcher: HttpFetcherFn | None = None,
        prune_root: Path | None = None,
        use_abs_read_path: bool = False,
        protected_dirs: Collection[Path] = (),
        protected_session_dirs: Collection[Path] = (),
        attachment_leases: ActiveAttachmentLeases | None = None,
        empty_dir_grace_seconds: float = 3600.0,
    ) -> None:
        self.media_cache_dir = media_cache_dir
        self._prune_root = prune_root if prune_root is not None else media_cache_dir
        self._use_abs_read_path = use_abs_read_path
        self._protected_dirs = tuple(protected_dirs)
        self._protected_session_dirs = tuple(protected_session_dirs)
        self._attachment_leases = attachment_leases
        self._empty_dir_grace_seconds = max(0.0, float(empty_dir_grace_seconds))
        self.max_files = max(1, int(max_files))
        self.max_bytes = max(1, int(max_bytes_mb)) * 1024 * 1024
        self._http_fetcher = http_fetcher or _default_http_fetcher
        self.ingested_count: int = 0

    def _persist_sanitized_image(self, raw: bytes, image_ref: str) -> CachedMedia | None:
        if len(raw) > MAX_IMAGE_BYTES:
            logger.warning(
                "Rejected image exceeding %d bytes (%s)", MAX_IMAGE_BYTES, _redact_ref(image_ref)
            )
            return None

        ext = detect_image_extension(raw)
        if ext is None:
            logger.warning("Rejected non-image payload (%s)", _redact_ref(image_ref))
            return None

        sanitized = _sanitize_image_bytes(raw, ext)
        digest = hashlib.sha256(sanitized).hexdigest()[:16]
        filename = f"img_{digest}{ext}"
        target = self.media_cache_dir / filename

        if target.exists():
            try:
                os.utime(target, None)
            except OSError:
                pass
        else:
            try:
                atomic_write_bytes(target, sanitized)
            except (PermissionError, FileExistsError):
                if not target.is_file():
                    raise
            self.prune()

        self.ingested_count += 1
        return CachedMedia(
            path=target,
            filename=filename,
            relative_path=f".media_cache/{filename}",
            digest=digest,
            ext=ext,
            size_bytes=len(sanitized),
            read_path=target.resolve().as_posix() if self._use_abs_read_path else "",
        )

    async def ingest(self, image_ref: str, *, proxy: str = "") -> CachedMedia | None:
        """Fetch, validate, sanitize, and atomically cache an image into .media_cache/."""
        raw = await self._load_raw_bytes(image_ref, proxy=proxy)
        if not raw:
            return None
        return await asyncio.to_thread(self._persist_sanitized_image, raw, image_ref)

    async def _load_raw_bytes(self, image_ref: str, *, proxy: str) -> bytes | None:
        stripped = (image_ref or "").strip()
        if not stripped:
            return None

        if _extract_base64_payload(stripped) is not None:
            return await asyncio.to_thread(_decode_base64_image, stripped)

        if _is_http_url(stripped):
            return await self._http_fetcher(stripped, proxy, MAX_IMAGE_BYTES)

        return await asyncio.to_thread(_read_local_image_bytes, stripped)

    def prune(self) -> int:
        """Evict oldest-mtime files when count or total byte usage exceeds configured limits."""
        root = self._prune_root
        if not root.is_dir():
            return 0

        now = time.time()
        protected = tuple(p.resolve() for p in self._protected_dirs)
        protected_turns = (
            protected
            if self._attachment_leases is not None
            else (*protected, *(p.resolve() for p in self._protected_session_dirs))
        )
        # Turn directories are never subject to image LRU eviction. Expired orphan
        # directories have a separate grace period from idle session directories.
        for turn in root.rglob("turn_*"):
            if turn.is_symlink() or not turn.is_dir():
                continue
            resolved = turn.resolve()
            if any(resolved.is_relative_to(p) for p in protected_turns):
                continue
            try:
                if now - turn.stat().st_mtime > _ORPHAN_TURN_GRACE_SECONDS:
                    if self._attachment_leases is None:
                        shutil.rmtree(turn, ignore_errors=True)
                    else:
                        self._attachment_leases.remove_orphan(turn)
            except OSError:
                pass
        for reaping in root.rglob(f"{_REAPING_TURN_PREFIX}*"):
            if reaping.is_symlink() or not reaping.is_dir():
                continue
            try:
                if now - reaping.stat().st_mtime > _ORPHAN_TURN_GRACE_SECONDS:
                    shutil.rmtree(reaping, ignore_errors=True)
            except OSError:
                pass
        entries: list[tuple[float, int, Path]] = []
        removed = 0
        for entry in root.rglob("*"):
            if any(
                part.startswith(("turn_", _REAPING_TURN_PREFIX))
                for part in entry.relative_to(root).parts
            ):
                continue
            if any(entry.resolve().is_relative_to(p) for p in protected):
                continue
            if not entry.is_file():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if entry.name.endswith(".tmp"):
                if now - st.st_mtime > 600:
                    entry.unlink(missing_ok=True)
                    removed += 1
                continue
            entries.append((st.st_mtime, st.st_size, entry))

        total_bytes = sum(sz for _, sz, _ in entries)
        if len(entries) > self.max_files or total_bytes > self.max_bytes:
            entries.sort(key=lambda item: item[0])
            remaining_files = len(entries)
            for _, sz, path in entries:
                if remaining_files <= self.max_files and total_bytes <= self.max_bytes:
                    break
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                    remaining_files -= 1
                    total_bytes -= sz
                except OSError:
                    continue

        if root != self.media_cache_dir:
            protected_resolved: set[Path] = {self.media_cache_dir.resolve()}
            for pdir in (*self._protected_dirs, *self._protected_session_dirs):
                try:
                    protected_resolved.add(pdir.resolve())
                except OSError:
                    continue
            for child in list(root.iterdir()):
                if not child.is_dir():
                    continue
                try:
                    if child.resolve() in protected_resolved:
                        continue
                    child_st = child.stat()
                    if (now - child_st.st_mtime) <= self._empty_dir_grace_seconds:
                        continue
                    if not any(child.iterdir()):
                        child.rmdir()
                except OSError:
                    pass
        return removed
