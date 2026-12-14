"""Execute a turn-scoped local AstrBot tool under the caller's host permissions."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from contextlib import aclosing, nullcontext
from typing import Any

import jsonschema
from astrbot.api import logger
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from mcp.types import CallToolResult, ImageContent, TextContent

from . import bridge_tools
from .bridge_permissions import group_policy_block_reason, host_resource_settings
from .media import format_media_prompt_hint
from .permission_source import tool_route

MAX_TOOL_RESULT_CHARS = 65536


def _result(text: str, error: bool = False) -> dict[str, Any]:
    if len(text) > MAX_TOOL_RESULT_CHARS:
        suffix = "\n[…结果已截断]"
        text = text[: MAX_TOOL_RESULT_CHARS - len(suffix)] + suffix
    return {"content": [{"type": "text", "text": text}], "isError": error}


async def _hook(event, name, *args):
    try:
        from astrbot.core.pipeline.context_utils import call_event_hook
        from astrbot.core.star.star_handler import EventType

        if hook := getattr(EventType, name, None):
            await call_event_hook(event, hook, *args)
    except ImportError:
        return
    except Exception as exc:
        logger.warning("Bridge hook %s failed (%s)", name, type(exc).__name__)


async def _legacy_call(context, callback, method, **params):
    event = context.context.event
    res = callback(context if method == "call" else event, **params)

    def convert(item):
        if isinstance(item, MessageChain) and hasattr(item, "chain"):
            event.set_result(item)
            return None
        return item

    if inspect.isasyncgen(res):
        async with aclosing(res):
            async for item in res:
                yield convert(item)
    else:
        yield convert(await res if inspect.isawaitable(res) else res)


def _call_stream(raw, context, params):
    try:
        from astrbot.core.star.tool_execution import call_local_llm_tool
    except ImportError:
        call_local_llm_tool = _legacy_call
    if (handler := getattr(raw, "handler", None)) is not None:
        method = "decorator_handler"
    elif getattr(type(raw), "call", None) is not getattr(bridge_tools.FunctionTool, "call", None):
        method, handler = "call", raw.call
    else:
        method, handler = "run", raw.run
    sig = list(inspect.signature(handler).parameters.values())[1:]
    if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig):
        params = {
            p.name: params[p.name]
            for p in sig
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            and p.name in params
        }
    try:
        from astrbot.core.utils.plugin_scope import plugin_id_for_callback, plugin_scope

        scope = plugin_scope(
            plugin_id_for_callback(handler, getattr(raw, "handler_module_path", None))
        )
    except ImportError:
        scope = nullcontext()
    return scope, call_local_llm_tool(context, handler, method, **params)


async def _consume(binding, raw, params, check_active):
    text = ""
    is_error = False
    sent = 0
    structured = None
    image_count = 0

    def append(piece):
        nonlocal text
        # Keep a single extra character so _result can mark truncation.
        room = MAX_TOOL_RESULT_CHARS + 1 - len(text)
        if room > 0:
            text += (("\n" if text else "") + piece[:room])[:room]

    scope, stream = _call_stream(raw, binding.run_context, params)
    with scope:
        async with aclosing(stream):
            async for item in stream:
                check_active()
                if item is None:
                    result = binding.event.get_result()
                    binding.event.clear_result()
                    chain = getattr(result, "chain", None)
                    if chain:
                        if binding.content_safety_response_enabled:
                            append("".join(comp.text for comp in chain if isinstance(comp, Plain)))
                            if any(not isinstance(comp, Plain) for comp in chain):
                                append("非文本工具消息已由回复审核拦截。")
                        else:
                            await binding.event.send(
                                MessageChain(chain=chain, type="tool_direct_result")
                            )
                            binding.delivered = True
                            sent += 1
                elif isinstance(item, CallToolResult):
                    is_error |= bool(getattr(item, "is_error", getattr(item, "isError", False)))
                    obj = getattr(
                        item, "structured_content", getattr(item, "structuredContent", None)
                    )
                    if obj is not None:
                        encoded = json.dumps(obj, ensure_ascii=False)
                        if len(encoded) <= MAX_TOOL_RESULT_CHARS:
                            structured = obj
                        if not item.content:
                            append(encoded)
                    for part in item.content:
                        if isinstance(part, TextContent):
                            append(part.text)
                        elif isinstance(part, ImageContent):
                            budget = getattr(binding, "image_budget", None)
                            if budget and not budget.take():
                                if budget.stats is not None:
                                    budget.stats.observe("bridge", allowed=False)
                                append(budget.notice)
                                continue
                            cached = None
                            cache = binding.media_cache
                            if (
                                cache is not None
                                and cache.media_cache_dir == binding.media_cache_dir
                            ):
                                mime = getattr(part, "mime_type", getattr(part, "mimeType", ""))
                                cached = await cache.ingest(f"data:{mime};base64,{part.data}")
                            if budget and budget.stats is not None:
                                budget.stats.observe("bridge", allowed=True, failed=cached is None)
                            if cached:
                                image_count += 1
                                append(
                                    format_media_prompt_hint(
                                        image_count,
                                        cached.relative_path,
                                        read_path=cached.read_path,
                                    )
                                )
                            else:
                                append("工具图片无法读取。")
                elif type(item).__name__ == "ViewResult":
                    append(getattr(item, "text", None) or "交互式视图无法通过聊天工具展示。")
                elif isinstance(item, str):
                    append(item)
                elif isinstance(item, (list, dict, bool, int, float)):
                    append(json.dumps(item, ensure_ascii=False))
                else:
                    append(str(item))
    if sent and not text:
        text = f"工具已执行并直接向用户发送了消息（共 {sent} 条），请勿重复发送相同内容。"
    response = _result(text, is_error)
    if structured is not None:
        response["structuredContent"] = structured
    return response


async def _invoke_locked(binding, tool, params, rpc_cancel_event, deadline):
    def check_active():
        if (
            binding.cancel_event.is_set()
            or rpc_cancel_event.is_set()
            or asyncio.current_task().cancelling()
        ):
            raise asyncio.CancelledError
        if time.monotonic() >= deadline:
            raise TimeoutError

    async with binding.exec_lock:
        check_active()
        context = binding.run_context
        if getattr(context.context, "event", None) is not binding.event:
            return _result("工具上下文身份不匹配。", True)
        host = getattr(context.context, "context", None)
        if getattr(binding, "policy_host", None) is not None and binding.policy_host is not host:
            return _result("工具上下文身份不匹配。", True)
        pins = dict(getattr(binding, "tool_sources", ()))

        def admitted():
            if "bridge_tools:" + tool.name not in pins:
                return True
            inventory = bridge_tools.permission_origins(host.get_llm_tool_manager())
            return bridge_tools.matches_origin(tool.name, inventory, pins, tool)

        if not admitted():
            binding.permission_denied = True
            return _result("工具来源已变更或无法核验。", True)
        raw, manager, key = bridge_tools.unwrap_known_host_tool(tool)
        resources = None
        if raw is tool:
            manager = context.context.context.get_llm_tool_manager()
            # Hosts predating resource permissions authorize through the assembled tool set.
            resources = host_resource_settings()
            if resources is not None:
                key = resources.tool_ref(raw).key
        if getattr(binding, "is_group_chat", False):
            reason = await group_policy_block_reason(tool, manager, resource_key=key)
            check_active()
            if reason:
                binding.permission_denied = True
                return _result(f"群聊工具权限受限 ({reason})。", True)
        checker = getattr(manager, "_check_tool_permission", None)
        if callable(checker):
            if key is None:
                denied = await checker(raw.name, context)
            else:
                denied = await checker(raw.name, context, key)
            check_active()
            if denied is not None:
                binding.permission_denied = True
                return _result("工具权限不足。", True)
        elif (
            manager is None
            or raw is not tool
            or resources is not None
            or hasattr(manager, "_check_tool_permission")
        ):
            return _result("无法核验工具权限。", True)

        with tool_route(host, binding.event, binding.cancel_event, rpc_cancel_event, deadline):
            event = binding.event
            saved = event.get_result()
            response = _result("工具执行未完成。", True)
            try:
                event.clear_result()
                await _hook(event, "OnUsingLLMToolEvent", tool, params)
                event.clear_result()
                check_active()
                if not admitted():
                    binding.permission_denied = True
                    response = _result("工具来源已变更或无法核验。", True)
                    return response
                response = await _consume(binding, raw, params, check_active)
                return response
            finally:
                try:
                    event.clear_result()
                    if (
                        not binding.cancel_event.is_set()
                        and not rpc_cancel_event.is_set()
                        and time.monotonic() < deadline
                        and not asyncio.current_task().cancelling()
                    ):
                        await _hook(
                            event, "OnLLMToolRespondEvent", tool, params, CallToolResult(**response)
                        )
                finally:
                    event.clear_result()
                    if saved is not None:
                        event.set_result(saved)


async def execute_bridge_tool(
    slot, binding, name, arguments, rpc_cancel_event, *, bridge_tool_timeout_seconds=60
):
    """Execute a single admitted call. Cancellation covers the lock, host checks and all I/O."""
    tool = binding.host_tools_by_name.get(name)
    if name not in slot.allowed_tool_names or tool is None or tool.name != name:
        return _result("当前轮次未授权此工具。", True)
    ok, reason = bridge_tools.classify_bridge_tool(tool)
    if not ok:
        return _result(reason, True)
    if not isinstance(arguments, dict):
        return _result("arguments must be an object", True)
    raw, _, _ = bridge_tools.unwrap_known_host_tool(tool)
    deadline = min(
        binding.deadline,
        time.monotonic()
        + min(bridge_tool_timeout_seconds, getattr(raw, "execution_timeout", None) or float("inf")),
    )
    try:
        jsonschema.validate(arguments, raw.parameters or {"type": "object"})
    except (jsonschema.ValidationError, jsonschema.SchemaError) as exc:
        return _result(f"Invalid arguments: {exc.message}", True)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        binding.had_tool_timeout = True
        return _result("工具执行超时。", True)
    if binding.cancel_event.is_set() or rpc_cancel_event.is_set():
        binding.had_tool_cancelled = True
        return _result("工具调用已取消。", True)
    work = asyncio.create_task(_invoke_locked(binding, tool, arguments, rpc_cancel_event, deadline))
    waits = [
        work,
        asyncio.create_task(binding.cancel_event.wait()),
        asyncio.create_task(rpc_cancel_event.wait()),
    ]
    try:
        done, _ = await asyncio.wait(waits, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        if binding.cancel_event.is_set() or rpc_cancel_event.is_set():
            binding.had_tool_cancelled = True
            return _result("工具调用已取消。", True)
        if work not in done or time.monotonic() >= deadline:
            raise TimeoutError
        return work.result()
    except TimeoutError:
        binding.had_tool_timeout = True
        return _result("工具执行超时。", True)
    except asyncio.CancelledError:
        binding.had_tool_cancelled = True
        raise
    except Exception as exc:
        logger.warning("Bridge tool %s failed (%s)", name, type(exc).__name__)
        return _result(f"工具执行失败 ({type(exc).__name__})", True)
    finally:
        for task in waits:
            if not task.done():
                task.cancel()
        # A third-party tool can catch CancelledError. Its task retains the event
        # lock through cleanup, while the RPC still returns within its deadline.
        await asyncio.gather(*waits[1:], return_exceptions=True)
        work.add_done_callback(lambda task: None if task.cancelled() else task.exception())
