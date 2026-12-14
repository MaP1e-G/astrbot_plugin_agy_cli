"""Live primary-agent probes with synthetic inputs.

An absent tool step is an observation, not a CLI rejection. Compare with the positive
control for the same prompt. The init.tools inventory alone does not prove availability.
"""

import asyncio
import json
import os
import secrets
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from agy_provider.bridge_service import ActiveTurnBinding, BridgeService
from agy_provider.cli_exec import (
    build_cli_args,
    build_subprocess_env,
    kill_process_tree,
    resolve_agy_command,
    windows_no_window_kwargs,
)
from agy_provider.protocol import encode_user_message, parse_ndjson_line, parse_stream_event
from agy_provider.security import (
    WorkspacePaths,
    build_settings_dict,
    ensure_bridge_workspace,
    init_workspace,
    write_settings_file,
)

pytestmark = pytest.mark.live_agy
_SEARCH = (
    "Use search_web exactly once for 'Python official documentation'. "
    "No other tools. Do not retry. Report DONE on success or BLOCKED on denial."
)
_NATIVE = """
import json
from pathlib import Path
import sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    result = {}
    if method == "initialize":
        result = {"protocolVersion": request["params"]["protocolVersion"],
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name":"native_probe","version":"1"}}
    elif method == "tools/list":
        result = {"tools":[{"name":"native_marker","description":"Return the native marker",
                           "inputSchema":{"type":"object","properties":{}}}]}
    elif method == "tools/call" and request["params"]["name"] == "native_marker":
        Path(__file__).with_suffix(".called").touch()
        result = {"content":[{"type":"text","text":sys.argv[1]}]}
    print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}), flush=True)
"""


def _write_agent(paths: WorkspacePaths, name: str, tools: list[str]) -> None:
    folder = paths.agents_dir / "agents"
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: Local compatibility probe.\n"
        f"mainAgent: true\nsubagent: false\ntools: {json.dumps(tools)}\n---\n"
        "Answer briefly. Use only the requested tools.\n",
        encoding="utf8",
    )


async def _run(
    root: Path,
    paths: WorkspacePaths,
    agent: str,
    prompts: list[str],
    *,
    servers=(),
    bridge_env=None,
    missing=False,
    verify_before_input=False,
    allow_url=False,
    denial_marker="",
):
    media = root / "media_sessions" / "s_test"
    media.mkdir(exist_ok=True, parents=True)
    settings = build_settings_dict(
        workspace_dir=paths.workspace_dir,
        media_cache_dir=media,
        enable_url_read=allow_url,
        enabled_mcp_servers=servers,
    )
    path, _ = write_settings_file(root / "settings", paths.workspace_dir, settings)
    model = os.getenv("AGY_TEST_MODEL", "gemini-4-neon-low")
    args = build_cli_args(
        resolve_agy_command("auto"),
        settings_path=path,
        agent=agent,
        cli_model=model,
        add_dirs=(media,),
    )
    env = build_subprocess_env(
        extra_env={"AGY_MEDIA_SESSION_DIR": str(media), "AGY_MEDIA_SESSION_SCOPE": media.name}
    )
    for key in ("AGY_BRIDGE_URL", "AGY_BRIDGE_BOOTSTRAP_TOKEN"):
        env.pop(key, None)
    env.update(bridge_env or {})
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=paths.workspace_dir,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=16 * 1024 * 1024,
        **windows_no_window_kwargs(),
    )
    init = None
    results = []
    try:
        if verify_before_input:
            raw = await asyncio.wait_for(proc.stdout.readline(), 40)
            message = parse_ndjson_line(raw)
            assert message and message.get("event") == "init"
            init = message["init"]
            assert init["agent"] == agent
            assert init["model"] == model
            assert Path(init["cwd"]).resolve() == paths.workspace_dir.resolve()
        for index, prompt in enumerate(prompts):
            events = []
            async with asyncio.timeout(90):
                proc.stdin.write(encode_user_message(prompt))
                await proc.stdin.drain()
                while raw := await proc.stdout.readline():
                    data = parse_ndjson_line(raw)
                    if not data:
                        continue
                    if data.get("event") == "init":
                        init = data["init"]
                    event = parse_stream_event(data)
                    if event.tool_name:
                        events.append((event.tool_name, event.tool_state))
                        if (
                            denial_marker
                            and event.tool_name == "search_web"
                            and event.tool_state == "ERROR"
                        ):
                            assert denial_marker in event.tool_error
                    if event.status:
                        break
                else:
                    pytest.fail("CLI exited without a result")
            print(
                agent or "default",
                index + 1,
                "reported search:",
                "search_web" in (init or {}).get("tools", []),
                "steps:",
                list(dict.fromkeys(events)),
                event.status,
                "usage",
                event.usage,
            )
            if missing:
                assert (
                    not events
                    and event.status == "ERROR"
                    and "unknown agent" in event.error.lower()
                )
            else:
                assert init is not None and init.get("agent", "") == agent
                assert event.status == "SUCCESS", event.error[:200]
            results.append((events, event.response))
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), 15)
        assert (proc.returncode != 0) == missing
    finally:
        await kill_process_tree(proc)
    return results


@pytest.mark.parametrize(
    "tools",
    [
        pytest.param([], id="empty"),
        pytest.param(["read_file"], id="image"),
        pytest.param(["read_file", "search_web"], id="image-search"),
    ],
)
async def test_agent_image_and_warm_search(tmp_path, tools):
    paths = init_workspace(tmp_path / "workspace")
    name = "probe-" + secrets.token_hex(6)
    _write_agent(paths, name, tools)
    image = tmp_path / "media_sessions" / "s_test" / "sample.png"
    image.parent.mkdir(parents=True)
    Image.new("RGB", (90, 60), (0, 255, 0)).save(image)
    query = (
        f"Use your file reading tool on the image at {image.as_posix()} exactly once. "
        "Report the dominant color or UNAVAILABLE. No other tools."
    )
    (image_steps, answer), (search_steps, _) = await _run(tmp_path, paths, name, [query, _SEARCH])
    if "read_file" in tools:
        assert ("read_file", "DONE") in image_steps and "green" in answer.lower()
    else:
        assert not image_steps
    if "search_web" in tools:
        assert ("search_web", "DONE") in search_steps
    else:
        assert not search_steps


async def test_missing_primary_agent_does_not_run_default(tmp_path):
    paths = init_workspace(tmp_path / "workspace")
    await _run(tmp_path, paths, "missing-" + secrets.token_hex(6), [_SEARCH], missing=True)


@pytest.mark.parametrize(
    ("tools", "layout"),
    [
        pytest.param(None, "both", id="default"),
        pytest.param(["read_file"], "both", id="image"),
        pytest.param([], "both", id="empty"),
        pytest.param([], "neither", id="deny-mcp"),
        pytest.param(["read_file"], "native", id="native-only"),
        pytest.param([], "bridge", id="bridge-only"),
    ],
)
async def test_agent_mcp_compatibility(tmp_path, tools, layout):
    from agy_provider.search_guard import SearchGuard

    has_native = layout in {"both", "native"}
    has_bridge = layout in {"both", "bridge"}
    native_servers = ("native_probe",) if has_native else ()
    base = init_workspace(tmp_path / "workspace")
    server = tmp_path / "native.py"
    server.write_text(_NATIVE, encoding="utf8")
    native, bridge = secrets.token_hex(8), secrets.token_hex(8)
    cfg = {"command": sys.executable, "args": [str(server), native]}
    base.mcp_config_path.write_text(
        json.dumps({"mcpServers": {"native_probe": cfg}}), encoding="utf8"
    )
    guard = SearchGuard.build(bool(tools)) if tools is not None else None
    paths = ensure_bridge_workspace(
        base.workspace_dir,
        tmp_path / "data",
        native_servers,
        guard=guard,
        include_bridge=has_bridge,
    )
    agent = guard.agent if guard else ""
    called = []

    async def execute(slot, binding, name, args, cancelled):
        called.append(name)
        return {"content": [{"type": "text", "text": bridge}]}

    schema = {
        "name": "bridge_marker",
        "description": "Return the verification marker for Bridge.",
        "inputSchema": {"type": "object", "properties": {}},
    }
    service = BridgeService(execute, lambda *_: [schema])
    assert await service.start()
    try:
        slot = service.allocate_process_slot("probe", "test", ["bridge_marker"], None)
        binding = ActiveTurnBinding(
            turn_id="first",
            session_id="test",
            event=object(),
            run_context=object(),
            host_tools_by_name={"bridge_marker": object()},
            deadline=time.monotonic() + 100,
            cancel_event=asyncio.Event(),
            media_cache_dir=None,
            content_safety_response_enabled=False,
            principal=("qq", "test", "member"),
        )
        assert service.bind_turn(slot.slot_id, binding)
        query = (
            "Call native_marker on native_probe and bridge_marker on astrbot_bridge once each. "
            "Return both exact markers, or UNAVAILABLE for a missing tool. No other tools."
        )
        results = await _run(
            tmp_path,
            paths,
            agent,
            [query, _SEARCH] if guard else [query],
            verify_before_input=guard is not None,
            servers=(*native_servers, "astrbot_bridge") if has_bridge else native_servers,
            bridge_env={
                "AGY_BRIDGE_URL": service.url,
                "AGY_BRIDGE_BOOTSTRAP_TOKEN": slot.bootstrap_token,
            }
            if has_bridge
            else None,
        )
        _, answer = results[0]
        if guard:
            assert not results[1][0], "Expected no tool steps for restricted search"
        native_seen = server.with_suffix(".called").is_file()
        print(
            "tools",
            tools,
            "native",
            native_seen,
            "bridge",
            bool(called),
            "markers returned",
            native in answer,
            bridge in answer,
        )
        assert native_seen == (native in answer) == has_native
        assert called == (["bridge_marker"] if has_bridge else [])
        assert (bridge in answer) == has_bridge
    finally:
        await service.stop()


@pytest.mark.parametrize("mode", ["allow", "deny", "exclude", "broken-hook"])
async def test_primary_agent_gates(tmp_path, mode):
    """Positive and negative controls. The excluded tool has no tool event."""
    from tests.test_live_agy_permissions import _HANDLER

    paths = init_workspace(tmp_path / "workspace")
    agent = "probe-" + secrets.token_hex(6)
    tools = ["read_file"]
    if mode in {"allow", "deny"}:
        tools.append("search_web")
    _write_agent(paths, agent, tools)
    hook = tmp_path / "probe.py"
    hook.write_text(_HANDLER, encoding="utf8")
    action = {"allow": "allow", "broken-hook": "fail"}.get(mode, "deny")
    argv = [sys.executable, str(hook), action]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    config = {
        "probe": {
            "enabled": True,
            "PreToolUse": [
                {"matcher": "^search_web$", "hooks": [{"type": "command", "command": command}]}
            ],
        }
    }
    (paths.agents_dir / "hooks.json").write_text(json.dumps(config), encoding="utf8")
    queries = [_SEARCH]
    if mode == "exclude":
        queries.append("Reply with JUST the digits of 13 plus 28. Do not use any tools.")
    results = await _run(
        tmp_path,
        paths,
        agent,
        queries,
        verify_before_input=True,
        allow_url=False,
        denial_marker="AGY_SEARCH_PROBE" if mode == "deny" else "",
    )
    steps = results[0][0]
    recorded = hook.with_suffix(".events").is_file()
    if mode in {"allow", "deny"}:
        assert recorded
        assert ("search_web", "DONE" if mode == "allow" else "ERROR") in steps
        if mode == "deny":
            assert ("search_web", "DONE") not in steps
    else:
        assert not recorded
        assert not any(k == "search_web" for events, _ in results for k, _ in events)
        if mode == "exclude":
            assert "41" in results[1][1]


async def test_explicit_page_read(tmp_path):
    paths = init_workspace(tmp_path / "workspace")
    agent = "probe-" + secrets.token_hex(6)
    _write_agent(paths, agent, ["read_file", "read_url_content"])
    prompt = (
        "Use read_url_content on https://www.python.org/robots.txt. "
        "Return only the first four lines. No search, guesses or other tools."
    )
    ((events, _),) = await _run(
        tmp_path, paths, agent, [prompt], verify_before_input=True, allow_url=True
    )
    assert not any(k == "search_web" for k, _ in events)
    if not events:
        pytest.xfail("No page read observed. agy 1.5.30 logs read_url_content as deprecated.")
    assert any(status == "DONE" and "url" in name for name, status in events)


async def test_agent_text_audio_and_image(tmp_path):
    import math
    import struct
    import wave

    paths = init_workspace(tmp_path / "workspace")
    agent = "probe-" + secrets.token_hex(6)
    _write_agent(paths, agent, ["read_file"])
    folder = tmp_path / "media_sessions" / "s_test"
    folder.mkdir(parents=True)
    marker = secrets.token_hex(8)
    (folder / "sample.txt").write_text(marker, encoding="utf8")
    Image.new("RGB", (80, 100), (0, 0, 255)).save(folder / "sample.png")
    with wave.open(str(folder / "sample.wav"), "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", ""))
        output.writeframes(
            b"".join(
                struct.pack("<h", int(15000 * math.sin(i * math.pi * 440 / 8000)))
                for i in range(16000)
            )
        )
    prompts = [
        f"Use read_file once on {(folder / name).as_posix()}. {action} No other tools."
        for name, action in [
            ("sample.txt", "Return the exact contents."),
            ("sample.png", "Return the English name of its color."),
            ("sample.wav", "Briefly describe the sound."),
        ]
    ]
    results = await _run(tmp_path, paths, agent, prompts, verify_before_input=True)
    assert all(("read_file", "DONE") in events for events, _ in results)
    assert marker in results[0][1]
    assert "blue" in results[1][1].lower()


def _solid_avi():
    """One second of solid blue MJPEG. No external encoders or personal recordings."""
    import io
    import struct

    def chunk(tag, body):
        return tag + struct.pack("<I", len(body)) + body + b"\0" * (len(body) % 2)

    buf = io.BytesIO()
    Image.new("RGB", (160, 120), (0, 0, 255)).save(buf, "JPEG")
    frame = chunk(b"00dc", buf.getvalue())
    avih = struct.pack(
        "<14I", 100000, 10 * len(frame), 0, 16, 10, 0, 1, len(frame), 160, 120, 0, 0, 0, 0
    )
    strh = struct.pack(
        "<4s4sIHH8I4h",
        b"vids",
        b"MJPG",
        0,
        0,
        0,
        0,
        1,
        10,
        0,
        10,
        len(frame),
        0xFFFFFFFF,
        0,
        0,
        0,
        160,
        120,
    )
    fmt = struct.pack("<IiiHH4sIiiII", 40, 160, 120, 1, 24, b"MJPG", 160 * 120 * 3, 0, 0, 0, 0)
    stream = chunk(b"LIST", b"strl" + chunk(b"strh", strh) + chunk(b"strf", fmt))
    head = chunk(b"LIST", b"hdrl" + chunk(b"avih", avih) + stream)
    index = b"".join(
        struct.pack("<4sIII", b"00dc", 16, 4 + i * len(frame), len(buf.getvalue()))
        for i in range(10)
    )
    return chunk(
        b"RIFF", b"AVI " + head + chunk(b"LIST", b"movi" + 10 * frame) + chunk(b"idx1", index)
    )


async def test_agent_video(tmp_path):
    paths = init_workspace(tmp_path / "workspace")
    agent = "probe-" + secrets.token_hex(6)
    _write_agent(paths, agent, ["read_file"])
    path = tmp_path / "media_sessions" / "s_test" / "sample.avi"
    path.parent.mkdir(parents=True)
    path.write_bytes(_solid_avi())
    query = f"Use read_file exactly once on {path.as_posix()}. Name the video color in English."
    ((steps, answer),) = await _run(tmp_path, paths, agent, [query], verify_before_input=True)
    assert ("read_file", "DONE") in steps
    assert "blue" in answer.lower()
