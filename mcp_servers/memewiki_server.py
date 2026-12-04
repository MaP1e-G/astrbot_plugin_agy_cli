"""Local stdio MCP server providing short-lived SQLite MemeWiki lookup and public API fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import urllib.parse
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiohttp

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - exercised in AstrBot Python 3.12 (mcp 1.x)
    from mcp.server.fastmcp import FastMCP as _MCPServer

MEMEWIKI_API_BASE = "https://cnmeme.wiki/api/v1/public/memes"
DEFAULT_API_TIMEOUT_SECONDS = 3.0
SQLITE_TIMEOUT_SECONDS = 2.0
MEMEWIKI_USER_AGENT = "astrbot-plugin-agy-cli-memewiki/1.0"

MemeApiFetcher = Callable[[str, int, float], Awaitable[tuple[int, dict[str, Any]]]]

logger = logging.getLogger("astrbot_plugin_agy_cli.mcp.memewiki")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)


def _escape_like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _parse_tags(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if not isinstance(raw, str):
        return []
    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return [str(item).strip() for item in loaded if str(item).strip()]
        except ValueError:
            pass
    parts = text.replace(",", "、").split("、")
    return [part.strip() for part in parts if part.strip()]


def _format_meme_url(slug: str) -> str:
    cleaned = slug.strip()
    if not cleaned:
        return ""
    return f"https://cnmeme.wiki/词条/{urllib.parse.quote(cleaned, safe='')}"


def _row_to_entry(row: tuple[Any, ...]) -> dict[str, Any]:
    title, slug, tags, usage, origin, other, summary = row
    slug_str = str(slug or "").strip()
    usage_str = str(usage or "").strip()
    origin_str = str(origin or "").strip()
    summary_str = str(summary or "").strip()
    other_str = str(other or "").strip()
    if not usage_str and not origin_str and not other_str:
        other_str = summary_str
    return {
        "title": str(title or "").strip(),
        "slug": slug_str,
        "tags": _parse_tags(tags),
        "usage": usage_str,
        "origin": origin_str,
        "other": other_str,
        "summary": summary_str,
        "url": _format_meme_url(slug_str),
    }


def _api_item_to_entry(item: dict[str, Any]) -> dict[str, Any]:
    title = str(item.get("title") or "").strip()
    slug = str(item.get("slug") or "").strip()
    usage = str(item.get("usage") or "").strip()
    origin = str(item.get("origin") or "").strip()
    other = str(item.get("other") or "").strip()
    summary = str(item.get("summary") or item.get("excerpt") or "").strip()
    if not usage and not origin and not other:
        other = str(item.get("content") or summary).strip()
    return {
        "title": title,
        "slug": slug,
        "tags": _parse_tags(item.get("tags")),
        "usage": usage,
        "origin": origin,
        "other": other,
        "summary": summary,
        "url": str(item.get("url") or "").strip() or _format_meme_url(slug),
    }


def _query_local_sqlite_sync(
    term: str,
    db_path: Path | str | None,
    limit: int,
) -> list[dict[str, Any]] | None:
    """Open short-lived read-only SQLite URI connection and close immediately in finally."""
    raw_path = db_path if db_path is not None else os.environ.get("MEMEWIKI_DB_PATH", "")
    raw_str = str(raw_path).strip()
    if not raw_str:
        return None

    target = Path(raw_str)
    if not target.is_file():
        return None

    uri = f"{target.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
        results: list[dict[str, Any]] = []
        seen_titles: set[str] = set()

        def _append_rows(rows: list[tuple[Any, ...]]) -> None:
            for row in rows:
                if len(results) >= limit:
                    break
                entry = _row_to_entry(row)
                title_key = entry["title"]
                if title_key and title_key not in seen_titles:
                    seen_titles.add(title_key)
                    results.append(entry)

        # 1. Exact title match first
        exact_rows = conn.execute(
            "SELECT title, slug, tags, usage, origin, other, summary FROM memes WHERE title = ?",
            (term,),
        ).fetchall()
        _append_rows(exact_rows)

        # 2. Title contains query OR complete title appears inside query sentence
        if len(results) < limit:
            like_pattern = _escape_like(term)
            title_rows = conn.execute(
                "SELECT title, slug, tags, usage, origin, other, summary "
                "FROM memes "
                "WHERE title LIKE ? ESCAPE '\\' "
                "   OR (length(title) >= 2 AND instr(?, title) > 0) "
                "ORDER BY CASE WHEN instr(?, title) > 0 THEN 0 ELSE 1 END, "
                "         length(title) DESC "
                "LIMIT ?",
                (like_pattern, term, term, limit * 2),
            ).fetchall()
            _append_rows(title_rows)

        # 3. Tags or summary fallback match
        if len(results) < limit:
            like_pattern = _escape_like(term)
            meta_rows = conn.execute(
                "SELECT title, slug, tags, usage, origin, other, summary "
                "FROM memes "
                "WHERE tags LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' "
                "LIMIT ?",
                (like_pattern, like_pattern, limit * 2),
            ).fetchall()
            _append_rows(meta_rows)

        return results or None
    except sqlite3.Error as exc:
        logger.warning("Short-lived read-only SQLite query failed: %s", exc)
        return None
    finally:
        if conn is not None:
            conn.close()


async def _default_api_fetcher(
    term: str,
    limit: int,
    timeout_seconds: float,
) -> tuple[int, dict[str, Any]]:
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    headers = {"User-Agent": MEMEWIKI_USER_AGENT}
    params = {"q": term, "limit": str(limit)}
    async with (
        aiohttp.ClientSession(timeout=timeout, headers=headers, trust_env=True) as session,
        session.get(MEMEWIKI_API_BASE, params=params) as resp,
    ):
        text = await resp.text()
        try:
            payload = json.loads(text)
        except ValueError:
            payload = {"error": text[:300] if text else f"HTTP {resp.status}"}
        if not isinstance(payload, dict):
            payload = {"error": f"HTTP {resp.status}"}
        return resp.status, payload


async def run_meme_query(
    term: str,
    *,
    limit: int = 5,
    db_path: Path | str | None = None,
    api_fetcher: MemeApiFetcher | None = None,
    timeout_seconds: float = DEFAULT_API_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Query MemeWiki using local short-lived read-only SQLite first, then cnmeme.wiki API."""
    cleaned_term = str(term or "").strip()
    if not cleaned_term:
        return {
            "ok": True,
            "term": "",
            "source": "none",
            "total_results": 0,
            "results": [],
        }

    clamped_limit = max(1, min(int(limit), 20))

    local_hits = await asyncio.to_thread(
        _query_local_sqlite_sync, cleaned_term, db_path, clamped_limit
    )
    if local_hits:
        return {
            "ok": True,
            "term": cleaned_term,
            "source": "local_sqlite",
            "total_results": len(local_hits),
            "results": local_hits,
        }

    fetcher = api_fetcher if api_fetcher is not None else _default_api_fetcher
    try:
        status, payload = await fetcher(cleaned_term, clamped_limit, float(timeout_seconds))
    except TimeoutError:
        return {
            "ok": False,
            "error_code": "timeout",
            "message": f"cnmeme.wiki API request timed out after {timeout_seconds:.1f}s.",
            "term": cleaned_term,
            "results": [],
        }
    except Exception as exc:
        return {
            "ok": False,
            "error_code": "upstream_error",
            "message": f"cnmeme.wiki API request failed: {type(exc).__name__}: {exc}",
            "term": cleaned_term,
            "results": [],
        }

    if status != 200:
        detail = str(payload.get("error") or f"HTTP {status}")
        return {
            "ok": False,
            "error_code": "upstream_error",
            "message": f"cnmeme.wiki API returned HTTP {status}: {detail}",
            "term": cleaned_term,
            "results": [],
        }

    raw_items = payload.get("items") or []
    entries: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for raw_item in raw_items:
            if len(entries) >= clamped_limit:
                break
            if not isinstance(raw_item, dict):
                continue
            entry = _api_item_to_entry(raw_item)
            if entry["title"]:
                entries.append(entry)

    return {
        "ok": True,
        "term": cleaned_term,
        "source": "cnmeme_api",
        "total_results": len(entries),
        "results": entries,
    }


async def query_meme(term: str, limit: int = 5) -> str:
    """Query Chinese internet meme definitions from local MemeWiki SQLite or cnmeme.wiki."""
    try:
        result = await run_meme_query(term, limit=limit)
    except Exception as exc:
        result = {
            "ok": False,
            "error_code": "upstream_error",
            "message": f"Unhandled memewiki error: {type(exc).__name__}: {exc}",
            "term": str(term or ""),
            "results": [],
        }
    return json.dumps(result, ensure_ascii=False)


def build_mcp_server() -> _MCPServer:
    """Construct the stdio MCP server instance exposing query_meme."""
    server = _MCPServer("memewiki")
    server.tool()(query_meme)
    return server


def main() -> None:
    """Run the MemeWiki MCP server over stdio."""
    server = build_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
