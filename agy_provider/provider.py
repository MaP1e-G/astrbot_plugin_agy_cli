"""AstrBot Chat Provider adapter bridging official agy CLI via AgyProcessPool."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import astrbot.core.message.components as Comp
from astrbot.api import logger
from astrbot.api.provider import LLMResponse, Provider
from astrbot.core.message.message_event_result import MessageChain

from . import cli_exec, native_turn, summary
from .attachment_sources import acquire_attachment_sources, release_attachment_sources
from .bridge_context import BridgeContext, consume_context
from .cli_exec import (
    build_subprocess_env,
    kill_process_tree,
    resolve_agy_command,
)
from .config import (
    AgyProviderError,
    RuntimeConfigStore,
    prepare_provider_config,
    resolve_effective_provider_options,
)
from .permission_source import _connectivity
from .protocol import sanitize_internal_media_paths
from .runner import AgyProcessPool, CallLogRecorder, ProcessFactoryFn
from .security import McpDiscoveryRoots

RUNTIME_CONFIG_STORE = RuntimeConfigStore()

_MAX_PROGRESS_SENDS_PER_TURN = 2

# Direct callers in AstrBot 4.30. For telemetry only. A shared prompt, model or
# random session id cannot distinguish these calls from another plugin's request.
_CAPTION_SOURCES = {
    (
        "astrbot.builtin_stars.astrbot.group_chat_context",
        "GroupChatContext.get_image_caption",
    ): "group",
    ("astrbot.core.agent_media", "_request_img_caption"): "request",
    ("astrbot.core.agent_media", "append_quoted_content"): "quote",
}


def _caption_source() -> str | None:
    """Identify text_chat's direct caller for the log without retaining its frame."""
    try:
        caller = sys._getframe(2)
        return _CAPTION_SOURCES.get((caller.f_globals.get("__name__"), caller.f_code.co_qualname))
    except Exception:
        # Frame access can be restricted by the host. This label is optional.
        return None


@dataclass(slots=True)
class _ActiveLlmEventBinding:
    """Task-scoped one-shot binding from an active chat LLM request to its AstrMessageEvent."""

    event: Any
    reply_with_quote: bool
    session_keys: frozenset[str]
    consumed: bool = False


@dataclass(slots=True)
class _ActiveSessionCanonicalizer:
    """Task-scoped one-shot mapping from alternate event session keys to unified_msg_origin."""

    canonical_session_id: str
    session_keys: frozenset[str]
    consumed: bool = False


_ACTIVE_LLM_EVENT_VAR: contextvars.ContextVar[_ActiveLlmEventBinding | None] = (
    contextvars.ContextVar("agy_cli_active_llm_event", default=None)
)

_ACTIVE_SESSION_CANONICAL_VAR: contextvars.ContextVar[_ActiveSessionCanonicalizer | None] = (
    contextvars.ContextVar("agy_cli_canonical_session", default=None)
)


def bind_canonical_session(
    keys: Iterable[str | None],
    canonical_session_id: str | None,
) -> None:
    """Bind the current task's canonical session ID (typically event.unified_msg_origin)."""
    canonical = canonical_session_id.strip() if isinstance(canonical_session_id, str) else ""
    if not canonical:
        _ACTIVE_SESSION_CANONICAL_VAR.set(None)
        return
    session_keys = frozenset(
        raw.strip() for raw in (*keys, canonical) if isinstance(raw, str) and raw.strip()
    )
    _ACTIVE_SESSION_CANONICAL_VAR.set(
        _ActiveSessionCanonicalizer(
            canonical_session_id=canonical,
            session_keys=session_keys,
        )
    )


def resolve_canonical_session_id(session_id: str | None) -> str | None:
    """Normalize a bare host session_id (e.g. proactive reply) to event.unified_msg_origin."""
    cleaned = session_id.strip() if isinstance(session_id, str) else ""
    if not cleaned:
        return session_id
    binding = _ACTIVE_SESSION_CANONICAL_VAR.get()
    if binding is None or binding.consumed or cleaned not in binding.session_keys:
        return session_id
    binding.consumed = True
    _ACTIVE_SESSION_CANONICAL_VAR.set(None)
    return binding.canonical_session_id


def clear_canonical_session() -> None:
    """Clear the task-local canonical session binding."""
    _ACTIVE_SESSION_CANONICAL_VAR.set(None)


def bind_active_llm_event(
    keys: Iterable[str | None],
    event: Any,
    *,
    reply_with_quote: bool = False,
) -> None:
    """Bind the current asyncio task's chat event for optional pre-tool progress pushes."""
    session_keys = frozenset(raw.strip() for raw in keys if isinstance(raw, str) and raw.strip())
    _ACTIVE_LLM_EVENT_VAR.set(
        _ActiveLlmEventBinding(
            event=event,
            reply_with_quote=bool(reply_with_quote),
            session_keys=session_keys,
        )
    )


def consume_active_llm_event(session_id: str | None) -> tuple[Any, bool] | None:
    """Consume the task-local event binding once if it matches session_id."""
    binding = _ACTIVE_LLM_EVENT_VAR.get()
    if binding is None or binding.consumed:
        return None
    cleaned = (session_id or "").strip()
    if binding.session_keys and cleaned and cleaned not in binding.session_keys:
        return None
    binding.consumed = True
    _ACTIVE_LLM_EVENT_VAR.set(None)
    return binding.event, binding.reply_with_quote


def clear_active_llm_event() -> None:
    """Clear the task-local event binding."""
    _ACTIVE_LLM_EVENT_VAR.set(None)


ModelsRunnerFn = Callable[[list[str], dict[str, str], float], Awaitable[tuple[int, str, str]]]


def _default_data_dir() -> Path:
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir("astrbot_plugin_agy_cli"))
    except Exception:
        return Path.cwd() / ".tmp_plugin_data" / "astrbot_plugin_agy_cli"


async def _default_models_runner(
    cmd: list[str], env: dict[str, str], timeout: float
) -> tuple[int, str, str]:
    proc = await cli_exec.spawn_managed_process(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException:
        await kill_process_tree(proc)
        raise

    return (
        proc.returncode if proc.returncode is not None else 1,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


class AgyCliProvider(Provider):
    """AstrBot 4.29.x Chat Completion Provider powered by agy CLI stream-json."""

    def __init__(
        self,
        provider_config: dict[str, Any],
        provider_settings: dict[str, Any],
        *,
        config_store: RuntimeConfigStore | None = None,
        data_dir: Path | None = None,
        pool: AgyProcessPool | None = None,
        process_factory: ProcessFactoryFn | None = None,
        models_runner: ModelsRunnerFn | None = None,
        mcp_discovery_roots: McpDiscoveryRoots | None = None,
        temp_dir: Path | None = None,
        allowed_attachment_dir: Path | None = None,
        graceful_close_timeout: float = 2.0,
        call_log_recorder: CallLogRecorder | None = None,
    ) -> None:
        safe_config = prepare_provider_config(provider_config)
        super().__init__(safe_config, provider_settings)
        self._key = ""
        self.set_model(str(safe_config.get("model") or "").strip())

        self._config_store = config_store or RUNTIME_CONFIG_STORE
        self._data_dir = data_dir if data_dir is not None else _default_data_dir()
        self._models_runner = models_runner or _default_models_runner
        self._pool = pool or AgyProcessPool(
            self._config_store,
            data_dir=self._data_dir,
            process_factory=process_factory,
            mcp_discovery_roots=mcp_discovery_roots,
            temp_dir=temp_dir,
            allowed_attachment_dir=allowed_attachment_dir,
            graceful_close_timeout=graceful_close_timeout,
            call_log_recorder=call_log_recorder,
        )

    @property
    def pool(self) -> AgyProcessPool:
        return self._pool

    def get_current_key(self) -> str:
        return self._key

    def set_key(self, key: str) -> None:
        self._key = key

    async def initialize(self) -> None:
        if self._config_store.get().prewarm_enabled:
            self._pool.schedule_startup(self.provider_config)

    async def terminate(self) -> None:
        """Close all warm and in-flight agy subprocesses owned by this provider instance."""
        await self._pool.close_all(shutdown=True)

    def get_status(self) -> dict[str, Any]:
        """Return sanitized provider & process pool status for /agy status."""
        opts = resolve_effective_provider_options(self.provider_config, self._config_store.get())
        return {
            "id": str(self.provider_config.get("id") or "agy_cli"),
            "model": self.get_model(),
            "modalities": list(self.provider_config.get("modalities") or []),
            "enabled_mcp_servers": list(opts.enabled_mcp_servers),
            "mcp_servers_overridden": opts.mcp_servers_overridden,
            "enabled_bridge_tools": list(
                opts.bridge_tools_override
                if opts.bridge_tools_overridden
                else opts.enabled_bridge_tools
            ),
            "bridge_tools_overridden": opts.bridge_tools_overridden,
            "enabled_group_bridge_tools": list(
                opts.group_bridge_tools_override
                if opts.group_bridge_tools_overridden
                else opts.enabled_group_bridge_tools
            ),
            "group_bridge_tools_overridden": opts.group_bridge_tools_overridden,
            "pool": self._pool.get_status(),
        }

    async def reset(self, scope: str = "all") -> dict[str, int | bool]:
        """Reset circuit breaker and/or warm sessions."""
        return await self._pool.reset(scope)

    def _known_media_roots(self) -> tuple[Path, ...]:
        return (self._data_dir / "media_sessions",)

    def _fallback_models(self) -> list[str]:
        current = self.get_model().strip()
        return [current] if current else []

    async def get_models(self) -> list[str]:
        """Run `agy models`, verify exit code 0, and parse stdout TSV first column only."""
        runtime_cfg = self._config_store.get()
        try:
            agy_cmd = resolve_agy_command(runtime_cfg.executable)
        except AgyProviderError as exc:
            logger.warning("agy executable unavailable during get_models(): %s", exc)
            return self._fallback_models()

        proxy = str(self.provider_config.get("proxy") or "").strip()
        env = build_subprocess_env(proxy, disable_auto_update=runtime_cfg.disable_auto_update)

        try:
            returncode, stdout_text, stderr_text = await self._models_runner(
                [*agy_cmd, "models"], env, 25.0
            )
        except Exception as exc:
            logger.warning("Failed to run `agy models`: %s", exc)
            return self._fallback_models()

        if returncode != 0:
            logger.warning(
                "`agy models` exited with %s: %s",
                returncode,
                stderr_text.strip()[:300],
            )
            return self._fallback_models()

        models: list[str] = []
        seen: set[str] = set()
        for raw_line in stdout_text.splitlines():
            if "\t" not in raw_line:
                continue
            slug = raw_line.split("\t", 1)[0].strip()
            if slug and slug not in seen:
                seen.add(slug)
                models.append(slug)

        return models or self._fallback_models()

    @staticmethod
    def _extract_turn_kwargs(kwargs: Mapping[str, Any]) -> tuple[str | None, Any, bool]:
        conversation_id = kwargs.get("conversation_id")
        if not conversation_id:
            conv = kwargs.get("conversation")
            conversation_id = getattr(conv, "cid", None)
        abort_signal = kwargs.get("abort_signal")
        persist = kwargs.get("persist", True) is not False
        return (str(conversation_id) if conversation_id else None), abort_signal, persist

    def _build_progress_sender(
        self,
        session_id: str | None,
        persist: bool,
    ) -> Callable[[str], Awaitable[bool]] | None:
        if not persist or not session_id:
            return None
        if not self._config_store.get().send_pre_tool_progress:
            return None
        consumed = consume_active_llm_event(session_id)
        if consumed is None:
            return None
        event, reply_with_quote = consumed
        if event is None or not callable(getattr(event, "send", None)):
            return None

        sent_count = 0

        async def _send_progress(text: str) -> bool:
            nonlocal sent_count
            cleaned = (text or "").strip()
            if len(cleaned) < 2 or sent_count >= _MAX_PROGRESS_SENDS_PER_TURN:
                return False
            try:
                components: list[Any] = []
                if reply_with_quote:
                    msg_obj = getattr(event, "message_obj", None)
                    msg_id = getattr(msg_obj, "message_id", None) if msg_obj is not None else None
                    reply_cls = getattr(Comp, "Reply", None)
                    if msg_id and reply_cls is not None:
                        components.append(reply_cls(id=str(msg_id)))
                components.append(Comp.Plain(cleaned))
                await event.send(MessageChain(components))
                sent_count += 1
                return True
            except Exception as exc:
                logger.warning("Pre-tool progress send failed for session %s: %s", session_id, exc)
                return False

        return _send_progress

    def _turn_identity(
        self, session_id, persist, conversation_id, abort_signal
    ) -> tuple[str | None, BridgeContext | None]:
        if not persist or not session_id:
            return session_id, None
        runtime = self._config_store.get()
        native = native_turn.claim(self, session_id, conversation_id, abort_signal)
        if native is None:
            session_id = resolve_canonical_session_id(session_id)
            ctx = consume_context(session_id) if runtime.bridge_enabled else None
        else:
            session_id, ctx = native
        if (
            not runtime.bridge_enabled
            or ctx is None
            or ctx.service is None
            or not ctx.service.url
            or ctx.chat_identity(allow_group=runtime.bridge_allow_group_chat) is None
        ):
            return session_id, None
        return session_id, ctx

    async def text_chat(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: Any = None,
        contexts: Sequence[Any] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: Any = None,
        model: str | None = None,
        extra_user_content_parts: Sequence[Any] | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Execute a non-streaming turn via AgyProcessPool."""
        summary_step = None
        if (
            contexts
            and request_max_retries == 1
            and not kwargs
            and tool_choice == "auto"
            and all(
                x is None
                for x in (
                    prompt,
                    session_id,
                    image_urls,
                    audio_urls,
                    func_tool,
                    system_prompt,
                    tool_calls_result,
                    model,
                    extra_user_content_parts,
                )
            )
        ):
            result, summary_step = await summary.handle(
                self, contexts, request_max_retries, self.get_model()
            )
            if result is not None:
                return result
        del func_tool, tool_calls_result, tool_choice
        conversation_id, abort_signal, persist = self._extract_turn_kwargs(kwargs)
        provider_id = str(self.provider_config.get("id") or "agy_cli")
        effective_model = (model or "").strip() or self.get_model()
        caption_source = None
        if (
            image_urls
            and (not persist or not session_id)
            and self._config_store.get().call_log_enabled
        ):
            caption_source = _caption_source()
        # AstrBot 4.30 passes an unrelated UUID and no task tag to passive captions.
        # Only use caller identity to suppress work; it can never grant permission.
        runtime = self._config_store.permissions
        if runtime and image_urls and not persist and not contexts and not extra_user_content_parts:
            origin = sys._getframe(1).f_code
            if origin.co_qualname == "GroupChatContext.get_image_caption":
                policies, cid, blocked = runtime.capture()
                profile = policies.select(cid)
                if blocked or (profile and "enable_image_read" in dict(profile.rules)):
                    self._pool.record_skipped_caption(
                        provider_id,
                        effective_model,
                        runtime.blocked_reason if blocked else "caption_disabled",
                        policies.revision,
                        profile=profile,
                        bound=any(key == cid for key, _ in policies.bindings),
                        count=len(image_urls),
                        caption_source=caption_source,
                    )
                    return LLMResponse(role="assistant", completion_text="")
        effective_session_id, bridge = self._turn_identity(
            session_id, persist, conversation_id, abort_signal
        )

        offset, resumed, progress = 0, None, None
        rounds = None
        if persist and prompt is None:
            if not image_urls and not audio_urls:
                rounds = native_turn.replay_rounds(
                    self, session_id, conversation_id, abort_signal, contexts
                )
            contexts, offset, resumed, progress = native_turn.steering_input(
                self, session_id, conversation_id, abort_signal, contexts
            )
        source_binding = acquire_attachment_sources(
            effective_session_id,
            conversation_id=conversation_id,
            prompt=prompt,
            contexts=contexts[:-offset] if offset and resumed else contexts,
            resumed=resumed,
            extra_user_content_parts=extra_user_content_parts,
            conversation_id_supplied="conversation_id" in kwargs or "conversation" in kwargs,
        )
        try:
            if progress is None:
                progress = self._build_progress_sender(effective_session_id, persist)
            response = await self._pool.run_turn(
                provider_id=provider_id,
                provider_config=self.provider_config,
                prompt=prompt,
                session_id=effective_session_id,
                conversation_id=conversation_id,
                caption_source=caption_source,
                summary=summary_step,
                image_urls=image_urls,
                audio_urls=audio_urls,
                attachment_sources=source_binding.sources if source_binding else (),
                proactive_attachments=native_turn.proactive_attachments(
                    self, session_id, conversation_id, abort_signal, source_binding
                )
                if persist and prompt is None
                else (),
                attachment_notices=source_binding.notices if source_binding else (),
                attachment_notice_origins=source_binding.resolved_notice_origins()
                if source_binding
                else (),
                attachment_notice_request_id=source_binding.notice_request_id
                if source_binding
                else None,
                attachment_notice_conversation_id=(
                    source_binding.conversation_id if source_binding else conversation_id
                ),
                contexts=contexts,
                replay_rounds=rounds,
                attachment_offset=offset if source_binding and resumed else 0,
                system_prompt=system_prompt,
                model=effective_model,
                extra_user_content_parts=extra_user_content_parts,
                request_max_retries=request_max_retries,
                abort_signal=abort_signal,
                persist=persist,
                on_progress_text=progress,
                bridge_context=bridge,
                debounce_seconds=native_turn.debounce_delay(
                    self, session_id, conversation_id, abort_signal
                )
                if persist and session_id
                else 0,
                is_stream=False,
            )
            if response.role == "err":
                response.completion_text = sanitize_internal_media_paths(
                    response.completion_text,
                    known_media_roots=self._known_media_roots(),
                )
            release_attachment_sources(source_binding)
            return response
        except asyncio.CancelledError:
            if persist:
                native_turn.preserve_for_steering(
                    self, session_id, conversation_id, abort_signal, source_binding, progress
                )
            release_attachment_sources(source_binding)
            raise
        except Exception as exc:
            if abort_signal is not None and abort_signal.is_set():
                release_attachment_sources(source_binding)
            detail = (
                sanitize_internal_media_paths(
                    str(exc), known_media_roots=self._known_media_roots()
                ).strip()
                or "agy 执行失败"
            )
            raise AgyProviderError(detail) from exc

    async def text_chat_stream(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: Any = None,
        contexts: Sequence[Any] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: Any = None,
        model: str | None = None,
        extra_user_content_parts: Sequence[Any] | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[LLMResponse, None]:
        """Execute a streaming turn via AgyProcessPool."""
        del func_tool, tool_calls_result, tool_choice
        conversation_id, abort_signal, persist = self._extract_turn_kwargs(kwargs)
        effective_session_id, bridge = self._turn_identity(
            session_id, persist, conversation_id, abort_signal
        )
        provider_id = str(self.provider_config.get("id") or "agy_cli")
        effective_model = (model or "").strip() or self.get_model()

        offset, resumed, progress = 0, None, None
        rounds = None
        if persist and prompt is None:
            if not image_urls and not audio_urls:
                rounds = native_turn.replay_rounds(
                    self, session_id, conversation_id, abort_signal, contexts
                )
            contexts, offset, resumed, progress = native_turn.steering_input(
                self, session_id, conversation_id, abort_signal, contexts
            )
        source_binding = acquire_attachment_sources(
            effective_session_id,
            conversation_id=conversation_id,
            prompt=prompt,
            contexts=contexts[:-offset] if offset and resumed else contexts,
            resumed=resumed,
            extra_user_content_parts=extra_user_content_parts,
            conversation_id_supplied="conversation_id" in kwargs or "conversation" in kwargs,
        )
        try:
            async with contextlib.aclosing(
                self._pool.stream_turn(
                    provider_id=provider_id,
                    provider_config=self.provider_config,
                    prompt=prompt,
                    session_id=effective_session_id,
                    conversation_id=conversation_id,
                    image_urls=image_urls,
                    audio_urls=audio_urls,
                    attachment_sources=source_binding.sources if source_binding else (),
                    proactive_attachments=native_turn.proactive_attachments(
                        self, session_id, conversation_id, abort_signal, source_binding
                    )
                    if persist and prompt is None
                    else (),
                    attachment_notices=source_binding.notices if source_binding else (),
                    attachment_notice_origins=source_binding.resolved_notice_origins()
                    if source_binding
                    else (),
                    attachment_notice_request_id=source_binding.notice_request_id
                    if source_binding
                    else None,
                    attachment_notice_conversation_id=(
                        source_binding.conversation_id if source_binding else conversation_id
                    ),
                    contexts=contexts,
                    replay_rounds=rounds,
                    attachment_offset=offset if source_binding and resumed else 0,
                    system_prompt=system_prompt,
                    model=effective_model,
                    extra_user_content_parts=extra_user_content_parts,
                    request_max_retries=request_max_retries,
                    abort_signal=abort_signal,
                    persist=persist,
                    on_progress_text=None,
                    bridge_context=bridge,
                    debounce_seconds=native_turn.debounce_delay(
                        self, session_id, conversation_id, abort_signal
                    )
                    if persist and session_id
                    else 0,
                    is_stream=True,
                )
            ) as stream:
                async for chunk in stream:
                    if chunk.role == "err":
                        chunk.completion_text = sanitize_internal_media_paths(
                            chunk.completion_text,
                            known_media_roots=self._known_media_roots(),
                        )
                    if not chunk.is_chunk:
                        release_attachment_sources(source_binding)
                    yield chunk
            release_attachment_sources(source_binding)
        except (asyncio.CancelledError, GeneratorExit):
            if persist:
                native_turn.preserve_for_steering(
                    self, session_id, conversation_id, abort_signal, source_binding, progress
                )
            release_attachment_sources(source_binding)
            raise
        except Exception as exc:
            if abort_signal is not None and abort_signal.is_set():
                release_attachment_sources(source_binding)
            detail = (
                sanitize_internal_media_paths(
                    str(exc), known_media_roots=self._known_media_roots()
                ).strip()
                or "agy 执行失败"
            )
            raise AgyProviderError(detail) from exc

    async def test(self, timeout: float = 45.0) -> None:
        """Verify live connectivity; explicitly raise AgyProviderError on error or empty reply."""
        token = _connectivity.set(asyncio.current_task())
        try:
            async with asyncio.timeout(timeout):
                resp = await self.text_chat(
                    prompt="REPLY `PONG` ONLY",
                    session_id=None,
                    request_max_retries=1,
                    persist=False,
                )
        finally:
            _connectivity.reset(token)
        if resp.role == "err" or not (resp.completion_text or "").strip():
            raise AgyProviderError(resp.completion_text or "agy provider returned empty response")
