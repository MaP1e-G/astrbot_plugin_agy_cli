"""Synchronous stream-json NDJSON codec, TokenUsage delta, and error classification."""

from __future__ import annotations

import enum
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from astrbot.core.provider.entities import TokenUsage

from .media_sanitizer import sanitize_internal_media_paths as sanitize_internal_media_paths

_ASK_DENIAL_STDOUT_MARKER = "user denied permission for"
_ASK_DENIAL_STDERR_MARKER = "headless mode cannot prompt for"

_EFFORT_UNSUPPORTED_MARKERS: tuple[str, ...] = (
    "--effort is not supported for model",
    "effort is not supported",
    "unsupported effort",
)
_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "429",
    "rate limit",
    "rate_limit",
    "quota",
    "resource_exhausted",
    "too many requests",
)
_FATAL_AUTH_MARKERS: tuple[str, ...] = (
    "403",
    "permission_denied",
    "terms of service",
    "disabled in this account",
    "authentication required",
    "not authenticated",
    "unauthenticated",
    "login required",
    "suspended",
    "unauthorized",
    "invalid api key",
)
_TRANSIENT_MARKERS: tuple[str, ...] = (
    "timeout",
    "timed out",
    "temporarily unavailable",
    "connection reset",
    "econnreset",
    "502",
    "503",
    "504",
)

_STATE_PREFIX_RE = re.compile(r"^(?:STEP_STATE_|TOOL_STATE_|STATUS_)")
_TOOL_ERROR_STATES: frozenset[str] = frozenset(
    {
        "ERROR",
        "FAILED",
        "DENIED",
        "REJECTED",
        "CANCELED",
        "CANCELLED",
        "BLOCKED",
        "WAITING_FOR_APPROVAL",
        "PERMISSION_DENIED",
    }
)
_THINK_STEP_HINTS: tuple[str, ...] = ("think", "thought", "reason", "planner", "plan")
_RESPONSE_STEP_TYPES: frozenset[str] = frozenset(
    {
        "agent_response",
        "planner_response",
        "response",
        "assistant",
        "text",
        "output",
        "message",
        "answer",
    }
)
_MAX_TOOL_DETAIL_CHARS = 2000
_THINKING_TEXT_KEYS: tuple[str, ...] = (
    "thinking_delta",
    "thought_delta",
    "reasoning_delta",
    "thinking",
    "thought",
    "reasoning",
    "text",
    "content",
    "delta",
)
_THINKING_DELTA_KEYS: frozenset[str] = frozenset(
    {
        "thinking_delta",
        "thought_delta",
        "reasoning_delta",
        "delta",
    }
)
_TOOL_ARG_DETAIL_KEYS: tuple[str, ...] = (
    "command",
    "arguments",
    "args",
    "input",
    "params",
    "parameters",
    "query",
    "path",
    "url",
)
_TOOL_OUT_DETAIL_KEYS: tuple[str, ...] = (
    "error",
    "error_message",
    "tool_error",
    "detail",
    "tool_output",
    "tool_result",
    "output",
    "result",
    "response",
    "message",
    "text",
    "content",
)


class StreamEventKind(enum.StrEnum):
    """Normalized categories of agy stream-json stdout events."""

    INIT = "init"
    CHECKPOINT = "checkpoint"
    TEXT_DELTA = "text_delta"
    TEXT_FULL = "text_full"
    THINKING = "thinking"
    TOOL_CALL = "tool_call"
    TOOL_ERROR = "tool_error"
    RESULT = "result"
    OTHER = "other"


class CliErrorKind(enum.StrEnum):
    """Classified error category for agy CLI failures."""

    EFFORT_UNSUPPORTED = "effort_unsupported"
    RATE_LIMIT = "rate_limit"
    FATAL_AUTH = "fatal_auth"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ParsedStreamEvent:
    """Normalized representation of a single decoded stream-json event."""

    kind: StreamEventKind
    conversation_id: str = ""
    text_delta: str = ""
    text_full: str = ""
    tool_error: str = ""
    status: str = ""
    response: str = ""
    error: str = ""
    num_turns: int | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    step_id: str = ""
    thinking_text: str = ""
    thinking_is_delta: bool = False
    tool_name: str = ""
    mcp_server: str = ""
    tool_state: str = ""
    tool_detail: str = ""
    duration_ms: int | None = None


def encode_user_message(text: str) -> bytes:
    """Encode a prompt turn as a single-line agy stream-json NDJSON message."""
    payload = json.dumps(
        {"event": "user", "message": {"content": text}},
        ensure_ascii=False,
    )
    return (payload + "\n").encode("utf-8")


def parse_ndjson_line(raw: bytes | str) -> dict[str, Any] | None:
    """Parse one NDJSON stdout line (including 10 MiB+ lines), returning None on noise."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    stripped = text.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _flatten_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        for key in (
            "error",
            "error_message",
            "message",
            "reason",
            "detail",
            "text",
            "output",
            "stderr",
            "content",
            "result",
        ):
            sub = _flatten_text(value.get(key))
            if sub:
                return sub
        return ""
    if isinstance(value, list):
        parts = [_flatten_text(item) for item in value[:6]]
        return " | ".join(part for part in parts if part)
    return str(value).strip()


def _extract_step_tool_error(step: Mapping[str, Any]) -> str:
    tool_info = step.get("tool_info")
    if isinstance(tool_info, Mapping):
        info_err = _flatten_text(tool_info.get("error")) or _flatten_text(tool_info)
        if info_err:
            return re.sub(r"\s+", " ", info_err).strip()

    for key in (
        "error",
        "error_message",
        "tool_error",
        "reason",
        "message",
        "detail",
        "tool_output",
        "tool_result",
        "output",
        "result",
        "response",
        "content",
    ):
        txt = _flatten_text(step.get(key))
        if txt:
            return re.sub(r"\s+", " ", txt).strip()
    return ""


def _truncate_detail(text: str, limit: int = _MAX_TOOL_DETAIL_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _extract_thinking_text(*sources: Mapping[str, Any]) -> tuple[str, bool]:
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for key in _THINKING_TEXT_KEYS:
            val = source.get(key)
            is_delta = key in _THINKING_DELTA_KEYS
            if isinstance(val, str) and val:
                return val, is_delta
            if isinstance(val, (Mapping, list)):
                flat = _flatten_text(val)
                if flat:
                    return flat, is_delta
    return "", False


def _format_detail_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    if isinstance(value, (Mapping, list)):
        if not value:
            return ""
        try:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
        except Exception:
            return _flatten_text(value)
    return str(value).strip()


def _pick_detail_from_sources(
    keys: tuple[str, ...],
    step: Mapping[str, Any],
    tool_info_map: Mapping[str, Any],
) -> str:
    for source in (step, tool_info_map):
        if not source:
            continue
        for key in keys:
            formatted = _format_detail_value(source.get(key))
            if formatted:
                return formatted
    return ""


def _extract_tool_detail(step: Mapping[str, Any], tool_info_map: Mapping[str, Any]) -> str:
    arg_text = _pick_detail_from_sources(_TOOL_ARG_DETAIL_KEYS, step, tool_info_map)
    out_text = _pick_detail_from_sources(_TOOL_OUT_DETAIL_KEYS, step, tool_info_map)
    if arg_text and out_text and arg_text != out_text:
        combined = f"{arg_text} -> {out_text}"
    else:
        combined = arg_text or out_text
    if not combined and tool_info_map:
        combined = _format_detail_value(tool_info_map)
    return _truncate_detail(combined)


def _extract_usage_mapping(event: Mapping[str, Any], res: Mapping[str, Any]) -> dict[str, Any]:
    for obj in (res, event):
        for key in ("usage", "usage_metadata", "usageMetadata", "token_usage"):
            val = obj.get(key)
            if isinstance(val, Mapping):
                return dict(val)
    return {}


def parse_stream_event(
    payload: Mapping[str, Any],
    *,
    include_tool_detail: bool = True,
) -> ParsedStreamEvent:
    """Classify and extract typed fields from an agy stream-json event dict."""
    ev_type = str(payload.get("event") or "").strip()

    if ev_type in ("init", "session/init"):
        init_obj = payload.get("init")
        init_map = init_obj if isinstance(init_obj, Mapping) else {}
        cid = str(payload.get("conversation_id") or init_map.get("conversation_id") or "").strip()
        return ParsedStreamEvent(kind=StreamEventKind.INIT, conversation_id=cid)

    if ev_type == "step_update":
        raw_step = payload.get("step_update")
        step = raw_step if isinstance(raw_step, Mapping) else {}
        st_type = str(step.get("step_type") or "").strip().lower()
        raw_state = str(step.get("state") or step.get("status") or "").strip().upper()
        state = _STATE_PREFIX_RE.sub("", raw_state)
        raw_step_id = (
            step.get("step_index")
            if step.get("step_index") is not None
            else step.get("step_id")
            if step.get("step_id") is not None
            else step.get("index")
            if step.get("index") is not None
            else step.get("id")
            if step.get("id") is not None
            else payload.get("step_index")
            if payload.get("step_index") is not None
            else payload.get("step_id")
        )
        step_id = "" if raw_step_id is None else str(raw_step_id).strip()

        if st_type == "checkpoint":
            # Never interpret checkpoint text as an assistant reply. Its usage
            # is already included in the cumulative result counters.
            seconds = step.get("duration_seconds")
            duration_ms = None
            # Reject booleans, non-finite values and unsafe JS millisecond counts.
            if type(seconds) in (int, float) and 0 <= seconds <= (2**53 - 1) / 1000:
                duration_ms = round(seconds * 1000)
            return ParsedStreamEvent(
                kind=StreamEventKind.CHECKPOINT,
                step_id=step_id,
                status=state,
                duration_ms=duration_ms,
            )

        is_tool_step = (
            st_type
            in (
                "tool",
                "tool_call",
                "tool_use",
                "mcp",
                "mcp_tool",
                "command",
            )
            or "tool" in st_type
            or "mcp" in st_type
            or bool(
                step.get("tool_name")
                or step.get("mcp_server")
                or step.get("server_name")
                or step.get("tool_info")
            )
        )
        if is_tool_step:
            raw_tool_info = step.get("tool_info")
            tool_info_map = raw_tool_info if isinstance(raw_tool_info, Mapping) else {}
            extracted_tool_name = str(
                step.get("tool_name")
                or step.get("name")
                or tool_info_map.get("tool_name")
                or tool_info_map.get("name")
                or step.get("step_type")
                or ""
            ).strip()
            extracted_mcp_server = str(
                step.get("mcp_server")
                or step.get("server_name")
                or tool_info_map.get("mcp_server")
                or tool_info_map.get("server_name")
                or ""
            ).strip()
            if state in _TOOL_ERROR_STATES:
                tool_name = str(step.get("tool_name") or step.get("name") or "tool").strip()
                err_detail = _extract_step_tool_error(step) or state
                return ParsedStreamEvent(
                    kind=StreamEventKind.TOOL_ERROR,
                    tool_error=f"{tool_name}: {err_detail}",
                    step_id=step_id,
                    tool_name=extracted_tool_name,
                    mcp_server=extracted_mcp_server,
                    tool_state=state,
                    tool_detail=_truncate_detail(err_detail) if include_tool_detail else "",
                )
            return ParsedStreamEvent(
                kind=StreamEventKind.TOOL_CALL,
                step_id=step_id,
                tool_name=extracted_tool_name,
                mcp_server=extracted_mcp_server,
                tool_state=state,
                tool_detail=(
                    _extract_tool_detail(step, tool_info_map) if include_tool_detail else ""
                ),
            )

        if st_type in ("thought", "thinking", "reasoning"):
            thinking_text, thinking_is_delta = _extract_thinking_text(step, payload)
            return ParsedStreamEvent(
                kind=StreamEventKind.THINKING,
                step_id=step_id,
                thinking_text=thinking_text,
                thinking_is_delta=thinking_is_delta,
            )

        delta_piece = (
            step.get("text_delta")
            or step.get("content_delta")
            or step.get("response_delta")
            or step.get("delta")
        )
        if isinstance(delta_piece, str) and delta_piece:
            return ParsedStreamEvent(
                kind=StreamEventKind.TEXT_DELTA,
                text_delta=delta_piece,
                step_id=step_id,
            )

        if st_type in _RESPONSE_STEP_TYPES:
            full_piece = step.get("text") or step.get("content") or step.get("response")
            if isinstance(full_piece, str) and full_piece:
                return ParsedStreamEvent(
                    kind=StreamEventKind.TEXT_FULL,
                    text_full=full_piece,
                    step_id=step_id,
                )

        has_think = any(
            step.get(k)
            for k in (
                "thinking",
                "thought",
                "thinking_delta",
                "thought_delta",
                "reasoning",
                "reasoning_delta",
            )
        )
        if has_think or any(hint in st_type for hint in _THINK_STEP_HINTS):
            thinking_text, thinking_is_delta = _extract_thinking_text(step, payload)
            return ParsedStreamEvent(
                kind=StreamEventKind.THINKING,
                step_id=step_id,
                thinking_text=thinking_text,
                thinking_is_delta=thinking_is_delta,
            )

        return ParsedStreamEvent(kind=StreamEventKind.OTHER, step_id=step_id)

    if ev_type in ("thought", "thinking", "reasoning"):
        nested = payload.get(ev_type)
        nested_map = nested if isinstance(nested, Mapping) else {}
        thinking_text, thinking_is_delta = _extract_thinking_text(payload, nested_map)
        return ParsedStreamEvent(
            kind=StreamEventKind.THINKING,
            thinking_text=thinking_text,
            thinking_is_delta=thinking_is_delta,
        )

    if ev_type in ("assistant", "delta", "text", "content_block_delta"):
        msg_obj = payload.get("message")
        msg_content = msg_obj.get("content") if isinstance(msg_obj, Mapping) else None
        piece = (
            payload.get("delta") or payload.get("text_delta") or payload.get("text") or msg_content
        )
        if isinstance(piece, str) and piece:
            return ParsedStreamEvent(kind=StreamEventKind.TEXT_DELTA, text_delta=piece)
        return ParsedStreamEvent(kind=StreamEventKind.OTHER)

    if ev_type == "result":
        raw_res = payload.get("result")
        res = raw_res if isinstance(raw_res, Mapping) else {}
        status = str(res.get("status") or payload.get("status") or "").strip()
        cid = str(res.get("conversation_id") or payload.get("conversation_id") or "").strip()
        response = res.get("response") if isinstance(res.get("response"), str) else ""
        error = str(res.get("error") or payload.get("error") or "").strip()
        raw_turns = res.get("num_turns")
        num_turns = (
            int(raw_turns)
            if isinstance(raw_turns, (int, float)) and not isinstance(raw_turns, bool)
            else None
        )
        return ParsedStreamEvent(
            kind=StreamEventKind.RESULT,
            conversation_id=cid,
            status=status,
            response=response,
            error=error,
            num_turns=num_turns,
            usage=_extract_usage_mapping(payload, res),
        )

    return ParsedStreamEvent(kind=StreamEventKind.OTHER)


def resolve_final_response_text(result_response: str | None, streamed_chunks: Iterable[str]) -> str:
    """Resolve final assistant text, falling back to streamed chunks if result.response is empty."""
    explicit = (result_response or "").strip()
    if explicit:
        return explicit
    return "".join(streamed_chunks).strip()


def strip_sent_progress_prefix(
    full_text: str,
    sent_segments: Iterable[str],
    post_progress_chunks: Iterable[str] = (),
) -> str:
    """Strip already-pushed pre-tool progress segments from full_text to avoid duplicate output."""
    remainder = (full_text or "").strip()
    matched_any = False
    for seg in sent_segments:
        cleaned = (seg or "").strip()
        if not cleaned or not remainder:
            continue
        if remainder.startswith(cleaned):
            remainder = remainder[len(cleaned) :].lstrip()
            matched_any = True
            continue
        # Tolerate minor newline/space differences at start or as a standalone line.
        tokens_pat = r"\s+".join(re.escape(tok) for tok in cleaned.split())
        replaced, count = re.subn(rf"^\s*{tokens_pat}\s*", "", remainder, count=1)
        if count:
            remainder = replaced.strip()
            matched_any = True
            continue
        replaced, count = re.subn(
            rf"(?:^|\n)[ \t]*{tokens_pat}[ \t]*(?=\n|$)",
            "\n",
            remainder,
            count=1,
        )
        if count:
            remainder = re.sub(r"\n{3,}", "\n\n", replaced).strip()
            matched_any = True

    if remainder:
        return remainder
    post_text = "".join(post_progress_chunks).strip()
    if post_text:
        return post_text
    return "" if matched_any else (full_text or "").strip()


def _pick_usage_int(usage: Mapping[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        val = usage.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return int(val)
    return 0


def compute_usage_delta(
    usage: Mapping[str, Any] | None,
    previous: tuple[int, int, int] | None = None,
) -> tuple[TokenUsage, tuple[int, int, int]]:
    """Compute per-turn TokenUsage delta from cumulative usage without double-subtracting cache."""
    if not isinstance(usage, Mapping) or not usage:
        prev_tuple = previous if previous is not None else (0, 0, 0)
        return TokenUsage(input_other=0, input_cached=0, output=0), prev_tuple

    cur_in = _pick_usage_int(
        usage,
        ("input_tokens", "inputTokens", "uncached_input_tokens"),
    )
    cur_cached = _pick_usage_int(
        usage,
        (
            "cache_read_tokens",
            "cached_content_token_count",
            "cachedContentTokenCount",
            "cache_read_input_tokens",
        ),
    )
    cur_out = _pick_usage_int(
        usage,
        ("output_tokens", "outputTokens", "candidates_token_count", "completion_tokens"),
    )

    if previous is not None:
        prev_in, prev_cached, prev_out = previous
        if cur_in >= prev_in and cur_cached >= prev_cached and cur_out >= prev_out:
            delta = TokenUsage(
                input_other=cur_in - prev_in,
                input_cached=cur_cached - prev_cached,
                output=cur_out - prev_out,
            )
            return delta, (cur_in, cur_cached, cur_out)

    delta = TokenUsage(input_other=cur_in, input_cached=cur_cached, output=cur_out)
    new_prev = (
        (cur_in, cur_cached, cur_out)
        if (cur_in or cur_cached or cur_out)
        else (previous or (0, 0, 0))
    )
    return delta, new_prev


class UsageTracker:
    """Stateful per-process tracker converting cumulative result.usage into per-turn deltas."""

    def __init__(self) -> None:
        self._previous: tuple[int, int, int] | None = None

    def reset(self) -> None:
        self._previous = None

    def record(self, usage: Mapping[str, Any] | None) -> TokenUsage:
        delta, self._previous = compute_usage_delta(usage, previous=self._previous)
        return delta


def detect_headless_ask_denial(
    stdout_tool_errors: Iterable[str],
    stderr_lines: Iterable[str],
) -> str | None:
    """Detect headless Ask permission auto-denial across stdout tool errors and stderr delta."""
    for err in stdout_tool_errors:
        cleaned = err.strip()
        if cleaned and _ASK_DENIAL_STDOUT_MARKER in cleaned.lower():
            return cleaned

    for line in stderr_lines:
        cleaned = line.strip()
        if cleaned and _ASK_DENIAL_STDERR_MARKER in cleaned.lower():
            return cleaned

    return None


def classify_cli_error(error_text: str, stderr_lines: Iterable[str] = ()) -> CliErrorKind:
    """Classify CLI failure text and stderr lines into a CliErrorKind."""
    combined = " ".join(part for part in [error_text, *stderr_lines] if part).lower()
    if not combined:
        return CliErrorKind.UNKNOWN

    if any(marker in combined for marker in _EFFORT_UNSUPPORTED_MARKERS):
        return CliErrorKind.EFFORT_UNSUPPORTED
    if any(marker in combined for marker in _RATE_LIMIT_MARKERS):
        return CliErrorKind.RATE_LIMIT
    if any(marker in combined for marker in _FATAL_AUTH_MARKERS):
        return CliErrorKind.FATAL_AUTH
    if any(marker in combined for marker in _TRANSIENT_MARKERS):
        return CliErrorKind.TRANSIENT
    return CliErrorKind.UNKNOWN
