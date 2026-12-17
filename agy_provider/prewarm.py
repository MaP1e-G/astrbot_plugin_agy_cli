"""One standby budget per runtime. No conversation, event or sender is stored here."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import Context
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from weakref import WeakSet

from astrbot.api import logger

if TYPE_CHECKING:
    from .bridge_service import BridgeService
    from .config import EffectiveProviderOptions, PluginRuntimeConfig, ResolvedCliModelEffort
    from .runner import AgyProcessPool, SessionHandle, _TurnSecuritySetup
    from .search_guard import SearchGuard


@dataclass(frozen=True, slots=True, repr=False)
class Launch:
    provider_id: str
    model: str
    resolved: ResolvedCliModelEffort
    options: EffectiveProviderOptions
    command: tuple[str, ...]
    guard: SearchGuard | None
    sources: tuple[tuple[str, str], ...]
    images: bool
    bridge: BridgeService | None
    tools: tuple[str, ...]
    revision: int
    generation: int

    def signature(self, cfg, setup):
        from .config import compute_config_sig

        return compute_config_sig(
            effective_model=self.model,
            cli_model=self.resolved.cli_model,
            cli_effort=self.resolved.cli_effort,
            proxy=self.options.proxy,
            agent=self.options.agent,
            sandbox=cfg.sandbox,
            disable_auto_update=cfg.disable_auto_update,
            disable_slash_commands=bool(self.guard) or cfg.disable_slash_commands,
            settings_hash=setup.settings_hash,
            mcp_sources_hash=setup.mcp_sources_hash,
            bridge_enabled_for_turn=self.bridge is not None,
            effective_bridge_tools=self.tools,
        )


@dataclass(slots=True, eq=False)
class Entry:
    owner: AgyProcessPool
    launch: Launch = field(repr=False)
    pinned: bool
    requested_at: float
    source: str
    ready_at: float | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    ready: tuple[SessionHandle, _TurnSecuritySetup] | None = None
    deadline: float | None = None


class StandbyPool:
    """All reservations and transfers are synchronous on the host's event loop."""

    def __init__(self):
        # Providers share the same media and settings roots. A busy provider must
        # not prune another provider's idle session or unused standby directory.
        self.owners: WeakSet[AgyProcessPool] = WeakSet()
        self.entries: OrderedDict[tuple[AgyProcessPool, Launch], Entry] = OrderedDict()
        self._jobs: set[Entry] = set()
        self._pins: set[tuple[AgyProcessPool, Launch]] = set()

    def counts(self, owner):
        items = [v for v in self.entries.values() if v.owner is owner]
        ready = sum(bool(v.ready and v.ready[0].alive) for v in items)
        return {"ready": ready, "starting": sum(v.ready is None for v in items)}

    def _remove(self, key):
        entry = self.entries.pop(key)
        entry.done.set()
        return entry

    def request(
        self,
        owner,
        launch: Launch,
        cfg: PluginRuntimeConfig,
        *,
        pin=False,
        warm_hit=False,
        claimed=False,
    ) -> str:
        if not owner.standby_allowed(launch, cfg):
            return "inactive"
        key = (owner, launch)
        if pin:
            self._pins.add(key)
        pinned = key in self._pins
        if current := self.entries.get(key):
            current.pinned |= pinned
            if current.ready is None or self._usable(current):
                self.entries.move_to_end(key)
                return "pending" if current.ready is None else "exists"
            self._remove(key)
        replaced = False
        if len(self.entries) >= cfg.prewarm_capacity:
            # A follow-up can refresh recency, but should not churn a full pool.
            if warm_hit and not pinned:
                return "full"
            victim = next(
                (k for k, v in self.entries.items() if not v.pinned and (pinned or v.ready)), None
            )
            if victim is None:
                return "full"
            self._remove(victim)
            replaced = True
        # Wait for retired processes to exit before starting replacements.
        retiring = [v.task for v in self._jobs if v.done.is_set() and v.task]
        source = "startup" if pin else "claim" if claimed else "success"
        entry = Entry(owner, launch, pinned, owner._clock(), source)
        self.entries[key] = entry
        self._jobs.add(entry)
        entry.task = asyncio.create_task(self._run(entry, cfg, retiring), context=Context())
        entry.task.add_done_callback(lambda _: self._jobs.discard(entry), context=Context())
        return "rotated" if replaced else "scheduled"

    @staticmethod
    def _usable(entry):
        return entry.ready[0].alive and (
            entry.deadline is None or entry.owner._clock() < entry.deadline
        )

    def take(self, owner, launch, cfg, trace):
        key = (owner, launch)
        entry = self.entries.get(key)
        if entry is None:
            trace["standby"] = (
                "other" if any(e.owner is owner for e in self.entries.values()) else "empty"
            )
            return None
        now = owner._clock()
        trace.update(source=entry.source, pinned=entry.pinned)
        if not entry.ready:
            trace.update(standby="starting", starting_ms=round(1000 * (now - entry.requested_at)))
            return None
        self._remove(key)
        if not self._usable(entry):
            trace["standby"] = "expired" if entry.ready[0].alive else "dead"
            return None
        if not owner.standby_allowed(launch, cfg):
            trace["standby"] = "stale"
            return None
        if entry.ready_at is not None:
            trace.update(
                startup_ms=round(1000 * (entry.ready_at - entry.requested_at)),
                idle_ms=round(1000 * (now - entry.ready_at)),
            )
        # Ownership moves exactly once. A used process never re-enters the pool.
        result, entry.ready = entry.ready, None
        return result

    async def _run(self, entry, cfg, retiring):
        owner, launch = entry.owner, entry.launch
        key = (owner, launch)
        try:
            if retiring:
                await asyncio.wait(retiring)
            if entry.done.is_set() or not owner.standby_allowed(launch, cfg):
                return
            entry.ready = await owner.start_blank(launch, cfg, entry.done)
            entry.ready_at = owner._clock()
            entry.deadline = cfg.idle_deadline(entry.ready_at, prewarm=True)
            while not entry.done.is_set() and owner.standby_allowed(launch, cfg):
                if not self._usable(entry):
                    break
                delay = owner._idle_reap_poll_max_seconds
                if entry.deadline is not None:
                    delay = max(0.01, min(delay, entry.deadline - owner._clock()))
                try:
                    await asyncio.wait_for(entry.done.wait(), delay)
                except TimeoutError:
                    pass
        except Exception as exc:
            if not entry.done.is_set():
                logger.warning("[agy] 预热未完成，聊天仍可正常启动 (%s)", type(exc).__name__)
        finally:
            if self.entries.get(key) is entry:
                self.entries.pop(key)
            if entry.ready:
                await owner.discard_blank(*entry.ready)

    async def clear(self, owner=None):
        for key in list(self._pins):
            if owner is None or key[0] is owner:
                self._pins.remove(key)
        for key in list(self.entries):
            if owner is None or key[0] is owner:
                self._remove(key)
        jobs = [e.task for e in self._jobs if (owner is None or e.owner is owner) and e.task]
        if jobs:
            await asyncio.wait(jobs)
