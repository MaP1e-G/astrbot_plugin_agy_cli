"""Subprocess resolution, CLI argument/env building, process-tree cleanup, and circuit breaker."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .config import AgyProviderError
from .linux_process import LinuxProcess
from .protocol import CliErrorKind


def windows_no_window_kwargs() -> dict[str, Any]:
    """Return Windows subprocess kwargs that suppress console windows (no-op on POSIX)."""
    if os.name != "nt":
        return {}
    kwargs: dict[str, Any] = {}
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if no_win:
        kwargs["creationflags"] = no_win
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    startf_use = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    sw_hide = getattr(subprocess, "SW_HIDE", 0)
    if startupinfo_cls is not None and startf_use:
        si = startupinfo_cls()
        si.dwFlags |= startf_use
        si.wShowWindow = sw_hide
        kwargs["startupinfo"] = si
    return kwargs


async def spawn_managed_process(*argv, **kwargs):
    """Use a private session for each real Linux CLI, model list or media probe."""
    if sys.platform == "linux":
        return await LinuxProcess.spawn(*argv, **kwargs)
    return await asyncio.create_subprocess_exec(*argv, **windows_no_window_kwargs(), **kwargs)


async def kill_process_tree(proc: Any, *, use_taskkill: bool = True) -> None:
    """Stop an owned Linux process group, a Windows tree, or a single child."""
    if isinstance(proc, LinuxProcess):
        await proc.stop()
        return
    if getattr(proc, "returncode", None) is not None:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and use_taskkill and isinstance(pid, int) and pid > 0:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                subprocess.run,
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                **windows_no_window_kwargs(),
            )
    if getattr(proc, "returncode", None) is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


def resolve_agy_command(configured: str = "auto") -> list[str]:
    """Resolve official agy CLI executable cross-platform (Windows & POSIX)."""
    target = (configured or "").strip()
    if target and target.lower() != "auto":
        path_obj = Path(target)
        if os.name == "nt" and path_obj.suffix.lower() in (".cmd", ".bat"):
            return ["cmd.exe", "/c", str(path_obj)]
        return [target]

    candidates = ["agy.exe", "agy", "agy.cmd"] if os.name == "nt" else ["agy"]
    for candidate in candidates:
        found = shutil.which(candidate)
        if not found:
            continue
        if os.name == "nt" and Path(found).suffix.lower() in (".cmd", ".bat"):
            sibling_exe = Path(found).with_suffix(".exe")
            if sibling_exe.exists():
                return [str(sibling_exe)]
            return ["cmd.exe", "/c", found]
        return [found]

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            exe_path = Path(local_app) / "agy" / "bin" / "agy.exe"
            if exe_path.exists():
                return [str(exe_path)]
    elif sys.platform == "linux":
        # Non-interactive shells may omit the per-user install directory.
        with contextlib.suppress(OSError, RuntimeError):
            user_cli = Path.home() / ".local" / "bin" / "agy"
            if user_cli.is_absolute() and user_cli.is_file() and os.access(user_cli, os.X_OK):
                return [str(user_cli)]

    raise AgyProviderError(
        "未找到官方 Antigravity CLI (`agy`)。请先安装官方 CLI 并执行 `agy` 完成登录，"
        "或在插件配置 executable 中填写 agy 可执行文件绝对路径。"
    )


def build_subprocess_env(
    proxy: str = "",
    *,
    disable_auto_update: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build subprocess environment variables with UTF-8 encoding, optional proxy, and extras."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    cleaned_proxy = (proxy or "").strip()
    if cleaned_proxy:
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            env[key] = cleaned_proxy
        env["NO_PROXY"] = "localhost,127.0.0.1,::1"
        env["no_proxy"] = "localhost,127.0.0.1,::1"
    if extra_env:
        for key, val in extra_env.items():
            env[str(key)] = str(val)
    if disable_auto_update:
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def build_cli_args(
    agy_cmd: Sequence[str],
    *,
    settings_path: Path,
    cli_model: str = "",
    cli_effort: str = "",
    agent: str = "",
    sandbox: bool = False,
    disable_slash_commands: bool = True,
    add_dirs: Sequence[Path] = (),
) -> list[str]:
    """Assemble agy CLI headless stream-json arguments without passing empty --model."""
    args = [
        *agy_cmd,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--settings",
        str(settings_path),
    ]
    for extra_dir in add_dirs:
        args.extend(["--add-dir", str(extra_dir)])
    if cli_model.strip():
        args.extend(["--model", cli_model.strip()])
    if cli_effort.strip():
        args.extend(["--effort", cli_effort.strip()])
    if agent.strip():
        args.extend(["--agent", agent.strip()])
    if sandbox:
        args.append("--sandbox")
    if disable_slash_commands:
        args.append("--disable-slash-commands")
    return args


class CircuitBreaker:
    """Time-based cooldown circuit breaker for rate-limit and fatal auth errors."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._open_until: float = 0.0
        self._reason: str = ""
        self._kind: CliErrorKind | None = None

    def check(self) -> None:
        """Raise AgyProviderError immediately if circuit breaker is currently open."""
        remaining = self._open_until - self._clock()
        if remaining > 0:
            raise AgyProviderError(
                f"agy 熔断冷却中 (剩余 {remaining:.0f}s): {self._reason or 'upstream error'}"
            )

    def trip(
        self,
        kind: CliErrorKind,
        reason: str,
        *,
        rate_limit_cooldown_seconds: int,
        fatal_error_pause_seconds: int,
    ) -> None:
        """Open circuit breaker on RATE_LIMIT or FATAL_AUTH failures."""
        if kind == CliErrorKind.FATAL_AUTH:
            duration = max(0, int(fatal_error_pause_seconds))
        elif kind == CliErrorKind.RATE_LIMIT:
            duration = max(0, int(rate_limit_cooldown_seconds))
        else:
            return
        if duration <= 0:
            return
        target_until = self._clock() + duration
        if target_until > self._open_until:
            self._open_until = target_until
        self._reason = (reason or "").strip()[:300]
        self._kind = kind

    def reset(self) -> None:
        """Clear circuit breaker cooldown immediately."""
        self._open_until = 0.0
        self._reason = ""
        self._kind = None

    def status(self) -> dict[str, Any]:
        """Return sanitized status summary for admin diagnostics."""
        remaining = max(0.0, self._open_until - self._clock())
        return {
            "open": remaining > 0,
            "remaining_seconds": round(remaining, 1),
            "reason": self._reason if remaining > 0 else "",
            "kind": self._kind.value if (remaining > 0 and self._kind is not None) else None,
        }
