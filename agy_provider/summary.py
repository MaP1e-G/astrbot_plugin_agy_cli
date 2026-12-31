"""Verified native compaction. Never borrow a chat session or a parent pool slot."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import NamedTuple

from astrbot.api import logger
from astrbot.core.provider.entities import LLMResponse

from . import summary_source as source
from .config import AgyProviderError, RuntimeConfigStore, resolve_effective_provider_options
from .permission_source import config_id
from .summary_plan import Stop, prepare
from .turn_stream import PromptFrame, PromptTooLarge, _merge_token_usage


class Revision(NamedTuple):
    generation: int
    runtime: int
    closed: bool
    status: str
    generation_id: str | None
    revision: int
    config_id: str | None


def revision(config: RuntimeConfigStore) -> Revision | None:
    runtime = config.permissions
    if runtime is None:
        return None
    store = runtime.store
    state = store.state
    return Revision(
        config.generation,
        id(runtime),
        store.closed,
        state.status,
        state.generation,
        state.policies.revision,
        config_id(runtime.host),
    )


@dataclass(frozen=True, slots=True)
class SummaryStep:
    op: source.Operation
    info: dict

    @property
    def restricted(self):
        return self.info["part"] > 0

    def check(self, config):
        if not self.restricted:
            return
        if not self.op.active or self.op.abort.is_set():
            raise asyncio.CancelledError()
        if time.monotonic() >= self.op.deadline:
            raise TimeoutError("摘要总时限已到")
        snapshot = revision(config)
        if (
            not snapshot
            or snapshot.closed
            or snapshot.status not in ("new", "ok", "backup")
            or snapshot != self.op.baseline
        ):
            raise AgyProviderError("summary_permission_changed")


@asynccontextmanager
async def _deadline(abort, remaining):
    # Keep the host Task identity. A queued pool request must also wake on abort.
    async with asyncio.timeout(remaining) as timer:

        async def wake():
            await abort.wait()
            if not timer.expired():
                timer.reschedule(asyncio.get_running_loop().time())

        watcher = asyncio.create_task(wake())
        try:
            yield
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


async def handle(provider, contexts, retries, model):
    """Return a recovered response or a diagnostic label for the ordinary call."""
    op = source.current.get()
    if op is None or op.provider is not provider:
        return None, None
    if op.active and op.owner is asyncio.current_task() and op.abort.is_set():
        raise asyncio.CancelledError()
    if op.started and op.active and op.owner is asyncio.current_task():
        # Never turn a failed restricted attempt back into an unrestricted text retry.
        raise AgyProviderError("summary_already_attempted")
    try:
        verified = source.identify(
            op, provider, {"contexts": contexts, "request_max_retries": retries}
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None, None
    pool = provider.pool
    cfg = provider._config_store
    info = dict(
        id=op.stamp, attempt=int(verified.retry), rounds=len(verified.rounds), part=0, parts=0
    )
    if not verified.retry:
        op.baseline = revision(cfg)
        options = resolve_effective_provider_options(provider.provider_config, cfg.get())
        op.deadline = min(op.deadline, time.monotonic() + options.timeout)
    try:
        plan = await prepare(verified, contexts, "C2", metrics=info)
    except Stop as exc:
        if not info.get("overflow"):
            # Unsupported projections have no proof of overflow. Retain the normal byte guards.
            return None, SummaryStep(op, dict(info, reason=str(exc)))
        op.started = True
        pool.record_summary_stop(provider.provider_config, model, info, str(exc))
        raise AgyProviderError(f"摘要无法完整分段 ({exc})") from exc
    if plan is None:
        return None, SummaryStep(op, info)

    op.started = True
    count = len(plan.chunks)
    info["parts"] = count
    prior = ""
    usage = None
    try:
        for index, chunk in enumerate(plan.chunks):
            in_pool = False
            step = SummaryStep(op, dict(info, part=index + 1))
            step.check(cfg)
            frame = plan.frame(index, chunk, prior)
            PromptFrame(frame)
            remaining = op.deadline - time.monotonic() - (35 if index + 1 < count else 0)
            if remaining <= 0:
                raise TimeoutError("摘要剩余时间不足")
            async with _deadline(op.abort, remaining):
                in_pool = True
                response = await pool.run_turn(
                    provider_id=str(provider.provider_config.get("id") or "agy_cli"),
                    provider_config=provider.provider_config,
                    model=model,
                    prompt=frame,
                    persist=False,
                    abort_signal=op.abort,
                    request_max_retries=1,
                    summary=step,
                )
            in_pool = False
            step.check(cfg)
            prior = (response.completion_text or "").strip()
            if response.role != "assistant" or not prior:
                raise AgyProviderError("summary_empty")
            if response.usage:
                usage = _merge_token_usage(usage, response.usage)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if op.abort.is_set():
            raise asyncio.CancelledError() from exc
        reason = (
            "timeout"
            if isinstance(exc, TimeoutError)
            else "byte_limit"
            if isinstance(exc, PromptTooLarge)
            else "permission_changed"
            if str(exc) == "summary_permission_changed"
            else "child_failed"
        )
        if not in_pool:
            pool.record_summary_stop(provider.provider_config, model, step.info, reason)
        logger.warning(
            "[agy] AstrBot 摘要恢复未完成，操作 %s，第 %d/%d 段，原因 %s。未交付局部摘要。",
            op.stamp,
            index + 1,
            count,
            reason,
        )
        raise AgyProviderError(f"摘要恢复失败 ({reason})") from exc
    return LLMResponse(role="assistant", completion_text=prior, usage=usage), None
