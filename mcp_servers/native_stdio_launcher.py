"""Launch a native MCP from its original config without persisting startup secrets."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

VARIABLE_PREFIX = "AGY_NATIVE_MCP_VAR_"
STARTUP_FIELDS = ("command", "args", "env")


def startup_hash(entry: dict) -> str:
    startup = {key: entry[key] for key in STARTUP_FIELDS if key in entry}
    return hashlib.sha256(
        json.dumps(startup, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def main() -> int:
    try:
        config, name, expected_hash = sys.argv[1:]
        entry = json.loads(Path(config).read_text(encoding="utf-8-sig"))["mcpServers"][name]
        if startup_hash(entry) != expected_hash:
            raise ValueError("Native MCP configuration changed before launch")
        # Only agy-expanded plugin placeholders participate. Do not expand arbitrary
        # host environment variables, or share one server's env with another.
        env = os.environ.copy()
        variables = {
            key.removeprefix(VARIABLE_PREFIX): env.pop(key)
            for key in tuple(env)
            if key.startswith(VARIABLE_PREFIX)
        }

        def expand(value):
            return re.sub(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                lambda match: variables.get(match[1], match[0]),
                value if isinstance(value, str) else str(value),
            )

        command = expand(entry["command"])
        args = [expand(value) for value in entry.get("args") or []]
        env.update({key: expand(value) for key, value in (entry.get("env") or {}).items()})
        if os.name != "nt":
            os.execvpe(command, [command, *args], env)
        command = shutil.which(command, path=env.get("PATH")) or command
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        # Inherit the CLI's stdio handles directly, including under pythonw.exe.
        # Keeping the child in the same process tree lets the pool's taskkill /T
        # reap it together with the CLI and this launcher.
        with subprocess.Popen(
            [command, *args],
            env=env,
            startupinfo=startup,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=0,
            stdout=1,
            stderr=2,
        ) as child:
            try:
                return child.wait()
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait()
    except Exception:
        # Configuration and executable errors can contain args or credentials.
        try:
            os.write(2, b"Native MCP launch failed; check the original configuration.\n")
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
