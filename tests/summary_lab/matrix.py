"""Run with the desktop interpreter and a local AstrBot app directory."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.summary_lab import probe  # noqa: E402, I001

from astrbot.core.agent.message import load_messages  # noqa: E402

from agy_provider.turn_stream import PromptTooLarge  # noqa: E402
from tests.summary_lab.recovery import Stop, over, prepare, recover, render, sizes  # noqa: E402
from tests.summary_lab.source import Operation, Source, Unverified, identify  # noqa: E402


def user(text):
    return {"role": "user", "content": text}


def answer(text):
    return {"role": "assistant", "content": text}


def sample(n=90, chars=1000):
    rows = tuple((user(f"R{i:03}-" + "群" * chars), answer("ok")) for i in range(n))
    src = Source((), rows, user("总结讨论"), False)
    actual = [m for row in rows for m in row] + [src.instruction]
    return src, actual


async def boundaries():
    def check(raw, delivered, *, limited=False, error=None, parts=1, mutate=False):
        provider = NS(provider_config={"modalities": ["text", "image"]})
        op = Operation(
            tuple(load_messages(raw)),
            NS(provider=provider, instruction_text="test", TASK_CONTINUATION_INSTRUCTION="hello"),
            asyncio.Event(),
            limited,
        )
        if mutate:
            op.raw[0]._turn_continuation = True
        data = delivered + [user(op.instruction)]
        try:
            result = identify(op, provider, dict(contexts=data, request_max_retries=1))
        except Unverified as e:
            assert str(e) == error, (str(e), error)
            return
        assert error is None and len(result.rounds) == parts, (result, error)
        assert all(any(x is item for item in data) for r in result.rounds for x in r)
        return result

    repeated = [user("a"), answer("b")]
    check(repeated * 100, repeated * 98, parts=98)
    check(repeated * 100, repeated * 98, limited=True, error="ambiguous")
    late = [user("later"), answer("yes")]
    check(repeated + late, late, limited=True)
    check(repeated + late, late, error="mismatch")
    check(repeated, repeated, mutate=True, error="changed")
    sysmsg = {"role": "system", "content": "sys"}
    check([sysmsg, dict(user("ephemeral"), _no_save=True), *repeated], [sysmsg, *repeated])
    check([answer("orphan"), *repeated], repeated, error="mismatch")
    check([sysmsg] + repeated + late, [sysmsg] + late, limited=True)
    check(repeated + [sysmsg] + late, repeated + [sysmsg] + late, error="mismatch")
    ack = answer("Acknowledged.")
    assert len(check([user("z"), ack], [user("z"), ack]).rounds[0]) == 2
    assert len(check([user("z")], [user("z"), ack]).rounds[0]) == 1
    check([user("z"), {**answer("temp"), "_no_save": True}], [user("z"), ack])
    check(
        repeated + [dict(user("same"), _turn_continuation=True), answer("later")],
        repeated + [user("same"), answer("later")],
    )
    call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"type": "function", "id": "1", "function": {"name": "demo", "arguments": "{}"}}
        ],
    }
    tool = {"role": "tool", "tool_call_id": "1", "content": "value"}
    check(repeated + [call, tool], repeated)
    check(repeated + [call], repeated)
    check(repeated + [call, call], repeated)
    cleaned = user("[Tool result]\nvalue")
    check([user("one"), call, tool, *late], [user("one"), cleaned, *late], parts=2)
    check(
        [user("one"), call, tool, dict(late[0], _turn_continuation=True), late[1]],
        [user("one"), cleaned, *late],
    )
    check([user("z"), call], [user("z")], error="incomplete")
    check([user("z"), tool], [user("z"), user("[Tool result]\nvalue"), ack], error="orphan_tool")
    print("PASS boundaries")


async def limits():
    for notice in (
        "[File Attachment: path /tmp/secret.pdf]",
        "[Video Attachment: path /tmp/test.mp4]",
        "[Audio Attachment: path /tmp/clip.wav]",
        "[附图 2：图片加载失败]？！",
        "[Tool result]",
        "[Tool result]\nnonempty tool payload",
    ):
        rows = ((user(notice), answer("x" * 95000)),) * 2
        src = Source((), rows, user("summary"), False)
        try:
            await prepare(src, [*rows[0], *rows[1], src.instruction], "C2")
        except Stop as exc:
            assert str(exc) == "no_substantive_history"
        else:
            raise AssertionError("accepted placeholders")
    rows = ((user("a" * 170000), answer("first")), (user("b" * 150000), answer("second")))
    src = Source((), rows, user("final-summary-only"), False)
    plan = await prepare(src, [*rows[0], *rows[1], src.instruction], "C2")
    assert plan.spans == ((0, 1), (1, 2))
    assert "final-summary-only" not in plan.frame(0, plan.chunks[0])
    assert "final-summary-only" in plan.frame(1, plan.chunks[1], "prior")
    for k in range(2, 5):
        src, data = sample(k, 31000 if k == 2 else 45200)
        for mode in ("C1", "C2"):
            plan = await prepare(src, data, mode, max_chunks=4)
            assert len(plan.chunks) == k
            text = "".join(plan.chunks)
            assert all(text.count(f"R{i:03}-") == 1 for i in range(k))
    for n, chars in [(3, 45200), (5, 46000), (2, 61000), (1, 61000)]:
        try:
            await prepare(*sample(n, chars), "C2")
        except Stop:
            pass
        else:
            raise AssertionError("unsafe split")
    src, data = sample(80, 1100)
    assert len((await prepare(src, data, "C1")).chunks) == 2
    tricky = [user('" ' * 62000), answer("yes"), user("summary")]
    body, _ = await render(tricky, lower=True)
    assert sizes(body)[0] < 180000 and over(body)
    image = {"type": "image_url", "image_url": {"url": "https://example.invalid/unread"}}
    old = (
        "文字保留\n[File Attachment: path /tmp/should-not-read.pdf]\n"
        "[附件1] 类型:图片 URL:https://a.qpic.cn/old?rkey=NO_DOWNLOAD\n"
        "另一条 https://multimedia.nt.qq.com.cn/old?rkey=NO_DOWNLOAD后面的文字"
    )
    rows = ((user(old), answer("ok")), *src.rounds)
    mixed = Source((), rows, src.instruction, False)
    plan = await prepare(mixed, [user(old), answer("ok"), *data], "C2")
    frame = plan.chunks[0]
    assert "文字保留" in frame and "后面的文字" in frame and "历史轮次附件" in frame
    assert not any(bad in frame for bad in ("should-not-read", "NO_DOWNLOAD", "rkey="))
    for extra, reason in (
        (user([{"type": "input_audio", "input_audio": {}}]), "unsupported_part"),
        ({"role": "tool", "content": "payload", "tool_call_id": "tool"}, "unrendered_tool"),
    ):
        try:
            await prepare(
                Source((), ((extra,), *src.rounds), src.instruction, False), [extra, *data], "C2"
            )
        except Stop as exc:
            assert str(exc) == reason
        else:
            raise AssertionError(reason)
    only_images = ((user("[Image]"), answer("x" * 99000)),) * 2
    try:
        await prepare(
            Source((), only_images, src.instruction, True),
            [m for row in only_images for m in row] + [src.instruction],
            "C2",
        )
    except Stop as exc:
        assert str(exc) == "no_substantive_history"
    else:
        raise AssertionError("placeholder-only user history")
    for count in (1, 20, 100):
        data = [
            user([{"type": "text", "text": "x" * 179850}, *([image] * count)]),
            answer("ok"),
            user("summary"),
        ]
        low, _ = await render(data, lower=True)
        full, _ = await render(data, lower=False)
        assert not over(low) and all(a <= b for a, b in zip(sizes(low), sizes(full), strict=True))
        if count > 10:
            assert over(full)
    print("PASS byte limits and coverage")


async def execution():
    src, actual = sample()

    def op():
        return NS(active=True, started=False, abort=asyncio.Event())

    async def single(mode):
        urls = (" https://multimedia.nt.qq.com.cn/file?rkey=" + "x" * 180) * 160
        rows = ((user("a" * 80000 + urls), answer("ok")), (user("b" * 75000), answer("ok")))
        cleaned = Source((), rows, user("final-summary-only"), False)
        calls = []

        async def send(i, frame, abort):
            calls.append(i)
            assert "rkey=" not in frame and "final-summary-only" in frame and not over(frame)
            return "result"

        assert (
            await recover(
                op(), cleaned, [*rows[0], *rows[1], cleaned.instruction], mode, send, lambda: 0
            )
            == "result"
        )
        assert calls == [0]

    for mode in ("C1", "C2"):
        await single(mode)

    async def parallel_failure(case):
        finished = []

        async def send(i, frame, abort):
            try:
                assert i >= 0
                if case == "empty":
                    return ""
                if case == "mixed":
                    if i == 0:
                        raise TimeoutError()
                    return ""
                if i == 1:
                    await asyncio.sleep(10)
                if case == "cancel":
                    raise asyncio.CancelledError()
                raise TimeoutError()
            finally:
                finished.append(i)

        expected = {"cancel": asyncio.CancelledError, "timeout": TimeoutError}.get(case, Stop)
        try:
            await recover(op(), src, actual, "C1", send, lambda: 0, parallel=True)
        except expected as exc:
            if expected is Stop:
                assert str(exc) == "empty"
        else:
            raise AssertionError("unhandled failure")
        assert sorted(finished) == [0, 1]

    for case in ("empty", "cancel", "timeout", "mixed"):
        await asyncio.wait_for(parallel_failure(case), 2)

    async def concurrent(slots, mode):
        sem = asyncio.Semaphore(slots)
        peak = active = 0
        calls = []

        async def send(idx, text, abort):
            nonlocal peak, active
            async with sem:
                active += 1
                peak = max(peak, active)
                calls.append(idx)
                try:
                    assert not over(text)
                    await asyncio.sleep(0.01)
                    if mode == "C2" and idx == 1:
                        assert "part0" in text
                    if idx == -1:
                        assert "part0" in text and "part1" in text
                    return f"part{idx}"
                finally:
                    active -= 1

        async def run():
            return await recover(op(), src, actual, mode, send, lambda: 0, parallel=True)

        both = await asyncio.wait_for(asyncio.gather(run(), run()), 2)
        assert both == (["part-1"] * 2 if mode == "C1" else ["part1"] * 2)
        assert peak == slots and not active
        assert len(calls) == (6 if mode == "C1" else 4)

    for slots in (1, 2):
        for mode in ("C1", "C2"):
            await concurrent(slots, mode)

    async def failure(case):
        item = op()
        rev = 0
        calls = []
        finished = asyncio.Event()
        started = asyncio.Event()

        async def bad(idx, text, abort):
            nonlocal rev
            calls.append(idx)
            started.set()
            try:
                if case == "cancel":
                    abort.set()
                if case in ("timeout", "cancel", "outer_cancel"):
                    await asyncio.sleep(10)
                if case == "permission":
                    rev += 1
                if case == "failure":
                    raise RuntimeError("failed")
                if case == "huge":
                    return "字" * 61000
                return " " if case == "empty" else "ok"
            finally:
                finished.set()

        task = asyncio.create_task(
            recover(
                item,
                src,
                actual,
                "C2",
                bad,
                lambda: rev,
                timeout=0.4 if case == "timeout" else 4,
                reserve=0,
            )
        )
        if case == "outer_cancel":
            await started.wait()
            task.cancel()
        expected = {
            "timeout": TimeoutError,
            "cancel": asyncio.CancelledError,
            "outer_cancel": asyncio.CancelledError,
            "failure": RuntimeError,
            "huge": PromptTooLarge,
        }.get(case, Stop)
        try:
            await task
        except expected:
            pass
        else:
            raise AssertionError(case)
        assert calls == [0] and finished.is_set(), (case, calls)
        try:
            await recover(item, src, actual, "C2", bad, lambda: rev)
        except Stop as e:
            assert str(e) == "already_attempted"
        else:
            raise AssertionError("reran")

    for case in ("empty", "cancel", "timeout", "permission", "failure", "huge", "outer_cancel"):
        await failure(case)
    print("PASS cancellation, deadlines, permissions, duplicate attempts, concurrency")


async def main():
    await boundaries()
    await limits()
    await execution()
    assert probe.tmp.name


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), 30))
