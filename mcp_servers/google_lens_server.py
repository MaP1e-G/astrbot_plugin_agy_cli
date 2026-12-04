"""Local stdio MCP server providing SerpAPI Google Lens reverse image search."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import ntpath
import os
import posixpath
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

import aiohttp
from PIL import Image, ImageOps, UnidentifiedImageError

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - exercised in AstrBot Python 3.12 (mcp 1.x)
    from mcp.server.fastmcp import FastMCP as _MCPServer

SERPAPI_BASE_URL = "https://serpapi.com"
SERPAPI_IMAGE_UPLOAD_URL = f"{SERPAPI_BASE_URL}/image"
SERPAPI_SEARCH_URL = f"{SERPAPI_BASE_URL}/search"
SERPAPI_MAX_UPLOAD_BYTES = 500 * 1000
HTTP_TIMEOUT_SECONDS = 30.0

VALID_SEARCH_TYPES = frozenset({"all", "exact_matches", "products", "visual_matches"})
_API_KEY_PARAM_RE = re.compile(r"(api_key=)[^&\s\"']+", re.IGNORECASE)
_MEDIA_CACHE_PREFIXES = (".media_cache/", ".media_cache\\")

logger = logging.getLogger("astrbot_plugin_agy_cli.mcp.google_lens")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)


class SerpApiTransport(Protocol):
    """Injectable transport interface for SerpAPI upload and Google Lens query."""

    async def upload_image(self, api_key: str, image_bytes: bytes) -> tuple[int, dict[str, Any]]:
        """Upload compliant image bytes to SerpAPI and return (status, parsed_json)."""

    async def search_lens(self, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        """Query SerpAPI Google Lens search endpoint and return (status, parsed_json)."""


class AiohttpSerpApiTransport:
    """Default aiohttp-backed SerpAPI HTTP transport."""

    def __init__(self, timeout_seconds: float = HTTP_TIMEOUT_SECONDS) -> None:
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    async def upload_image(self, api_key: str, image_bytes: bytes) -> tuple[int, dict[str, Any]]:
        form = aiohttp.FormData()
        form.add_field("api_key", api_key)
        form.add_field(
            "image",
            image_bytes,
            filename="image",
            content_type="application/octet-stream",
        )
        async with (
            aiohttp.ClientSession(timeout=self._timeout, trust_env=True) as session,
            session.post(SERPAPI_IMAGE_UPLOAD_URL, data=form) as resp,
        ):
            payload = await _safe_read_json(resp)
            return resp.status, payload

    async def search_lens(self, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        async with (
            aiohttp.ClientSession(timeout=self._timeout, trust_env=True) as session,
            session.get(SERPAPI_SEARCH_URL, params=params) as resp,
        ):
            payload = await _safe_read_json(resp)
            return resp.status, payload


async def _safe_read_json(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    text = await resp.text()
    try:
        parsed = json.loads(text)
    except Exception:
        return {"error": text[:300] if text else f"HTTP {resp.status}"}
    return parsed if isinstance(parsed, dict) else {"error": f"HTTP {resp.status}"}


def _error_payload(error_code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error_code": error_code,
        "message": message,
    }


def _redact_secrets(text: str, api_keys: Sequence[str]) -> str:
    redacted = _API_KEY_PARAM_RE.sub(r"\1***REDACTED***", text)
    for key in api_keys:
        if key:
            redacted = redacted.replace(key, "***REDACTED***")
    return redacted


def _parse_api_keys(raw_keys: Sequence[str] | str | None) -> list[str]:
    if raw_keys is None:
        raw_env = os.environ.get("SERPAPI_API_KEYS", "")
        parts = raw_env.split(",")
    elif isinstance(raw_keys, str):
        parts = raw_keys.split(",")
    else:
        parts = list(raw_keys)
    seen: set[str] = set()
    cleaned: list[str] = []
    for part in parts:
        token = str(part).strip()
        if token and token not in seen:
            seen.add(token)
            cleaned.append(token)
    return cleaned


def _is_http_url(ref: str) -> bool:
    lowered = ref.lower()
    return lowered.startswith("http://") or lowered.startswith("https://")


def _strip_media_cache_prefix(ref: str) -> str:
    lowered = ref.lower()
    for prefix in _MEDIA_CACHE_PREFIXES:
        if lowered.startswith(prefix):
            return ref[len(prefix) :]
    return ref


def _is_explicitly_unsafe_local_ref(raw_ref: str, stripped_ref: str) -> bool:
    if not raw_ref or not stripped_ref:
        return True
    if "\x00" in raw_ref or "\x00" in stripped_ref:
        return True
    if "://" in raw_ref:
        return True
    if raw_ref.startswith(("/", "\\")) or stripped_ref.startswith(("/", "\\")):
        return True
    if ntpath.isabs(raw_ref) or posixpath.isabs(raw_ref):
        return True
    if ntpath.isabs(stripped_ref) or posixpath.isabs(stripped_ref):
        return True
    if len(raw_ref) >= 2 and raw_ref[1] == ":" and raw_ref[0].isalpha():
        return True
    if len(stripped_ref) >= 2 and stripped_ref[1] == ":" and stripped_ref[0].isalpha():
        return True
    raw_parts = raw_ref.replace("\\", "/").split("/")
    stripped_parts = stripped_ref.replace("\\", "/").split("/")
    return ".." in raw_parts or ".." in stripped_parts


def _resolve_local_cache_file(
    image_ref: str,
    cache_dir: Path | str | None,
) -> tuple[Path | None, dict[str, Any] | None]:
    if cache_dir is not None:
        raw_cache_str = str(cache_dir).strip()
    else:
        # Prefer per-session isolated directory injected by agy subprocess env.
        session_dir = os.environ.get("AGY_MEDIA_SESSION_DIR", "").strip()
        if session_dir:
            raw_cache_str = session_dir
        else:
            raw_cache_str = os.environ.get("AGY_MEDIA_CACHE_DIR", "").strip()
            session_scope = os.environ.get("AGY_MEDIA_SESSION_SCOPE", "").strip()
            if raw_cache_str and session_scope:
                if len(session_scope) > 64 or not all(
                    c.isalnum() or c in ("_", "-") for c in session_scope
                ):
                    return None, _error_payload("path_denied", "Invalid AGY_MEDIA_SESSION_SCOPE.")
                base_root = Path(raw_cache_str).resolve()
                scoped = (base_root / session_scope).resolve()
                if not scoped.is_relative_to(base_root) or scoped == base_root:
                    return None, _error_payload("path_denied", "Invalid AGY_MEDIA_SESSION_SCOPE.")
                raw_cache_str = str(scoped)
    if not raw_cache_str:
        return None, _error_payload("path_denied", "AGY_MEDIA_CACHE_DIR is not configured.")

    cache_root = Path(raw_cache_str).resolve()
    raw_ref = image_ref.strip()
    stripped_ref = _strip_media_cache_prefix(raw_ref)

    if _is_explicitly_unsafe_local_ref(raw_ref, stripped_ref):
        return None, _error_payload(
            "path_denied",
            "Local image_ref must be a relative path inside AGY_MEDIA_CACHE_DIR.",
        )

    rel_parts = [
        part for part in stripped_ref.replace("\\", "/").split("/") if part and part != "."
    ]
    if not rel_parts:
        return None, _error_payload(
            "path_denied",
            "Local image_ref must point to a file inside AGY_MEDIA_CACHE_DIR.",
        )

    try:
        candidate = (cache_root.joinpath(*rel_parts)).resolve()
    except (OSError, ValueError):
        return None, _error_payload(
            "path_denied",
            "Invalid local image_ref path.",
        )
    if not candidate.is_relative_to(cache_root) or candidate == cache_root:
        return None, _error_payload(
            "path_denied",
            "Resolved image path escapes AGY_MEDIA_CACHE_DIR.",
        )

    if not candidate.exists() or not candidate.is_file():
        return None, _error_payload(
            "file_not_found",
            f"Image file not found in media cache: {stripped_ref}",
        )
    return candidate, None


def _fits_serpapi_upload(image_bytes: bytes, max_upload_bytes: int) -> bool:
    if not image_bytes or len(image_bytes) > max_upload_bytes:
        return False
    return image_bytes.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")) or (
        len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP"
    )


def _compress_to_jpeg(
    image_bytes: bytes,
    max_upload_bytes: int,
) -> tuple[bytes | None, str | None]:
    """Decode any Pillow-supported image (first frame, EXIF-oriented) to <= limit JPEG."""
    if not image_bytes:
        return None, "unsupported_image_format"

    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            if getattr(opened, "n_frames", 1) > 1:
                opened.seek(0)
            frame = ImageOps.exif_transpose(opened)
            rgba = frame.convert("RGBA")
            rgb_source = Image.new("RGB", rgba.size, (255, 255, 255))
            rgb_source.paste(rgba, mask=rgba.getchannel("A"))
    except Image.DecompressionBombError:
        return None, "image_too_large"
    except (UnidentifiedImageError, OSError, ValueError):
        return None, "unsupported_image_format"

    side = min(max(rgb_source.size), 2048)
    while True:
        candidate = rgb_source.copy()
        candidate.thumbnail((side, side), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        candidate.save(out, format="JPEG", quality=85, optimize=True)
        size = out.tell()
        if size <= max_upload_bytes:
            return out.getvalue(), None
        if side <= 256:
            return None, "image_too_large"
        side = max(256, int(side * min(0.9, (max_upload_bytes / size) ** 0.5 * 0.95)))


def _prepare_upload_bytes(
    raw_bytes: bytes,
    max_upload_bytes: int,
) -> tuple[bytes | None, dict[str, Any] | None]:
    if _fits_serpapi_upload(raw_bytes, max_upload_bytes):
        return raw_bytes, None

    compressed, err_code = _compress_to_jpeg(raw_bytes, max_upload_bytes)
    if compressed is not None:
        return compressed, None

    if err_code == "image_too_large":
        return None, _error_payload(
            "image_too_large",
            f"Compressed JPEG still exceeds SerpAPI {max_upload_bytes} byte limit.",
        )
    return None, _error_payload(
        "unsupported_image_format",
        "Image format cannot be decoded into a supported raster image (e.g. SVG or corrupt data).",
    )


def _is_quota_error(status: int, payload: dict[str, Any]) -> bool:
    if status in (401, 403, 429):
        return True
    err_msg = str(payload.get("error") or "").lower()
    return any(
        marker in err_msg
        for marker in ("api key", "exceeded", "quota", "rate limit", "credits", "run out")
    )


def _format_results(
    payload: dict[str, Any],
    *,
    search_type: str,
    language: str,
    max_results: int,
) -> dict[str, Any]:
    result_key = "visual_matches" if search_type in {"all", "products"} else search_type
    raw_matches = payload.get(result_key, [])
    items: list[dict[str, Any]] = []
    if isinstance(raw_matches, list):
        for match in raw_matches:
            if len(items) >= max_results:
                break
            if not isinstance(match, dict):
                continue
            title = str(match.get("title") or "").strip()
            link = str(match.get("link") or "").strip()
            if not title or not link:
                continue
            entry: dict[str, Any] = {
                "title": title,
                "link": link,
                "source": str(match.get("source") or "").strip(),
                "thumbnail": str(match.get("thumbnail") or "").strip(),
            }
            if "price" in match and match["price"] is not None:
                entry["price"] = match["price"]
            items.append(entry)

    return {
        "ok": True,
        "search_type": search_type,
        "language": language,
        "total_results": len(items),
        "results": items,
    }


async def run_google_lens_search(
    image_ref: str,
    *,
    search_type: str = "all",
    language: str = "zh-cn",
    max_results: int = 5,
    cache_dir: Path | str | None = None,
    api_keys: Sequence[str] | str | None = None,
    transport: SerpApiTransport | None = None,
    max_upload_bytes: int = SERPAPI_MAX_UPLOAD_BYTES,
) -> dict[str, Any]:
    """Execute validated, size-compliant SerpAPI Google Lens search."""
    cleaned_ref = str(image_ref or "").strip()
    if not cleaned_ref:
        return _error_payload("path_denied", "image_ref must not be empty.")

    normalized_type = str(search_type or "").strip().lower()
    if normalized_type not in VALID_SEARCH_TYPES:
        normalized_type = "all"
    normalized_lang = str(language or "").strip().lower() or "zh-cn"
    clamped_max = max(1, min(int(max_results), 20))

    upload_bytes: bytes | None = None
    image_url: str | None = None

    if _is_http_url(cleaned_ref):
        image_url = cleaned_ref
    else:
        target_path, path_err = _resolve_local_cache_file(cleaned_ref, cache_dir)
        if path_err is not None or target_path is None:
            return path_err or _error_payload("path_denied", "Invalid local image path.")
        try:
            raw_bytes = await asyncio.to_thread(target_path.read_bytes)
        except OSError as exc:
            return _error_payload("file_not_found", f"Failed to read cached image: {exc}")

        upload_bytes, prep_err = await asyncio.to_thread(
            _prepare_upload_bytes, raw_bytes, max_upload_bytes
        )
        if prep_err is not None or upload_bytes is None:
            return prep_err or _error_payload(
                "unsupported_image_format", "Failed to prepare image bytes."
            )

    keys = _parse_api_keys(api_keys)
    if not keys:
        return _error_payload(
            "missing_api_key",
            "SERPAPI_API_KEYS environment variable is not set or empty.",
        )

    active_transport = transport if transport is not None else AiohttpSerpApiTransport()

    for key in keys:
        try:
            if upload_bytes is not None:
                up_status, up_payload = await active_transport.upload_image(key, upload_bytes)
                if _is_quota_error(up_status, up_payload):
                    logger.warning("SerpAPI upload key exhausted/rejected (...%s)", key[-4:])
                    continue
                image_id = up_payload.get("image_id") if up_status == 200 else None
                if not isinstance(image_id, str) or not image_id:
                    raw_err = str(up_payload.get("error") or f"HTTP {up_status}")
                    return _error_payload(
                        "upstream_error",
                        f"SerpAPI image upload failed: {_redact_secrets(raw_err, keys)}",
                    )
                image_param = {"image_id": image_id}
            else:
                image_param = {"url": image_url or ""}

            params = {
                "api_key": key,
                "engine": "google_lens",
                **image_param,
                "type": normalized_type,
                "hl": normalized_lang,
                "auto_crop": "false",
                "no_cache": "false",
            }
            search_status, search_payload = await active_transport.search_lens(params)
        except Exception as exc:
            safe_err = _redact_secrets(f"{type(exc).__name__}: {exc}", keys)
            logger.error("SerpAPI request failed: %s", safe_err)
            return _error_payload("upstream_error", f"SerpAPI request failed: {safe_err}")

        if _is_quota_error(search_status, search_payload):
            logger.warning("SerpAPI search key exhausted/rejected (...%s)", key[-4:])
            continue

        err_msg = str(search_payload.get("error") or "")
        if "hasn't returned any results" in err_msg.lower():
            return _format_results(
                {},
                search_type=normalized_type,
                language=normalized_lang,
                max_results=clamped_max,
            )

        if search_status != 200 or err_msg:
            safe_err = _redact_secrets(err_msg or f"HTTP {search_status}", keys)
            return _error_payload("upstream_error", f"SerpAPI Google Lens error: {safe_err}")

        return _format_results(
            search_payload,
            search_type=normalized_type,
            language=normalized_lang,
            max_results=clamped_max,
        )

    return _error_payload(
        "quota_exhausted",
        "All configured SerpAPI API keys have exhausted quota or been rejected.",
    )


async def search_image_by_lens(
    image_ref: str,
    search_type: str = "all",
    language: str = "zh-cn",
    max_results: int = 5,
) -> str:
    """Search image origin/matches via Google Lens (local .media_cache path or http(s) URL)."""
    try:
        result = await run_google_lens_search(
            image_ref,
            search_type=search_type,
            language=language,
            max_results=max_results,
        )
    except Exception as exc:
        keys = _parse_api_keys(None)
        safe_err = _redact_secrets(f"{type(exc).__name__}: {exc}", keys)
        result = _error_payload("upstream_error", f"Unhandled google_lens error: {safe_err}")
    return json.dumps(result, ensure_ascii=False)


def build_mcp_server() -> _MCPServer:
    """Construct the stdio MCP server instance exposing search_image_by_lens."""
    server = _MCPServer("google_lens")
    server.tool()(search_image_by_lens)
    return server


def main() -> None:
    """Run the Google Lens MCP server over stdio."""
    server = build_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
