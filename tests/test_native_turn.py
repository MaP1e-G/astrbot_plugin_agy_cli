"""Native steering identity must be narrower than the task-local chat context."""

import asyncio
import contextvars
from types import SimpleNamespace as NS

import pytest

from agy_provider import native_turn
from agy_provider.bridge_context import BridgeContext

ORIGIN = "qq:GroupMessage:42"


def event(sender="alice"):
    return NS(
        unified_msg_origin=ORIGIN,
        _execution_active=True,
        get_platform_id=lambda: "qq",
        get_sender_id=lambda: sender,
        is_private_chat=lambda: False,
        get_message_type=lambda: "GroupMessage",
    )


class Turn:
    done = cancellation_requested = False

    def steer(self, input):
        receipt = object()
        runner = self.session._runner
        ticket = NS(seq=runner._follow_up_seq, consumed=True)
        self.session._steering.append((ticket, receipt))
        runner._follow_up_seq += 1
        return receipt


@pytest.fixture
def turn():
    turn = Turn()
    owner = event()
    turn.input = NS(event=owner, permissions="member")
    service = NS(url="local")
    provider = NS(_config_store=NS(bridge_service=service))
    tool = NS(name="lookup")
    run = NS(
        context=NS(event=owner, permissions="member", _output_turn=turn), tools=NS(tools=[tool])
    )
    runner = NS(
        provider=provider,
        run_context=run,
        _abort_signal=asyncio.Event(),
        _follow_up_seq=0,
        req=NS(session_id="42", conversation=NS(cid="chat")),
    )
    turn.session = NS(active_turn=turn, _runner=runner, umo=ORIGIN, is_main=True, _steering=[])
    bridge = BridgeContext(
        owner, None, frozenset({"42", ORIGIN}), True, {"lookup": tool}, True, run, service=service
    )
    assert native_turn.begin(owner, run, bridge, lambda x: x is provider)
    try:
        yield turn
    finally:
        native_turn.end(run)


def claim(turn, **kwargs):
    runner = turn.session._runner
    params = dict(provider=runner.provider, sid="42", cid="chat", signal=runner._abort_signal)
    return native_turn.claim(**{**params, **kwargs})


def test_steering_markers_require_exact_live_user_suffix(turn):
    runner = turn.session._runner

    def message(text, *, temporary=False, continuation=False):
        return NS(
            role="user",
            _no_save=False,
            _turn_continuation=continuation,
            content=[NS(type="text", _no_save=temporary)],
            model_dump=lambda: {"role": "user", "content": [{"type": "text", "text": text}]},
        )

    live = runner.run_context.messages = [
        message("older", temporary=True),
        message("original", temporary=True),
        message("This is a steer", continuation=True),
        message("temporary", temporary=True, continuation=True),
    ]
    sent = [m.model_dump() for m in live]

    def restore(signal=runner._abort_signal):
        return native_turn.steering_input(runner.provider, "42", "chat", signal, sent)[0]

    assert restore() is sent
    turn.steer(NS(event=event(), permissions="member", content=None))
    assert restore(asyncio.Event()) is sent
    result = restore()
    assert [m["content"][0].get("_no_save", False) for m in result] == [False, True, False, True]
    assert sent == [m.model_dump() for m in live]
    sent[1]["content"][0]["text"] = "changed"
    assert restore() is sent
    sent.pop(0)
    assert restore() is sent


def test_fixed_wait_only_for_verified_chat_and_new_steering(turn):
    from agy_provider.scheduling import Delay, Schedule, TurnWindow

    runner = turn.session._runner
    store = runner.provider._config_store
    manager = NS(get_conf_info=lambda origin: {"id": "club" if origin == ORIGIN else "other"})
    store.permissions = NS(host=NS(astrbot_config_mgr=manager))
    store.schedule = NS(state=Schedule(overrides={"club": Delay(True, 1500, 4000)}))

    def delay(signal):
        return native_turn.debounce_delay(runner.provider, "42", "chat", signal)

    assert delay(asyncio.Event()) == 0
    turn.input.event.event_kind = "agent_wakeup"
    assert delay(runner._abort_signal) == 0
    turn.input.event.event_kind = "message"
    assert delay(runner._abort_signal) == 1.5
    assert delay(runner._abort_signal) == 0
    turn.steer(NS(event=event("bob"), permissions="member", content=None))
    assert delay(runner._abort_signal) == 1.5
    assert claim(turn) == (ORIGIN, None)
    window = TurnWindow()
    rule = Delay(True)
    assert [window.delay(i, rule, at) for i, at in enumerate([0, 2, 4, 6, 8, 10, 12])] == [
        3,
        3,
        3,
        3,
        2,
        0,
        0,
    ]


def test_strict_binding_and_revoke_in_copied_context(turn):
    for wrong in (
        {"provider": object()},
        {"signal": asyncio.Event()},
        {"signal": None},
        {"cid": "another"},
        {"sid": "wrong"},
    ):
        assert claim(turn, **wrong) == (wrong.get("sid", "42"), None)
    assert claim(turn)[1].host_tools_by_name.keys() == {"lookup"}
    assert claim(turn) == (ORIGIN, None)
    turn.steer(NS(event=event(), permissions="member", content=None))
    turn.session._runner.run_context.tools.tools = [NS(name="lookup")]
    origin, ctx = claim(turn)
    assert origin == ORIGIN and ctx.host_tools_by_name == {}
    turn.steer(NS(event=event(), permissions="member", content=None))
    copied = contextvars.copy_context()
    native_turn.end(turn.session._runner.run_context)
    assert copied.run(claim, turn) == ("42", None)
    assert "steer" not in vars(turn)


def test_steer_before_agent_begin_cannot_inherit_initial_grant(turn):
    Turn.steer(turn, NS(event=event("bob"), permissions="member", content=None))
    assert claim(turn) == (ORIGIN, None)


@pytest.mark.parametrize(
    "change", ["author", "role", "synthetic", "unobserved", "unconsumed", "service"]
)
def test_unverified_steer_never_restores_bridge(turn, change):
    input = NS(event=event(), permissions="member", content=None)
    if change == "author":
        input.event = event("bob")
    elif change == "role":
        input.permissions = "admin"
    elif change == "synthetic":
        input.content = ["text"]
    if change == "unobserved":
        Turn.steer(turn, input)
    else:
        turn.steer(input)
    if change == "unconsumed":
        turn.session._steering[0][0].consumed = False
    if change == "service":
        turn.session._runner.provider._config_store.bridge_service = object()
    assert claim(turn) == (ORIGIN, None)
    turn.steer(NS(event=event(), permissions="member", content=None))
    assert claim(turn) == (ORIGIN, None)


@pytest.mark.parametrize("missing", [False, True])
def test_failed_schedule_lookup_keeps_default_for_verified_chat(turn, missing):
    from agy_provider.scheduling import Delay, Schedule

    runner = turn.session._runner
    store = runner.provider._config_store
    store.permissions = (
        None if missing else NS(host=NS(astrbot_config_mgr=NS(get_conf_info=lambda _: {})))
    )
    store.schedule = NS(state=Schedule(default=Delay(True), overrides={"club": Delay(False)}))
    assert native_turn.debounce_delay(runner.provider, "42", "chat", None) == 0
    assert native_turn.debounce_delay(runner.provider, "42", "chat", runner._abort_signal) == 3
