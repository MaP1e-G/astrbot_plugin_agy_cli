"""Cold replay uses the host prefix for alignment but writes a bounded suffix."""

import asyncio
import json
import os
from types import SimpleNamespace as NS

import pytest

from agy_provider import native_turn
from agy_provider.config import AgyProviderError
from tests.conftest import FakeAgyProcess
from tests.test_runner import _make_pool, _success_events

pytest_plugins = ["tests.test_native_turn"]


def user(text):
    return {"role": "user", "content": text}


def answer(text="ok"):
    return {"role": "assistant", "content": text}


def history(n, size):
    return [m for i in range(n) for m in (user(f"Q{i} " + "x" * size), answer())]


def verify(turn, messages, continuation=()):
    runner = turn.session._runner
    runner.run_context.messages = [
        NS(
            role=m["role"],
            content=m.get("content"),
            tool_calls=m.get("tool_calls"),
            tool_call_id=m.get("tool_call_id"),
            _turn_continuation=i in continuation,
            _no_save=False,
            model_dump=lambda m=m: dict(m),
        )
        for i, m in enumerate(messages)
    ]
    return native_turn.replay_rounds(runner.provider, "42", "chat", runner._abort_signal, messages)


@pytest.fixture
async def harness(tmp_path):
    procs, logs = [], []

    async def spawn(*args, **kwargs):
        proc = FakeAgyProcess(scripted_turns=[_success_events("ok") for _ in range(4)])
        procs.append(proc)
        return proc

    pool, _ = _make_pool(
        tmp_path,
        spawn,
        runtime_overrides={
            "call_log_enabled": True,
            "call_log_record_prompt": True,
            "call_log_record_raw_contexts": True,
            "prewarm_enabled": False,
        },
    )
    pool._call_log_recorder = logs.append
    try:
        yield pool, procs, logs
    finally:
        await pool.close_all(shutdown=True)


OPTS = dict(provider_id="p", provider_config={}, session_id="42", conversation_id="chat")


def written(proc):
    return json.loads(proc.stdin_lines[-1])["message"]["content"]


async def test_standby_replays_1307_sized_input(turn, tmp_path, fake_process_factory):
    """Match #1307's aggregate size and count without retaining chat data."""
    from tests.test_prewarm import chat, make, ready

    factory, _ = fake_process_factory
    provider, store = make(tmp_path, factory, prewarm_startup=["group||p"], call_log_enabled=True)
    records = []
    provider.pool._call_log_recorder = records.append
    messages = []
    for n in range(133):
        messages.append(user(f"question-{n} " + "群" * 283 + "x"))
        if n < 13:
            messages.append(user(f"addition-{n}"))
        messages.append(answer(f"response-{n} " + "群" * 100))
    history_bytes = len("[Conversation History]\n") + sum(
        len((m["role"].capitalize() + ": " + m["content"] + "\n\n").encode()) for m in messages
    )
    messages[-2]["content"] += "x" * (164192 - history_bytes)
    messages.append(user("x" * (5462 - len("[Current Message]\n"))))
    system = "s" * (10654 - len("[System Instructions]\n\n\n"))
    try:
        await provider.initialize()
        blank, _ = await ready(store)
        await chat(
            provider,
            "42",
            conversation_id="chat",
            contexts=messages,
            system_prompt=system,
            replay_rounds=verify(turn, messages),
        )
        assert records[0]["cold_reason"] == "prewarmed"
        (check,) = records[0]["diagnostics"]["prompt_writes"]
        assert check["original_body_bytes"] == 180308
        assert check["omitted_rounds"] == 26 and check["messages"]["omitted"] == 65
        assert check["body_bytes"] == len(written(blank.proc).encode()) == 149088
        assert check["wire_bytes"] == len(blank.proc.stdin_lines[0].encode()) + 1
        assert len(messages) == 280 and len(blank.committed_fps) == 281
        assert records[0]["sent_message_count"] == 215
    finally:
        await provider.terminate()


async def test_unverified_failure_reports_sections_without_text(harness):
    pool, procs, logs = harness
    with pytest.raises(AgyProviderError, match="超限"):
        await pool.run_turn(**OPTS, contexts=history(10, 19000), prompt="secret")
    assert not procs[0].stdin_lines
    (check,) = logs[0]["diagnostics"]["prompt_writes"]
    assert check["trim_reason"] == "unverified_source"
    assert check["sections"]["history_bytes"] > 180000
    assert check["wire_bytes"] is None and "secret" not in json.dumps(check)
    assert not logs[0]["raw_contexts"] and not logs[0]["stdin_prompt"]


async def test_replay_then_two_warm_hits_and_prefix_edit(turn, harness):
    pool, procs, logs = harness
    messages = history(10, 19000) + [user("unanswered"), user("latest")]

    async def run():
        await pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages))

    await run()
    text = written(procs[0])
    assert "Q2 " not in text and "Q3 " in text and text.endswith("latest")
    assert "unanswered" in text
    (check,) = logs[0]["diagnostics"]["prompt_writes"]
    assert check["trimmed"] and check["original_body_bytes"] > 180000
    assert check["body_bytes"] == len(text.encode()) <= 150000
    assert check["messages"]["omitted"] == 6
    assert logs[0]["sent_message_count"] == 16
    handle = pool._warm_pool["p", "42"]
    assert len(handle.committed_fps) == 23 and handle.dropped_prefix_count == 6
    for question in ("followup", "and again"):
        messages += [answer(), user(question)]
        await run()
        assert logs[-1]["warm_hit"] and written(procs[0]) == question
        assert handle.dropped_prefix_count == 6
    messages[0] = user("edited")
    messages += [answer(), user("check")]
    await run()
    assert len(procs) == 2 and logs[-1]["cold_reason"] == "prefix_mismatch"


@pytest.mark.live_agy
async def test_live_bounded_replay_then_warm_delta(tmp_path, turn):
    """Use a simulated AstrBot projection and a real CLI. Only synthetic history."""
    pool, _ = _make_pool(
        tmp_path,
        None,
        runtime_overrides={
            "executable": "auto",
            "call_log_enabled": True,
            "prewarm_enabled": False,
        },
    )
    logs = []
    pool._call_log_recorder = logs.append
    messages = history(10, 19000) + [user("Reply with only the digits of 13 times 7. No tools.")]

    async def run():
        return await pool.run_turn(
            **OPTS,
            model=os.getenv("AGY_TEST_MODEL", "gemini-4-hydrogen-low"),
            contexts=messages,
            replay_rounds=verify(turn, messages),
        )

    try:
        first = await run()
        assert "91" in first.completion_text
        handle = pool._warm_pool["p", "42"]
        (check,) = logs[-1]["diagnostics"]["prompt_writes"]
        print("replay bytes", check["original_body_bytes"], check["body_bytes"])
        assert check["trimmed"] and check["original_body_bytes"] > 180000
        assert check["body_bytes"] <= 150000 and check["messages"]["omitted"] == 6
        question = "Add 6 to your last result. Reply in digits only. No tools."
        messages.extend([answer(first.completion_text), user(question)])
        followup = await run()
        assert "97" in followup.completion_text
        assert logs[-1]["warm_hit"] and pool._warm_pool["p", "42"] is handle
        (delta,) = logs[-1]["diagnostics"]["prompt_writes"]
        assert delta["body_bytes"] == len(question.encode())
        print("warm delta bytes", delta["body_bytes"])
    finally:
        await pool.close_all(shutdown=True)


@pytest.mark.parametrize("size,kept", [(16000, 10), (39000, 4), (52000, 3)])
async def test_soft_target_only_after_overflow_and_four_round_floor(turn, harness, size, kept):
    pool, procs, logs = harness
    messages = history(10, size) + [user("now")]
    await pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages))
    assert written(procs[0]).count("Assistant: ok") == kept
    assert logs[0]["sent_message_count"] == kept * 2 + 1


async def test_wire_overflow_preserves_steering_and_tool_group(turn, harness):
    pool, procs, logs = harness
    call = dict(answer("calling"), tool_calls=[{"id": "id"}])
    messages = [
        {"role": "system", "content": "rules"},
        user('"' * 94000),
        call,
        {"role": "tool", "content": "result", "tool_call_id": "id"},
        answer(),
        user("request"),
        answer("partial"),
        user("steered"),
    ]
    await pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages, {7}))
    text = written(procs[0])
    assert all(x in text for x in ("rules", "request", "partial", "steered"))
    assert "calling" not in text and "result" not in text
    (check,) = logs[0]["diagnostics"]["prompt_writes"]
    assert check["original_wire_bytes"] > 184000 and check["messages"]["omitted"] == 4


async def test_fail_closed_no_cut_across_protected_messages(turn, harness):
    pool, procs, logs = harness
    messages = [
        user("old"),
        answer(),
        {"role": "system", "content": "important"},
        user("x" * 181000),
        answer(),
        user("latest"),
    ]
    awaitable = pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages))
    with pytest.raises(AgyProviderError, match="超限"):
        await awaitable
    assert not procs[0].stdin_lines and not logs[0]["sent_message_count"]


async def test_completed_rounds_beyond_system_count_toward_soft_target(turn, harness):
    pool, procs, logs = harness
    messages = []
    for i, size in enumerate([60000, 75000, 20000, 20000, 20000, 20000]):
        if i == 3:
            messages.append({"role": "system", "content": "summary"})
        messages.extend([user(f"U{i} " + "x" * size), answer(f"A{i}")])
    messages.append(user("now"))
    rounds = verify(turn, messages)
    assert rounds.cuts == (2, 4)
    await pool.run_turn(**OPTS, contexts=messages, replay_rounds=rounds)
    (check,) = logs[0]["diagnostics"]["prompt_writes"]
    assert check["trim_reason"] == "soft_target"
    assert check["omitted_rounds"] == 2 and check["body_bytes"] <= 150000
    text = written(procs[0])
    assert "U1 " not in text and "U2 " in text and "summary" in text


def test_system_keeps_immediately_preceding_round(turn):
    messages = [user("question"), answer(), {"role": "system", "content": "summary"}, user("now")]
    assert verify(turn, messages).cuts == ()


def test_projection_requires_entire_sequence_and_live_tool_pair(turn, monkeypatch):
    messages = [
        user("old"),
        dict(answer(None), tool_calls=[{"id": "call"}]),
        {"role": "tool", "tool_call_id": "call", "content": "result"},
        answer(),
        user("now"),
    ]
    verify(turn, messages)
    runner = turn.session._runner
    runner.provider.provider_config = {"modalities": ["text"]}

    def sanitize(items, modalities):
        (msg,) = items
        if msg.tool_calls:
            return [], None
        if msg.role == "tool":
            return [user("result placeholder")], None
        return [msg.model_dump()], None

    monkeypatch.setattr(native_turn, "sanitize_contexts_by_modalities", sanitize)
    args = (runner.provider, "42", "chat", runner._abort_signal)
    sent = [messages[0], user("result placeholder"), *messages[3:]]
    rounds = native_turn.replay_rounds(*args, sent)
    assert rounds.roles == ("user", "user", "assistant", "user") and rounds.cuts == (3,)
    for wrong in (sent[:-1], sent + [user("extra")], [*sent[:-1], user("changed")]):
        assert native_turn.replay_rounds(*args, wrong) is None
    runner.run_context.messages[2].tool_call_id = "unpaired"
    assert native_turn.replay_rounds(*args, sent) is None
    monkeypatch.setattr(native_turn, "sanitize_contexts_by_modalities", None)
    assert native_turn.replay_rounds(*args, sent) is None


async def test_replay_with_thinking_only_assistant(turn, harness):
    pool, procs, logs = harness
    messages = history(10, 19000) + [user("now")]
    messages[-2] = answer([{"type": "think", "think": "not a visible reply"}])
    await pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages))
    (check,) = logs[0]["diagnostics"]["prompt_writes"]
    assert sum(check["sections"].values()) == check["body_bytes"] == len(written(procs[0]).encode())
    assert "not a visible reply" not in written(procs[0])
    # 21 planned minus six omitted and one invisible assistant.
    assert check["messages"]["written"] == 14


@pytest.mark.parametrize("case", ["effort", "empty", "abort"])
async def test_replay_attempt_accounting(turn, tmp_path, case):
    procs, logs = [], []
    abort = asyncio.Event()

    async def spawn(*args, **kwargs):
        if case == "abort":
            proc = FakeAgyProcess(on_stdin_line=lambda *_: abort.set())
        elif case == "effort" and not procs:
            error = {"status": "ERROR", "error": "--effort is not supported for model"}
            proc = FakeAgyProcess(scripted_turns=[[{"event": "result", "result": error}]])
        elif case == "empty":
            empty = {"event": "result", "result": {"status": "SUCCESS", "response": ""}}
            proc = FakeAgyProcess(scripted_turns=[[empty], _success_events("ok")])
        else:
            proc = FakeAgyProcess(scripted_turns=[_success_events("ok")])
        procs.append(proc)
        return proc

    pool, _ = _make_pool(
        tmp_path,
        spawn,
        runtime_overrides={
            "default_effort": "high",
            "call_log_enabled": True,
            "call_log_record_prompt": True,
            "prewarm_enabled": False,
        },
    )
    pool._call_log_recorder = logs.append
    messages = history(10, 19000) + [user("now")]
    try:
        opts = dict(OPTS, provider_config={"id": "p", "model": "plain"}, abort_signal=abort)
        result = pool.run_turn(**opts, contexts=messages, replay_rounds=verify(turn, messages))
        if case == "abort":
            with pytest.raises(AgyProviderError):
                await result
            assert logs[0]["status"] == "aborted" and not pool._warm_pool
            assert procs[0].terminated or procs[0].killed
        else:
            assert (await result).completion_text == "ok"
            assert pool._warm_pool["p", "42"].dropped_prefix_count == 6
        (record,) = logs
        writes = record["diagnostics"]["prompt_writes"]
        assert record["sent_message_count"] == 15
        assert writes[0]["trimmed"] and all(w["written"] for w in writes)
        original = json.loads(procs[0].stdin_lines[0])["message"]["content"]
        assert record["stdin_prompt"] == original
        if case == "effort":
            assert record["effort_retried"] and len(procs) == len(writes) == 2
            assert writes[1]["trimmed"] and writes[0]["messages"] is not writes[1]["messages"]
        elif case == "empty":
            assert record["empty_retry_used"] == 1 and len(writes) == 2
            assert "trimmed" not in writes[1] and "messages" not in writes[1]
        else:
            assert len(writes) == 1
    finally:
        await pool.close_all(shutdown=True)


async def test_notice_must_not_make_current_impossible(turn, harness):
    pool, procs, _ = harness
    text = "z" * 180000
    messages = history(1, 1000) + [user(text)]
    await pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages))
    assert written(procs[0]) == text


@pytest.mark.parametrize("kind", ["unanswered", "stateless", "no_conversation", "continuation"])
async def test_protected_overflow_never_writes(turn, harness, kind):
    pool, procs, logs = harness
    messages = history(2, 1500) + [user("群" * 60001)]
    opts = dict(OPTS)
    if kind == "unanswered":
        messages.append(user("follow-up"))
    elif kind == "continuation":
        messages.extend([answer("partial"), user("continue")])
    else:
        messages.extend([answer(), user("now")])
        opts.update({"persist": False} if kind == "stateless" else {"conversation_id": None})
    flags = {len(messages) - 1} if kind == "continuation" else set()
    with pytest.raises(AgyProviderError, match="超限"):
        await pool.run_turn(**opts, contexts=messages, replay_rounds=verify(turn, messages, flags))
    assert not procs[0].stdin_lines
    assert logs[0]["sent_message_count"] == logs[0]["image_count"] == 0
    assert logs[0]["raw_contexts"] is None


async def test_no_media_reingest_and_correct_counts(turn, harness, monkeypatch, tmp_path):
    from agy_provider.media import CachedMedia, MediaCacheManager

    loaded = []

    async def fake_ingest(self, ref, **kwargs):
        loaded.append(ref)
        name = f"img-{len(loaded)}.png"
        return CachedMedia(tmp_path / name, name, name, name, "png", 1)

    monkeypatch.setattr(MediaCacheManager, "ingest", fake_ingest)
    pool, _, logs = harness
    messages = history(10, 19000) + [user("current")]
    for i in (0, 20):
        messages[i]["content"] = [
            {"type": "text", "text": messages[i]["content"]},
            {"type": "image_url", "image_url": {"url": f"https://example.invalid/{i}.png"}},
        ]
    await pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages))
    (check,) = logs[0]["diagnostics"]["prompt_writes"]
    assert len(set(loaded)) == len(loaded) == 2
    assert check["images"]["loaded_omitted"] == 1
    assert check["images"]["written"] == logs[0]["image_count"] == 1
    assert sum(check["sections"].values()) == check["body_bytes"]
    assert sum(check["original_sections"].values()) == check["original_body_bytes"]


async def test_trim_keeps_proactive_quoted_image_in_written_counts(turn, harness, tmp_path):
    from agy_provider.attachments import ProactiveAttachment
    from tests.test_media import _make_png_bytes

    pool, procs, logs = harness
    pool._allowed_attachment_dir = tmp_path
    quote = tmp_path / "quoted.png"
    quote.write_bytes(_make_png_bytes())
    messages = history(10, 19000) + [user("current")]
    await pool.run_turn(
        **OPTS,
        contexts=messages,
        proactive_attachments=(ProactiveAttachment("Image", str(quote), "", True),),
        replay_rounds=verify(turn, messages),
    )
    (check,) = logs[0]["diagnostics"]["prompt_writes"]
    assert check["trimmed"] and "[引用消息]" in written(procs[0])
    assert written(procs[0]).count("read_file(") == 1
    assert check["images"]["kept"] == check["images"]["written"] == logs[0]["image_count"] == 1


def test_reject_wrong_signal_mutated_context_and_open_tool(turn):
    messages = history(1, 1) + [user("latest")]
    assert verify(turn, messages).cuts == (2,)
    runner = turn.session._runner
    args = (runner.provider, "42", "chat")
    assert native_turn.replay_rounds(*args, None, messages) is None
    assert (
        native_turn.replay_rounds(*args, runner._abort_signal, [user("other"), *messages[1:]])
        is None
    )
    messages[1]["tool_calls"] = [{"id": "dangling"}]
    assert verify(turn, messages) is None


async def test_oversized_warm_followup_preserves_alignment(turn, harness):
    pool, procs, logs = harness
    messages = history(10, 19000) + [user("one")]
    await pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages))
    handle = pool._warm_pool["p", "42"]
    original = handle.committed_fps
    messages += [answer(), user("x" * 180001)]
    with pytest.raises(AgyProviderError, match="超限"):
        await pool.run_turn(**OPTS, contexts=messages, replay_rounds=verify(turn, messages))
    assert len(procs[0].stdin_lines) == 1
    assert handle.committed_fps == original and handle.dropped_prefix_count == 6
    (check,) = logs[-1]["diagnostics"]["prompt_writes"]
    assert check["trim_reason"] == "warm_increment"
    assert check["dropped_prefix_count"] == 6
