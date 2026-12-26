"""Offline admission and lifecycle tests for native search restrictions."""

import asyncio
import json
import os
import shlex
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_provider import search_guard as guard
from agy_provider.permissions import template_rules
from tests.conftest import FakeAgyProcess
from tests.test_permission_turn import install, update
from tests.test_runner import _success_events


def setup(tmp_path, factory, monkeypatch, *, case="ok", model="gemini-4-neon-low"):
    def launch(cmd, kwargs):
        if "--agent" not in cmd:
            return FakeAgyProcess(scripted_turns=[_success_events("inherited")])
        name = cmd[cmd.index("--agent") + 1]
        first = _success_events("ok")[1:]
        if case == "effort_retry" and "--effort" in cmd:
            first = [
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "error": "--effort is not supported for model demo",
                    },
                }
            ]
        proc = FakeAgyProcess(scripted_turns=[first, _success_events("ok")[1:]])
        init = {"agent": name, "cwd": kwargs["cwd"], "model": cmd[cmd.index("--model") + 1]}
        if case == "hang":
            return proc
        if case == "exit":
            proc.finish(1)
        elif case == "malformed":
            proc.emit_stdout_event("not json")
            proc.finish(1)
        else:
            if case in ("banner", "flood", "wrong_event", "truncated"):
                for _ in range(8 if case == "flood" else 1):
                    proc.emit_stdout_event("Loading extension...")
                if case == "wrong_event":
                    proc.emit_stdout_event({"event": "assistant", "delta": "early"})
                if case == "truncated":
                    proc.emit_stdout_event('{"event": "init",')
                init["conversation_id"] = "conv-guard-123"
            if case == "other_supported":
                init["model"] = "gemini-4-hydrogen-medium"
            elif case not in {"ok", "effort_retry", "banner", "wrong_event", "truncated", "flood"}:
                init[case] = "unexpected"
            if case == "banner":
                first[-1]["result"].pop("conversation_id", None)
            proc.emit_stdout_event({"event": "init", "init": init})
        return proc

    monkeypatch.setattr(guard, "WINDOWS", True)
    monkeypatch.setattr(guard, "verified_executable", lambda _, **kw: "agy.exe")
    provider, store = install(tmp_path, factory(launch), template_rules("text"))
    provider.provider_config["model"] = model
    provider.set_model(model)
    return provider, store


async def test_guard_rechecks_startup_after_global_effort_retry(
    tmp_path, fake_process_factory, monkeypatch
):
    from dataclasses import replace

    factory, spawned = fake_process_factory
    provider, _ = setup(tmp_path, factory, monkeypatch, case="effort_retry", model="demo")
    runtime = provider._config_store
    runtime.update(replace(runtime.get(), default_effort="low"))
    try:
        result = await provider.text_chat(session_id="chat", prompt="hello")
        assert result.completion_text == "ok"
        assert ["--effort" in cmd for cmd, _, _ in spawned] == [True, False]
        for cmd, _, proc in spawned:
            assert "--agent" in cmd and cmd[cmd.index("--model") + 1] == "demo"
            assert len(proc.stdin_lines) == 1
    finally:
        await provider.terminate()


@pytest.mark.parametrize("key", ["effort", "reasoning_effort"])
@pytest.mark.parametrize("case", ["ok", "model"])
async def test_guard_checks_actual_model_after_override(
    tmp_path, fake_process_factory, monkeypatch, key, case
):
    factory, spawned = fake_process_factory
    provider, _ = setup(tmp_path, factory, monkeypatch, case=case, model="gemini-4-hydrogen-high")
    provider.provider_config["custom_extra_body"][key] = "low"
    try:
        result = await provider.text_chat(session_id="chat", prompt="private")
        cmd, _, proc = spawned[0]
        assert cmd[cmd.index("--model") + 1] == "gemini-4-hydrogen"
        assert cmd[cmd.index("--effort") + 1] == "low"
        assert len(proc.stdin_lines) == int(case == "ok")
        assert (result.completion_text == "ok") == (case == "ok")
    finally:
        await provider.terminate()


@pytest.mark.parametrize(
    "model", ["gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "future-chat-v9"]
)
@pytest.mark.parametrize("template", ["text", "image"])
async def test_guarded_chat_without_model_allowlist(
    tmp_path, fake_process_factory, monkeypatch, model, template
):
    factory, spawned = fake_process_factory
    provider, store = setup(tmp_path, factory, monkeypatch, model=model)
    update(store, template_rules(template))
    try:
        result = await provider.text_chat(session_id="chat", prompt="13 × 7 等于多少")
        assert result.completion_text == "ok"
        cmd, _, proc = spawned[0]
        assert "--agent" in cmd and cmd[cmd.index("--model") + 1] == model
        assert len(proc.stdin_lines) == 1
    finally:
        await provider.terminate()


async def test_cancel_before_init(tmp_path, fake_process_factory, monkeypatch):
    factory, spawned = fake_process_factory
    provider, _ = setup(tmp_path, factory, monkeypatch, case="hang")
    task = asyncio.create_task(provider.text_chat(session_id="chat", prompt="private"))
    try:
        async with asyncio.timeout(5):
            while not spawned:
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        proc = spawned[0][2]
        assert proc.returncode is not None and not proc.stdin_lines
        assert not provider._pool._warm_pool
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await provider.terminate()


@pytest.mark.parametrize("reset", [False, True])
async def test_late_version_probe_preserves_request_epoch(
    tmp_path, fake_process_factory, monkeypatch, reset
):
    factory, spawned = fake_process_factory
    provider, store = setup(tmp_path, factory, monkeypatch)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def verify(_, *, disable_auto_update):
        assert disable_auto_update
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        return "agy.exe"

    monkeypatch.setattr(guard, "verified_executable", verify)
    old = asyncio.create_task(provider.text_chat(session_id="chat", prompt="old"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        update(store, {})
        if reset:
            await provider._pool.reset()
        assert (
            await provider.text_chat(session_id="chat", prompt="new")
        ).completion_text == "inherited"
        release.set()
        if reset:
            with pytest.raises(guard.AgyProviderError):
                await old
            assert len(spawned) == 1
        else:
            assert (await old).completion_text == "ok"
            assert (
                await provider.text_chat(session_id="chat", prompt="last")
            ).completion_text == "inherited"
            assert ["--agent" in cmd for cmd, _, _ in spawned] == [False, True, False]
        assert "--agent" not in spawned[0][0]
    finally:
        release.set()
        await asyncio.gather(old, return_exceptions=True)
        await provider.terminate()


async def test_guard_accepts_banner_and_retains_verified_cid(
    tmp_path, fake_process_factory, monkeypatch
):
    factory, spawned = fake_process_factory
    provider, _ = setup(tmp_path, factory, monkeypatch, case="banner")
    try:
        response = await provider.text_chat(session_id="chat", prompt="hello")
        assert response.completion_text == "ok" and response.id == "conv-guard-123"
        assert provider.pool.get_status()["warm_sessions"][0]["agy_cid_prefix"] == "conv-gua"
        assert len(spawned[0][2].stdin_lines) == 1
    finally:
        await provider.terminate()


@pytest.mark.parametrize(
    "case",
    [
        "agent",
        "model",
        "other_supported",
        "cwd",
        "exit",
        "malformed",
        "wrong_event",
        "truncated",
        "flood",
    ],
)
@pytest.mark.parametrize("linux", [False, True], ids=["windows", "linux"])
async def test_invalid_start_never_writes_user_input(
    tmp_path, fake_process_factory, monkeypatch, case, linux
):
    factory, spawned = fake_process_factory
    provider, _ = setup(tmp_path, factory, monkeypatch, case=case)
    if linux:
        monkeypatch.setattr(guard, "WINDOWS", False)
        monkeypatch.setattr(guard, "LINUX", True)
        monkeypatch.setattr(guard, "LINUX_TESTED_VERSION", "test")
    try:
        response = await provider.text_chat(session_id="chat", prompt="sensitive")
        assert "权限" in response.completion_text
        assert len(spawned) == 1 and not spawned[0][2].stdin_lines
        assert not provider._pool._warm_pool
    finally:
        await provider.terminate()


async def test_approved_workspaces_and_warm_recheck(tmp_path, fake_process_factory, monkeypatch):
    factory, spawned = fake_process_factory
    provider, store = setup(tmp_path, factory, monkeypatch)
    try:
        history = []

        async def ask(text):
            result = await provider.text_chat(
                session_id="chat", prompt=text, contexts=list(history)
            )
            history.extend(
                [{"role": "user", "content": text}, {"role": "assistant", "content": "ok"}]
            )
            return result.completion_text

        assert await ask("hi") == "ok"
        cmd, kwargs, proc = spawned[0]
        name = cmd[cmd.index("--agent") + 1]
        folder = Path(kwargs["cwd"]) / ".agents"
        assert "tools: []" in (folder / "agents" / (name + ".md")).read_text()
        assert "astrbot_bridge" not in (folder / "mcp_config.json").read_text()
        assert not (tmp_path / "ws" / ".agents" / "hooks.json").exists()
        assert await ask("again") == "ok"
        assert len(spawned) == 1 and len(proc.stdin_lines) == 2
        hook = folder / "hooks.json"
        hook.chmod(0o600)
        hook.write_bytes(b"{}")
        assert "权限" in await ask("protected")
        assert len(proc.stdin_lines) == 2 and not provider._pool._warm_pool
        assert await ask("recover") == "ok"
        assert Path(spawned[-1][1]["cwd"]) != folder.parent
        assert hook.read_bytes() == b"{}"
        assert len(spawned) == 2 and len(spawned[-1][2].stdin_lines) == 1
        update(store, template_rules("image"))
        assert await ask("image") == "ok"
        cmd, kwargs, proc = spawned[-1]
        new = cmd[cmd.index("--agent") + 1]
        assert new != name
        path = Path(kwargs["cwd"]) / ".agents" / "agents" / (new + ".md")
        assert 'tools: ["read_file"]' in path.read_text()
        assert "search_web" not in path.read_text()
    finally:
        await provider.terminate()


async def test_missing_executable_or_page_access_never_spawns(
    tmp_path, fake_process_factory, monkeypatch
):
    factory, spawned = fake_process_factory
    provider, store = setup(tmp_path, factory, monkeypatch)
    try:
        update(store, {"search_web": False})
        assert "权限" in (await provider.text_chat(session_id="s", prompt="hi")).completion_text
        update(store, template_rules("image"))
        monkeypatch.setattr(guard, "verified_executable", lambda _, **kw: None)
        assert "权限" in (await provider.text_chat(session_id="s", prompt="hi")).completion_text
        assert not spawned
    finally:
        await provider.terminate()


@pytest.mark.parametrize(
    "case", ["platform", "sandbox", "local_hooks", "dangling", "missing_on_launch"]
)
async def test_unverified_combinations_never_launch_chat(
    tmp_path, fake_process_factory, monkeypatch, case
):
    factory, spawned = fake_process_factory
    provider, _ = setup(tmp_path, factory, monkeypatch)
    hooks = tmp_path / "ws" / ".agents" / "hooks.json"
    probes = []

    def probe(command, *, disable_auto_update):
        assert disable_auto_update
        probes.append(command)
        return "agy.exe" if len(probes) == 1 else None

    monkeypatch.setattr(guard, "verified_executable", probe)
    if case == "platform":
        monkeypatch.setattr(guard, "WINDOWS", False)
        monkeypatch.setattr(guard, "LINUX", False)
    elif case == "sandbox":
        provider._config_store.update({"sandbox": True, "workspace_dir": str(tmp_path / "ws")})
    elif case == "local_hooks":
        hooks.parent.mkdir(parents=True, exist_ok=True)
        hooks.write_bytes(b'{"existing":{}}')
    elif case == "dangling":
        original = type(hooks).is_symlink
        monkeypatch.setattr(type(hooks), "is_symlink", lambda p: p == hooks or original(p))
    try:
        result = await provider.text_chat(session_id="s", prompt="test")
        assert "权限" in result.completion_text
        assert not spawned and not provider._pool._pending_warm_spawns
        assert len(probes) == {"local_hooks": 1, "dangling": 1, "missing_on_launch": 2}.get(case, 0)
        if case == "local_hooks":
            assert hooks.read_bytes() == b'{"existing":{}}'
    finally:
        await provider.terminate()


@pytest.mark.parametrize("case", ["ok", "agent", "model", "cwd", "malformed"])
async def test_new_cli_warns_but_still_checks_init(
    tmp_path, fake_process_factory, monkeypatch, caplog, case
):
    factory, spawned = fake_process_factory
    resolve = guard.verified_executable
    provider, _ = setup(tmp_path, factory, monkeypatch, model="future-chat", case=case)
    binary = tmp_path / "agy.exe"
    binary.write_bytes(b"stub")
    monkeypatch.setattr(guard, "verified_executable", resolve)
    monkeypatch.setattr(guard.shutil, "which", lambda _: str(binary))
    monkeypatch.setattr(
        guard.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"2.0.1\r\n")
    )
    try:
        result = await provider.text_chat(session_id="s", prompt="private")
        assert caplog.text.count("2.0.1") == 1
        assert "private" not in caplog.text
        assert len(spawned) == 1
        assert len(spawned[0][2].stdin_lines) == (1 if case == "ok" else 0)
        assert (result.completion_text == "ok") == (case == "ok")
    finally:
        await provider.terminate()


def test_version_probe_is_advisory_and_cached_by_binary(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(guard, "WINDOWS", True)
    binary = tmp_path / "agy.exe"
    binary.write_bytes(b"stub")
    monkeypatch.setattr(guard.shutil, "which", lambda _: str(binary))
    calls = []

    def probe(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout=b"1.5.30\r\n")
        if len(calls) == 2:
            return SimpleNamespace(returncode=0, stdout=b"1.5.31")
        if len(calls) == 3:
            return SimpleNamespace(returncode=0, stdout=b"invalid\nPRIVATE DATA")
        if len(calls) == 4:
            return SimpleNamespace(returncode=1, stdout=b"1.5.30")
        raise guard.subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(guard.subprocess, "run", probe)
    assert guard.verified_executable(str(binary)) == str(binary)
    assert not caplog.text
    # Rapid same-size rewrites can share a timestamp on Windows. Model distinct upgrades.
    mtime = binary.stat().st_mtime_ns
    for content in (b"new", b"unknown", b"exit", b"timeout"):
        binary.write_bytes(content)
        mtime += 2_000_000_000
        os.utime(binary, ns=(mtime, mtime))
        for _ in range(2):
            assert guard.verified_executable(str(binary)) == str(binary)
    assert len(calls) == 5
    assert caplog.text.count("1.5.31") == 1
    assert "PRIVATE DATA" not in caplog.text
    assert len(caplog.records) == 4


def test_linux_hook_argv_roundtrip_and_denial(monkeypatch):
    interpreter = sys.executable
    monkeypatch.setattr(guard, "WINDOWS", False)
    python = "/tmp/带 空格/it's $HOME (dev)/python"
    monkeypatch.setattr(sys, "executable", python)
    hook = json.loads(guard.hook_bytes())["agy-search-guard"]["PreToolUse"][0]
    assert hook["matcher"] == "^search_web$"
    argv = shlex.split(hook["hooks"][0]["command"])
    assert argv[:4] == [python, "-I", "-S", "-c"]
    assert len(argv) == 5
    output = subprocess.check_output([interpreter, *argv[1:]], timeout=5)
    assert json.loads(output) == {"decision": "deny", "reason": guard.DENIAL}


@pytest.mark.skipif(sys.platform != "linux", reason="Linux executable permissions and symlinks")
def test_linux_executable_and_hook_paths(tmp_path, monkeypatch):
    import os

    folder = tmp_path / "it's $HOME (测试)"
    folder.mkdir()
    python = folder / "python 3"
    python.symlink_to(sys.executable)
    monkeypatch.setattr(sys, "executable", str(python))
    hook = json.loads(guard.hook_bytes())["agy-search-guard"]["PreToolUse"][0]
    command = hook["hooks"][0]["command"]
    output = subprocess.check_output(["/bin/sh", "-c", command], timeout=5)
    assert json.loads(output) == {"decision": "deny", "reason": guard.DENIAL}
    cli = folder / "agy"
    target = folder / "agy-bin"
    cli.symlink_to(target)
    probes = []
    monkeypatch.setattr(guard, "_report_version", lambda *args: probes.append(args[0]))
    assert guard.verified_executable(str(cli)) is None
    target.write_bytes(b"#!/bin/sh\nexit 0\n")
    target.chmod(0o700)
    assert guard.verified_executable(str(cli)) is None
    target.write_bytes(Path(sys.executable).read_bytes())
    target.chmod(0o600)
    assert guard.verified_executable(str(cli)) is None
    target.chmod(0o111)
    if not os.access(target, os.R_OK):
        assert guard.verified_executable(str(cli)) is None
    assert not probes
    target.chmod(0o700)
    assert guard.verified_executable(str(cli)) == str(target)
    assert probes == [str(target)]
    python.unlink()
    assert guard.verified_executable(str(cli)) is None
