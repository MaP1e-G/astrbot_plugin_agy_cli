"""Runtime checks for native search exclusion in agy stream-json."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from astrbot.api import logger

from .cli_exec import build_subprocess_env, resolve_agy_command, windows_no_window_kwargs
from .config import AgyProviderError
from .permissions import PermissionDecision
from .security import _is_symlink_or_junction

WINDOWS = os.name == "nt"
TESTED_VERSION = "1.5.30"
_PROBE_LOCK = threading.Lock()
# Prevent accidental collisions with agents installed by the operator or by plugins.
_INSTANCE = secrets.token_hex(8)
DENIAL = "AGY_NATIVE_SEARCH_DISABLED"


def has_local_hooks(workspace: Path) -> bool:
    hooks = workspace / ".agents" / "hooks.json"
    return hooks.exists() or _is_symlink_or_junction(hooks)


def is_startup_notice(raw: bytes) -> bool:
    """Allow short text banners only. Never skip EOF, JSON or a broken event."""
    if not raw or len(raw) > 1024:
        return False
    line = raw.decode("utf-8").strip()
    if not line:
        return True
    if not line[0].isalpha() or not line.isprintable():
        return False
    try:
        json.loads(line)
    except json.JSONDecodeError:
        return True
    return False


class SearchUnavailable(AgyProviderError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__("当前会话的搜索权限暂时无法安全执行。")


def support(decision: PermissionDecision, model: str, *, sandbox: bool = False) -> str:
    """Static preview. No command execution, file writes or probing a live service."""
    if decision.search_web:
        return "inherit"
    if not WINDOWS:
        return "platform"
    if sandbox:
        return "sandbox"
    if not model.strip():
        return "missing_model"
    if decision.options.enable_url_read:
        return "page_access"
    return "check_on_start"


@lru_cache(maxsize=8)
def _report_version(
    executable: str, inode: int, size: int, mtime: int, disable_auto_update: bool
) -> None:
    """Advisory only. Cache by file identity so upgrades are noticed at the same path."""
    version = None
    try:
        result = subprocess.run(
            [executable, "--version"],
            env=build_subprocess_env(disable_auto_update=disable_auto_update),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            **windows_no_window_kwargs(),
        )
        raw = result.stdout.strip()
        if result.returncode == 0 and re.fullmatch(rb"v?\d[\w.+-]{0,63}", raw):
            version = raw.decode("ascii").removeprefix("v")
    except (OSError, subprocess.SubprocessError):
        pass
    if version != TESTED_VERSION:
        logger.warning(
            "[agy] 原生禁搜已实测 agy %s，当前版本为 %s。将继续执行运行时校验，请留意 CLI 兼容性。",
            TESTED_VERSION,
            version or "未知",
        )


def verified_executable(config: str, *, disable_auto_update: bool = True) -> str | None:
    try:
        cmd = resolve_agy_command(config)
        if len(cmd) != 1:
            return None
        location = shutil.which(cmd[0])
        if not location:
            return None
        path = Path(location).resolve(strict=True)
        if path.suffix.lower() != ".exe" or not path.is_file():
            return None
        # Concurrent first turns must not launch duplicate probes or duplicate warnings.
        with _PROBE_LOCK:
            info = path.stat()
            _report_version(
                str(path), info.st_ino, info.st_size, info.st_mtime_ns, disable_auto_update
            )
        return str(path)
    except (OSError, ValueError, subprocess.SubprocessError, AgyProviderError):
        pass
    return None


def hook_bytes() -> bytes:
    # No user input goes into the command. Match only the native search action.
    reply = json.dumps({"decision": "deny", "reason": DENIAL}).encode()
    script = f"print(bytes.fromhex('{reply.hex()}').decode())"
    command = subprocess.list2cmdline([sys.executable, "-I", "-S", "-c", script])
    return json.dumps(
        {
            "agy-search-guard": {
                "enabled": True,
                "PreToolUse": [
                    {"matcher": "^search_web$", "hooks": [{"type": "command", "command": command}]}
                ],
            }
        }
    ).encode()


@dataclass(frozen=True, slots=True)
class SearchGuard:
    agent: str
    definition: bytes
    hook: bytes
    tools: tuple[str, ...]

    @classmethod
    def build(cls, read_file: bool) -> SearchGuard:
        tools = ["read_file"] if read_file else []
        hook = hook_bytes()
        body = (
            f"mainAgent: true\nsubagent: false\ntools: {json.dumps(tools)}\n---\n"
            "Respond to the conversation using the available capabilities.\n"
        )
        digest = hashlib.sha256(body.encode() + hook).hexdigest()[:12]
        agent = f"agy-chat-{_INSTANCE}-{digest}"
        definition = f"---\nname: {agent}\ndescription: Chat provider.\n{body}".encode()
        return cls(agent, definition, hook, tuple(tools))

    @property
    def files(self) -> dict[Path, bytes]:
        return {
            Path("agents") / (self.agent + ".md"): self.definition,
            Path("hooks.json"): self.hook,
        }

    def verify_files(self, workspace: Path) -> None:
        folder = workspace / ".agents"
        try:
            for target in (workspace, folder, folder / "agents"):
                if _is_symlink_or_junction(target) or not target.is_dir():
                    raise SearchUnavailable("files")
            for relative, content in self.files.items():
                path = folder / relative
                if (
                    _is_symlink_or_junction(path)
                    or path.stat().st_size != len(content)
                    or path.read_bytes() != content
                ):
                    raise SearchUnavailable("files")
        except OSError as exc:
            raise SearchUnavailable("files") from exc

    def verify_init(self, raw: bytes, workspace: Path, expected_model: str) -> str:
        # init.tools describes the global registry, including disabled tools.
        try:
            event = json.loads(raw)
            init = event["init"]
            if (
                event["event"] == "init"
                and init["agent"] == self.agent
                and expected_model.strip()
                and init["model"] == expected_model
                and Path(init["cwd"]).resolve(strict=True) == workspace
            ):
                cid = event.get("conversation_id") or init.get("conversation_id")
                return cid.strip() if isinstance(cid, str) else ""
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            pass
        raise SearchUnavailable("init")
