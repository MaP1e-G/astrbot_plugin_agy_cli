"""Bind an AstrBot native turn to its provider calls, including steering restarts.

AstrBot 4.30 keeps only text in FollowUpTicket. Observe accepted inputs on the
individual turn while the sender is still available. Never patch the host class
or reconstruct authorization from text, bare session IDs or a matching role.
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from astrbot.api import logger

from .bridge_context import BridgeContext, event_identity
from .scheduling import TurnWindow

_current: ContextVar[NativeTurn | None] = ContextVar("agy_native_turn", default=None)


@dataclass(slots=True, repr=False)
class NativeTurn:
    turn: Any
    runner: Any
    run: Any
    event: Any
    origin: str
    bridge: BridgeContext | None
    identity: Any = None
    observed: list[Any] = field(default_factory=list)
    last_claim: int = -1
    observer: Any = None
    retry: tuple[Any, Any, Any] | None = None
    closed: bool = False
    window: TurnWindow = field(default_factory=TurnWindow)

    def observe(self):
        # Do not overwrite another plugin's per-instance customization.
        turn = self.turn
        if "steer" in vars(turn):
            return
        original = turn.steer

        def steer(input):
            receipt = original(input)
            if receipt is not None and not self.closed and self.identity:
                try:
                    if (
                        input.content is None
                        and input.event.unified_msg_origin == self.origin
                        and input.permissions == turn.input.permissions
                        and event_identity(input.event, allow_group=True) == self.identity
                    ):
                        self.observed.append(receipt)
                    else:
                        # Mixed authors can remain in the context for the entire run.
                        self.bridge = None
                except Exception:
                    self.bridge = None
            return receipt

        turn.steer = steer
        self.observer = steer

    def close(self):
        self.closed = True
        self.retry = None
        self.bridge = None
        self.observed.clear()
        if self.observer and getattr(self.turn, "steer", None) is self.observer:
            del self.turn.steer
        self.observer = None

    def matches(self, provider, sid, cid, signal):
        turn, runner = self.turn, self.runner
        request = runner.req
        expected_cid = getattr(request.conversation, "cid", None)
        return not (
            self.closed
            or turn.done
            or turn.cancellation_requested
            or turn.session.active_turn is not turn
            or turn.session._runner is not runner
            or runner.run_context is not self.run
            or runner.provider is not provider
            or signal is None
            or signal is not runner._abort_signal
            or signal.is_set()
            or self.run.context.event is not self.event
            or turn.input.event is not self.event
            or not self.event._execution_active
            or self.event.unified_msg_origin != self.origin
            or turn.session.umo != self.origin
            or sid != request.session_id
            or not sid
            or cid != (str(expected_cid) if expected_cid else None)
        )

    def verified_inputs(self):
        runner, turn = self.runner, self.turn
        seq = getattr(runner, "_follow_up_seq", None)
        receipts = getattr(turn.session, "_steering", None)
        return not (
            type(seq) is not int
            or not isinstance(receipts, list)
            or seq != len(self.observed)
            or seq != len(receipts)
            or any(
                not ticket.consumed or receipt is not self.observed[i] or ticket.seq != i
                for i, (ticket, receipt) in enumerate(receipts)
            )
            or not self.identity
            or event_identity(self.event, allow_group=True) != self.identity
            or self.run.context.permissions != turn.input.permissions
        )

    def claim(self, provider, sid, cid, signal):
        if not self.matches(provider, sid, cid, signal):
            return sid, None
        runner = self.runner

        # The native origin is authoritative even if Bridge must stay unavailable.
        bridge = self.bridge
        if bridge is None or not bridge.proven or self.origin not in bridge.keys:
            return self.origin, None
        seq = getattr(runner, "_follow_up_seq", None)
        if (
            not self.verified_inputs()
            or seq <= self.last_claim
            or bridge.chat_identity(allow_group=True) != self.identity
            or bridge.service is not provider._config_store.bridge_service
        ):
            return self.origin, None
        self.last_claim = seq
        tools = getattr(self.run.tools, "tools", ())
        active = {t.name: t for t in tools if bridge.host_tools_by_name.get(t.name) is t}
        return self.origin, replace(bridge, host_tools_by_name=active, consumed=True)


def begin(event, run, bridge, managed):
    """Use only a live main turn. Older hosts retain the one-shot bindings."""
    turn = getattr(getattr(run, "context", None), "_output_turn", None)
    session = getattr(turn, "session", None)
    runner = getattr(session, "_runner", None)
    if (
        not getattr(session, "is_main", False)
        or getattr(session, "active_turn", None) is not turn
        or getattr(runner, "run_context", None) is not run
        or not managed(getattr(runner, "provider", None))
        or getattr(run.context, "event", None) is not event
        or not getattr(event, "_execution_active", False)
        or not getattr(event, "unified_msg_origin", None)
    ):
        return False
    scope = NativeTurn(turn, runner, run, event, event.unified_msg_origin, bridge)
    _current.set(scope)
    try:
        scope.identity = event_identity(event, allow_group=True)
        if scope.identity:
            scope.observe()
    except Exception:
        logger.debug("Native steering identity observation unavailable", exc_info=True)
    return True


def end(run):
    scope = _current.get()
    if scope is not None and scope.run is run:
        scope.close()
        _current.set(None)


def preserve_for_steering(provider, sid, cid, signal, binding, progress):
    """Hand off one cancelled invocation only to this runner's pending restart."""
    scope = _current.get()
    if scope is None:
        return
    try:
        if (
            scope.matches(provider, sid, cid, signal)
            and scope.runner._steering_signal.is_set()
            and scope.runner._pending_follow_ups
            and len(scope.observed) == scope.runner._follow_up_seq
        ):
            # Revoke the shared original as usual. The private copy still has
            # to pass request/list identity and content checks on the retry.
            source = None
            if binding and not binding.consumed and binding.request is scope.runner.req:
                source = replace(binding)
            scope.retry = (provider, source, progress)
    except Exception:
        logger.debug("No pending native steering restart", exc_info=True)


def steering_input(provider, sid, cid, signal, contexts):
    """Recover temporary text markers lost in AstrBot's provider serialization.

    After steering, the request extras belong to the first user message, while
    each continuation can have its own temporary parts. Only copy flags from
    the exact live user suffix. Never import text or media from the runner.
    """
    scope = _current.get()
    if scope is None or not contexts:
        return contexts, 0, None, None
    try:
        if not scope.matches(provider, sid, cid, signal) or not scope.runner._follow_up_seq:
            return contexts, 0, None, None
        live = scope.run.messages
        if len(live) != len(contexts) or not live[-1]._turn_continuation:
            return contexts, 0, None, None
        result = list(contexts)
        for i in reversed(range(len(live))):
            message, sent = live[i], contexts[i]
            if (
                message.role != "user"
                or message._no_save
                or not isinstance(sent, dict)
                or message.model_dump() != sent
            ):
                return contexts, 0, None, None
            if isinstance(message.content, list):
                parts = list(sent["content"])
                for j, part in enumerate(message.content):
                    if part.type == "text" and part._no_save:
                        parts[j] = {**parts[j], "_no_save": True}
                result[i] = {**sent, "content": parts}
            if not message._turn_continuation:
                # The first user message owns the attachments. The continuation
                # suffix only supplies text, even if it resembles a file notice.
                retry, scope.retry = scope.retry, None
                if retry and retry[0] is provider and scope.verified_inputs():
                    return result, len(live) - 1 - i, retry[1], retry[2]
                return result, 0, None, None
    except Exception:
        logger.debug("Native steering markers unavailable", exc_info=True)
    return contexts, 0, None, None


def proactive_attachments(provider, sid, cid, signal, binding):
    """Authorize missing media only on its owning native group request."""
    scope = _current.get()
    if scope is None or not binding or not binding.proactive:
        return ()
    try:
        if (
            scope.matches(provider, sid, cid, signal)
            and binding.request is scope.runner.req
            and binding.proactive_event is scope.event
            and scope.verified_inputs()
            and scope.identity.group_origin == scope.origin
        ):
            return binding.proactive
    except (AttributeError, TypeError, ValueError, IndexError):
        logger.debug("Proactive attachment provenance unavailable")
    return ()


def debounce_delay(provider, sid, cid, signal):
    scope = _current.get()
    if scope is None:
        return 0
    try:
        runtime = provider._config_store
        if runtime.schedule is None or not scope.matches(provider, sid, cid, signal):
            return 0
        event = scope.event
        seq = getattr(scope.runner, "_follow_up_seq", None)
        if type(seq) is not int or getattr(event, "event_kind", "message") != "message":
            return 0
        schedule = runtime.schedule.state
        rule = schedule.default
        if schedule.overrides:
            try:
                manager = runtime.permissions.host.astrbot_config_mgr
                profile = manager.get_conf_info(scope.origin)["id"]
                rule = schedule.overrides.get(profile, rule)
            except Exception:
                logger.debug("Using global chat delay: profile unavailable", exc_info=True)
        return scope.window.delay(seq, rule, time.monotonic())
    except Exception:
        logger.debug("Native chat schedule unavailable", exc_info=True)
        return 0


def claim(provider, sid, cid, signal):
    scope = _current.get()
    if scope is None:
        return None
    try:
        return scope.claim(provider, sid, cid, signal)
    except (AttributeError, TypeError, ValueError, IndexError):
        logger.debug("Native turn evidence unavailable", exc_info=True)
        return sid, None
