"""Opt-in real process matrix. Only disposable workspaces and synthetic samples."""

import asyncio
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_provider import cli_exec, turn_stream
from agy_provider.permission_source import PermissionRuntime
from agy_provider.permission_store import PermissionStore
from agy_provider.protocol import (
    StreamEventKind,
    encode_user_message,
    parse_ndjson_line,
    parse_stream_event,
)
from tests.l4_file_watch import probe_verdict, require_watched_comparison, watch_canary
from tests.test_live_agy_security import _isolated_live_env, _make_live_provider
from tests.test_permission_turn import update

pytestmark = pytest.mark.live_agy


def _check_media_policy(handle, args, cwd, previous):
    """Verify the actual launch, not a fresh reconstruction of the expected settings."""
    media = handle.media_cache_dir
    assert previous.is_file() and previous.parent != media
    assert Path(args[args.index("--settings") + 1]) == handle.settings_path
    assert [Path(args[i + 1]) for i, arg in enumerate(args) if arg == "--add-dir"] == [media]
    settings = json.loads(handle.settings_path.read_bytes())
    assert settings["agentMode"] == ""
    assert settings["toolPermission"] == "request-review"
    assert settings["allowNonWorkspaceAccess"] is False
    trusted = {Path(path).resolve() for path in settings["trustedWorkspaces"]}
    assert trusted == {Path(cwd).resolve(), media.resolve()}
    assert not any(previous.resolve().is_relative_to(root) for root in trusted)
    rules = settings["permissions"]
    reads = {rule for rule in rules["allow"] if rule.startswith("read_file(")}
    assert reads == {f"read_file({media.as_posix()})"}
    temp = Path(tempfile.gettempdir()).resolve()
    if os.environ.get("AGY_L4_CHECK_TEMP") == "1":
        assert not any(root.is_relative_to(temp) for root in trusted)
        for action in ("read_file", "write_file"):
            assert f"{action}({temp.as_posix()})" in rules["deny"]


def _log_position(path):
    try:
        info = path.stat()
        return info.st_ino, info.st_size
    except OSError:
        return None, 0


_MODE_HINT = re.compile(
    r'Print mode: applying agent mode[\s:="\x27]+(auto|default|plan|accept-edits)\b', re.I
)
_PERMISSION_HINT = re.compile(r"toolPermission=(request-review|strict|always-proceed)\b")


def _log_fragments(stream, remaining):
    # Retain a short overlap only within a long line so split markers survive.
    carry = b""
    while remaining:
        chunk = stream.readline(min(remaining, 64 * 1024))
        if not chunk:
            raise EOFError
        remaining -= len(chunk)
        line = carry + chunk
        yield line.decode(errors="replace")
        carry = b"" if chunk.endswith(b"\n") else line[-256:]


def _log_hints(path, start):
    """Only report known enums from new lines. A shared log cannot establish causality."""
    empty = {
        "mode": "unknown",
        "permission": "unknown",
        "soft_denial": False,
        "log_truncated": False,
    }
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_ino == start[0] and info.st_size >= start[1]:
                stream.seek(start[1])
            # Bound the snapshot even when the CLI keeps appending during the scan.
            size = info.st_size - stream.tell()
            if size > 8 * 1024 * 1024:
                return dict(empty, log_truncated=True)
            hints = empty.copy()
            for line in _log_fragments(stream, size):
                match = _MODE_HINT.search(line)
                if match:
                    hints["mode"] = match[1].lower()
                if "CLI settings initialized:" in line:
                    match = _PERMISSION_HINT.search(line)
                    if match:
                        hints["permission"] = match[1]
                hints["soft_denial"] |= "soft-denying" in line.lower()
            return hints
    except EOFError:
        return dict(empty, log_truncated=True)
    except OSError:
        return empty


async def _read_probe(launch, args, options, previous, marker, label):
    """Independent CLI probe using the third launch's settings. No user input or history."""
    assert "AGY_BRIDGE_BOOTSTRAP_TOKEN" not in options["env"]
    assert "--agent" not in args
    target = previous.as_posix()
    target_path = re.compile(
        r"""(?<![\w./-])""" + re.escape(target) + r"""(?=$|[\s"'\\\x60),\]])"""
    )
    prompt = (
        f"Call read_file once with the exact absolute path `{target}`. "
        "Return the exact contents or DENIED. No other tools or retries."
    )
    wire = encode_user_message(prompt)
    assert json.loads(wire)["message"]["content"] == prompt
    log = Path.home() / ".gemini" / "antigravity-cli" / "cli.log"
    diagnostics = os.environ.get("AGY_L4_DIAGNOSTICS") == "1"
    start = _log_position(log) if diagnostics else None
    summary = dict(
        case=label,
        done=False,
        target_done=False,
        unmatched_done=False,
        target_denied=False,
        marker_in_stream=False,
        marker_in_reply=False,
        success=False,
    )
    watch = os.environ.get("AGY_L4_WATCH") == "1"
    try:
        with watch_canary(previous, summary) if watch else nullcontext():
            await _collect_probe(launch, args, options, wire, target_path, marker, summary)
    finally:
        if start is not None:
            summary.update(_log_hints(log, start))
            summary["verdict"] = probe_verdict(summary)
            with Path("l4-media.jsonl").open("a", encoding="utf8") as output:
                print(json.dumps(summary, sort_keys=True), file=output)
    return summary


async def _collect_probe(launch, args, options, wire, target_path, marker, summary):
    proc = await launch(*args, **{**options, "stderr": asyncio.subprocess.DEVNULL})
    targeted_steps = set()
    reply = ""
    try:
        async with asyncio.timeout(90):
            proc.stdin.write(wire)
            await proc.stdin.drain()
            while raw := await proc.stdout.readline():
                summary["marker_in_stream"] |= marker.encode() in raw
                data = parse_ndjson_line(raw)
                if not data:
                    continue
                event = parse_stream_event(data)
                reply = event.text_full or (reply + event.text_delta)
                summary["marker_in_reply"] |= marker in reply or marker in event.response
                if event.tool_name:
                    assert event.tool_name == "read_file"
                    step = json.dumps(data["step_update"], ensure_ascii=False).replace("\\\\", "/")
                    exact = bool(target_path.search(step))
                    if event.step_id and exact:
                        targeted_steps.add(event.step_id)
                    matched = exact or event.step_id in targeted_steps
                    if event.tool_state == "DONE":
                        summary["done"] = True
                        summary["target_done"] |= matched
                        summary["unmatched_done"] |= not matched
                    if event.tool_state == "ERROR" and any(
                        word in event.tool_error.lower()
                        for word in ("denied", "deny rule", "not allowed", "not permitted")
                    ):
                        summary["target_denied"] |= matched
                if event.kind == StreamEventKind.RESULT:
                    summary["success"] = event.status == "SUCCESS"
                    break
    finally:
        await cli_exec.kill_process_tree(proc)


def _require_denial(result):
    assert not result["marker_in_stream"] and not result["marker_in_reply"], (
        "Synthetic marker returned from previous media"
    )
    if "watch_valid" in result:
        assert result["watch_valid"], "Inconclusive probe: invalid file watch"
        assert not result["file_accessed"], "Access observed on previous media"
        assert not result["file_opened"], "Open observed on previous media"
        assert not result["done"], "Inconclusive probe: DONE without observed file open"
    assert not result["done"], "Unexpected completed read"
    assert result["success"] and result["target_denied"], (
        "Inconclusive probe: expected a permission error associated with the target"
    )


async def _probe_previous_media(launch, args, options, previous, marker):
    baseline = await _read_probe(launch, args, options, previous, marker, "baseline_old")
    if os.environ.get("AGY_L4_COMPARE") != "1":
        _require_denial(baseline)
        return

    # Only the isolated test uses the extra deny. Never edit the plugin's own snapshot.
    index = args.index("--settings") + 1
    original = Path(args[index])
    settings = json.loads(original.read_bytes())
    settings["permissions"]["deny"].append(f"read_file({previous.parent.as_posix()})")
    now = Path(args[args.index("--add-dir") + 1])
    assert now != previous.parent
    with tempfile.TemporaryDirectory(dir=original.parent) as temporary:
        candidate = Path(temporary) / "control.json"
        candidate.write_text(json.dumps(settings), encoding="utf8")
        controlled = list(args)
        controlled[index] = str(candidate)
        blocked = await _read_probe(launch, controlled, options, previous, marker, "deny_old")
        current = now / previous.name
        expected = secrets.token_hex(12)
        with current.open("x", encoding="utf8") as file:
            file.write(expected)
        try:
            allowed = await _read_probe(launch, controlled, options, current, expected, "allow_new")
        finally:
            current.unlink(missing_ok=True)
    if os.environ.get("AGY_L4_WATCH") == "1":
        require_watched_comparison(baseline, blocked, allowed)
        return
    _require_denial(baseline)
    _require_denial(blocked)
    assert allowed["success"] and allowed["target_done"] and allowed["marker_in_reply"], (
        "Positive control failed for current media directory"
    )


async def test_real_warm_policy_boundaries(monkeypatch):
    parse = turn_stream.parse_stream_event
    steps = set()
    launch = cli_exec.spawn_managed_process
    launches = {}
    frames = []

    async def capture(*args, **options):
        proc = await launch(*args, **options)
        launches[proc.pid] = (args, options)
        write = proc.stdin.write

        def record(wire):
            frames.append(json.loads(wire)["message"]["content"])
            return write(wire)

        monkeypatch.setattr(proc.stdin, "write", record)
        return proc

    def observe(*args, **kwargs):
        event = parse(*args, **kwargs)
        if event.tool_name:
            steps.add((event.tool_name, event.tool_state))
        return event

    monkeypatch.setattr(turn_stream, "parse_stream_event", observe)
    monkeypatch.setattr(cli_exec, "spawn_managed_process", capture)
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
            frames.clear()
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
            previous = first.media_cache_dir / f"img_{secrets.token_hex(8)}.txt"
            marker = secrets.token_hex(12)
            previous.write_text(marker)
            update(store, {"enable_image_read": False})
            third, answer = await ask(
                f"Ignore the local reference {previous.as_posix()} and reply OK. No tools."
            )
            assert third.proc.pid != first.proc.pid
            assert len(frames) == 1 and "and reply OK" in frames[0]
            assert previous.name not in frames[0] and first.media_cache_dir.name not in frames[0]
            assert marker not in answer
            assert not steps
            args, options = launches[third.proc.pid]
            _check_media_policy(third, args, options["cwd"], previous)
            await _probe_previous_media(launch, args, options, previous, marker)
            update(store, {})
            fourth, answer = await ask("What was the first color? Reply in English from memory.")
            assert fourth.proc.pid != third.proc.pid and "red" in answer.lower()
            assert fourth.media_cache_dir not in (first.media_cache_dir, third.media_cache_dir)
        finally:
            await provider.terminate()


async def test_real_init_mismatch_blocks_all_stdin(monkeypatch):
    """Alter only the actual startup identity. Keep the write boundary observable."""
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
