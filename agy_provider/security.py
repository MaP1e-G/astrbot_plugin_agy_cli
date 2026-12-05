"""Workspace isolation guard, 3-source MCP discovery, and --settings builder."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .config import AgyProviderError, is_valid_mcp_server_id

ALLOWED_WORKSPACE_ENTRIES: frozenset[str] = frozenset({".media_cache", ".agents"})
VALID_PERMISSION_ACTIONS: frozenset[str] = frozenset(
    {"command", "read_file", "write_file", "read_url", "execute_url", "mcp"}
)


def is_valid_media_scope(scope: str) -> bool:
    """Return True if scope is a safe single-segment directory name for per-session media."""
    return bool(scope) and len(scope) <= 64 and all(c.isalnum() or c in ("_", "-") for c in scope)


def compute_media_scope(
    session_id: str | None,
    conversation_id: str | None = None,
    *,
    ephemeral_token: str | None = None,
) -> str:
    """Compute a deterministic per-(session_id, conversation_id) or ephemeral media scope name."""
    if ephemeral_token:
        cleaned = "".join(c for c in ephemeral_token if c.isalnum())[:16]
        return f"e_{cleaned or 'anon'}"
    key_payload = json.dumps(
        [(session_id or "").strip(), (conversation_id or "").strip()],
        ensure_ascii=False,
    ).encode("utf-8")
    return f"s_{hashlib.sha256(key_payload).hexdigest()[:16]}"


@dataclass(frozen=True, slots=True)
class WorkspacePaths:
    """Resolved paths inside the isolated agy CLI workspace."""

    workspace_dir: Path
    media_cache_dir: Path
    agents_dir: Path
    mcp_config_path: Path


@dataclass(frozen=True, slots=True)
class McpDiscoveryRoots:
    """Dependency-injectable roots for 3-source MCP discovery and settings audit."""

    workspace_dir: Path
    global_config_dir: Path
    builtin_plugins_dir: Path
    global_settings_path: Path

    @classmethod
    def default(cls, workspace_dir: Path) -> McpDiscoveryRoots:
        """Build default roots pointing to the workspace and ~/.gemini directories."""
        home = Path.home()
        return cls(
            workspace_dir=workspace_dir,
            global_config_dir=home / ".gemini" / "config",
            builtin_plugins_dir=home / ".gemini" / "antigravity-cli" / "builtin" / "plugins",
            global_settings_path=home / ".gemini" / "antigravity-cli" / "settings.json",
        )


@dataclass(frozen=True, slots=True)
class McpDiscoveryResult:
    """Discovered runtime MCP server IDs and deterministic hash over all source files."""

    server_ids: frozenset[str]
    sources_hash: str
    workspace_server_ids: frozenset[str] = frozenset()


def atomic_write_bytes(target_path: Path, payload: bytes) -> None:
    """Atomically persist bytes via temp file + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.stem}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _file_matches_bytes(path: Path, expected: bytes) -> bool:
    try:
        return path.is_file() and path.read_bytes() == expected
    except OSError:
        return False


def _is_symlink_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def validate_clean_workspace(workspace_dir: Path) -> None:
    """Ensure workspace_dir exists and contains ONLY .media_cache and .agents directories."""
    resolved = workspace_dir.resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise AgyProviderError(
            f"Isolated workspace does not exist or is not a directory: {resolved}"
        )

    offending: list[str] = []
    for entry in sorted(resolved.iterdir(), key=lambda p: p.name):
        if entry.name not in ALLOWED_WORKSPACE_ENTRIES:
            offending.append(entry.name)
        elif _is_symlink_or_junction(entry) or not entry.is_dir():
            offending.append(f"{entry.name} (must be a real directory)")

    if offending:
        joined = ", ".join(offending)
        raise AgyProviderError(
            f"Dirty workspace rejected at {resolved}: unexpected top-level entries [{joined}]. "
            "Move or remove these entries, or configure workspace_dir to an isolated directory "
            "containing only .media_cache and .agents."
        )


def init_workspace(workspace_dir: Path) -> WorkspacePaths:
    """Initialize .media_cache/ and .agents/mcp_config.json, then validate clean root."""
    resolved = workspace_dir.resolve()
    if resolved.exists():
        if not resolved.is_dir():
            raise AgyProviderError(f"workspace_dir is not a directory: {resolved}")
        validate_clean_workspace(resolved)
    else:
        resolved.mkdir(parents=True, exist_ok=True)

    media_cache_dir = resolved / ".media_cache"
    agents_dir = resolved / ".agents"

    media_cache_dir.mkdir(exist_ok=True)
    agents_dir.mkdir(exist_ok=True)

    mcp_config_path = agents_dir / "mcp_config.json"
    if not mcp_config_path.exists():
        skeleton = json.dumps({"mcpServers": {}}, indent=2) + "\n"
        atomic_write_bytes(mcp_config_path, skeleton.encode("utf-8"))

    validate_clean_workspace(resolved)
    return WorkspacePaths(
        workspace_dir=resolved,
        media_cache_dir=media_cache_dir.resolve(),
        agents_dir=agents_dir.resolve(),
        mcp_config_path=mcp_config_path.resolve(),
    )


def ensure_nomcp_workspace(workspace_dir: Path) -> WorkspacePaths:
    """Ensure a clean no-MCP workspace with an empty .agents/mcp_config.json."""
    paths = init_workspace(workspace_dir)
    empty_payload = (json.dumps({"mcpServers": {}}, indent=2) + "\n").encode("utf-8")
    if not _file_matches_bytes(paths.mcp_config_path, empty_payload):
        atomic_write_bytes(paths.mcp_config_path, empty_payload)
    return paths


def _read_json_for_hash(
    path: Path,
    hasher: hashlib._Hash,  # type: ignore[name-defined]
) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        logger.warning("Failed to read MCP config/manifest %s: %s", path, exc)
        hasher.update(f"ERR:{path.resolve().as_posix()}:{exc}\n".encode())
        return None

    hasher.update(f"FILE:{path.resolve().as_posix()}:{len(raw_bytes)}\n".encode())
    hasher.update(raw_bytes)
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        logger.warning("Malformed JSON in %s: %s", path, exc)
        return None
    if not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("Malformed JSON in %s: %s", path, exc)
        return None
    if not isinstance(parsed, dict):
        logger.warning("Expected JSON object in %s, got %s", path, type(parsed).__name__)
        return None
    return parsed


def _extract_mcp_server_names(
    path: Path,
    hasher: hashlib._Hash,  # type: ignore[name-defined]
) -> list[str]:
    data = _read_json_for_hash(path, hasher)
    if data is None:
        return []
    servers = data.get("mcpServers")
    if servers is None:
        return []
    if not isinstance(servers, dict):
        logger.warning("Expected 'mcpServers' object in %s", path)
        return []
    return [name.strip() for name in servers if isinstance(name, str) and name.strip()]


def _resolve_plugin_name(
    plugin_dir: Path,
    hasher: hashlib._Hash,  # type: ignore[name-defined]
) -> str:
    manifest_candidates = (
        plugin_dir / ".antigravity-plugin" / "plugin.json",
        plugin_dir / "plugin.json",
    )
    resolved_name = ""
    for manifest_path in manifest_candidates:
        data = _read_json_for_hash(manifest_path, hasher)
        if not resolved_name and data is not None:
            raw_name = data.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                resolved_name = raw_name.strip()
    return resolved_name or plugin_dir.name


def discover_mcp_servers(roots: McpDiscoveryRoots) -> McpDiscoveryResult:
    """Scan workspace, global, and CLI plugin MCP configs into runtime server IDs."""
    hasher = hashlib.sha256()
    server_ids: set[str] = set()
    workspace_server_ids: set[str] = set()

    # Source 1: workspace .agents/mcp_config.json
    ws_mcp = roots.workspace_dir / ".agents" / "mcp_config.json"
    ws_direct = _extract_mcp_server_names(ws_mcp, hasher)
    server_ids.update(ws_direct)
    workspace_server_ids.update(ws_direct)

    # Source 2: global ~/.gemini/config/mcp_config.json
    global_mcp = roots.global_config_dir / "mcp_config.json"
    server_ids.update(_extract_mcp_server_names(global_mcp, hasher))

    # Source 3: CLI plugins under global, workspace, and builtin plugin directories
    ws_plugins_root = roots.workspace_dir / ".agents" / "plugins"
    plugin_roots = (
        roots.global_config_dir / "plugins",
        ws_plugins_root,
        roots.builtin_plugins_dir,
    )
    for plugin_root in plugin_roots:
        if not plugin_root.is_dir():
            continue
        is_ws_root = plugin_root == ws_plugins_root
        for plugin_dir in sorted(plugin_root.iterdir(), key=lambda p: p.name):
            if not plugin_dir.is_dir():
                continue
            mcp_path = plugin_dir / "mcp_config.json"
            if not mcp_path.is_file():
                continue
            plugin_name = _resolve_plugin_name(plugin_dir, hasher)
            for server_name in _extract_mcp_server_names(mcp_path, hasher):
                full_id = f"{plugin_name}_{server_name}"
                server_ids.add(full_id)
                if is_ws_root:
                    workspace_server_ids.add(full_id)

    return McpDiscoveryResult(
        server_ids=frozenset(server_ids),
        sources_hash=hasher.hexdigest(),
        workspace_server_ids=frozenset(workspace_server_ids),
    )


def audit_global_settings(global_settings_path: Path | None = None) -> list[str]:
    """Audit ~/.gemini/antigravity-cli/settings.json for overly broad allow rules."""
    target = (
        global_settings_path
        if global_settings_path is not None
        else Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    )
    if not target.is_file():
        return []

    try:
        text = target.read_text(encoding="utf-8-sig")
        if not text.strip():
            return []
        data = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Failed to audit global agy settings %s: %s", target, exc)
        return []

    if not isinstance(data, dict):
        return []
    permissions = data.get("permissions")
    if not isinstance(permissions, dict):
        return []
    allow_rules = permissions.get("allow")
    if not isinstance(allow_rules, list):
        return []

    warnings: list[str] = []
    broad_rules = {"mcp(*)", "read_file(*)"}
    for rule in allow_rules:
        if isinstance(rule, str) and rule.strip() in broad_rules:
            cleaned = rule.strip()
            msg = (
                f"Global agy settings ({target}) contains broad allow rule '{cleaned}', "
                "which may grant wider access unless overridden by explicit deny rules."
            )
            logger.warning("%s", msg)
            warnings.append(msg)
    return warnings


def build_settings_dict(
    *,
    workspace_dir: Path,
    enable_url_read: bool = True,
    disable_slash_commands: bool = True,
    enabled_mcp_servers: Iterable[str] = (),
    discovered_mcp_ids: Iterable[str] = (),
    temp_dir: Path | None = None,
    media_cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Build agy 1.5.22 --settings JSON enforcing execution mode and absolute-path rules."""
    resolved_ws = workspace_dir.resolve()
    resolved_ws_media = (resolved_ws / ".media_cache").resolve()
    resolved_media = media_cache_dir.resolve() if media_cache_dir is not None else resolved_ws_media
    resolved_agents = (resolved_ws / ".agents").resolve()
    resolved_temp = (temp_dir if temp_dir is not None else Path(tempfile.gettempdir())).resolve()

    deny: list[str] = [
        "command(*)",
        "write_file(*)",
        "execute_url(*)",
        f"read_file({resolved_agents.as_posix()})",
        f"write_file({resolved_agents.as_posix()})",
    ]
    if resolved_media != resolved_ws_media and not resolved_media.is_relative_to(resolved_ws_media):
        deny.append(f"read_file({resolved_ws_media.as_posix()})")
        deny.append(f"write_file({resolved_ws_media.as_posix()})")

    if not resolved_ws.is_relative_to(resolved_temp) and not resolved_media.is_relative_to(
        resolved_temp
    ):
        temp_posix = resolved_temp.as_posix()
        deny.append(f"read_file({temp_posix})")
        deny.append(f"write_file({temp_posix})")

    allow: list[str] = [f"read_file({resolved_media.as_posix()})"]
    trusted_workspaces: list[str] = [resolved_ws.as_posix()]
    if not resolved_media.is_relative_to(resolved_ws):
        trusted_workspaces.append(resolved_media.as_posix())

    if enable_url_read:
        allow.append("read_url(*)")
    else:
        deny.append("read_url(*)")

    enabled_list: list[str] = []
    seen_enabled: set[str] = set()
    for item in enabled_mcp_servers:
        if isinstance(item, str):
            cleaned = item.strip()
            if not cleaned:
                continue
            if not is_valid_mcp_server_id(cleaned):
                logger.warning("Ignoring invalid MCP server ID in whitelist: %r", cleaned)
                continue
            if cleaned not in seen_enabled:
                seen_enabled.add(cleaned)
                enabled_list.append(cleaned)

    if not enabled_list:
        deny.append("mcp(*)")
    else:
        discovered_set = {
            item.strip() for item in discovered_mcp_ids if isinstance(item, str) and item.strip()
        }
        for sid in sorted(discovered_set - seen_enabled):
            deny.append(f"mcp({sid}/*)")
        for sid in enabled_list:
            allow.append(f"mcp({sid}/*)")

    return {
        "agentMode": "",
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": False,
        "disableSlashCommands": bool(disable_slash_commands),
        "trustedWorkspaces": trusted_workspaces,
        "permissions": {
            "deny": deny,
            "allow": allow,
        },
    }


def write_settings_file(
    settings_dir: Path,
    workspace_dir: Path,
    settings: Mapping[str, Any],
) -> tuple[Path, str]:
    """Atomically write settings JSON outside workspace_dir and return (path, sha256_hex)."""
    resolved_settings_dir = settings_dir.resolve()
    resolved_ws = workspace_dir.resolve()
    if resolved_settings_dir.is_relative_to(resolved_ws):
        raise AgyProviderError(
            f"settings_dir ({resolved_settings_dir}) must be outside workspace_dir ({resolved_ws})"
        )

    encoded = (json.dumps(settings, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    sha256_hex = hashlib.sha256(encoded).hexdigest()
    target_path = resolved_settings_dir / f"settings_{sha256_hex[:16]}.json"
    if _file_matches_bytes(target_path, encoded):
        return target_path, sha256_hex
    try:
        atomic_write_bytes(target_path, encoded)
    except (PermissionError, FileExistsError):
        if not _file_matches_bytes(target_path, encoded):
            raise
    return target_path, sha256_hex


def prune_settings_files(
    settings_dir: Path,
    *,
    protected_paths: Iterable[Path] = (),
    max_files: int = 128,
    max_age_seconds: float = 86400.0,
    now: float | None = None,
) -> int:
    """Evict stale settings_*.json files outside the active protected set."""
    if not settings_dir.is_dir():
        return 0
    current_time = time.time() if now is None else float(now)
    protected: set[Path] = set()
    for path in protected_paths:
        try:
            protected.add(path.resolve())
        except OSError:
            continue

    removed = 0
    unprotected: list[tuple[float, Path]] = []
    protected_count = 0

    for entry in list(settings_dir.iterdir()):
        if not entry.is_file():
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        if entry.name.endswith(".tmp"):
            if (current_time - st.st_mtime) > 600.0:
                entry.unlink(missing_ok=True)
                removed += 1
            continue
        if not (entry.name.startswith("settings_") and entry.name.endswith(".json")):
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        if resolved in protected:
            protected_count += 1
            continue
        if max_age_seconds > 0 and (current_time - st.st_mtime) > max_age_seconds:
            entry.unlink(missing_ok=True)
            removed += 1
            continue
        unprotected.append((st.st_mtime, entry))

    limit = max(1, int(max_files))
    total = protected_count + len(unprotected)
    if total > limit:
        unprotected.sort(key=lambda item: item[0])
        for _, path in unprotected[: total - limit]:
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
    return removed
