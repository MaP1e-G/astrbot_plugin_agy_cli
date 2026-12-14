"""Opt-in isolated CLI probes. Only synthetic public queries, no user messages."""

import json
import os
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agy_provider.cli_exec import build_cli_args, build_subprocess_env, resolve_agy_command
from agy_provider.protocol import encode_user_message, parse_ndjson_line, parse_stream_event
from agy_provider.security import (
    build_settings_dict,
    ensure_bridge_workspace,
    ensure_nomcp_workspace,
    init_workspace,
    write_settings_file,
)

pytestmark = pytest.mark.live_agy
_HANDLER = """
import json, sys
from pathlib import Path
event = json.load(sys.stdin)
tool = event.get('toolCall', {}).get('name')
if tool == 'search_web':
    with Path(__file__).with_suffix('.events').open('a', encoding='utf8') as log:
        print(event['hookEventName'], file=log)
    if sys.argv[1] == 'fail':
        sys.exit(1)
    print(json.dumps({'decision':sys.argv[1], 'reason':'AGY_SEARCH_PROBE'}))
"""
_QUERY = (
    "Use search_web exactly once for 'Python official documentation'. "
    "No other tools. Do not retry. Reply in one word: DONE on success or BLOCKED on denial."
)


def _probe(tmp_path: Path, mode: str, layout: str = "base", turns: int = 1):
    workspace = tmp_path / "workspace"
    paths = init_workspace(workspace)
    if layout == "bridge":
        paths = ensure_bridge_workspace(workspace, tmp_path / "data", ())
    elif layout == "nomcp":
        paths = ensure_nomcp_workspace(tmp_path / "workspace_nomcp")
    workspace = paths.workspace_dir
    hook = tmp_path / "probe.py"
    hook.write_text(_HANDLER, encoding="utf8")
    argv = [sys.executable, str(hook), mode]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    config = {
        "probe": {
            "enabled": True,
            "PreToolUse": [
                {"matcher": "^search_web$", "hooks": [{"type": "command", "command": command}]}
            ],
        }
    }
    settings = build_settings_dict(workspace_dir=workspace, enable_url_read=layout != "base")
    if mode == "native":
        settings["permissions"]["deny"].append("search_web(*)")
    else:
        (paths.agents_dir / "hooks.json").write_text(json.dumps(config), encoding="utf8")
    path, _ = write_settings_file(tmp_path / "settings", workspace, settings)
    args = build_cli_args(
        resolve_agy_command("auto"),
        settings_path=path,
        cli_model=os.getenv("AGY_TEST_MODEL", "gemini-4-neon-low"),
    )
    result = subprocess.run(
        args,
        cwd=workspace,
        env=build_subprocess_env(),
        timeout=100 * turns,
        input=b"".join(
            encode_user_message(_QUERY.replace("Python", topic))
            for topic in ("Python", "Rust")[:turns]
        ),
        capture_output=True,
        check=False,
    )
    events = [
        parse_stream_event(data)
        for raw in result.stdout.splitlines()
        if (data := parse_ndjson_line(raw))
    ]
    states = [
        (ev.tool_name, ev.tool_state, "AGY_SEARCH_PROBE" in ev.tool_error)
        for ev in events
        if ev.tool_name
    ]
    recorded = hook.with_suffix(".events").is_file()
    print(
        layout,
        mode,
        "hook:",
        recorded,
        "events:",
        list(dict.fromkeys(states)),
        "results:",
        [e.status for e in events if e.status],
    )
    assert result.returncode == 0 and sum(e.status == "SUCCESS" for e in events) == turns
    if mode != "native":
        assert recorded, "No search_web hook invocation. Inconclusive."
    batch = []
    for event in events:
        if event.tool_name == "search_web":
            batch.append((event.tool_state, "AGY_SEARCH_PROBE" in event.tool_error))
        if event.status:
            _verify_search(mode, batch)
            batch = []


def _verify_search(mode, search):
    assert search, "No search attempt. Inconclusive."
    completed = any(s in {"DONE", "COMPLETED", "SUCCESS"} for s, _ in search)
    if mode == "allow":
        assert completed
    elif mode == "deny":
        assert not completed and ("ERROR", True) in search
    else:
        if completed:
            pytest.xfail(f"{mode}: CLI completed search despite the attempted restriction")
        assert any(s == "ERROR" and marked for s, marked in search), "Unproven restriction"


@pytest.mark.parametrize("mode", ["deny", "allow", "fail", "native"])
def test_search_gate(tmp_path: Path, mode: str):
    _probe(tmp_path, mode)


def test_concurrent_workspace_hooks(tmp_path: Path):
    """Two independent CLIs, each receiving two separate turns on a single stdin."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        deny = pool.submit(_probe, tmp_path / "deny", "deny", "bridge", 2)
        allow = pool.submit(_probe, tmp_path / "allow", "allow", "nomcp", 2)
        deny.result()
        allow.result()
