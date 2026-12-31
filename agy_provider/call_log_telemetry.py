"""Per-turn telemetry collection, sanitization, and shared call-log recorder hooks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Protocol

from astrbot.api import logger
from astrbot.core.provider.entities import TokenUsage

from .call_log_store import CallLogRecord, SessionEvent
from .config import PluginRuntimeConfig, ResolvedCliModelEffort, RuntimeConfigStore
from .context_sync import ContextSyncPayload, ContextSyncPlan
from .media import ImageStats
from .permissions import PermissionDecision, Profile
from .protocol import CliErrorKind, ParsedStreamEvent, classify_cli_error
from .replay import ReplayReport
from .turn_stream import PromptAttemptState, PromptFrame, PromptTooLarge, RequestAbortedError

__all__ = [
    "CallLogRecorder",
    "CallLogRecorderProtocol",
    "SessionTracker",
    "TurnTelemetryCollector",
    "get_shared_call_log_recorder",
    "set_shared_call_log_recorder",
]


class CallLogRecorderProtocol(Protocol):
    """Optional object interface accepted alongside plain callables for call log recording."""

    def record_call(self, record: dict[str, Any]) -> Any: ...


CallLogRecorder = Callable[[dict[str, Any]], Any] | CallLogRecorderProtocol

_SHARED_CALL_LOG_RECORDER_LOCK = threading.Lock()
_SHARED_CALL_LOG_RECORDER: CallLogRecorder | None = None


def set_shared_call_log_recorder(recorder: CallLogRecorder | None) -> None:
    """Register or clear the process-wide shared call log recorder."""
    global _SHARED_CALL_LOG_RECORDER
    with _SHARED_CALL_LOG_RECORDER_LOCK:
        _SHARED_CALL_LOG_RECORDER = recorder


def get_shared_call_log_recorder() -> CallLogRecorder | None:
    """Return the currently registered process-wide shared call log recorder, if any."""
    with _SHARED_CALL_LOG_RECORDER_LOCK:
        return _SHARED_CALL_LOG_RECORDER


class SessionTracker:
    """Pool-local event order. Missing writes must break, never invent, a causal link."""

    def __init__(self, config: RuntimeConfigStore, recorder: CallLogRecorder | None) -> None:
        self._config = config
        self._recorder = recorder
        self._epoch = None
        self._orders: OrderedDict[str, tuple[str, int, float]] = OrderedDict()

    def record(
        self,
        handle: Any,
        *,
        kind: str = "retired",
        reason: str | None = None,
        warm_reason: str | None = None,
        standby: str | None = None,
        idle_seconds: float | None = None,
        call_id: str | None = None,
        initial_use: bool = True,
    ) -> None:
        try:
            if kind == "retired" and not handle.trace_generation:
                return
            recorder = self._recorder
            if recorder is None:
                recorder = get_shared_call_log_recorder()
            emit = getattr(recorder, "record_session_event", None)
            if not callable(emit) or not self._config.get().call_log_enabled:
                self._orders.clear()
                return
            epoch = getattr(recorder, "session_epoch", recorder)
            if self._epoch is not epoch:
                self._epoch = epoch
                self._orders.clear()

            provider, session = handle.key
            key = json.dumps([provider, session], separators=(",", ":"))
            ref = hashlib.sha256(key.encode("ascii")).hexdigest()[:32]
            now = time.monotonic()
            previous = self._orders.pop(ref, None)
            if previous is None or now - previous[2] > 86400:
                pool_ref, order = uuid.uuid4().hex, 1
            else:
                pool_ref, order = previous[0], previous[1] + 1
            self._orders[ref] = pool_ref, order, now
            if len(self._orders) > 1024:
                self._orders.popitem(last=False)
            if not handle.trace_generation:
                handle.trace_generation = uuid.uuid4().hex
            emit(
                SessionEvent(
                    created_at=time.time(),
                    provider_id=provider,
                    session_ref=ref,
                    session_tail="***" + session[-6:] if len(session) > 6 else "***",
                    generation=handle.trace_generation,
                    pool_epoch_ref=pool_ref,
                    session_order=order,
                    kind=kind,
                    reason=reason,
                    warm_reason=warm_reason,
                    standby=standby,
                    idle_seconds=idle_seconds,
                    pid=getattr(handle.proc, "pid", None) or None,
                    turns=handle.num_turns,
                    call_id=call_id,
                    initial_use=initial_use,
                )
            )
        except Exception:
            logger.debug("Could not record warm session event", exc_info=True)


def _make_preview(text: str | None, max_len: int = 160) -> str:
    if not text:
        return ""
    single_line = " ".join(text.split())
    if len(single_line) <= max_len:
        return single_line
    return single_line[: max_len - 3] + "..."


def _sanitize_image_url_for_log(image_url: str) -> str:
    stripped = (image_url or "").strip()
    if not stripped:
        return ""
    low = stripped.lower()
    if low.startswith("data:") or low.startswith("base64://"):
        digest = hashlib.sha256(stripped.encode("utf-8", errors="replace")).hexdigest()[:16]
        prefix = stripped.split(",", 1)[0] + "," if low.startswith("data:") else "base64://"
        return f"{prefix}<redacted digest={digest} len={len(stripped)}>"
    return stripped[:200]


def _build_raw_contexts_snapshot(payload: ContextSyncPayload) -> dict[str, Any]:
    messages_out: list[dict[str, Any]] = []
    for msg in payload.messages:
        parts_out: list[dict[str, Any]] = []
        for part in msg.parts:
            if part.kind == "image":
                parts_out.append(
                    {
                        "kind": "image",
                        "image_id": part.image_id,
                        "image_url": _sanitize_image_url_for_log(part.image_url),
                    }
                )
            elif part.kind in ("text", "think"):
                item: dict[str, Any] = {"kind": part.kind, "text": part.text}
                if part.no_save:
                    item["no_save"] = True
                parts_out.append(item)
            else:
                parts_out.append({"kind": part.kind})
        messages_out.append({"role": msg.role, "parts": parts_out})
    return {
        "system_prompt": payload.system_text,
        "messages": messages_out,
    }


def _classify_turn_error_kind(
    err_msg: str,
    stderr_lines: Sequence[str],
    *,
    is_circuit_breaker: bool = False,
) -> str:
    if is_circuit_breaker:
        return "circuit_breaker"
    if "headless 模式下被拒绝" in err_msg:
        return "ask_denial"
    if "未返回有效文本内容" in err_msg:
        return "empty_reply"
    # Local validation includes the full path, which can contain HTTP-like codes.
    if err_msg.startswith(
        (
            "Dirty workspace rejected at ",
            "Isolated workspace does not exist",
            "workspace_dir is not a directory:",
            "Bridge workspace links ",
        )
    ):
        return "workspace_error"
    classified = classify_cli_error(err_msg, stderr_lines)
    if classified != CliErrorKind.UNKNOWN:
        return classified.value
    if "工作区" in err_msg or "workspace" in err_msg.lower():
        return "workspace_error"
    return CliErrorKind.UNKNOWN.value


def _invoke_call_log_recorder(recorder: CallLogRecorder, record: dict[str, Any]) -> None:
    try:
        record_fn = getattr(recorder, "record_call", None)
        if callable(record_fn):
            record_fn(record)
        else:
            recorder(record)  # type: ignore[operator]
    except Exception as exc:
        logger.warning("Failed to record agy call log: %s", exc)


def _tool_timing(events: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Measure CLI-observed intervals, counting overlapping tools only once."""
    starts: dict[str, int] = {}
    intervals: list[tuple[int, int]] = []
    result = {}
    for event in events:
        at = event.get("elapsed_ms")
        if not isinstance(at, int):
            continue
        result.setdefault("first_tool_ms", at)
        step = event.get("step_id")
        if not step:
            continue
        state = event.get("state")
        if state in {"ACTIVE", "RUNNING", "IN_PROGRESS", "STARTED"}:
            starts.setdefault(step, at)
        elif event.get("kind") == "tool_error" or state in {
            "DONE",
            "SUCCESS",
            "COMPLETED",
            "FINISHED",
        }:
            start = starts.pop(step, None)
            if start is not None and at >= start:
                intervals.append((start, at))
    if intervals:
        total = end = 0
        for left, right in sorted(intervals):
            total += max(0, right - max(left, end))
            end = max(right, end)
        result.update(tool_ms=total, paired_tools=len(intervals))
    return result


class TurnTelemetryCollector:
    """Encapsulates per-turn telemetry state, outcome classification, and one-shot emission."""

    def __init__(
        self,
        *,
        runtime_cfg: PluginRuntimeConfig,
        clock: Callable[[], float],
        turn_started_at: float | None = None,
        created_at: float | None = None,
        provider_id: str,
        effective_model: str,
        session_id: str | None,
        conversation_id: str | None,
        is_stream: bool,
        is_stateless: bool,
        pool_recorder: CallLogRecorder | None = None,
        attempt_state: PromptAttemptState | None = None,
        caption_source: str | None = None,
    ) -> None:
        self._clock = clock
        self.turn_started_at = clock() if turn_started_at is None else turn_started_at
        self.created_at = time.time() if created_at is None else created_at
        self.provider_id = provider_id
        self.effective_model = effective_model
        self.session_id = session_id
        self.conversation_id = conversation_id
        self.is_stream = is_stream
        self.is_stateless = is_stateless
        self.attempt_state = attempt_state if attempt_state is not None else PromptAttemptState()

        recorder = pool_recorder if pool_recorder is not None else get_shared_call_log_recorder()
        call_log_enabled = bool(getattr(runtime_cfg, "call_log_enabled", False))
        self._recorder = recorder
        self.should_record = call_log_enabled and recorder is not None
        self.call_id = uuid.uuid4().hex if self.should_record else None
        self._tracker: SessionTracker | None = None
        self._standby: str | None = None
        self._first_use = True
        self.attempt_written = False
        self.record_prompt = bool(getattr(runtime_cfg, "call_log_record_prompt", True))
        self.record_response = bool(getattr(runtime_cfg, "call_log_record_response", True))
        self.record_tools = bool(getattr(runtime_cfg, "call_log_record_tools", True))
        self.record_thinking = bool(getattr(runtime_cfg, "call_log_record_thinking", True))
        self.record_raw_contexts = bool(getattr(runtime_cfg, "call_log_record_raw_contexts", False))

        self.payload: ContextSyncPayload | None = None
        self.resolved: ResolvedCliModelEffort | None = None
        self.plan: ContextSyncPlan | None = None
        self.initial_warm_hit: bool | None = None
        self.initial_cold_reason: str | None = None
        self.rendered_prompt: str | None = None
        self.replay = ReplayReport()
        self.written_counts = (0, 0)
        self.active_handle: Any = None
        self.turn_stderr_start_seq = 0
        self.captured_pid = 0
        self.captured_agy_cid = ""
        self.captured_num_turns = 0
        self.captured_stderr_lines: list[str] = []
        self.stderr_for_classify: list[str] = []
        self.effort_retried = False
        self.empty_retry_used = 0
        self.turn_completed = False
        self.status_finalized = False
        self.terminal_status = "error"
        self.terminal_error_kind = ""
        self.terminal_error_message = ""
        self.terminal_final_text: str | None = None
        self.terminal_usage: Any = None
        self.record_emitted = False
        self.capabilities: dict[str, Any] | None = None
        self.image_stats: ImageStats | None = None
        self.diagnostics: dict[str, Any] = {}
        if self.should_record:
            if caption_source in ("group", "request", "quote"):
                self.diagnostics["caption_source"] = caption_source
            self._capture_event()
        self._checkpoint_steps: dict[str, dict[str, Any]] = {}
        self._waiting: tuple[str, float] | None = None

    def _capture_event(self) -> None:
        """Correlate calls within a live AstrBot event, never across a whole session."""
        try:
            from astrbot.core.platform.astr_message_event import current_message_event

            event = current_message_event.get()
            if not getattr(event, "_execution_active", False):
                return
            wake = getattr(event, "is_at_or_wake_command", None)
            if self.diagnostics.get("caption_source") == "group" and isinstance(wake, bool):
                self.diagnostics["wake_detected"] = wake
            trace = event.trace
            key = trace.trace_id
            if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
                return
            self.diagnostics["event_ref"] = hashlib.sha256(key.encode("ascii")).hexdigest()[:12]
            # Host and plugin both use wall time here. Ignore backward jumps.
            elapsed = self.created_at - trace.started_at
            if 0 <= elapsed < 86400:
                self.diagnostics["event_age_ms"] = round(elapsed * 1000)
        except Exception:
            # Optional host metadata must never break an otherwise valid turn.
            return

    def begin_wait(self, key: str) -> None:
        if self.should_record:
            self._waiting = key, self._clock()

    def end_wait(self) -> None:
        if self._waiting:
            key, start = self._waiting
            self._waiting = None
            self.diagnostics[key] = max(0, round(1000 * (self._clock() - start)))

    def capture_policy(
        self, decision: PermissionDecision, profile: Profile | None, *, bound: bool
    ) -> None:
        """Capture only the resolved switches, never the host's raw configuration."""
        if not self.should_record:
            return
        self.capabilities = {
            "profile": profile.name[:160] if profile else None,
            "source": ("binding" if bound else "fallback") if profile else "inherit",
            "revision": decision.revision,
            "image_read": decision.image_read,
            "image_limit": decision.max_images_per_turn,
            "read_url": decision.options.enable_url_read,
            "search_web": decision.search_web,
            "guard": "inherit" if decision.search_web else "pending",
            "video": decision.attachments.enable_video_read,
            "audio": decision.attachments.enable_audio_read,
            "file": decision.attachments.enable_file_read,
        }

    def capture_tool_config(
        self, mcp: Sequence[str], bridge: Sequence[str], agent: Sequence[str] | None
    ) -> None:
        if self.capabilities is None:
            return
        for field, names in (
            ("mcp_servers", mcp),
            ("bridge_tools", bridge),
            ("agent_tools", agent),
        ):
            self.capabilities[field] = None
            if names is not None:
                self.capabilities[field + "_count"] = len(names)
                if self.capture_tools:
                    self.capabilities[field] = [name[:128] for name in names[:64]]

    def capture_caption_block(self, profile: Profile, *, bound: bool, count: int) -> None:
        if self.should_record:
            self.capabilities = {
                "profile": profile.name[:160],
                "source": "binding" if bound else "fallback",
                "image_read": False,
            }
            self.image_stats = ImageStats(received=count, blocked=count, current=count)

    @property
    def capture_thinking(self) -> bool:
        return self.should_record and self.record_thinking

    @property
    def capture_tools(self) -> bool:
        return self.should_record and self.record_tools

    def bind_handle(
        self,
        handle: Any,
        plan: ContextSyncPlan,
        *,
        tracker: SessionTracker | None = None,
        standby: str | None = None,
    ) -> None:
        """Attach the current attempt's handle and sync plan, capturing initial warm/cold state."""
        self.active_handle = handle
        self.plan = plan
        self._tracker = tracker
        self._standby = standby
        self.attempt_written = False
        self.turn_stderr_start_seq = handle.stderr_seq
        if self.initial_warm_hit is None:
            self.initial_warm_hit = plan.warm_hit
            self.initial_cold_reason = (
                "prewarmed"
                if not plan.warm_hit and getattr(handle, "from_standby", False)
                else plan.cold_reason
            )
        self.snapshot_handle()

    def release_handle(self) -> None:
        """Snapshot telemetry from the active handle and detach it before disposal."""
        self.snapshot_handle()
        self.active_handle = None

    def snapshot_handle(self, handle: Any | None = None) -> None:
        """Capture PID, conversation id, turn count, and stderr delta from the active handle."""
        target = self.active_handle if handle is None else handle
        if target is None:
            return
        pid_val = int(getattr(target.proc, "pid", 0) or 0)
        if pid_val:
            self.captured_pid = pid_val
        if target.agy_conversation_id:
            self.captured_agy_cid = target.agy_conversation_id
        self.captured_num_turns = target.num_turns
        delta_lines = target.stderr_delta_since(self.turn_stderr_start_seq)
        self.stderr_for_classify = delta_lines
        if self.should_record and self.record_tools:
            self.captured_stderr_lines = delta_lines

    def mark_circuit_breaker_error(self, exc: BaseException) -> None:
        """Record a pre-flight circuit breaker rejection before raising."""
        self.status_finalized = True
        self.terminal_status = "error"
        self.terminal_error_kind = "circuit_breaker"
        self.terminal_error_message = str(exc) or type(exc).__name__

    def mark_blocked(self, reason: str, revision: int) -> None:
        """Commit the refusal before yielding. Hosts may close the stream at that yield."""
        if self.should_record:
            if self.capabilities is None:
                self.capabilities = {}
            self.capabilities["revision"] = revision
            if reason.startswith("search_"):
                self.capabilities["guard"] = "failed"
            # Keep counts, but omit private tool names on pre-input refusals.
            for field in ("agent_tools", "bridge_tools", "mcp_servers"):
                if field in self.capabilities:
                    self.capabilities[field] = None
        self.status_finalized = True
        self.terminal_status = "blocked"
        self.terminal_error_kind = reason
        self.terminal_error_message = f"{reason} · revision={revision}"
        self.emit_once()

    def note_prompt(self, frame: PromptFrame) -> None:
        """Record sizes independently of whether retaining prompt text is enabled."""
        # A retry can start a new process with the same step numbers.
        self._checkpoint_steps.clear()
        if self.should_record:
            self.diagnostics.setdefault("prompt_writes", []).append(
                {
                    **(self.replay.details if not self.empty_retry_used else {}),
                    "body_bytes": frame.body_bytes,
                    "wire_bytes": len(frame.wire),
                    "action": "warn" if frame.warn else "allow",
                    "written": False,
                }
            )

    def note_checkpoint(self, event: ParsedStreamEvent) -> None:
        """Capture terminal CLI checkpoint timing only, independent of tool logging."""
        if not self.should_record or event.status not in {
            "DONE",
            "SUCCESS",
            "COMPLETED",
            "FINISHED",
            "ERROR",
            "FAILED",
            "CANCELLED",
            "CANCELED",
        }:
            return
        prior = self._checkpoint_steps.get(event.step_id)
        if prior is not None:
            if prior["duration_ms"] is None and prior["state"] == event.status:
                prior["duration_ms"] = event.duration_ms
            return
        entries = self.diagnostics.setdefault("checkpoints", [])
        if len(entries) >= 32:
            self.diagnostics["checkpoints_truncated"] = True
            return
        entry = {
            "state": event.status,
            "duration_ms": event.duration_ms,
            "elapsed_ms": max(0, round((self._clock() - self.turn_started_at) * 1000)),
        }
        entries.append(entry)
        if event.step_id:
            self._checkpoint_steps[event.step_id] = entry

    def mark_prompt_written(self, frame: PromptFrame) -> None:
        """Record the rendered user prompt once it has been written to CLI stdin."""
        if self.should_record:
            self.diagnostics["prompt_writes"][-1]["written"] = True
        if not self.attempt_written:
            self.attempt_written = True
            if self._tracker and self.plan and self.should_record:
                kind = "prewarmed" if self.active_handle.from_standby else "cold_start"
                self._tracker.record(
                    self.active_handle,
                    kind="warm_hit" if self.plan.warm_hit else kind,
                    warm_reason=self.plan.cold_reason or None,
                    standby=self._standby,
                    call_id=self.call_id,
                    initial_use=self._first_use,
                )
            self._first_use = False
        if self.empty_retry_used:
            return
        self.rendered_prompt = frame.text
        self.written_counts = (self.replay.sent_count, self.replay.image_count)
        if self.should_record:
            check = self.diagnostics["prompt_writes"][-1]
            if "messages" in check:
                check["messages"]["written"] = self.replay.sent_count
                check["images"]["written"] = self.replay.image_count
        if self.should_record and "stdin_ms" not in self.diagnostics:
            self.diagnostics["stdin_ms"] = max(
                0, round(1000 * (self._clock() - self.turn_started_at))
            )
        if self.capabilities is not None and self.capabilities.get("search_web") is False:
            # This callback follows both init verification and the pre-write file check.
            self.capabilities["guard"] = (
                "reused" if self.plan and self.plan.warm_hit else "verified"
            )

    def add_usage(self, usage: Any) -> None:
        """Accumulate per-attempt token usage deltas across retries without double-counting."""
        if usage is None:
            return
        in_other = int(getattr(usage, "input_other", 0) or 0)
        in_cached = int(getattr(usage, "input_cached", 0) or 0)
        output = int(getattr(usage, "output", 0) or 0)
        if in_other == 0 and in_cached == 0 and output == 0:
            if self.terminal_usage is None:
                self.terminal_usage = usage
            return
        prev_in = int(getattr(self.terminal_usage, "input_other", 0) or 0)
        prev_cached = int(getattr(self.terminal_usage, "input_cached", 0) or 0)
        prev_out = int(getattr(self.terminal_usage, "output", 0) or 0)
        self.terminal_usage = TokenUsage(
            input_other=prev_in + in_other,
            input_cached=prev_cached + in_cached,
            output=prev_out + output,
        )

    def mark_success(
        self,
        final_response: Any,
        *,
        usage_already_recorded: bool = False,
    ) -> None:
        """Record successful completion and capture final response text, usage, and handle state."""
        self.turn_completed = True
        self.status_finalized = True
        self.terminal_status = "success"
        self.terminal_error_kind = ""
        self.terminal_error_message = ""
        self.terminal_final_text = final_response.completion_text
        if not usage_already_recorded:
            self.add_usage(final_response.usage)
        self.snapshot_handle()

    def mark_cancelled(self, exc: BaseException) -> None:
        """Record cancellation or generator exit if no terminal status has been finalized yet."""
        self.snapshot_handle()
        if not self.turn_completed and not self.status_finalized:
            self.status_finalized = True
            self.terminal_status = "aborted"
            is_cancel = isinstance(exc, asyncio.CancelledError)
            if isinstance(exc, RequestAbortedError):
                self.terminal_error_kind = "aborted"
            else:
                self.terminal_error_kind = "cancelled" if is_cancel else "generator_exit"
            self.terminal_error_message = str(exc) or (
                "请求已取消" if is_cancel else "流式输出已中止"
            )

    def mark_exception(self, exc: Exception, *, timeout_seconds: float | None = None) -> str:
        """Classify and record an exception if status is not yet finalized; return error text."""
        err_msg = str(exc) or type(exc).__name__
        if isinstance(exc, TimeoutError) and timeout_seconds is not None:
            err_msg = f"等待 agy 响应超时 ({timeout_seconds:.0f}s)"
        self.snapshot_handle()
        if not self.status_finalized:
            self.status_finalized = True
            if isinstance(exc, PromptTooLarge):
                self.terminal_status = "error"
                self.terminal_error_kind = "prompt_too_large"
                self.diagnostics.setdefault("prompt_writes", []).append(
                    {
                        **self.replay.details,
                        "body_bytes": exc.body_bytes,
                        "wire_bytes": exc.wire_bytes,
                        "action": "body_limit" if exc.wire_bytes is None else "wire_limit",
                        "written": False,
                    }
                )
                self.record_raw_contexts = False
                logger.warning("%s", err_msg)
            elif isinstance(exc, TimeoutError):
                self.terminal_status = "timeout"
                self.terminal_error_kind = "timeout"
            elif isinstance(exc, RequestAbortedError):
                self.terminal_status = "aborted"
                self.terminal_error_kind = "aborted"
            elif "summary" in self.diagnostics and err_msg in (
                "summary_permission_changed",
                "summary_tool_activity",
                "summary_effort_retry",
            ):
                self.terminal_status = "error"
                self.terminal_error_kind = err_msg
            else:
                self.terminal_status = "error"
                self.terminal_error_kind = _classify_turn_error_kind(
                    err_msg, self.stderr_for_classify
                )
            self.terminal_error_message = err_msg
        return err_msg

    def _build_record(self) -> dict[str, Any]:
        latency_ms = max(0, int(round((self._clock() - self.turn_started_at) * 1000)))
        created_at_iso = (
            datetime.fromtimestamp(self.created_at, tz=UTC).isoformat().replace("+00:00", "Z")
        )

        metadata = {
            "id": self.call_id,
            "created_at": self.created_at,
            "created_at_iso": created_at_iso,
            "provider_id": str(self.provider_id or ""),
            "model": self.effective_model,
            "cli_model": self.resolved.cli_model if self.resolved is not None else "",
            "cli_effort": self.resolved.cli_effort if self.resolved is not None else "",
            "is_stream": bool(self.is_stream),
            "is_stateless": bool(self.is_stateless),
            "status": self.terminal_status,
            "error_kind": self.terminal_error_kind,
            "error_message": self.terminal_error_message,
            "latency_ms": latency_ms,
            "capabilities": dict(self.capabilities) if self.capabilities is not None else None,
        }
        if self.image_stats is not None and metadata["capabilities"] is not None:
            metadata["capabilities"]["images"] = asdict(self.image_stats)
        if self.terminal_status == "blocked":
            # Even when raw logging is enabled, never serialize the assembled
            # payload, session IDs, stderr or tool details of a rejected request.
            # Keep just the source label, without a link to other calls.
            if "caption_source" in self.diagnostics:
                metadata["diagnostics"] = {"caption_source": self.diagnostics["caption_source"]}
            elif "summary" in self.diagnostics:
                metadata["diagnostics"] = {"summary": {"blocked": True}}
            return asdict(CallLogRecord(**metadata))

        self.snapshot_handle()
        self.end_wait()
        if self.record_tools:
            self.diagnostics.update(_tool_timing(self.attempt_state.tool_events))
        metadata["diagnostics"] = dict(self.diagnostics) or None
        ttft_ms = (
            max(0, int(round((self.attempt_state.first_text_at - self.turn_started_at) * 1000)))
            if self.attempt_state.first_text_at is not None
            else None
        )
        in_tokens = int(getattr(self.terminal_usage, "input_other", 0) or 0)
        cached_tokens = int(getattr(self.terminal_usage, "input_cached", 0) or 0)
        out_tokens = int(getattr(self.terminal_usage, "output", 0) or 0)
        total_tokens = in_tokens + cached_tokens + out_tokens

        if self.payload is not None:
            context_msg_count = len(self.payload.messages)
            sent_msg_count, img_count = self.written_counts
        else:
            context_msg_count = 0
            sent_msg_count = 0
            img_count = 0

        prompt_chars = len(self.rendered_prompt) if self.rendered_prompt is not None else 0
        resp_chars = len(self.terminal_final_text) if self.terminal_final_text is not None else 0
        return {
            **metadata,
            "session_id": str(self.session_id or ""),
            "conversation_id": str(self.conversation_id or ""),
            "agy_conversation_id": self.captured_agy_cid,
            "pid": self.captured_pid,
            "warm_hit": bool(self.initial_warm_hit) if self.initial_warm_hit is not None else False,
            "cold_reason": self.initial_cold_reason if self.initial_cold_reason is not None else "",
            "num_turns": self.captured_num_turns,
            "ttft_ms": ttft_ms,
            "empty_retry_used": int(self.empty_retry_used),
            "effort_retried": bool(self.effort_retried),
            "input_tokens": in_tokens,
            "cached_tokens": cached_tokens,
            "output_tokens": out_tokens,
            "total_tokens": total_tokens,
            "context_message_count": context_msg_count,
            "sent_message_count": sent_msg_count,
            "image_count": img_count,
            "prompt_chars": prompt_chars,
            "response_chars": resp_chars,
            "tool_call_count": self.attempt_state.tool_call_count,
            "tool_error_count": self.attempt_state.tool_error_count,
            "prompt_preview": (
                _make_preview(self.rendered_prompt)
                if (self.record_prompt and self.rendered_prompt)
                else ""
            ),
            "response_preview": (
                _make_preview(self.terminal_final_text)
                if (self.record_response and self.terminal_final_text)
                else ""
            ),
            "stdin_prompt": (
                self.rendered_prompt
                if (self.record_prompt and self.rendered_prompt is not None)
                else None
            ),
            "final_response": (
                self.terminal_final_text
                if (self.record_response and self.terminal_final_text is not None)
                else None
            ),
            "progress_segments": (
                tuple(self.attempt_state.sent_progress_segments) if self.record_response else None
            ),
            "thinking_text": (
                "".join(self.attempt_state.thinking_chunks) if self.record_thinking else None
            ),
            "tool_events": tuple(self.attempt_state.tool_events) if self.record_tools else None,
            "stderr_lines": tuple(self.captured_stderr_lines) if self.record_tools else None,
            "raw_contexts": (
                _build_raw_contexts_snapshot(self.payload)
                if (self.record_raw_contexts and self.payload is not None)
                else None
            ),
            "recorded_flags": {
                "prompt": self.record_prompt,
                "response": self.record_response,
                "tools": self.record_tools,
                "thinking": self.record_thinking,
                "raw_contexts": self.record_raw_contexts,
            },
        }

    def emit_once(self) -> None:
        """Build and submit the call log record at most once, isolating any errors."""
        if not self.should_record or self.record_emitted:
            return
        self.record_emitted = True
        assert self._recorder is not None
        try:
            record = self._build_record()
            _invoke_call_log_recorder(self._recorder, record)
        except Exception as exc:
            logger.warning("Failed to build agy call log record: %s", exc)
