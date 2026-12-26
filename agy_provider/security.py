"""Workspace isolation guard, 3-source MCP discovery, and --settings builder."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .search_guard import SearchGuard

from astrbot.api import logger

from .config import AgyProviderError, is_valid_mcp_server_id

if "." in __package__:
    from ..mcp_servers.native_stdio_launcher import STARTUP_FIELDS, VARIABLE_PREFIX, startup_hash
else:
    from mcp_servers.native_stdio_launcher import STARTUP_FIELDS, VARIABLE_PREFIX, startup_hash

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


@dataclass(frozen=True, slots=True, weakref_slot=True)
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
    origins: tuple[tuple[str, str], ...] = ()

    def native_origins(self) -> dict[str, str]:
        """An empty origin denotes a name with multiple registrations."""
        items = {}
        for name, source in self.origins:
            if name != "astrbot_bridge":
                items[name] = source if name not in items else ""
        return items


def filter_native_mcp(
    names: Iterable[str], origins: Mapping[str, str], pins: Mapping[str, str]
) -> tuple[str, ...]:
    return tuple(
        name
        for name in names
        if origins.get(name) and pins.get("mcp_servers:" + name, origins[name]) == origins[name]
    )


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


_snapshot_lock = threading.Lock()
_leased_workspaces: weakref.WeakValueDictionary[int, WorkspacePaths] = weakref.WeakValueDictionary()
_snapshot_cache: dict[tuple[Path, Path, tuple[str, ...], bool, str], tuple[tuple, Path]] = {}
_legacy_cleanup_pending: set[Path] = set()


def _check_snapshot_path(path: Path) -> None:
    if _is_symlink_or_junction(path):
        raise AgyProviderError(f"Bridge workspace links are not supported: {path}")


def _mcp_servers(path: Path) -> dict[str, Any]:
    _check_snapshot_path(path)
    if not path.exists():
        return {}
    mapping = json.loads(path.read_text(encoding="utf-8-sig"))
    servers = mapping.get("mcpServers", {}) if isinstance(mapping, dict) else None
    if not isinstance(servers, dict):
        raise AgyProviderError(f"Invalid MCP server configuration: {path}")
    return servers


def _encode_servers(servers: dict[str, Any]) -> bytes:
    return json.dumps({"mcpServers": servers}, ensure_ascii=False, sort_keys=True).encode()


def _python_interpreter() -> Path:
    interpreter = Path(sys.executable)
    if os.name == "nt" and interpreter.with_name("pythonw.exe").is_file():
        interpreter = interpreter.with_name("pythonw.exe")
    return interpreter


def _native_stdio_reference(name: str, entry: Any, config: Path) -> Any:
    if (
        not isinstance(entry, dict)
        or not entry.get("command")
        or entry.get("serverUrl")
        or not isinstance(entry.get("env"), dict)
        or not entry["env"]
    ):
        return entry  # Remote and envless transports retain the CLI's native handling.
    launcher = Path(__file__).resolve().parents[1] / "mcp_servers/native_stdio_launcher.py"
    result = {key: value for key, value in entry.items() if key not in STARTUP_FIELDS}
    result.update(
        command=str(_python_interpreter()),
        args=[
            str(launcher),
            str(config),
            name,
            startup_hash(entry),
        ],
    )
    # Let agy resolve declared plugin variables, including PLUGIN_ROOT and
    # PLUGIN_DATA, using its own variable store and original substitution rules.
    references = set(
        re.findall(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
            json.dumps({key: entry[key] for key in STARTUP_FIELDS if key in entry}),
        )
    )
    if references:
        result["env"] = {VARIABLE_PREFIX + key: "${" + key + "}" for key in sorted(references)}
    return result


def _bridge_snapshot_inputs(
    agents: Path, allowed: frozenset[str], *, include_bridge: bool = True
) -> tuple[dict[Path, bytes], dict[Path, Path]]:
    """Return generated configs and source paths relative to the snapshot .agents."""
    direct = _mcp_servers(agents / "mcp_config.json")
    if "astrbot_bridge" in direct:
        logger.warning("Workspace MCP name astrbot_bridge is reserved for the built-in adapter")
    servers = {
        name: _native_stdio_reference(name, entry, agents / "mcp_config.json")
        for name, entry in direct.items()
        if name in allowed
    }
    if include_bridge:
        adapter = Path(__file__).resolve().parents[1] / "mcp_servers" / "astrbot_bridge_adapter.py"
        servers["astrbot_bridge"] = {"command": str(_python_interpreter()), "args": [str(adapter)]}
    generated = {Path("mcp_config.json"): _encode_servers(servers)}
    sources: dict[Path, Path] = {}
    plugins = agents / "plugins"
    _check_snapshot_path(plugins)
    if not plugins.is_dir():
        return generated, sources
    for plugin in sorted(plugins.iterdir()):
        _check_snapshot_path(plugin)
        if not plugin.is_dir():
            continue
        config_path = plugin / "mcp_config.json"
        entries = _mcp_servers(config_path)
        if not entries:
            continue
        for item in (
            plugin / ".antigravity-plugin",
            plugin / ".antigravity-plugin/plugin.json",
            plugin / "plugin.json",
        ):
            _check_snapshot_path(item)
        name = _resolve_plugin_name(plugin, hashlib.sha256())
        selected = {
            key: _native_stdio_reference(key, val, config_path)
            for key, val in entries.items()
            if f"{name}_{key}" in allowed
        }
        if not selected:
            continue
        generated[config_path.relative_to(agents)] = _encode_servers(selected)
        for directory, subdirs, filenames in os.walk(plugin):
            for subdir in subdirs:
                _check_snapshot_path(Path(directory) / subdir)
            for filename in filenames:
                source = Path(directory) / filename
                _check_snapshot_path(source)
                if not source.is_file():
                    raise AgyProviderError(f"Unsupported workspace plugin entry: {source}")
                if source != config_path:
                    sources[source.relative_to(agents)] = source
    return generated, sources


def ensure_bridge_workspace(
    workspace_dir: Path,
    data_dir: Path,
    enabled_mcp_servers: Iterable[str],
    *,
    lease: bool = False,
    include_bridge: bool = True,
    guard: SearchGuard | None = None,
) -> WorkspacePaths:
    """Publish a complete, content-addressed snapshot; reuse it on metadata-only warm checks."""
    validate_clean_workspace(workspace_dir)
    agents = workspace_dir.resolve() / ".agents"
    root = data_dir.resolve() / "workspace_bridges"
    _check_snapshot_path(root)
    allowed = frozenset(enabled_mcp_servers)
    key = (agents, root, tuple(sorted(allowed)), include_bridge, guard.agent if guard else "")
    with _snapshot_lock:
        generated, sources = _bridge_snapshot_inputs(agents, allowed, include_bridge=include_bridge)
        if guard:
            generated.update(guard.files)
        metadata = []
        for relative, source in sorted(sources.items()):
            info = source.stat()
            metadata.append((relative, info.st_size, info.st_mtime_ns, info.st_mode))
        signature = (tuple(sorted(generated.items())), tuple(metadata))
        cached = _snapshot_cache.get(key)
        if cached and cached[0] == signature and cached[1].is_dir():
            directory = cached[1]
        else:
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root, prefix="staging-") as scratch:
                stage = Path(scratch) / "workspace"
                (stage / ".media_cache").mkdir(parents=True)
                digest = hashlib.sha256()
                for relative in sorted(generated.keys() | sources.keys()):
                    dest = stage / ".agents" / relative
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if relative in generated:
                        dest.write_bytes(generated[relative])
                    else:
                        shutil.copy2(sources[relative], dest)
                    # Include executable mode and unambiguously framed file names/content.
                    with dest.open("rb") as stream:
                        content_hash = hashlib.file_digest(stream, "sha256").hexdigest()
                    mode = stat.S_IMODE(dest.stat().st_mode) & ~0o222
                    digest.update(json.dumps([relative.as_posix(), mode, content_hash]).encode())
                    dest.chmod(mode)
                directory = root / ("wb_" + digest.hexdigest()[:16])
                _check_snapshot_path(directory)
                if guard and directory.is_dir():
                    try:
                        guard.verify_files(directory)
                    except AgyProviderError:
                        # Other processes can still hold leases on the old directory.
                        guard.verify_files(stage)
                        directory = root / ("wb_" + secrets.token_hex(8))
                        stage.rename(directory)
                if not directory.exists():
                    try:
                        stage.rename(directory)
                    except OSError:
                        if not directory.is_dir():
                            raise
        _check_snapshot_path(directory)
        validate_clean_workspace(directory)
        if guard:
            try:
                guard.verify_files(directory)
            except AgyProviderError:
                # Fail this turn. Rebuild from trusted inputs on the next request.
                _snapshot_cache.pop(key, None)
                raise
        if key not in _snapshot_cache and len(_snapshot_cache) >= 128:
            _snapshot_cache.pop(next(iter(_snapshot_cache)))
        _snapshot_cache[key] = (signature, directory)
        paths = WorkspacePaths(
            directory,
            directory / ".media_cache",
            directory / ".agents",
            directory / ".agents/mcp_config.json",
        )
        if lease:
            _leased_workspaces[id(paths)] = paths
        return paths


def prune_bridge_workspaces(
    data_dir: Path,
    protected: Iterable[Path],
    *,
    min_age_seconds: float = 3600,
    retire_legacy: bool = False,
) -> int:
    """Remove owned, unused snapshots; retire legacy stdio secret copies immediately."""
    root = data_dir.resolve() / "workspace_bridges"
    if not root.is_dir() or _is_symlink_or_junction(root):
        return 0
    keep = {path.resolve() for path in protected}
    cutoff = time.time() - min_age_seconds
    count = 0

    def retry_readonly(func, path, error):
        if not isinstance(error, PermissionError) or _is_symlink_or_junction(Path(path)):
            raise error
        os.chmod(path, stat.S_IWRITE)
        func(path)

    with _snapshot_lock:
        keep.update(paths.workspace_dir for paths in _leased_workspaces.values())
        for directory in root.iterdir():
            if not re.fullmatch(r"wb_[0-9a-f]{16}", directory.name):
                continue
            if _is_symlink_or_junction(directory) or not directory.is_dir():
                continue
            if directory.resolve() in keep:
                if retire_legacy:
                    _legacy_cleanup_pending.add(directory)
                continue
            try:
                expired = directory.stat().st_mtime <= cutoff
                migrate = retire_legacy or directory in _legacy_cleanup_pending
                if not expired and not (migrate and _has_legacy_stdio_secrets(directory)):
                    _legacy_cleanup_pending.discard(directory)
                    continue
                _legacy_cleanup_pending.discard(directory)
                # POSIX unlink depends on the parent directory. Changing a file's
                # mode cannot fix it, and rmtree may pass os.open to onexc.
                shutil.rmtree(directory, onexc=retry_readonly if os.name == "nt" else None)
                count += 1
            except (OSError, ValueError, AgyProviderError) as exc:
                logger.warning(
                    "Failed to prune bridge workspace %s (%s)", directory, type(exc).__name__
                )
    return count


def _has_legacy_stdio_secrets(directory: Path) -> bool:
    """Identify bridge snapshots still copying a local stdio server's nonempty env."""
    agents = directory / ".agents"
    _check_snapshot_path(agents)
    direct = _mcp_servers(agents / "mcp_config.json")
    if "astrbot_bridge" not in direct:
        return False
    configs = []
    for current, subdirs, names in os.walk(agents):
        for name in (*subdirs, *names):
            if _is_symlink_or_junction(Path(current) / name):
                return False
        if "mcp_config.json" in names:
            configs.append(Path(current) / "mcp_config.json")
    for config in configs:
        for name, entry in _mcp_servers(config).items():
            if name == "astrbot_bridge" or not isinstance(entry, dict):
                continue
            if (
                entry.get("command")
                and not entry.get("serverUrl")
                and isinstance(entry.get("env"), dict)
                and entry["env"]
            ):
                args = entry.get("args") or []
                launcher_name = str(args[0]).replace("\\", "/").rsplit("/", 1)[-1] if args else ""
                if launcher_name != "native_stdio_launcher.py":
                    return True
    return False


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
    origins = [(name, "workspace") for name in ws_direct]
    server_ids.update(ws_direct)
    workspace_server_ids.update(ws_direct)

    # Source 2: global ~/.gemini/config/mcp_config.json
    global_mcp = roots.global_config_dir / "mcp_config.json"
    global_ids = _extract_mcp_server_names(global_mcp, hasher)
    origins.extend((name, "global") for name in global_ids)
    server_ids.update(global_ids)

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
                kind = (
                    "workspace"
                    if is_ws_root
                    else "builtin"
                    if plugin_root == roots.builtin_plugins_dir
                    else "global"
                )
                origins.append((full_id, f"{kind}/{plugin_dir.name}"))
                server_ids.add(full_id)
                if is_ws_root:
                    workspace_server_ids.add(full_id)

    return McpDiscoveryResult(
        server_ids=frozenset(server_ids),
        sources_hash=hasher.hexdigest(),
        workspace_server_ids=frozenset(workspace_server_ids),
        origins=tuple(origins),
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
