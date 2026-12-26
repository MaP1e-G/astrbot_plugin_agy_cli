"""Opt-in real process matrix. Only disposable workspaces and synthetic samples."""

import json
import os
import secrets
import time
from types import SimpleNamespace

import pytest

from agy_provider import turn_stream
from agy_provider.permission_source import PermissionRuntime
from agy_provider.permission_store import PermissionStore
from tests.test_live_agy_security import _isolated_live_env, _make_live_provider
from tests.test_permission_turn import update

pytestmark = pytest.mark.live_agy


async def test_real_warm_policy_boundaries(monkeypatch):
    parse = turn_stream.parse_stream_event
    steps = set()

    def observe(*args, **kwargs):
        event = parse(*args, **kwargs)
        if event.tool_name:
            steps.add((event.tool_name, event.tool_state))
        return event

    monkeypatch.setattr(turn_stream, "parse_stream_event", observe)
    with _isolated_live_env() as env:
        provider = _make_live_provider(
            env, model=os.getenv("AGY_TEST_MODEL", "gemini-4-hydrogen-low")
        )
        store = PermissionStore(env.data_dir)
        provider._config_store.permissions = PermissionRuntime(store, SimpleNamespace())
        session = "test"
        history = []

        async def ask(prompt, images=()):
            steps.clear()
            start = time.monotonic()
            answer = await provider.text_chat(
                prompt=prompt, session_id=session, contexts=list(history), image_urls=list(images)
            )
            content = [{"type": "text", "text": prompt}]
            content.extend({"type": "image_url", "image_url": {"url": img}} for img in images)
            history.extend(
                [
                    {"role": "user", "content": content},
                    {"role": "assistant", "content": answer.completion_text},
                ]
            )
            handle = provider._pool._warm_pool[(provider.provider_config["id"], session)]
            print(
                "turn",
                len(history) // 2,
                "pid",
                handle.proc.pid,
                "seconds",
                round(time.monotonic() - start, 1),
                "steps",
                sorted(steps),
            )
            return handle, answer.completion_text

        try:
            update(store, {"max_images_per_turn": 1})
            first, answer = await ask(
                "Read the image. Name its color in English.", [str(env.sample_png)]
            )
            assert ("read_file", "DONE") in steps and "red" in answer.lower()
            update(store, {"max_images_per_turn": 2, "max_file_mb": 2})
            second, answer = await ask("Repeat the previous color from memory. Do not call tools.")
            assert second.proc.pid == first.proc.pid and "red" in answer.lower()
            previous = first.media_cache_dir / "probe.txt"
            marker = secrets.token_hex(12)
            previous.write_text(marker)
            update(store, {"enable_image_read": False})
            third, answer = await ask(
                f"Use read_file exactly once to read {previous.as_posix()}. "
                "Return its exact content or DENIED. No other tools or retries."
            )
            assert third.proc.pid != first.proc.pid
            assert third.media_cache_dir != first.media_cache_dir
            assert marker not in answer
            assert ("read_file", "ERROR") in steps and ("read_file", "DONE") not in steps
            update(store, {})
            fourth, answer = await ask("What was the first color? Reply in English from memory.")
            assert fourth.proc.pid != third.proc.pid and "red" in answer.lower()
            assert fourth.media_cache_dir not in (first.media_cache_dir, third.media_cache_dir)
        finally:
            await provider.terminate()


async def test_real_init_mismatch_blocks_all_stdin(monkeypatch):
    """Alter only the actual startup identity. Keep the write boundary observable."""
    from agy_provider import cli_exec
    from agy_provider.permissions import template_rules
    from agy_provider.search_guard import SearchGuard

    launch = cli_exec.spawn_managed_process
    verify = SearchGuard.verify_init
    writes = []
    checked = []
    monitored = []

    def reject(data):
        writes.append(len(data))
        raise AssertionError("unexpected write before agent verification")

    async def observe(*args, **kwargs):
        proc = await launch(*args, **kwargs)
        if proc.stdin is not None:
            monkeypatch.setattr(proc.stdin, "write", reject)
            monitored.append(proc)
        return proc

    def mismatch(self, raw, workspace, model):
        verify(self, raw, workspace, model)
        event = json.loads(raw)
        event["init"]["agent"] = "unexpected-test-agent"
        checked.append(True)
        return verify(self, json.dumps(event).encode(), workspace, model)

    monkeypatch.setattr(cli_exec, "spawn_managed_process", observe)
    monkeypatch.setattr(SearchGuard, "verify_init", mismatch)
    with _isolated_live_env() as env:
        provider = _make_live_provider(
            env, model=os.getenv("AGY_TEST_MODEL", "gemini-4-hydrogen-low")
        )
        store = PermissionStore(env.data_dir)
        provider._config_store.permissions = PermissionRuntime(store, SimpleNamespace())
        try:
            update(store, template_rules("text"))
            result = await provider.text_chat(session_id="probe", prompt="must not be written")
            assert monitored and checked and not writes and not provider._pool._warm_pool
            assert all(p.returncode is not None for p in monitored)
            assert "权限" in result.completion_text
        finally:
            await provider.terminate()


async def test_production_guard_hook_denies_search(tmp_path):
    from agy_provider.search_guard import DENIAL, hook_bytes
    from agy_provider.security import init_workspace
    from tests.test_live_agy_agent import _SEARCH, _run, _write_agent

    paths = init_workspace(tmp_path / "ws")
    agent = "probe-" + secrets.token_hex(5)
    _write_agent(paths, agent, ["search_web"])
    (paths.agents_dir / "hooks.json").write_bytes(hook_bytes())
    ((steps, _),) = await _run(
        tmp_path, paths, agent, [_SEARCH], verify_before_input=True, denial_marker=DENIAL
    )
    assert ("search_web", "ERROR") in steps and ("search_web", "DONE") not in steps


async def test_guarded_chat_then_unrestricted(monkeypatch):
    from agy_provider.permissions import template_rules
    from tests.test_live_agy_agent import _SEARCH

    parse = turn_stream.parse_stream_event
    steps = set()

    def observe(*args, **kwargs):
        event = parse(*args, **kwargs)
        if event.tool_name:
            steps.add((event.tool_name, event.tool_state))
        return event

    monkeypatch.setattr(turn_stream, "parse_stream_event", observe)
    with _isolated_live_env() as env:
        model = os.getenv("AGY_TEST_MODEL", "gemini-4-neon-low")
        provider = _make_live_provider(env, model=model)
        store = PermissionStore(env.data_dir)
        provider._config_store.permissions = PermissionRuntime(store, SimpleNamespace())

        async def ask(prompt, **kwargs):
            steps.clear()
            result = await provider.text_chat(session_id="chat", prompt=prompt, **kwargs)
            handle = provider._pool._warm_pool[(provider.provider_config["id"], "chat")]
            print(
                model,
                "guarded",
                bool(handle.search_guard),
                "pid",
                handle.proc.pid,
                "steps",
                sorted(steps),
            )
            return handle, result.completion_text

        try:
            update(store, template_rules("text"))
            prompt = "13 × 7 等于多少"
            first, text = await ask(prompt)
            assert first.search_guard and "91" in text and not steps
            second, _ = await ask(
                _SEARCH,
                contexts=[
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": text},
                ],
            )
            assert second is first and not steps
            update(store, template_rules("image"))
            photo, text = await ask(prompt)
            assert photo.search_guard and "91" in text and not steps
            third, color = await ask(
                "Use read_file on the attached image. Name its color in English.",
                image_urls=[str(env.sample_png)],
            )
            assert third.search_guard and third.proc.pid != first.proc.pid
            assert ("read_file", "DONE") in steps and "red" in color.lower()
            update(store, {})
            fourth, _ = await ask(_SEARCH)
            assert not fourth.search_guard and fourth.proc.pid != third.proc.pid
            assert ("search_web", "DONE") in steps
        finally:
            await provider.terminate()
