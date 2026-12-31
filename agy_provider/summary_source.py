"""Verify the native compressor's actual request without guessing purpose from content."""

import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import uuid4

from astrbot.api import logger

try:
    from astrbot.core.agent.context.compressor import LLMSummaryCompressor
    from astrbot.core.agent.context.manager import ContextManager
    from astrbot.core.agent.message import Message, dump_messages
    from astrbot.core.agent.runners.base import AgentState
    from astrbot.core.provider.modalities import sanitize_contexts_by_modalities as sanitize
except ImportError:  # Older hosts have no verifiable compressor.
    ContextManager = None


@dataclass(frozen=True, slots=True)
class Source:
    systems: tuple[dict, ...]
    rounds: tuple[tuple[dict, ...], ...]
    instruction: dict
    retry: bool


class Unverified(ValueError):
    pass


def meta(m):
    ids = tuple(x.get("id") if isinstance(x, dict) else x.id for x in m.tool_calls or ())
    return (m.role, m._no_save, m._turn_continuation, m.tool_call_id, ids)


@dataclass(slots=True)
class Operation:
    raw: tuple = field(repr=False)
    comp: object = field(repr=False)
    abort: asyncio.Event
    limited: bool
    active: bool = True
    started: bool = False
    deadline: float = field(default_factory=lambda: time.monotonic() + 180)
    baseline: tuple | None = None
    expected_retry: list | None = field(default=None, init=False, repr=False)
    stamp: str = field(default_factory=lambda: uuid4().hex)
    owner: object = field(default_factory=asyncio.current_task, repr=False)
    metadata: tuple = field(init=False, repr=False)
    provider: object = field(init=False, repr=False)
    instruction: str = field(init=False, repr=False)
    modalities: tuple = field(init=False)

    def __post_init__(self):
        self.metadata = tuple(map(meta, self.raw))
        self.provider = self.comp.provider
        self.modalities = tuple(self.provider.provider_config["modalities"])
        self.instruction = (
            "Generate a summary of our previous conversation history.\n"
            f"<extra_instruction>\n{self.comp.instruction_text}\n\n"
            f"{self.comp.TASK_CONTINUATION_INSTRUCTION}</extra_instruction>\n"
            "Respond ONLY with the summary content, without any additional text or formatting."
        )


current = ContextVar("summary_operation", default=None)


def begin(event, run):
    if ContextManager is None:
        return
    turn = getattr(getattr(run, "context", None), "_output_turn", None)
    session = getattr(turn, "session", None)
    runner = getattr(session, "_runner", None)
    if runner is None or not (
        getattr(session, "is_main", False)
        and getattr(session, "active_turn", None) is turn
        and getattr(runner, "run_context", None) is run
        and getattr(run.context, "event", None) is event
        and getattr(getattr(turn, "input", None), "event", None) is event
        and getattr(event, "_execution_active", False)
        and getattr(event, "unified_msg_origin", None)
        and getattr(session, "umo", None) == event.unified_msg_origin
    ):
        return
    try:
        restore = install(runner, turn)
        if restore:
            _installed.set((run, restore))
    except (AttributeError, TypeError, ImportError):
        logger.debug("[agy] Native summary observer unavailable", exc_info=True)


_installed = ContextVar("agy_summary_observer", default=None)


def end(run):
    binding = _installed.get()
    if binding and binding[0] is run:
        binding[1]()
        _installed.set(None)


def install(runner, turn):
    from .provider import AgyCliProvider

    manager = runner.request_context_manager
    comp = manager.compressor
    if (
        type(manager) is not ContextManager
        or "process" in vars(manager)
        or manager.config.custom_compressor is not None
        or type(comp) is not LLMSummaryCompressor
        or not isinstance(comp.provider, AgyCliProvider)
        or not turn.session.is_main
    ):
        return None
    run = runner.run_context
    original = manager.process
    live = True

    async def observed(messages, *args, **kwargs):
        if (
            not live
            or getattr(runner, "state", None) != AgentState.RUNNING
            or getattr(turn.session, "active_turn", None) is not turn
            or getattr(turn.session, "_runner", None) is not runner
            or runner.run_context is not run
            or runner.request_context_manager is not manager
            or runner.run_context.messages is not messages
            or manager.compressor is not comp
            or manager.config.custom_compressor is not None
            or manager.config.max_context_tokens <= 0
            or not getattr(run.context.event, "_execution_active", False)
            or not isinstance(getattr(runner, "_abort_signal", None), asyncio.Event)
        ):
            return await original(messages, *args, **kwargs)
        try:
            op = Operation(
                tuple(messages),
                comp,
                runner._abort_signal,
                getattr(manager.config, "enforce_max_turns", -1) != -1,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return await original(messages, *args, **kwargs)
        token = current.set(op)
        try:
            return await original(messages, *args, **kwargs)
        finally:
            op.active = False
            op.raw = ()
            op.expected_retry = None
            op.owner = None
            current.reset(token)

    manager.process = observed

    def restore():
        nonlocal live
        live = False
        if vars(manager).get("process") is observed:
            del manager.process

    return restore


def _project(op, retry):
    # Keep one slot per original record, including removed tools and temporary messages.
    for m in op.raw:
        if m._no_save:
            yield None
            continue
        clean = Message.model_validate(dump_messages([m])[0])
        items, _ = sanitize([clean], list(op.modalities))
        if retry:
            items, _ = sanitize(items, ["text", "tool_use"])
        if len(items) > 1:
            raise Unverified("non_local_projection")
        yield items[0] if items else None


def _start(m):
    return m.role == "user" and not m._turn_continuation and not m._no_save


def _match(op, actual, retry):
    raw = op.raw
    if not actual or actual[-1] != Message(role="user", content=op.instruction).model_dump():
        raise Unverified("instruction")
    proj = list(_project(op, retry))
    base = next((i for i, m in enumerate(raw) if m.role != "system"), len(raw))
    visible = [d for d in proj[:base] if d is not None]
    if list(actual[: len(visible)]) != visible:
        raise Unverified("system")
    systems = tuple(actual[: len(visible)])
    while base < len(raw) and raw[base]._no_save and not raw[base].tool_calls:
        base += 1
    body = tuple(actual[len(visible) : -1])
    ack = Message(role="assistant", content="Acknowledged.").model_dump()
    # Consider both interpretations of a literal acknowledgement. Stop at two witnesses.
    found = None
    reason = "mismatch"
    # Bound pathological repeated prefixes when the host may have pre-truncated.
    comparisons = max(10000, 8 * len(raw))
    for a in range(base, len(raw)):
        if not op.limited and a != base:
            break
        if not _start(raw[a]):
            continue
        j = 0
        last = None
        pending = set()
        closed = False
        cuts = [0]
        for i in range(a, len(raw)):
            comparisons -= 1
            if comparisons < 0:
                raise Unverified("ambiguous")
            msg = raw[i]
            role, temporary, continuation, tool_id, ids = op.metadata[i]
            if role == "user":
                if pending:
                    reason = "tool_gap"
                    break
                if not temporary and not continuation and closed and j > cuts[-1]:
                    cuts.append(j)
                closed = False
            elif role == "assistant":
                if pending or len(set(ids)) != len(ids) or not all(ids):
                    reason = "tool_order"
                    break
                pending.update(ids)
                closed = not pending and not temporary and proj[i] is not None
            elif role == "tool":
                if tool_id not in pending:
                    reason = "orphan_tool"
                    break
                pending.remove(tool_id)
                closed = not pending and not temporary and proj[i] is not None
            else:
                break
            if not msg._no_save:
                last = msg.role
            if proj[i] is not None:
                if j >= len(body) or proj[i] != body[j]:
                    break
                j += 1
            # Complete old rounds, or the prefix preceding the final tool batch.
            if i + 1 < len(raw) and not (_start(raw[i + 1]) or raw[i + 1].tool_calls):
                continue
            if not j or not (
                j == len(body) if last == "assistant" else j + 1 == len(body) and body[j] == ack
            ):
                continue
            if pending:
                reason = "incomplete"
                continue
            if found is not None:
                raise Unverified("ambiguous")
            found = (*cuts, j)
    if found is None:
        raise Unverified(reason)
    cuts = found
    # Only the actually delivered dictionaries can become input. Synthetic ack is excluded.
    return Source(
        systems, tuple(body[x:y] for x, y in zip(cuts, cuts[1:], strict=False)), actual[-1], retry
    )


def identify(op, p, kw):
    if not op or not op.active or op.abort.is_set() or p is not op.provider:
        raise Unverified("outside")
    if op.owner is not asyncio.current_task():
        raise Unverified("other_task")
    if set(kw) != {"contexts", "request_max_retries"} or kw["request_max_retries"] != 1:
        raise Unverified("shape")
    if (
        op.comp.provider is not p
        or tuple(p.provider_config["modalities"]) != op.modalities
        or op.metadata != tuple(map(meta, op.raw))
    ):
        raise Unverified("changed")
    actual = kw["contexts"]
    if op.expected_retry is not None:
        expected, op.expected_retry = op.expected_retry, None
        if actual != expected:
            raise Unverified("retry_changed")
        return _match(op, actual, True)
    source = _match(op, actual, False)
    if hasattr(ContextManager, "_run_compression"):
        text_only, stats = sanitize(actual, ["text", "tool_use"])
        if stats.fixed_image_blocks or stats.fixed_audio_blocks:
            op.expected_retry = text_only
    return source
