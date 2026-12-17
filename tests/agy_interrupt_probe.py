"""Manual live probe on Windows. Run python -m tests.agy_interrupt_probe <case>.

Uses synthetic messages and a private workspace. Each run may consume model quota.
The timeout case deliberately submits a follow-up after a partial result to
check whether the next result actually belongs to that follow-up.
"""

import argparse
import asyncio
import json
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import tests.conftest  # noqa: F401
from agy_provider.cli_exec import (
    build_cli_args,
    build_subprocess_env,
    kill_process_tree,
    resolve_agy_command,
    windows_no_window_kwargs,
)
from agy_provider.protocol import encode_user_message
from agy_provider.search_guard import SearchGuard
from agy_provider.security import (
    build_settings_dict,
    ensure_bridge_workspace,
    init_workspace,
    write_settings_file,
)

MODEL = "gemini-4-hydrogen-low"

# Run in a helper without a console. Only attach to the probe's own hidden console.
SEND_CTRL_C = """
import ctypes, os, sys, time
k = ctypes.windll.kernel32
pid = int(sys.argv[1])
k.FreeConsole()
if not k.AttachConsole(pid):
    raise ctypes.WinError()
try:
    pids = (ctypes.c_ulong * 8)()
    count = k.GetConsoleProcessList(pids, 8)
    if count != 2 or set(pids[:2]) != {os.getpid(), pid}:
        raise RuntimeError(f'Not an isolated pair ({count}), refusing to signal')
    if not k.SetConsoleCtrlHandler(None, True) or not k.GenerateConsoleCtrlEvent(0, 0):
        raise ctypes.WinError()
    time.sleep(.25)
finally:
    k.FreeConsole()
"""


async def run(root, case):
    guard = SearchGuard.build(False)
    paths = init_workspace(root / "workspace")
    paths = ensure_bridge_workspace(
        paths.workspace_dir, root / "data", (), include_bridge=False, guard=guard
    )
    ws = paths.workspace_dir
    settings = build_settings_dict(workspace_dir=ws, enable_url_read=False)
    path, _ = write_settings_file(root / "settings", ws, settings)
    args = build_cli_args(
        resolve_agy_command("auto"), settings_path=path, agent=guard.agent, cli_model=MODEL
    )
    env = build_subprocess_env()
    for name in ("AGY_BRIDGE_URL", "AGY_BRIDGE_BOOTSTRAP_TOKEN"):
        env.pop(name, None)
    flags = windows_no_window_kwargs()
    if case.startswith("ctrl-c"):
        flags["creationflags"] = subprocess.CREATE_NEW_CONSOLE
    if case == "timeout":
        args += ["--print-timeout", "4s"]
    start = time.monotonic()

    async def launch(*extra):
        return await asyncio.create_subprocess_exec(
            *args,
            *extra,
            cwd=ws,
            env=env,
            **flags,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )

    proc = await launch()

    def log(*parts):
        print(case, proc.pid, round(time.monotonic() - start, 3), *parts, flush=True)

    async def stderr():
        async for line in proc.stderr:
            s = line.decode(errors="replace").strip()
            if any(word in s.lower() for word in ("unsupported", "interrupt", "error", "failed")):
                log("stderr", s[:180])

    async def send(data):
        proc.stdin.write(data)
        await proc.stdin.drain()

    async def result(action=None):
        seen = set()
        while raw := await proc.stdout.readline():
            event = json.loads(raw)
            if event.get("event") == "result":
                r = event["result"]
                body = r.get("response", "")
                log(
                    "result",
                    r.get("status"),
                    r.get("finished_reason"),
                    r.get("num_turns"),
                    "chars",
                    len(body),
                    repr(body[:65]),
                    str(r.get("error", ""))[:140],
                )
                return r
            step = event.get("step_update", {})
            key = (step.get("step_type"), step.get("state"))
            if key not in seen:
                log("step", *key)
                seen.add(key)
            if key[0] == "tool":
                raise RuntimeError("unexpected tool")
            trigger = (
                key == ("user_input", "DONE")
                if case == "ctrl-c-early"
                else key == ("agent_response", "ACTIVE")
            )
            if action and trigger:
                await action()
                action = None
        log("EOF", await proc.wait())
        return None

    task = asyncio.create_task(stderr())
    try:
        async with asyncio.timeout(90):
            raw = await proc.stdout.readline()
            if not raw:
                log("init EOF", await proc.wait())
                return
            cid = guard.verify_init(raw, ws, MODEL)
            guard.verify_files(ws)
            log("verified init", MODEL)
            a, b = secrets.token_hex(5), secrets.token_hex(5)
            follow = encode_user_message(
                "No tools. Reply only with the values of markers A and B from earlier user "
                "messages, in order. Use NONE for each missing marker. Then give the first "
                "line of your most recent list, or NONE if unavailable."
            )
            sent = False

            async def interrupt():
                nonlocal sent
                log("trigger reached", case)
                sent = True
                if case in {"events", "control"}:
                    names = (
                        ("control_request",)
                        if case == "control"
                        else ("interrupt", "cancel", "abort", "stop")
                    )
                    for name in names:
                        await send(
                            (
                                json.dumps({"event": name, "request": {"subtype": "interrupt"}})
                                + "\n"
                            ).encode()
                        )
                    await send(follow)
                    log("follow-up written")
                if case.startswith("ctrl-c"):
                    signal = await asyncio.create_subprocess_exec(
                        sys._base_executable,
                        "-c",
                        SEND_CTRL_C,
                        str(proc.pid),
                        stderr=asyncio.subprocess.PIPE,
                        **windows_no_window_kwargs(),
                    )
                    _, err = await signal.communicate()
                    if signal.returncode:
                        raise RuntimeError(f"signal failed {signal.returncode} {err!r}")
                    log("signal sent")

            await send(encode_user_message(f"No tools. Marker A={a}. Reply only OK."))
            first = await result()
            if not first or first["status"] != "SUCCESS" or first.get("finished_reason"):
                return
            count = 180 if case == "timeout" else 65
            await send(
                encode_user_message(
                    f"No tools. Marker B={b}. Write a numbered list of {count} fruit names. "
                    "Start each line with a new random 6-digit code. "
                    "One per line. Finish with ENDLIST."
                )
            )
            r = await result(interrupt)
            log("intervened", sent, "complete list", bool(r and "ENDLIST" in r.get("response", "")))
            if not r:
                return
            if case == "ctrl-c-resume" and sent and cid:
                log("original process exit", await proc.wait())
                await task
                proc = await launch("--conversation", cid)
                task = asyncio.create_task(stderr())
                raw = await proc.stdout.readline()
                if not raw or guard.verify_init(raw, ws, MODEL) != cid:
                    log("could not verify resumed ID")
                    return
                log("resumed same conversation ID")
                await send(follow)
            elif case not in {"events", "control"} or not sent:
                await asyncio.sleep(1)
                log("returncode before follow-up", proc.returncode)
                if proc.returncode is None:
                    try:
                        await send(follow)
                        log("follow-up written")
                    except (ConnectionError, OSError) as exc:
                        log(type(exc).__name__)
            follow_result = await result()
            if (
                follow_result
                and follow_result.get("status") == "SUCCESS"
                and not follow_result.get("finished_reason")
                and follow_result.get("num_turns", 0) > r.get("num_turns", 0)
            ):
                answer = follow_result.get("response", "")
                log("recall", "A", a in answer, "B", b in answer)
            proc.stdin.close()
            log("exit", await proc.wait())
    finally:
        await kill_process_tree(proc)
        await task


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "case", choices=["events", "control", "ctrl-c", "ctrl-c-early", "ctrl-c-resume", "timeout"]
    )
    option = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="agy-interrupt-") as temp:
        asyncio.run(run(Path(temp), option.case))
