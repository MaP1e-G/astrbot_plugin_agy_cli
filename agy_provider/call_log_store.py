"""SQLite WAL-backed call log storage and retention manager."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SECONDS_PER_DAY = 86400.0
_MAX_STRUCTURED_JSON_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap for JSON blobs

_CREATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS call_logs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    created_at_iso TEXT NOT NULL,
    provider_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    cli_model TEXT NOT NULL DEFAULT '',
    cli_effort TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    agy_conversation_id TEXT NOT NULL DEFAULT '',
    pid INTEGER NOT NULL DEFAULT 0,
    is_stream INTEGER NOT NULL DEFAULT 0,
    is_stateless INTEGER NOT NULL DEFAULT 0,
    warm_hit INTEGER NOT NULL DEFAULT 0,
    cold_reason TEXT NOT NULL DEFAULT '',
    num_turns INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'success',
    error_kind TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    ttft_ms INTEGER,
    empty_retry_used INTEGER NOT NULL DEFAULT 0,
    effort_retried INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    context_message_count INTEGER NOT NULL DEFAULT 0,
    sent_message_count INTEGER NOT NULL DEFAULT 0,
    image_count INTEGER NOT NULL DEFAULT 0,
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    response_chars INTEGER NOT NULL DEFAULT 0,
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    tool_error_count INTEGER NOT NULL DEFAULT 0,
    prompt_preview TEXT NOT NULL DEFAULT '',
    response_preview TEXT NOT NULL DEFAULT '',
    stdin_prompt TEXT,
    final_response TEXT,
    progress_segments_json TEXT,
    thinking_text TEXT,
    tool_events_json TEXT,
    stderr_lines_json TEXT,
    raw_contexts_json TEXT,
    recorded_flags_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_call_logs_created_at ON call_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_call_logs_status ON call_logs(status);
CREATE INDEX IF NOT EXISTS idx_call_logs_model ON call_logs(model);
CREATE INDEX IF NOT EXISTS idx_call_logs_provider ON call_logs(provider_id);
CREATE INDEX IF NOT EXISTS idx_call_logs_session ON call_logs(session_id);

CREATE TABLE IF NOT EXISTS session_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    provider_id TEXT NOT NULL,
    session_ref TEXT NOT NULL,
    session_tail TEXT NOT NULL,
    generation TEXT NOT NULL,
    pool_epoch_ref TEXT NOT NULL,
    session_order INTEGER NOT NULL,
    kind TEXT NOT NULL,
    pid INTEGER,
    turns INTEGER,
    idle_seconds REAL,
    reason TEXT,
    warm_reason TEXT,
    standby TEXT,
    initial_use INTEGER NOT NULL,
    call_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_session ON session_events(session_ref, seq DESC);
CREATE INDEX IF NOT EXISTS idx_events_provider ON session_events(provider_id, seq DESC);
CREATE INDEX IF NOT EXISTS idx_events_call ON session_events(call_id);
CREATE INDEX IF NOT EXISTS idx_events_created ON session_events(created_at);
"""

# Intentionally excludes all heavy text/blob columns:
# stdin_prompt, final_response, progress_segments_json, thinking_text,
# tool_events_json, stderr_lines_json, raw_contexts_json.
_LIST_COLUMNS: tuple[str, ...] = (
    "seq",
    "id",
    "created_at",
    "created_at_iso",
    "provider_id",
    "model",
    "cli_model",
    "cli_effort",
    "session_id",
    "conversation_id",
    "agy_conversation_id",
    "pid",
    "is_stream",
    "is_stateless",
    "warm_hit",
    "cold_reason",
    "num_turns",
    "status",
    "error_kind",
    "error_message",
    "latency_ms",
    "ttft_ms",
    "empty_retry_used",
    "effort_retried",
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "total_tokens",
    "context_message_count",
    "sent_message_count",
    "image_count",
    "prompt_chars",
    "response_chars",
    "tool_call_count",
    "tool_error_count",
    "prompt_preview",
    "response_preview",
    "recorded_flags_json",
)

_DETAIL_COLUMNS: tuple[str, ...] = (
    *_LIST_COLUMNS[:-1],
    "stdin_prompt",
    "final_response",
    "progress_segments_json",
    "thinking_text",
    "tool_events_json",
    "stderr_lines_json",
    "raw_contexts_json",
    "recorded_flags_json",
)

_SEARCH_COLUMNS: tuple[str, ...] = (
    "id",
    "model",
    "provider_id",
    "session_id",
    "conversation_id",
    "agy_conversation_id",
    "prompt_preview",
    "response_preview",
    "error_message",
)

_WINDOW_SECONDS: dict[str, float] = {
    "24h": 24 * 3600.0,
    "7d": 7 * 24 * 3600.0,
}


def _sanitize_utf8(text: str) -> str:
    """Replace lone UTF-16 surrogates so SQLite/JSON encoding never fails."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", errors="replace")
    return str(obj)


def safe_json_dumps(
    value: Any,
    *,
    max_bytes: int | None = _MAX_STRUCTURED_JSON_BYTES,
) -> str | None:
    """Serialize *value* into valid UTF-8 JSON, keeping oversized payloads valid JSON."""
    if value is None:
        return None
    encoded = _sanitize_utf8(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=_json_default)
    )
    raw_bytes = encoded.encode("utf-8")
    if max_bytes is None or len(raw_bytes) <= max_bytes:
        return encoded

    if isinstance(value, (list, tuple)):
        kept_chunks: list[str] = []
        current_bytes = 2  # Account for opening "[" and closing "]"
        for item in value:
            elem_json = _sanitize_utf8(
                json.dumps(
                    item,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=_json_default,
                )
            )
            elem_bytes = len(elem_json.encode("utf-8"))
            sep_bytes = 1 if kept_chunks else 0
            if current_bytes + sep_bytes + elem_bytes > max_bytes:
                break
            kept_chunks.append(elem_json)
            current_bytes += sep_bytes + elem_bytes
        return "[" + ",".join(kept_chunks) + "]"

    if isinstance(value, Mapping):
        summary: dict[str, Any] = {
            "truncated": True,
            "original_bytes": len(raw_bytes),
        }
        sys_prompt = value.get("system_prompt")
        if isinstance(sys_prompt, str):
            summary["system_prompt"] = _sanitize_utf8(sys_prompt[:4096])
        messages = value.get("messages")
        if isinstance(messages, (list, tuple)):
            summary["message_count"] = len(messages)
        return _sanitize_utf8(
            json.dumps(summary, ensure_ascii=False, separators=(",", ":"), default=_json_default)
        )

    return _sanitize_utf8(
        json.dumps(
            {"truncated": True, "original_bytes": len(raw_bytes)},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )


def safe_json_loads(raw: str | None, *, default: Any = None) -> Any:
    """Deserialize JSON text safely, returning *default* for None or malformed payloads."""
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _coerce_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True
        if norm in {"false", "0", "no", "off"}:
            return False
    return default


def _coerce_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return _sanitize_utf8(str(value))


def _coerce_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    return _sanitize_utf8(str(value))


def _coerce_str_tuple(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes)):
        return (
            _sanitize_utf8(value if isinstance(value, str) else value.decode("utf-8", "replace")),
        )
    if isinstance(value, Iterable):
        return tuple(_sanitize_utf8(str(item)) for item in value)
    return None


def _coerce_tool_events(value: Any) -> tuple[dict[str, Any], ...] | None:
    if value is None:
        return None
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping)):
        return tuple(dict(item) for item in value if isinstance(item, Mapping))
    return None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True, slots=True)
class SessionEvent:
    """One observed warm-pool transition. Never include raw keys or request content."""

    created_at: float
    provider_id: str
    session_ref: str
    session_tail: str
    generation: str
    pool_epoch_ref: str
    session_order: int
    kind: str
    pid: int | None = None
    turns: int | None = None
    idle_seconds: float | None = None
    reason: str | None = None
    warm_reason: str | None = None
    standby: str | None = None
    initial_use: bool = True
    call_id: str | None = None


@dataclass(frozen=True, slots=True)
class CallLogRecord:
    """Immutable telemetry record for one provider request, including admission refusals."""

    id: str
    created_at: float
    created_at_iso: str
    provider_id: str = ""
    model: str = ""
    cli_model: str = ""
    cli_effort: str = ""
    session_id: str = ""
    conversation_id: str = ""
    agy_conversation_id: str = ""
    pid: int = 0
    is_stream: bool = False
    is_stateless: bool = False
    warm_hit: bool = False
    cold_reason: str = ""
    num_turns: int = 0
    status: str = "success"  # "success" | "error" | "timeout" | "aborted" | "blocked"
    error_kind: str = ""
    error_message: str = ""
    latency_ms: int = 0
    ttft_ms: int | None = None
    empty_retry_used: int = 0
    effort_retried: bool = False
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    context_message_count: int = 0
    sent_message_count: int = 0
    image_count: int = 0
    prompt_chars: int = 0
    response_chars: int = 0
    tool_call_count: int = 0
    tool_error_count: int = 0
    prompt_preview: str = ""
    response_preview: str = ""
    stdin_prompt: str | None = None
    final_response: str | None = None
    progress_segments: tuple[str, ...] | None = None
    thinking_text: str | None = None
    tool_events: tuple[dict[str, Any], ...] | None = None
    stderr_lines: tuple[str, ...] | None = None
    raw_contexts: dict[str, Any] | None = None
    recorded_flags: dict[str, bool] = field(default_factory=dict)
    capabilities: dict[str, Any] | None = None
    diagnostics: dict[str, Any] | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> CallLogRecord:
        """Construct a CallLogRecord from a telemetry mapping with safe defaults."""
        raw_created_at = data.get("created_at")
        created_at = (
            _coerce_float(raw_created_at, time.time())
            if raw_created_at is not None
            else time.time()
        )
        raw_iso = data.get("created_at_iso")
        created_at_iso = (
            _coerce_str(raw_iso)
            if raw_iso
            else datetime.fromtimestamp(created_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        raw_id = data.get("id")
        record_id = _coerce_str(raw_id) if raw_id else uuid.uuid4().hex
        raw_status = _coerce_str(data.get("status"), "success") or "success"
        raw_contexts_val = data.get("raw_contexts")
        raw_contexts = dict(raw_contexts_val) if isinstance(raw_contexts_val, Mapping) else None
        raw_flags_val = data.get("recorded_flags")
        recorded_flags = (
            {str(k): bool(v) for k, v in raw_flags_val.items()}
            if isinstance(raw_flags_val, Mapping)
            else {}
        )

        return cls(
            id=record_id,
            created_at=created_at,
            created_at_iso=created_at_iso,
            provider_id=_coerce_str(data.get("provider_id")),
            model=_coerce_str(data.get("model")),
            cli_model=_coerce_str(data.get("cli_model")),
            cli_effort=_coerce_str(data.get("cli_effort")),
            session_id=_coerce_str(data.get("session_id")),
            conversation_id=_coerce_str(data.get("conversation_id")),
            agy_conversation_id=_coerce_str(data.get("agy_conversation_id")),
            pid=_coerce_int(data.get("pid")),
            is_stream=_coerce_bool(data.get("is_stream")),
            is_stateless=_coerce_bool(data.get("is_stateless")),
            warm_hit=_coerce_bool(data.get("warm_hit")),
            cold_reason=_coerce_str(data.get("cold_reason")),
            num_turns=_coerce_int(data.get("num_turns")),
            status=raw_status,
            error_kind=_coerce_str(data.get("error_kind")),
            error_message=_coerce_str(data.get("error_message")),
            latency_ms=_coerce_int(data.get("latency_ms")),
            ttft_ms=_coerce_optional_int(data.get("ttft_ms")),
            empty_retry_used=_coerce_int(data.get("empty_retry_used")),
            effort_retried=_coerce_bool(data.get("effort_retried")),
            input_tokens=_coerce_int(data.get("input_tokens")),
            cached_tokens=_coerce_int(data.get("cached_tokens")),
            output_tokens=_coerce_int(data.get("output_tokens")),
            total_tokens=_coerce_int(data.get("total_tokens")),
            context_message_count=_coerce_int(data.get("context_message_count")),
            sent_message_count=_coerce_int(data.get("sent_message_count")),
            image_count=_coerce_int(data.get("image_count")),
            prompt_chars=_coerce_int(data.get("prompt_chars")),
            response_chars=_coerce_int(data.get("response_chars")),
            tool_call_count=_coerce_int(data.get("tool_call_count")),
            tool_error_count=_coerce_int(data.get("tool_error_count")),
            prompt_preview=_coerce_str(data.get("prompt_preview")),
            response_preview=_coerce_str(data.get("response_preview")),
            stdin_prompt=_coerce_optional_str(data.get("stdin_prompt")),
            final_response=_coerce_optional_str(data.get("final_response")),
            progress_segments=_coerce_str_tuple(data.get("progress_segments")),
            thinking_text=_coerce_optional_str(data.get("thinking_text")),
            tool_events=_coerce_tool_events(data.get("tool_events")),
            stderr_lines=_coerce_str_tuple(data.get("stderr_lines")),
            raw_contexts=raw_contexts,
            recorded_flags=recorded_flags,
            diagnostics=data.get("diagnostics")
            if isinstance(data.get("diagnostics"), dict)
            else None,
            capabilities=data.get("capabilities")
            if isinstance(data.get("capabilities"), dict)
            else None,
        )


def _row_to_summary_dict(row: sqlite3.Row, *, detail: bool = False) -> dict[str, Any]:
    flags = safe_json_loads(row["recorded_flags_json"], default={})
    capabilities = flags.pop("_capabilities", None) if isinstance(flags, dict) else None
    diagnostics = flags.pop("_diagnostics", None) if isinstance(flags, dict) else None
    result = {
        "seq": int(row["seq"]),
        "id": row["id"],
        "created_at": float(row["created_at"]),
        "created_at_iso": row["created_at_iso"],
        "provider_id": row["provider_id"],
        "model": row["model"],
        "cli_model": row["cli_model"],
        "cli_effort": row["cli_effort"],
        "session_id": row["session_id"],
        "conversation_id": row["conversation_id"],
        "agy_conversation_id": row["agy_conversation_id"],
        "pid": int(row["pid"]),
        "is_stream": bool(row["is_stream"]),
        "is_stateless": bool(row["is_stateless"]),
        "warm_hit": bool(row["warm_hit"]),
        "cold_reason": row["cold_reason"],
        "num_turns": int(row["num_turns"]),
        "status": row["status"],
        "error_kind": row["error_kind"],
        "error_message": row["error_message"],
        "latency_ms": int(row["latency_ms"]),
        "ttft_ms": int(row["ttft_ms"]) if row["ttft_ms"] is not None else None,
        "empty_retry_used": int(row["empty_retry_used"]),
        "effort_retried": bool(row["effort_retried"]),
        "input_tokens": int(row["input_tokens"]),
        "cached_tokens": int(row["cached_tokens"]),
        "output_tokens": int(row["output_tokens"]),
        "total_tokens": int(row["total_tokens"]),
        "context_message_count": int(row["context_message_count"]),
        "sent_message_count": int(row["sent_message_count"]),
        "image_count": int(row["image_count"]),
        "prompt_chars": int(row["prompt_chars"]),
        "response_chars": int(row["response_chars"]),
        "tool_call_count": int(row["tool_call_count"]),
        "tool_error_count": int(row["tool_error_count"]),
        "prompt_preview": row["prompt_preview"],
        "response_preview": row["response_preview"],
        "recorded_flags": flags if isinstance(flags, dict) else {},
    }
    if isinstance(diagnostics, dict):
        summary = diagnostics.get("summary")
        if isinstance(summary, dict):
            part, parts = summary.get("part"), summary.get("parts")
            result["summary_step"] = (
                f"{part}/{parts}"
                if type(part) is int and type(parts) is int and 1 <= part <= parts <= 2
                else ""
            )
        if diagnostics.get("caption_source") in ("group", "request", "quote"):
            result["caption_source"] = diagnostics["caption_source"]
        checkpoints = diagnostics.get("checkpoints")
        if isinstance(checkpoints, list) and checkpoints:
            result["checkpoint_count"] = len(checkpoints)
        writes = diagnostics.get("prompt_writes")
        if isinstance(writes, list) and any(
            isinstance(w, dict) and w.get("action") == "warn" for w in writes
        ):
            result["prompt_warning"] = True
    if detail:
        result["capabilities"] = capabilities if isinstance(capabilities, dict) else None
        result["diagnostics"] = diagnostics if isinstance(diagnostics, dict) else None
    return result


def _row_to_detail_dict(row: sqlite3.Row) -> dict[str, Any]:
    detail = _row_to_summary_dict(row, detail=True)
    detail["stdin_prompt"] = row["stdin_prompt"]
    detail["final_response"] = row["final_response"]
    detail["progress_segments"] = safe_json_loads(row["progress_segments_json"], default=None)
    detail["thinking_text"] = row["thinking_text"]
    detail["tool_events"] = safe_json_loads(row["tool_events_json"], default=None)
    detail["stderr_lines"] = safe_json_loads(row["stderr_lines_json"], default=None)
    detail["raw_contexts"] = safe_json_loads(row["raw_contexts_json"], default=None)
    return detail


class CallLogStore:
    """Thread-safe SQLite WAL store for agy CLI call telemetry."""

    def __init__(
        self,
        db_path: Path,
        *,
        max_records: int = 2000,
        retention_days: int = 14,
        prune_every: int = 20,
    ) -> None:
        self._db_path = Path(db_path)
        self._lock = threading.RLock()
        self._max_records = max(1, int(max_records))
        self._retention_days = max(0, int(retention_days))
        self._prune_every = max(1, int(prune_every))
        self._writes_since_prune = 0
        self._closed = False

        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=3.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=3000")
            conn.executescript(_CREATE_SCHEMA_SQL)
            conn.commit()
        except Exception:
            conn.close()
            raise
        self._conn: sqlite3.Connection | None = conn

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def _require_conn(self) -> sqlite3.Connection:
        if self._closed or self._conn is None:
            raise RuntimeError("CallLogStore is closed")
        return self._conn

    def update_retention(self, *, max_records: int, retention_days: int) -> None:
        """Update retention limits for subsequent prune cycles."""
        with self._lock:
            self._require_conn()
            self._max_records = max(1, int(max_records))
            self._retention_days = max(0, int(retention_days))

    def append_session_event(self, event: SessionEvent) -> int:
        """A retirement can be persisted even if there are no more calls."""
        with self._lock, self._require_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO session_events (
                    created_at, provider_id, session_ref, session_tail, generation,
                    pool_epoch_ref, session_order, kind, pid, turns, idle_seconds,
                    reason, warm_reason, standby, initial_use, call_id
                ) VALUES (
                    :created_at, :provider_id, :session_ref, :session_tail, :generation,
                    :pool_epoch_ref, :session_order, :kind, :pid, :turns, :idle_seconds,
                    :reason, :warm_reason, :standby, :initial_use, :call_id
                )
                """,
                asdict(event),
            )
            self._after_write(conn)
            return int(cur.lastrowid or 0)

    def append(self, record: CallLogRecord | Mapping[str, Any]) -> int:
        """Insert a single call record and return its assigned autoincrement seq."""
        rec = record if isinstance(record, CallLogRecord) else CallLogRecord.from_mapping(record)

        stdin_prompt = _sanitize_utf8(rec.stdin_prompt) if rec.stdin_prompt is not None else None
        final_response = (
            _sanitize_utf8(rec.final_response) if rec.final_response is not None else None
        )
        thinking_text = _sanitize_utf8(rec.thinking_text) if rec.thinking_text is not None else None
        progress_json = safe_json_dumps(
            list(rec.progress_segments) if rec.progress_segments is not None else None
        )
        tool_events_json = safe_json_dumps(
            list(rec.tool_events) if rec.tool_events is not None else None
        )
        stderr_json = safe_json_dumps(
            list(rec.stderr_lines) if rec.stderr_lines is not None else None
        )
        raw_contexts_json = safe_json_dumps(rec.raw_contexts)
        # Keep the existing SQLite schema. Extract this private metadata key on read
        # so public recorded_flags stays boolean-only and list responses stay small.
        flags = dict(rec.recorded_flags)
        if rec.capabilities is not None:
            flags["_capabilities"] = rec.capabilities
        if rec.diagnostics is not None:
            flags["_diagnostics"] = rec.diagnostics
        recorded_flags_json = safe_json_dumps(flags, max_bytes=None) or "{}"

        params = (
            _sanitize_utf8(rec.id),
            float(rec.created_at),
            _sanitize_utf8(rec.created_at_iso),
            _sanitize_utf8(rec.provider_id),
            _sanitize_utf8(rec.model),
            _sanitize_utf8(rec.cli_model),
            _sanitize_utf8(rec.cli_effort),
            _sanitize_utf8(rec.session_id),
            _sanitize_utf8(rec.conversation_id),
            _sanitize_utf8(rec.agy_conversation_id),
            int(rec.pid),
            1 if rec.is_stream else 0,
            1 if rec.is_stateless else 0,
            1 if rec.warm_hit else 0,
            _sanitize_utf8(rec.cold_reason),
            int(rec.num_turns),
            _sanitize_utf8(rec.status),
            _sanitize_utf8(rec.error_kind),
            _sanitize_utf8(rec.error_message),
            int(rec.latency_ms),
            int(rec.ttft_ms) if rec.ttft_ms is not None else None,
            int(rec.empty_retry_used),
            1 if rec.effort_retried else 0,
            int(rec.input_tokens),
            int(rec.cached_tokens),
            int(rec.output_tokens),
            int(rec.total_tokens),
            int(rec.context_message_count),
            int(rec.sent_message_count),
            int(rec.image_count),
            int(rec.prompt_chars),
            int(rec.response_chars),
            int(rec.tool_call_count),
            int(rec.tool_error_count),
            _sanitize_utf8(rec.prompt_preview),
            _sanitize_utf8(rec.response_preview),
            stdin_prompt,
            final_response,
            progress_json,
            thinking_text,
            tool_events_json,
            stderr_json,
            raw_contexts_json,
            recorded_flags_json,
        )

        with self._lock:
            conn = self._require_conn()
            cur = conn.execute(
                """
                INSERT INTO call_logs (
                    id, created_at, created_at_iso, provider_id, model, cli_model, cli_effort,
                    session_id, conversation_id, agy_conversation_id, pid,
                    is_stream, is_stateless, warm_hit, cold_reason, num_turns,
                    status, error_kind, error_message, latency_ms, ttft_ms,
                    empty_retry_used, effort_retried,
                    input_tokens, cached_tokens, output_tokens, total_tokens,
                    context_message_count, sent_message_count, image_count,
                    prompt_chars, response_chars, tool_call_count, tool_error_count,
                    prompt_preview, response_preview,
                    stdin_prompt, final_response, progress_segments_json, thinking_text,
                    tool_events_json, stderr_lines_json, raw_contexts_json, recorded_flags_json
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                """,
                params,
            )
            seq = int(cur.lastrowid or 0)
            self._after_write(conn)
            conn.commit()
            return seq

    def _after_write(self, conn: sqlite3.Connection) -> None:
        self._writes_since_prune += 1
        if self._writes_since_prune >= self._prune_every:
            self._writes_since_prune = 0
            self._prune_locked(conn, now=None)

    def _prune_locked(self, conn: sqlite3.Connection, *, now: float | None) -> int:
        deleted = 0
        current_now = time.time() if now is None else float(now)
        if self._retention_days > 0:
            cutoff = current_now - (self._retention_days * _SECONDS_PER_DAY)
            conn.execute("DELETE FROM session_events WHERE created_at < ?", (cutoff,))
            cur = conn.execute("DELETE FROM call_logs WHERE created_at < ?", (cutoff,))
            if cur.rowcount and cur.rowcount > 0:
                deleted += cur.rowcount

        cur = conn.execute(
            """
            DELETE FROM call_logs
            WHERE seq NOT IN (
                SELECT seq FROM call_logs
                ORDER BY seq DESC
                LIMIT ?
            )
            """,
            (self._max_records,),
        )
        if cur.rowcount and cur.rowcount > 0:
            deleted += cur.rowcount
        conn.execute(
            """DELETE FROM session_events WHERE seq <= (
                SELECT seq FROM session_events ORDER BY seq DESC LIMIT 1 OFFSET ?
            )""",
            (2 * self._max_records,),
        )
        return deleted

    def prune(self, *, now: float | None = None) -> int:
        """Delete expired rows and excess rows beyond max_records, returning deleted count."""
        with self._lock:
            conn = self._require_conn()
            self._writes_since_prune = 0
            deleted = self._prune_locked(conn, now=now)
            conn.commit()
            return deleted

    def list_calls(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        provider_id: str | None = None,
        model: str | None = None,
        warm_hit: bool | None = None,
        prewarmed: bool = False,
        session_id: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        """Query lightweight call summaries with filters and pagination."""
        clamped_limit = max(1, int(limit))
        clamped_offset = max(0, int(offset))

        clauses: list[str] = []
        params: list[Any] = []

        if status:
            clauses.append("status = ?")
            params.append(status)
        if provider_id:
            clauses.append("provider_id = ?")
            params.append(provider_id)
        if model:
            clauses.append("model = ?")
            params.append(model)
        if prewarmed:
            clauses.append("status != 'blocked' AND cold_reason = 'prewarmed'")
        elif warm_hit is not None:
            clauses.append("status != 'blocked'")
            clauses.append("warm_hit = ?")
            params.append(1 if warm_hit else 0)
            if not warm_hit:
                clauses.append("cold_reason NOT IN ('prewarmed', 'debounced')")
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if q and q.strip():
            pattern = f"%{_escape_like(q.strip().lower())}%"
            like_parts = [f"LOWER({col}) LIKE ? ESCAPE '\\'" for col in _SEARCH_COLUMNS]
            params.extend([pattern] * len(_SEARCH_COLUMNS))
            if re.fullmatch("[0-9a-f]{12}", q.strip().lower()):
                # Search only the short reference, never arbitrary diagnostic fields.
                like_parts.append(
                    "CASE WHEN json_valid(recorded_flags_json) THEN "
                    "json_extract(recorded_flags_json, '$._diagnostics.event_ref') END = ?"
                )
                params.append(q.strip().lower())
            clauses.append(f"({' OR '.join(like_parts)})")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        select_cols = ", ".join(_LIST_COLUMNS)

        with self._lock:
            conn = self._require_conn()
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM call_logs {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row is not None else 0

            latest_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS latest_seq FROM call_logs"
            ).fetchone()
            latest_seq = int(latest_row["latest_seq"]) if latest_row is not None else 0

            rows = conn.execute(
                f"""
                SELECT {select_cols}
                FROM call_logs
                {where_sql}
                ORDER BY created_at DESC, seq DESC
                LIMIT ? OFFSET ?
                """,
                [*params, clamped_limit, clamped_offset],
            ).fetchall()

            model_rows = conn.execute(
                "SELECT DISTINCT model FROM call_logs WHERE model != '' ORDER BY model ASC"
            ).fetchall()
            provider_rows = conn.execute(
                "SELECT DISTINCT provider_id FROM call_logs "
                "WHERE provider_id != '' ORDER BY provider_id ASC"
            ).fetchall()

        return {
            "items": [_row_to_summary_dict(row) for row in rows],
            "total": total,
            "limit": clamped_limit,
            "offset": clamped_offset,
            "latest_seq": latest_seq,
            "filters": {
                "models": [row["model"] for row in model_rows],
                "providers": [row["provider_id"] for row in provider_rows],
            },
        }

    def list_sessions(
        self,
        *,
        provider_id: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Group only the retained events, including providers no longer installed."""
        limit = min(200, max(1, limit))
        offset = min(2**63 - 1, max(0, offset))
        clauses = []
        params = []
        if provider_id:
            clauses.append("provider_id = ?")
            params.append(provider_id)
        if q:
            pattern = f"%{_escape_like(q)}%"
            clauses.append("(session_ref LIKE ? ESCAPE '\\' OR session_tail LIKE ? ESCAPE '\\')")
            params.extend([pattern, pattern])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            conn = self._require_conn()
            total = conn.execute(
                f"SELECT COUNT(DISTINCT session_ref) FROM session_events{where}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""SELECT provider_id, session_ref, session_tail, seq, created_at, kind, reason
                    FROM session_events WHERE seq IN (
                        SELECT MAX(seq) FROM session_events{where} GROUP BY session_ref
                    ) ORDER BY seq DESC LIMIT ? OFFSET ?""",
                [*params, limit, offset],
            ).fetchall()
            providers = conn.execute(
                "SELECT DISTINCT provider_id FROM session_events ORDER BY provider_id"
            ).fetchall()
        items = [
            {
                "provider_id": row["provider_id"],
                "session_ref": row["session_ref"],
                "session_tail": row["session_tail"],
                "latest": {k: row[k] for k in ("seq", "created_at", "kind", "reason")},
            }
            for row in rows
        ]
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "filters": {"providers": [p[0] for p in providers]},
        }

    def session_events(
        self,
        session_ref: str,
        *,
        limit: int = 50,
        before_seq: int | None = None,
        at_seq: int | None = None,
    ) -> dict[str, Any] | None:
        limit = min(200, max(1, limit))
        cursor = ""
        params: list[Any] = [session_ref]
        if before_seq is not None:
            cursor = "AND e.seq < ?"
            params.append(before_seq)
        elif at_seq is not None:
            cursor = "AND e.seq <= ?"
            params.append(at_seq)
        with self._lock:
            conn = self._require_conn()
            session = conn.execute(
                """SELECT session_ref, provider_id, session_tail FROM session_events
                   WHERE session_ref = ? ORDER BY seq DESC LIMIT 1""",
                (session_ref,),
            ).fetchone()
            if session is None:
                return None
            rows = conn.execute(
                f"""SELECT e.seq, e.created_at, e.generation, e.pid, e.turns, e.idle_seconds,
                           e.kind, e.reason, e.warm_reason, e.standby,
                           c.id AS call_id, c.seq AS call_seq, c.status AS call_status
                    FROM session_events e LEFT JOIN call_logs c
                    ON c.id = e.call_id AND c.provider_id = e.provider_id
                       AND c.status != 'blocked' AND c.is_stateless = 0
                    WHERE e.session_ref = ? {cursor}
                    ORDER BY e.seq DESC LIMIT ?""",
                [*params, limit + 1],
            ).fetchall()
        items = []
        for row in rows[:limit]:
            item = dict(row)
            call = {k: item.pop("call_" + k) for k in ("id", "seq", "status")}
            item["call"] = call if call["id"] else None
            items.append(item)
        return {
            "session": dict(session),
            "items": items,
            "next_before_seq": items[-1]["seq"] if len(rows) > limit else None,
        }

    @staticmethod
    def _session_trace(conn: sqlite3.Connection, call: sqlite3.Row) -> dict[str, Any] | None:
        if call["is_stateless"] or call["status"] == "blocked" or not call["session_id"]:
            return None
        use = conn.execute(
            """SELECT seq, session_ref, generation, pool_epoch_ref, session_order, kind
               FROM session_events WHERE call_id = ? AND provider_id = ?
               AND initial_use = 1 AND kind IN ('warm_hit', 'prewarmed', 'cold_start')
               ORDER BY seq LIMIT 1""",
            (call["id"], call["provider_id"]),
        ).fetchone()
        if use is None:
            return None
        trace = {
            "session_ref": use["session_ref"],
            "event_seq": use["seq"],
            "previous_retirement": None,
        }
        if use["kind"] == "warm_hit" or use["session_order"] <= 1:
            return trace
        # Look at the immediate predecessor *before* testing its kind. Never skip a gap.
        prev = conn.execute(
            """SELECT seq, created_at, kind, reason, generation, pool_epoch_ref, session_order
               FROM session_events WHERE session_ref = ? AND seq < ? ORDER BY seq DESC LIMIT 1""",
            (use["session_ref"], use["seq"]),
        ).fetchone()
        if (
            prev is not None
            and prev["kind"] == "retired"
            and prev["generation"] != use["generation"]
            and prev["pool_epoch_ref"] == use["pool_epoch_ref"]
            and prev["session_order"] + 1 == use["session_order"]
        ):
            trace["previous_retirement"] = {k: prev[k] for k in ("seq", "created_at", "reason")}
        return trace

    def get_call(self, call_id: str) -> dict[str, Any] | None:
        """Fetch a full deserialized call log record by its unique call ID."""
        if not call_id:
            return None
        select_cols = ", ".join(_DETAIL_COLUMNS)
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                f"SELECT {select_cols} FROM call_logs WHERE id = ?",
                (call_id,),
            ).fetchone()
            if row is None:
                return None
            trace = self._session_trace(conn, row)
        detail = _row_to_detail_dict(row)
        if trace:
            detail["session_trace"] = trace
        return detail

    def get_summary(self, *, window: str = "24h", now: float | None = None) -> dict[str, Any]:
        """Compute aggregate call, status, cache hit, token, and latency metrics."""
        norm_window = window if window in ("24h", "7d", "all") else "24h"
        current_now = time.time() if now is None else float(now)

        where_sql = ""
        params: list[Any] = []
        if norm_window in _WINDOW_SECONDS:
            cutoff = current_now - _WINDOW_SECONDS[norm_window]
            where_sql = "WHERE created_at >= ?"
            params.append(cutoff)

        with self._lock:
            conn = self._require_conn()
            global_row = conn.execute(
                "SELECT COUNT(*) AS all_time_calls, COALESCE(MAX(seq), 0) AS latest_seq "
                "FROM call_logs"
            ).fetchone()
            agg_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END), 0)
                        AS success_count,
                    COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0)
                        AS error_count,
                    COALESCE(SUM(CASE WHEN status = 'timeout' THEN 1 ELSE 0 END), 0)
                        AS timeout_count,
                    COALESCE(SUM(CASE WHEN status = 'aborted' THEN 1 ELSE 0 END), 0)
                        AS aborted_count,
                    COUNT(CASE WHEN status = 'blocked' THEN 1 END) AS blocked_count,
                    COUNT(CASE WHEN cold_reason = 'debounced' THEN 1 END) AS debounced_count,
                    COUNT(CASE WHEN status != 'blocked' AND warm_hit = 1 THEN 1 END)
                        AS warm_hit_count,
                    COUNT(CASE WHEN status != 'blocked' AND cold_reason = 'prewarmed'
                        THEN 1 END) AS prewarm_count,
                    COUNT(CASE WHEN status != 'blocked' AND warm_hit = 0
                        AND cold_reason NOT IN ('prewarmed', 'debounced') THEN 1 END)
                        AS cold_start_count,
                    COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS total_cached_tokens,
                    COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(AVG(CASE WHEN status != 'blocked' AND cold_reason != 'debounced'
                        THEN latency_ms END), 0.0)
                        AS avg_latency_ms,
                    AVG(CASE WHEN status != 'blocked' THEN ttft_ms END) AS avg_ttft_ms
                FROM call_logs
                {where_sql}
                """,
                params,
            ).fetchone()

        total_calls = int(agg_row["total_calls"]) if agg_row is not None else 0
        blocked_count = int(agg_row["blocked_count"]) if agg_row is not None else 0
        debounced_count = int(agg_row["debounced_count"]) if agg_row is not None else 0
        admitted = total_calls - blocked_count - debounced_count
        warm_hit_count = int(agg_row["warm_hit_count"]) if agg_row is not None else 0
        avg_ttft_raw = agg_row["avg_ttft_ms"] if agg_row is not None else None
        avg_latency_raw = float(agg_row["avg_latency_ms"]) if agg_row is not None else 0.0

        return {
            "window": norm_window,
            "total_calls": total_calls,
            "blocked_count": blocked_count,
            "debounced_count": debounced_count,
            "all_time_calls": int(global_row["all_time_calls"]) if global_row is not None else 0,
            "success_count": int(agg_row["success_count"]) if agg_row is not None else 0,
            "error_count": int(agg_row["error_count"]) if agg_row is not None else 0,
            "timeout_count": int(agg_row["timeout_count"]) if agg_row is not None else 0,
            "aborted_count": int(agg_row["aborted_count"]) if agg_row is not None else 0,
            "warm_hit_count": warm_hit_count,
            "prewarm_count": int(agg_row["prewarm_count"]) if agg_row is not None else 0,
            "cold_start_count": int(agg_row["cold_start_count"]) if agg_row is not None else 0,
            "warm_hit_rate": round(warm_hit_count / admitted, 4) if admitted > 0 else 0.0,
            "total_input_tokens": int(agg_row["total_input_tokens"]) if agg_row is not None else 0,
            "total_cached_tokens": (
                int(agg_row["total_cached_tokens"]) if agg_row is not None else 0
            ),
            "total_output_tokens": (
                int(agg_row["total_output_tokens"]) if agg_row is not None else 0
            ),
            "total_tokens": int(agg_row["total_tokens"]) if agg_row is not None else 0,
            "avg_latency_ms": round(avg_latency_raw, 1) if total_calls > 0 else 0.0,
            "avg_ttft_ms": round(float(avg_ttft_raw), 1) if avg_ttft_raw is not None else None,
            "latest_seq": int(global_row["latest_seq"]) if global_row is not None else 0,
        }

    def close(self) -> None:
        """Idempotently checkpoint WAL and close the SQLite connection."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            conn = self._conn
            self._conn = None
            if conn is not None:
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()
