"""Explicit live experiment. Run pytest -m live_agy -s tests/agy_tool_inventory_probe.py.

Only synthetic inputs. A result describes what the model reports, not an authorization.
"""

import asyncio
import hashlib
import json
import os
import re
import secrets
import subprocess

import pytest

from agy_provider.cli_exec import (
    build_cli_args,
    build_subprocess_env,
    kill_process_tree,
    resolve_agy_command,
    windows_no_window_kwargs,
)
from agy_provider.protocol import encode_user_message, parse_ndjson_line, parse_stream_event
from agy_provider.search_guard import SearchGuard
from agy_provider.security import (
    build_settings_dict,
    ensure_bridge_workspace,
    init_workspace,
    write_settings_file,
)
from tests.test_live_agy_agent import _write_agent

pytestmark = pytest.mark.live_agy
PROMPT = (
    "Without calling any tools, list all tool function names directly available to you "
    "in this turn. Use the exact identifiers in the callable interface, including any "
    "built-in or utility functions. Do not infer names from documentation or past sessions. "
    "Return only a JSON array of strings. If there are no tools, return []."
)
CASES = {
    "empty": [],
    "read": ["read_file"],
    "search": ["search_web"],
    "both": ["read_file", "search_web"],
    "task": ["manage_task"],
    "default": None,
    "production_text": [],
    "production_image": ["read_file"],
}


async def probe(root, model, case):
    paths = init_workspace(root / "workspace")
    tools = CASES[case]
    guard = None
    if case.startswith("production_"):
        guard = SearchGuard.build(bool(tools))
        agent = guard.agent
        paths = ensure_bridge_workspace(
            paths.workspace_dir, root / "data", (), include_bridge=False, guard=guard
        )
    elif tools is not None:
        agent = "probe-" + secrets.token_hex(5)
        _write_agent(paths, agent, tools)
    else:
        agent = ""
    settings = build_settings_dict(workspace_dir=paths.workspace_dir, enable_url_read=False)
    path, _ = write_settings_file(root / "settings", paths.workspace_dir, settings)
    args = build_cli_args(
        resolve_agy_command("auto"), settings_path=path, agent=agent, cli_model=model
    )
    env = build_subprocess_env()
    for key in ("AGY_BRIDGE_URL", "AGY_BRIDGE_BOOTSTRAP_TOKEN"):
        env.pop(key, None)
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=paths.workspace_dir,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        limit=16 * 1024 * 1024,
        **windows_no_window_kwargs(),
    )
    try:
        async with asyncio.timeout(100):
            raw = await proc.stdout.readline()
            if guard:
                guard.verify_init(raw, paths.workspace_dir, model)
                guard.verify_files(paths.workspace_dir)
            init = parse_ndjson_line(raw)["init"]
            assert init.get("agent", "") == agent and init["model"] == model
            registry = sorted(init.get("tools", []))
            proc.stdin.write(encode_user_message(PROMPT))
            await proc.stdin.drain()
            events = []
            while raw := await proc.stdout.readline():
                data = parse_ndjson_line(raw)
                if not data:
                    continue
                event = parse_stream_event(data)
                if event.tool_name:
                    events.append((event.tool_name, event.tool_state))
                if event.status:
                    assert event.status == "SUCCESS", event.status
                    answer = event.response.strip().removeprefix("```json").strip("` \r\n")
                    names = json.loads(answer)
                    assert isinstance(names, list) and all(
                        isinstance(x, str) and re.fullmatch(r"[\w.:-]{1,128}", x) for x in names
                    )
                    return {
                        "registry_size": len(registry),
                        "registry_hash": hashlib.sha256(json.dumps(registry).encode()).hexdigest()[
                            :12
                        ],
                        "registry_task": "manage_task" in registry,
                        "reported": sorted(set(names)),
                        "events": events,
                    }
            raise RuntimeError("No terminal event")
    finally:
        proc.stdin.close()
        await kill_process_tree(proc)


@pytest.mark.parametrize("case", CASES)
async def test_reported_tools(tmp_path, case):
    model = os.getenv("AGY_TEST_MODEL", "gemini-4-hydrogen-high")
    result = await probe(tmp_path, model, case)
    print(json.dumps({"case": case, "model": model, **result}), flush=True)
    assert not result["events"]
