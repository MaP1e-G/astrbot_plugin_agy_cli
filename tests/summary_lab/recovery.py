"""Lab-only alternative C1 and injected execution failures."""

import asyncio

from agy_provider.summary_plan import Stop, over, prepare, render, sizes
from agy_provider.turn_stream import PromptFrame, PromptTooLarge

__all__ = ["Stop", "over", "prepare", "recover", "render", "sizes"]


async def _parallel_map(one, indices):
    """Propagate one cause, including a self-cancelled child. Always drain siblings."""
    jobs = [asyncio.create_task(one(i)) for i in indices]
    try:
        return await asyncio.gather(*jobs)
    except Exception:
        # Only consider finished jobs. Cancellation during cleanup is not a root cause.
        errors = [j.exception() for j in jobs if j.done() and not j.cancelled()]
        if any(j.cancelled() for j in jobs):
            raise asyncio.CancelledError() from None
        for kind in (Stop, PromptTooLarge, TimeoutError):
            for error in errors:
                if isinstance(error, kind):
                    raise error from None
        raise
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


async def recover(
    op, source, actual, mode, send, revision, *, timeout=180, parallel=False, reserve=35
):
    """Parent owns no pool slot. send must enforce a stateless, restricted execution policy."""
    if op.started:
        raise Stop("already_attempted")
    if mode not in ("C1", "C2"):
        raise Stop("mode")
    start_revision = revision()

    def check():
        if not op.active or op.abort.is_set():
            raise asyncio.CancelledError()
        if revision() != start_revision:
            raise Stop("permission_changed")

    async with asyncio.timeout(min(timeout, 180)) as timer:
        check()
        plan = await prepare(source, actual, mode)
        if plan is None:
            return None
        check()
        op.started = True

        async def request(index, frame, last):
            check()
            PromptFrame(frame)
            left = timer.when() - asyncio.get_running_loop().time()
            budget = left if last else left - reserve
            if budget <= 0:
                raise TimeoutError("insufficient total budget")
            async with asyncio.timeout(budget):
                result = await send(index, frame, op.abort)
            check()
            if not isinstance(result, str) or not result.strip():
                raise Stop("empty")
            return result.strip()

        async def execute():
            if len(plan.chunks) == 1:
                return await request(0, plan.frame(0, plan.chunks[0]), True)
            if mode == "C2":
                prior = ""
                for i, data in enumerate(plan.chunks):
                    prior = await request(i, plan.frame(i, data, prior), i + 1 == len(plan.chunks))
                return prior

            async def one(i):
                return await request(i, plan.frame(i, plan.chunks[i]), False)

            indices = range(len(plan.chunks))
            if parallel:
                values = await _parallel_map(one, indices)
            else:
                values = [await one(i) for i in indices]
            data = "\n".join(f"摘要 {i + 1}：{value}" for i, value in enumerate(values))
            return await request(-1, plan.frame(-1, data), True)

        work = asyncio.create_task(execute())
        stop = asyncio.create_task(op.abort.wait())
        try:
            await asyncio.wait([work, stop], return_when=asyncio.FIRST_COMPLETED)
            check()
            return work.result()
        finally:
            work.cancel()
            stop.cancel()
            await asyncio.gather(work, stop, return_exceptions=True)
