"""Synthetic stdin CLI, model enumerator, ffprobe and resource holder for lifecycle tests."""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path


def watchdog(root, *, parent):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline and not (root / "stop").exists():
        if parent and (root / "exit").exists():
            os._exit(0)
        time.sleep(0.025)
    os._exit(0)


def hold(root):
    if sys.platform == "linux":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with socket.socket() as sock, (root / "held").open("wb") as stream:
        if sys.platform == "linux":
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        ready = {"port": sock.getsockname()[1], "pid": os.getpid()}
        if sys.platform == "linux":
            ready["pgid"] = os.getpgrp()
        (root / "tmp").write_text(json.dumps(ready), encoding="ascii")
        (root / "tmp").replace(root / "ready")
        watchdog(root, parent=False)


def main(root, mode, args):
    if mode == "holder":
        hold(root)
        return
    threading.Thread(target=watchdog, args=(root,), kwargs={"parent": True}, daemon=True).start()
    if mode != "single":
        # The detached case keeps both output pipes open after the leader exits.
        detached = mode == "detached"
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, str(root), "holder"],
            stdin=subprocess.DEVNULL,
            stdout=None if detached else subprocess.DEVNULL,
            stderr=None if detached else subprocess.DEVNULL,
            start_new_session=detached,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        while not (root / "ready").exists():
            if child.poll() is not None:
                raise RuntimeError("resource holder exited before readiness")
            time.sleep(0.01)
        if mode == "orphan":
            os._exit(0)
    if "--input-format" not in args:
        (root / "started").touch()
        threading.Event().wait()
    for turn, line in enumerate(sys.stdin, 1):
        json.loads(line)
        (root / "started").touch()
        if (root.parent / "block").exists():
            threading.Event().wait()
        print(json.dumps({"event": "init", "conversation_id": "test"}), flush=True)
        result = {
            "status": "SUCCESS",
            "response": "ok",
            "conversation_id": "test",
            "num_turns": turn,
        }
        print(json.dumps({"event": "result", "result": result}), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], sys.argv[3:])
