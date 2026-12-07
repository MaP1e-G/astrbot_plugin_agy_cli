"""Single-turn NDJSON I/O streaming and terminal result evaluation for agy CLI."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import astrbot.core.message.components as Comp
from astrbot.api import logger
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.entities import LLMResponse, TokenUsage

from .cli_exec import CircuitBreaker
from .config import AgyProviderError, PluginRuntimeConfig
from .context_sync import compute_assistant_turn_fp
from .protocol import (
    CliErrorKind,
    ParsedStreamEvent,
    StreamEventKind,
    classify_cli_error,
    detect_headless_ask_denial,
    encode_user_message,
    parse_ndjson_line,
    parse_stream_event,
    resolve_final_response_text,
    sanitize_internal_media_paths,
    strip_sent_progress_prefix,
)

EMPTY_REPLY_FOLLOWUP_PROMPT = (
    "你上一条响应未返回任何正文内容。请直接给出最终文本回复，不要只输出思考或空内容。"
)
_PROGRESS_SEND_MAX_TIMEOUT_SECONDS = 5.0
_PROGRESS_SEND_MAX_RESERVE_SECONDS = 5.0
_PROGRESS_SEND_MIN_REMAINING_SECONDS = 0.05
_MAX_TOOL_EVENTS_PER_TURN = 200


class RequestAbortedError(RuntimeError):
    """Internal signal raised when abort_signal fires during a turn."""


@dataclass(slots=True)
class PromptAttemptState:
    """Mutable per-attempt streaming accumulator across one NDJSON prompt round."""

    emitted_any_chunk: bool = False
    stderr_start_seq: int = 0
    streamed_chunks: list[str] = field(default_factory=list)
    sent_progress_segments: list[str] = field(default_factory=list)
    post_progress_chunks: list[str] = field(default_factory=list)
    turn_tool_errors: list[str] = field(default_factory=list)
    turn_result: ParsedStreamEvent | None = None
    prior_usage: TokenUsage | None = None
    retry_without_effort: bool = False
    first_text_at: float | None = None
    thinking_chunks: list[str] = field(default_factory=list)
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    tool_call_count: int = 0
    tool_error_count: int = 0
    seen_tool_call_step_ids: set[str] = field(default_factory=set)
    seen_tool_error_step_ids: set[str] = field(default_factory=set)


def _record_tool_event(
    state: PromptAttemptState,
    ev: ParsedStreamEvent,
    *,
    clock: Callable[[], float],
    turn_started_at: float | None,
) -> None:
    elapsed_ms = (
        max(0, int(round((clock() - turn_started_at) * 1000)))
        if turn_started_at is not None
        else None
    )
    detail = ev.tool_detail or ev.tool_error
    kind_str = ev.kind.value
    if ev.step_id:
        for existing in reversed(state.tool_events):
            if existing.get("step_id") == ev.step_id and existing.get("kind") == kind_str:
                if existing.get("state") == ev.tool_state:
                    if ev.tool_name and not existing.get("tool_name"):
                        existing["tool_name"] = ev.tool_name
                    if ev.mcp_server and not existing.get("mcp_server"):
                        existing["mcp_server"] = ev.mcp_server
                    if detail and len(detail) >= len(str(existing.get("detail") or "")):
                        existing["detail"] = detail
                    if elapsed_ms is not None:
                        existing["elapsed_ms"] = elapsed_ms
                    return
                break

    if len(state.tool_events) >= _MAX_TOOL_EVENTS_PER_TURN:
        return
    state.tool_events.append(
        {
            "step_id": ev.step_id,
            "kind": kind_str,
            "tool_name": ev.tool_name,
            "mcp_server": ev.mcp_server,
            "state": ev.tool_state,
            "detail": detail,
            "elapsed_ms": elapsed_ms,
        }
    )


async def await_io(
    coro: Awaitable[Any],
    *,
    deadline: float,
    clock: Callable[[], float],
    is_closing: Callable[[], bool],
    shutdown_event: asyncio.Event,
    abort_signal: asyncio.Event | None,
) -> Any:
    """Await a subprocess I/O coroutine bounded by deadline, abort_signal, and shutdown."""
    if is_closing() or shutdown_event.is_set():
        if hasattr(coro, "close"):
            coro.close()
        raise AgyProviderError("agy 进程池正在关闭或已重置")
    if abort_signal is not None and abort_signal.is_set():
        if hasattr(coro, "close"):
            coro.close()
        raise RequestAbortedError("agy 请求已中止")

    remaining = deadline - clock()
    if remaining <= 0:
        if hasattr(coro, "close"):
            coro.close()
        raise TimeoutError("等待 agy 响应超时")

    op_task: asyncio.Task[Any] = asyncio.create_task(coro)  # type: ignore[arg-type]
    shutdown_task: asyncio.Task[Any] = asyncio.create_task(shutdown_event.wait())
    wait_tasks: set[asyncio.Task[Any]] = {op_task, shutdown_task}
    abort_task: asyncio.Task[Any] | None = None
    if abort_signal is not None:
        abort_task = asyncio.create_task(abort_signal.wait())
        wait_tasks.add(abort_task)

    try:
        done, pending = await asyncio.wait(
            wait_tasks,
            timeout=remaining,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        if not done:
            raise TimeoutError("等待 agy 响应超时")
        if shutdown_task in done:
            raise AgyProviderError("agy 进程池正在关闭或已重置")
        if abort_task is not None and abort_task in done:
            raise RequestAbortedError("agy 请求已中止")
        return op_task.result()
    except asyncio.CancelledError:
        for task in wait_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*wait_tasks, return_exceptions=True)
        raise


def handle_cli_failure(
    circuit_breaker: CircuitBreaker,
    *,
    err_msg: str,
    stderr_delta: Sequence[str],
    runtime_cfg: PluginRuntimeConfig,
    num_turns: int,
    emitted_any_chunk: bool,
    effort_retried: bool,
    from_global_default: bool,
) -> bool:
    """Return True if cold-start effort-unsupported retry should run; else trip & raise."""
    kind = classify_cli_error(err_msg, stderr_delta)
    if (
        not emitted_any_chunk
        and not effort_retried
        and num_turns == 0
        and from_global_default
        and kind == CliErrorKind.EFFORT_UNSUPPORTED
    ):
        return True
    circuit_breaker.trip(
        kind,
        err_msg,
        rate_limit_cooldown_seconds=runtime_cfg.rate_limit_cooldown_seconds,
        fatal_error_pause_seconds=runtime_cfg.fatal_error_pause_seconds,
    )
    raise AgyProviderError(err_msg)


async def stream_single_prompt(
    *,
    active_handle: Any,
    prompt_text: str,
    deadline: float,
    abort_signal: asyncio.Event | None,
    runtime_cfg: PluginRuntimeConfig,
    effort_retried: bool,
    from_global_default: bool,
    state: PromptAttemptState,
    clock: Callable[[], float],
    is_closing: Callable[[], bool],
    shutdown_event: asyncio.Event,
    circuit_breaker: CircuitBreaker,
    drain_stderr_briefly: Callable[[Any], Awaitable[None]],
    on_progress_text: Callable[[str], Awaitable[bool]] | None = None,
    turn_started_at: float | None = None,
    capture_thinking: bool = False,
    capture_tools: bool = False,
    on_prompt_written: Callable[[str], None] | None = None,
) -> AsyncGenerator[LLMResponse, None]:
    """Write one NDJSON user turn and yield streaming chunks until RESULT or retryable exit."""
    state.stderr_start_seq = active_handle.stderr_seq
    state.streamed_chunks.clear()
    state.post_progress_chunks.clear()
    state.turn_tool_errors.clear()
    state.turn_result = None
    state.retry_without_effort = False

    if active_handle.proc.stdin is None or not active_handle.alive:
        await drain_stderr_briefly(active_handle)
        stderr_delta = active_handle.stderr_delta_since(0)
        err_msg = f"agy 进程不可用或已退出: {' | '.join(stderr_delta) or 'EOF'}"
        state.retry_without_effort = handle_cli_failure(
            circuit_breaker,
            err_msg=err_msg,
            stderr_delta=stderr_delta,
            runtime_cfg=runtime_cfg,
            num_turns=active_handle.num_turns,
            emitted_any_chunk=state.emitted_any_chunk,
            effort_retried=effort_retried,
            from_global_default=from_global_default,
        )
        return

    try:
        active_handle.proc.stdin.write(encode_user_message(prompt_text))
        if on_prompt_written is not None:
            on_prompt_written(prompt_text)
        await await_io(
            active_handle.proc.stdin.drain(),
            deadline=deadline,
            clock=clock,
            is_closing=is_closing,
            shutdown_event=shutdown_event,
            abort_signal=abort_signal,
        )
    except TimeoutError:
        raise
    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
        await drain_stderr_briefly(active_handle)
        stderr_delta = active_handle.stderr_delta_since(
            state.stderr_start_seq
        ) or active_handle.stderr_delta_since(0)
        err_msg = "agy 写入输入流失败: " + (
            " | ".join(stderr_delta) or str(exc) or type(exc).__name__
        )
        state.retry_without_effort = handle_cli_failure(
            circuit_breaker,
            err_msg=err_msg,
            stderr_delta=stderr_delta,
            runtime_cfg=runtime_cfg,
            num_turns=active_handle.num_turns,
            emitted_any_chunk=state.emitted_any_chunk,
            effort_retried=effort_retried,
            from_global_default=from_global_default,
        )
        return

    current_full_step_id: str | None = None
    current_full_step_text = ""
    last_thinking_step_id: str | None = None
    last_thinking_text = ""
    pending_step_segments: list[str] = []
    current_step_buf: list[str] = []

    def _seal_current_step() -> None:
        if not current_step_buf:
            return
        seg = "".join(current_step_buf).strip()
        current_step_buf.clear()
        if seg:
            pending_step_segments.append(seg)

    async def _flush_pre_tool_progress() -> None:
        _seal_current_step()
        if on_progress_text is None or not pending_step_segments:
            pending_step_segments.clear()
            return
        segments = [
            s for raw in pending_step_segments if (s := sanitize_internal_media_paths(raw).strip())
        ]
        pending_step_segments.clear()
        candidate = "\n".join(segments).strip()
        if not candidate:
            return
        now = clock()
        remaining = deadline - now
        if remaining <= _PROGRESS_SEND_MIN_REMAINING_SECONDS:
            logger.warning("Skipping pre-tool progress send: turn deadline nearly exhausted")
            return
        reserve = min(_PROGRESS_SEND_MAX_RESERVE_SECONDS, remaining * 0.5)
        send_timeout = min(_PROGRESS_SEND_MAX_TIMEOUT_SECONDS, max(0.0, remaining - reserve))
        if send_timeout <= 0.0:
            return

        async def _invoke_progress_send() -> bool:
            return bool(await on_progress_text(candidate))

        sent_ok = False
        try:
            sent_ok = bool(
                await await_io(
                    _invoke_progress_send(),
                    deadline=min(deadline, now + send_timeout),
                    clock=clock,
                    is_closing=is_closing,
                    shutdown_event=shutdown_event,
                    abort_signal=abort_signal,
                )
            )
        except (AgyProviderError, RequestAbortedError):
            raise
        except TimeoutError:
            logger.warning(
                "Pre-tool progress send timed out after %.2fs; keeping text in final reply",
                send_timeout,
            )
        except Exception as exc:
            logger.warning("Failed to send pre-tool progress text: %s", exc)
        if sent_ok:
            state.sent_progress_segments.extend(segments)
            state.post_progress_chunks.clear()

    while True:
        raw_line = await await_io(
            active_handle.proc.stdout.readline(),
            deadline=deadline,
            clock=clock,
            is_closing=is_closing,
            shutdown_event=shutdown_event,
            abort_signal=abort_signal,
        )
        if not raw_line:
            await drain_stderr_briefly(active_handle)
            stderr_delta = active_handle.stderr_delta_since(
                state.stderr_start_seq
            ) or active_handle.stderr_delta_since(0)
            err_msg = "agy 输出流意外结束: " + (" | ".join(stderr_delta) or "EOF")
            state.retry_without_effort = handle_cli_failure(
                circuit_breaker,
                err_msg=err_msg,
                stderr_delta=stderr_delta,
                runtime_cfg=runtime_cfg,
                num_turns=active_handle.num_turns,
                emitted_any_chunk=state.emitted_any_chunk,
                effort_retried=effort_retried,
                from_global_default=from_global_default,
            )
            return

        parsed = parse_ndjson_line(raw_line)
        if parsed is None:
            continue
        ev = parse_stream_event(parsed, include_tool_detail=capture_tools)

        if ev.kind == StreamEventKind.INIT:
            if ev.conversation_id:
                active_handle.agy_conversation_id = ev.conversation_id
        elif ev.kind in (StreamEventKind.TOOL_CALL, StreamEventKind.TOOL_ERROR):
            if ev.kind == StreamEventKind.TOOL_CALL:
                if not ev.step_id or ev.step_id not in state.seen_tool_call_step_ids:
                    if ev.step_id:
                        state.seen_tool_call_step_ids.add(ev.step_id)
                    state.tool_call_count += 1
            else:
                if not ev.step_id or ev.step_id not in state.seen_tool_error_step_ids:
                    if ev.step_id:
                        state.seen_tool_error_step_ids.add(ev.step_id)
                    state.tool_error_count += 1
            if capture_tools:
                _record_tool_event(state, ev, clock=clock, turn_started_at=turn_started_at)
            current_full_step_id = None
            current_full_step_text = ""
            await _flush_pre_tool_progress()
            if ev.kind == StreamEventKind.TOOL_ERROR and ev.tool_error:
                state.turn_tool_errors.append(ev.tool_error)
        elif ev.kind == StreamEventKind.THINKING:
            current_full_step_id = None
            current_full_step_text = ""
            _seal_current_step()
            if capture_thinking and ev.thinking_text:
                if (
                    ev.step_id
                    and last_thinking_step_id is not None
                    and ev.step_id != last_thinking_step_id
                ):
                    last_thinking_text = ""
                if ev.step_id:
                    last_thinking_step_id = ev.step_id
                if ev.thinking_is_delta:
                    last_thinking_text += ev.thinking_text
                    state.thinking_chunks.append(ev.thinking_text)
                else:
                    if last_thinking_text and ev.thinking_text.startswith(last_thinking_text):
                        think_delta = ev.thinking_text[len(last_thinking_text) :]
                    else:
                        think_delta = ev.thinking_text
                    last_thinking_text = ev.thinking_text
                    if think_delta:
                        state.thinking_chunks.append(think_delta)
        elif ev.kind == StreamEventKind.OTHER:
            current_full_step_id = None
            current_full_step_text = ""
            _seal_current_step()
        elif ev.kind == StreamEventKind.TEXT_DELTA and ev.text_delta:
            if state.first_text_at is None:
                state.first_text_at = clock()
            current_full_step_id = None
            current_full_step_text = ""
            state.streamed_chunks.append(ev.text_delta)
            if on_progress_text is not None:
                current_step_buf.append(ev.text_delta)
                state.post_progress_chunks.append(ev.text_delta)
            else:
                state.emitted_any_chunk = True
                yield LLMResponse(
                    role="assistant",
                    result_chain=MessageChain([Comp.Plain(ev.text_delta)]),
                    is_chunk=True,
                )
        elif ev.kind == StreamEventKind.TEXT_FULL and ev.text_full:
            if (
                ev.step_id
                and current_full_step_id is not None
                and ev.step_id != current_full_step_id
            ):
                current_full_step_text = ""
                _seal_current_step()
            if ev.step_id:
                current_full_step_id = ev.step_id

            if current_full_step_text and ev.text_full.startswith(current_full_step_text):
                delta = ev.text_full[len(current_full_step_text) :]
            elif not current_full_step_text:
                delta = ev.text_full
            else:
                delta = ""

            if delta:
                if state.first_text_at is None:
                    state.first_text_at = clock()
                current_full_step_text = ev.text_full
                state.streamed_chunks.append(delta)
                if on_progress_text is not None:
                    current_step_buf.append(delta)
                    state.post_progress_chunks.append(delta)
                else:
                    state.emitted_any_chunk = True
                    yield LLMResponse(
                        role="assistant",
                        result_chain=MessageChain([Comp.Plain(delta)]),
                        is_chunk=True,
                    )
        elif ev.kind == StreamEventKind.RESULT:
            state.turn_result = ev
            return


def _merge_token_usage(base: TokenUsage | None, delta: TokenUsage) -> TokenUsage:
    if base is None:
        return delta
    return TokenUsage(
        input_other=int(getattr(base, "input_other", 0) or 0)
        + int(getattr(delta, "input_other", 0) or 0),
        input_cached=int(getattr(base, "input_cached", 0) or 0)
        + int(getattr(delta, "input_cached", 0) or 0),
        output=int(getattr(base, "output", 0) or 0) + int(getattr(delta, "output", 0) or 0),
    )


def finalize_turn_success(
    *,
    active_handle: Any,
    turn_result: ParsedStreamEvent,
    final_text: str,
    incoming_fps: tuple[str, ...],
    clock: Callable[[], float],
    prior_usage: TokenUsage | None = None,
    on_usage: Callable[[TokenUsage], None] | None = None,
) -> LLMResponse:
    """Commit turn usage/fingerprints onto active_handle and return terminal LLMResponse."""
    attempt_usage = active_handle.usage_tracker.record(turn_result.usage)
    if on_usage is not None:
        on_usage(attempt_usage)
    response_usage = _merge_token_usage(prior_usage, attempt_usage)
    if response_usage.input_cached > 0:
        logger.debug(
            "[agy] turn cached_tokens=%d input_other=%d output=%d",
            response_usage.input_cached,
            response_usage.input_other,
            response_usage.output,
        )
    active_handle.num_turns = (
        turn_result.num_turns if turn_result.num_turns is not None else active_handle.num_turns + 1
    )
    active_handle.committed_fps = incoming_fps + (compute_assistant_turn_fp(final_text),)
    active_handle.last_used_at = clock()
    return LLMResponse(
        role="assistant",
        result_chain=MessageChain([Comp.Plain(final_text)]),
        is_chunk=False,
        id=active_handle.agy_conversation_id or None,
        usage=response_usage,
    )


def evaluate_turn_result(
    *,
    active_handle: Any,
    attempt_state: PromptAttemptState,
    incoming_fps: tuple[str, ...],
    runtime_cfg: PluginRuntimeConfig,
    is_stateless: bool,
    effort_retried: bool,
    from_global_default: bool,
    request_max_retries: int | None,
    empty_retry_used: int,
    clock: Callable[[], float],
    circuit_breaker: CircuitBreaker,
    on_usage: Callable[[TokenUsage], None] | None = None,
) -> LLMResponse | None:
    """Process a terminal RESULT event: return final LLMResponse, None to retry, or raise."""
    turn_result = attempt_state.turn_result
    assert turn_result is not None
    if turn_result.conversation_id:
        active_handle.agy_conversation_id = turn_result.conversation_id

    def _record_attempt_usage() -> TokenUsage | None:
        if turn_result.usage:
            attempt_usage = active_handle.usage_tracker.record(turn_result.usage)
            if on_usage is not None:
                on_usage(attempt_usage)
            return attempt_usage
        return None

    if turn_result.status != "SUCCESS":
        _record_attempt_usage()
        stderr_delta = active_handle.stderr_delta_since(attempt_state.stderr_start_seq)
        err_text = turn_result.error or turn_result.status or "agy error"
        attempt_state.retry_without_effort = handle_cli_failure(
            circuit_breaker,
            err_msg=err_text,
            stderr_delta=stderr_delta,
            runtime_cfg=runtime_cfg,
            num_turns=active_handle.num_turns,
            emitted_any_chunk=attempt_state.emitted_any_chunk,
            effort_retried=effort_retried,
            from_global_default=from_global_default,
        )
        return None

    raw_final_text = sanitize_internal_media_paths(
        resolve_final_response_text(turn_result.response, attempt_state.streamed_chunks)
    ).strip()
    if attempt_state.sent_progress_segments:
        final_text = strip_sent_progress_prefix(
            raw_final_text,
            attempt_state.sent_progress_segments,
            [sanitize_internal_media_paths(c) for c in attempt_state.post_progress_chunks],
        )
    else:
        final_text = raw_final_text
    final_text = sanitize_internal_media_paths(final_text).strip()
    if final_text:
        return finalize_turn_success(
            active_handle=active_handle,
            turn_result=turn_result,
            final_text=final_text,
            incoming_fps=incoming_fps,
            clock=clock,
            prior_usage=attempt_state.prior_usage,
            on_usage=on_usage,
        )

    # Empty SUCCESS response: check Ask denial BEFORE empty retry
    stderr_delta = active_handle.stderr_delta_since(attempt_state.stderr_start_seq)
    ask_detail = detect_headless_ask_denial(attempt_state.turn_tool_errors, stderr_delta)
    if ask_detail is not None:
        _record_attempt_usage()
        raise AgyProviderError(f"agy 工具权限在 headless 模式下被拒绝: {ask_detail}")

    can_retry_empty = (
        not attempt_state.emitted_any_chunk
        and not is_stateless
        and active_handle.alive
        and runtime_cfg.empty_reply_retry
        and (request_max_retries is None or request_max_retries > 1)
        and empty_retry_used == 0
    )
    if can_retry_empty:
        recorded = _record_attempt_usage()
        if recorded is not None:
            attempt_state.prior_usage = _merge_token_usage(attempt_state.prior_usage, recorded)
        return None

    if attempt_state.sent_progress_segments:
        return finalize_turn_success(
            active_handle=active_handle,
            turn_result=turn_result,
            final_text="（已完成工具查询，但未生成进一步回复）",
            incoming_fps=incoming_fps,
            clock=clock,
            prior_usage=attempt_state.prior_usage,
            on_usage=on_usage,
        )

    _record_attempt_usage()
    raise AgyProviderError("agy 未返回有效文本内容")
