"""A terminal denial must not repeat a tool delivery or a progress segment."""

from types import SimpleNamespace

import pytest

from agy_provider.config import AgyProviderError, PluginRuntimeConfig
from agy_provider.protocol import UsageTracker, parse_stream_event
from agy_provider.search_guard import DENIAL
from agy_provider.turn_stream import PromptAttemptState, evaluate_turn_result
from tests.test_runner import _success_events


def finish(channel, *, stateless=False, answer="", error=DENIAL, policy=True, refused=False):
    handle = SimpleNamespace(
        usage_tracker=UsageTracker(),
        num_turns=0,
        agy_conversation_id="",
        stderr_delta_since=lambda _: [],
        alive=True,
        search_guard=True,
    )
    state = PromptAttemptState(
        turn_result=parse_stream_event(_success_events(answer)[-1]),
        turn_tool_errors=[
            parse_stream_event(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "search_web",
                        "state": "ERROR",
                        "error": error,
                    },
                }
            )
        ],
        sent_progress_segments=["已发送"] if channel == "progress" else [],
        emitted_any_chunk=channel == "stream",
    )
    return evaluate_turn_result(
        active_handle=handle,
        attempt_state=state,
        incoming_fps=(),
        runtime_cfg=PluginRuntimeConfig(),
        is_stateless=stateless,
        effort_retried=False,
        from_global_default=False,
        request_max_retries=None,
        empty_retry_used=0,
        clock=lambda: 1,
        circuit_breaker=None,
        policy_active=policy,
        permission_denied=refused,
        delivered=channel == "direct",
    )


@pytest.mark.parametrize("channel", ["direct", "stream", "progress"])
def test_no_duplicate_after_delivery(channel):
    assert not finish(channel).completion_text
    assert finish(channel, answer="自然回复").completion_text == "自然回复"


def test_hook_denial_is_not_an_empty_retry():
    assert "未开放" in finish(None).completion_text
    assert not finish("direct", error="").completion_text
    with pytest.raises(AgyProviderError):
        finish(None, stateless=True)


def test_unbound_bridge_refusal_has_one_fallback_without_retry():
    assert "未开放" in finish(None, policy=False, refused=True, error="").completion_text
    assert finish(None, policy=False, refused=True, answer="reply").completion_text == "reply"
    for channel in ("direct", "stream", "progress"):
        assert not finish(channel, policy=False, refused=True).completion_text
    assert finish(None, policy=False, error="ordinary failure") is None


@pytest.mark.parametrize(
    "tool,message,blocked,denied",
    [
        ("call_mcp_tool", DENIAL, False, False),
        ("call_mcp_tool", "user denied permission for read_url(https://example.com)", True, False),
        ("call_mcp_tool", "Matches user-configured deny rule: read_url(*)", True, False),
        ("search_web", DENIAL, False, False),
        ("read_url", "Matches user-configured deny rule: read_url(*)", False, False),
        ("read_url", "Matches user-configured deny rule: read_url(*)", True, True),
        ("read_url", "Matches user-configured deny rule: write_file(*)", True, False),
    ],
)
async def test_empty_feedback_requires_the_matching_native_rule(
    tmp_path, fake_process_factory, tool, message, blocked, denied
):
    from tests.conftest import FakeAgyProcess
    from tests.test_permission_turn import install

    factory, spawned = fake_process_factory
    failure = {
        "event": "step_update",
        "step_update": {"step_type": "tool", "tool_name": tool, "state": "ERROR", "error": message},
    }

    def build(*_):
        return FakeAgyProcess(
            scripted_turns=[[failure, *_success_events("")], _success_events("retry")]
        )

    provider, _ = install(tmp_path, factory(build), {"read_url": False} if blocked else {})
    try:
        result = await provider.text_chat(session_id="chat", prompt="hi")
        assert len(spawned[0][2].stdin_lines) == (1 if denied else 2)
        if denied:
            assert "未开放" in result.completion_text
        else:
            assert result.completion_text == "retry"
    finally:
        await provider.terminate()
