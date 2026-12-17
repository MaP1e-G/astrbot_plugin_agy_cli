"""Configuration contracts, modalities clamping, and CLI effort resolution."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import tempfile
import threading
from collections.abc import Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .permission_source import PermissionRuntime
    from .scheduling import ScheduleStore

from astrbot.api import logger

PROVIDER_TYPE_NAME = "agy_cli_chat_completion"
SUPPORTED_MODALITIES: tuple[str, ...] = ("text", "image")
EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_EFFORT_SUFFIXES: tuple[str, ...] = tuple(f"-{level}" for level in EFFORT_LEVELS)
DEFAULT_MODEL_EFFORT_SENTINEL = "__default__"
DEFAULT_IDLE_TTL_SECONDS = 7200
DEFAULT_PREWARM_IDLE_TTL_SECONDS = 0
_INVALID_MCP_ID_CHARS: frozenset[str] = frozenset({"*", "/", "(", ")", "\x00", "\r", "\n"})

CONFIG_GROUPS: dict[str, tuple[str, ...]] = {
    "cli_runtime": (
        "executable",
        "disable_auto_update",
        "workspace_dir",
        "default_effort",
    ),
    "security_and_mcp": (
        "enable_url_read",
        "enabled_mcp_servers",
        "disable_slash_commands",
        "sandbox",
    ),
    "mcp_bridge": (
        "bridge_enabled",
        "enabled_bridge_tools",
        "bridge_allow_group_chat",
        "enabled_group_bridge_tools",
        "bridge_tool_timeout_seconds",
    ),
    "interaction_and_media": (
        "send_pre_tool_progress",
        "media_cache_max_files",
        "media_cache_max_bytes_mb",
    ),
    "multimodal_attachments": (
        "enable_video_read",
        "max_video_mb",
        "max_video_seconds",
        "enable_audio_read",
        "max_audio_mb",
        "max_audio_seconds",
        "enable_file_read",
        "max_file_mb",
        "allowed_file_extensions",
        "max_attachments_per_turn",
    ),
    "pool_and_reliability": (
        "max_warm_processes",
        "max_turns_per_session",
        "idle_ttl_seconds",
        "prewarm_idle_ttl_seconds",
        "prewarm_enabled",
        "prewarm_capacity",
        "prewarm_startup",
        "prewarm_excluded",
        "max_concurrent_requests",
        "empty_reply_retry",
        "rate_limit_cooldown_seconds",
        "fatal_error_pause_seconds",
    ),
    "call_log": (
        "call_log_enabled",
        "call_log_port",
        "call_log_record_prompt",
        "call_log_record_response",
        "call_log_record_tools",
        "call_log_record_thinking",
        "call_log_record_raw_contexts",
        "call_log_max_records",
        "call_log_retention_days",
    ),
}
_FIELD_TO_CONFIG_GROUP: dict[str, str] = {
    field_name: group_name
    for group_name, field_names in CONFIG_GROUPS.items()
    for field_name in field_names
}


def flatten_plugin_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Flatten grouped plugin config while preserving compatibility with legacy flat mappings.

    Values inside known ``CONFIG_GROUPS`` sections take precedence over legacy top-level keys.
    """
    if not isinstance(raw, Mapping):
        return {}

    flattened: dict[str, Any] = {}
    for field_name in _FIELD_TO_CONFIG_GROUP:
        if field_name in raw:
            flattened[field_name] = raw[field_name]

    for group_name, field_names in CONFIG_GROUPS.items():
        section = raw.get(group_name)
        if not isinstance(section, Mapping):
            continue
        for field_name in field_names:
            if field_name in section:
                flattened[field_name] = section[field_name]

    return flattened


def _warn_removed_agent(key: str, *values: object) -> None:
    if any(isinstance(value, str) and value.strip() for value in values):
        logger.warning(
            "AGY CLI 的自定义 Agent 设置 %s 已移除，旧值将被忽略。"
            "如曾依赖该 Agent 限制工具，请检查模型及宿主权限。",
            key,
        )


def migrate_legacy_flat_config(raw: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Group legacy keys and retire both historical locations for the agent setting.

    Returns ``(migrated_dict, changed)``. Existing values already present inside a target group
    are preserved over legacy top-level keys, and unknown keys are left untouched.
    """
    legacy_keys = [key for key in raw if key in _FIELD_TO_CONFIG_GROUP]
    runtime = raw.get("cli_runtime")
    grouped_agent = isinstance(runtime, dict) and "agent" in runtime
    if not legacy_keys and "agent" not in raw and not grouped_agent:
        return dict(raw), False

    migrated: dict[str, Any] = copy.deepcopy(dict(raw))
    migrated.pop("agent", None)
    if grouped_agent:
        migrated["cli_runtime"].pop("agent")
    for field_name in legacy_keys:
        group_name = _FIELD_TO_CONFIG_GROUP[field_name]
        legacy_value = migrated.pop(field_name)
        section = migrated.get(group_name)
        if not isinstance(section, dict):
            section = {}
            migrated[group_name] = section
        if field_name not in section or section[field_name] is None:
            section[field_name] = legacy_value

    return migrated, True


def migrate_legacy_plugin_config_file(config_path: Path) -> bool:
    """Atomically migrate the on-disk plugin config before AstrBot loads it.

    Returns ``True`` if the file was migrated and written, ``False`` otherwise.
    Never raises on I/O or JSON errors so plugin startup is never blocked.
    """
    try:
        if not config_path.is_file():
            return False
        text = config_path.read_text(encoding="utf-8-sig")
        if not text.strip():
            return False
        parsed = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Skipping legacy plugin config migration for %s: %s", config_path, exc)
        return False

    if not isinstance(parsed, dict):
        return False

    runtime = parsed.get("cli_runtime")
    _warn_removed_agent(
        "cli_runtime.agent",
        parsed.get("agent"),
        runtime.get("agent") if isinstance(runtime, dict) else None,
    )
    migrated, changed = migrate_legacy_flat_config(parsed)
    if not changed:
        return False

    payload = (json.dumps(migrated, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(config_path.parent),
            prefix=f".{config_path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, config_path)
        logger.info("Migrated legacy plugin config to current schema: %s", config_path)
        return True
    except OSError as exc:
        logger.warning("Failed to persist migrated plugin config %s: %s", config_path, exc)
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        return False


DEFAULT_CONFIG_TMPL: dict[str, Any] = {
    "id": "agy_cli",
    "provider": "agy_cli",
    "type": PROVIDER_TYPE_NAME,
    "provider_type": "chat_completion",
    "enable": True,
    "key": [],
    "model": "",
    "timeout": 180,
    "proxy": "",
    "max_context_tokens": 0,
    "modalities": ["text", "image"],
    "custom_extra_body": {},
}


class AgyProviderError(RuntimeError):
    """Unrecoverable provider error (never inherits EmptyModelOutputError)."""


def _coerce_str(value: object, default: str = "") -> str:
    if isinstance(value, str):
        return value.strip()
    return default


def _coerce_effort(value: object) -> str:
    if not isinstance(value, str):
        return ""
    norm = value.strip().lower()
    return norm if norm in EFFORT_LEVELS else ""


def _coerce_int(
    value: object, default: int, *, minimum: int = 0, maximum: int | None = None
) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if parsed < minimum:
        return default
    if maximum is not None and parsed > maximum:
        return default
    return parsed


def _coerce_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True
        if norm in {"false", "0", "no", "off"}:
            return False
    return default


def is_valid_mcp_server_id(server_id: str) -> bool:
    """Return True if server_id is safe to embed in an agy permission rule `mcp(<id>/*)`."""
    if not server_id or any(ch in _INVALID_MCP_ID_CHARS or ch.isspace() for ch in server_id):
        return False
    return True


def _expand_mcp_server_token(raw: str) -> list[str]:
    cleaned = raw.strip()
    if not cleaned:
        return []
    # Gracefully unwrap accidental JSON array or bracketed list pasted into AstrBot WebUI list box.
    if cleaned.startswith("[") and cleaned.endswith("]"):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, list):
                out: list[str] = []
                for elem in parsed:
                    if isinstance(elem, str):
                        out.extend(_expand_mcp_server_token(elem))
                return out
        except json.JSONDecodeError:
            pass
        inner = cleaned[1:-1].strip()
        if not inner:
            return []
        return [
            part.strip().strip("\"'").strip()
            for part in inner.split(",")
            if part.strip().strip("\"'").strip()
        ]
    return [cleaned]


def _process_entries(value: object) -> tuple[str, ...]:
    # Provider IDs may contain slashes. MCP name validation does not apply.
    if not isinstance(value, (tuple, list)):
        return ()
    return tuple(dict.fromkeys(s.strip() for s in value if isinstance(s, str) and s.strip()))


def _coerce_str_tuple(value: object) -> tuple[str, ...]:
    items: Iterable[object]
    if isinstance(value, str):
        items = (
            _expand_mcp_server_token(value) if value.strip().startswith("[") else value.split(",")
        )
    elif isinstance(value, Iterable):
        items = value
    else:
        return ()

    seen: set[str] = set()
    result: list[str] = []
    for raw in items:
        if not isinstance(raw, str):
            continue
        for candidate in _expand_mcp_server_token(raw):
            cleaned = candidate.strip()
            if cleaned and is_valid_mcp_server_id(cleaned) and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return tuple(result)


def _bridge_tool_names(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple, str)):
        return ()
    return tuple(name for name in _coerce_str_tuple(raw) if re.fullmatch(r"[\w.-]+", name))


DEFAULT_ALLOWED_FILE_EXTENSIONS = (
    "txt",
    "md",
    "json",
    "jsonl",
    "yaml",
    "yml",
    "toml",
    "csv",
    "tsv",
    "log",
    "xml",
    "html",
    "css",
    "js",
    "ts",
    "py",
    "java",
    "c",
    "cpp",
    "h",
    "go",
    "rs",
    "sql",
    "sh",
    "ps1",
    "ini",
    "cfg",
    "diff",
    "patch",
    "pdf",
)


def _file_extensions(raw: object) -> tuple[str, ...]:
    items = (raw,) if isinstance(raw, str) else raw if isinstance(raw, (list, tuple)) else ()
    return tuple(
        dict.fromkeys(
            cleaned
            for item in items
            if isinstance(item, str)
            for entry in _expand_mcp_server_token(item)
            for token in entry.split(",")
            if re.fullmatch(r"[a-z0-9]+", cleaned := token.strip().lower().lstrip("."))
        )
    )


@dataclass(frozen=True, slots=True)
class MultimodalAttachmentConfig:
    """Immutable per-turn attachment policy."""

    enable_video_read: bool = True
    max_video_mb: int = 20
    max_video_seconds: int = 120
    enable_audio_read: bool = True
    max_audio_mb: int = 10
    max_audio_seconds: int = 180
    enable_file_read: bool = True
    max_file_mb: int = 5
    allowed_file_extensions: tuple[str, ...] = DEFAULT_ALLOWED_FILE_EXTENSIONS
    max_attachments_per_turn: int = 4


@dataclass(frozen=True, slots=True)
class PluginRuntimeConfig:
    """Validated plugin-level runtime and security configuration."""

    enable_video_read: bool = True
    max_video_mb: int = 20
    max_video_seconds: int = 120
    enable_audio_read: bool = True
    max_audio_mb: int = 10
    max_audio_seconds: int = 180
    enable_file_read: bool = True
    max_file_mb: int = 5
    allowed_file_extensions: tuple[str, ...] = DEFAULT_ALLOWED_FILE_EXTENSIONS
    max_attachments_per_turn: int = 4

    executable: str = "auto"
    disable_auto_update: bool = True
    workspace_dir: str = ""
    default_effort: str = ""
    max_warm_processes: int = 6
    max_turns_per_session: int = 80
    idle_ttl_seconds: int = DEFAULT_IDLE_TTL_SECONDS
    prewarm_idle_ttl_seconds: int = DEFAULT_PREWARM_IDLE_TTL_SECONDS
    prewarm_enabled: bool = False
    prewarm_capacity: int = 6
    prewarm_startup: tuple[str, ...] = ()
    prewarm_excluded: tuple[str, ...] = ()
    max_concurrent_requests: int = 3
    enable_url_read: bool = True
    sandbox: bool = False
    disable_slash_commands: bool = True
    enabled_mcp_servers: tuple[str, ...] = ()
    rate_limit_cooldown_seconds: int = 60
    fatal_error_pause_seconds: int = 600
    media_cache_max_files: int = 400
    media_cache_max_bytes_mb: int = 300
    empty_reply_retry: bool = True
    send_pre_tool_progress: bool = True
    bridge_enabled: bool = False
    enabled_bridge_tools: tuple[str, ...] = ()
    bridge_allow_group_chat: bool = False
    enabled_group_bridge_tools: tuple[str, ...] = ()
    bridge_tool_timeout_seconds: int = 60
    call_log_enabled: bool = False
    call_log_port: int = 18765
    call_log_record_prompt: bool = True
    call_log_record_response: bool = True
    call_log_record_tools: bool = True
    call_log_record_thinking: bool = True
    call_log_record_raw_contexts: bool = False
    call_log_max_records: int = 2000
    call_log_retention_days: int = 14

    def idle_deadline(self, idle_since: float, *, prewarm: bool = False) -> float | None:
        """Return a monotonic idle deadline, or None if timed eviction is disabled."""
        ttl = self.prewarm_idle_ttl_seconds if prewarm else self.idle_ttl_seconds
        return idle_since + ttl if ttl > 0 else None

    def attachment_config(self) -> MultimodalAttachmentConfig:
        """Return the attachment policy without affecting process compatibility."""
        return MultimodalAttachmentConfig(
            enable_video_read=self.enable_video_read,
            max_video_mb=self.max_video_mb,
            max_video_seconds=self.max_video_seconds,
            enable_audio_read=self.enable_audio_read,
            max_audio_mb=self.max_audio_mb,
            max_audio_seconds=self.max_audio_seconds,
            enable_file_read=self.enable_file_read,
            max_file_mb=self.max_file_mb,
            allowed_file_extensions=self.allowed_file_extensions,
            max_attachments_per_turn=self.max_attachments_per_turn,
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> PluginRuntimeConfig:
        """Build a validated config from grouped or legacy flat mappings, applying safe defaults."""
        if not isinstance(raw, Mapping):
            return cls()

        flat = flatten_plugin_config(raw)
        executable = _coerce_str(flat.get("executable"), "auto") or "auto"
        return cls(
            enable_video_read=_coerce_bool(flat.get("enable_video_read"), True),
            max_video_mb=_coerce_int(flat.get("max_video_mb"), 20, minimum=1, maximum=200),
            max_video_seconds=_coerce_int(
                flat.get("max_video_seconds"), 120, minimum=0, maximum=3600
            ),
            enable_audio_read=_coerce_bool(flat.get("enable_audio_read"), True),
            max_audio_mb=_coerce_int(flat.get("max_audio_mb"), 10, minimum=1, maximum=100),
            max_audio_seconds=_coerce_int(
                flat.get("max_audio_seconds"), 180, minimum=0, maximum=3600
            ),
            enable_file_read=_coerce_bool(flat.get("enable_file_read"), True),
            max_file_mb=_coerce_int(flat.get("max_file_mb"), 5, minimum=1, maximum=50),
            allowed_file_extensions=_file_extensions(
                flat.get("allowed_file_extensions", DEFAULT_ALLOWED_FILE_EXTENSIONS)
            ),
            max_attachments_per_turn=_coerce_int(
                flat.get("max_attachments_per_turn"), 4, minimum=1, maximum=20
            ),
            executable=executable,
            disable_auto_update=_coerce_bool(flat.get("disable_auto_update"), True),
            workspace_dir=_coerce_str(flat.get("workspace_dir"), ""),
            default_effort=_coerce_effort(flat.get("default_effort")),
            max_warm_processes=_coerce_int(flat.get("max_warm_processes"), 6, minimum=1),
            max_turns_per_session=_coerce_int(flat.get("max_turns_per_session"), 80, minimum=1),
            idle_ttl_seconds=_coerce_int(flat.get("idle_ttl_seconds"), DEFAULT_IDLE_TTL_SECONDS),
            prewarm_idle_ttl_seconds=_coerce_int(
                flat.get("prewarm_idle_ttl_seconds"), DEFAULT_PREWARM_IDLE_TTL_SECONDS
            ),
            prewarm_enabled=_coerce_bool(flat.get("prewarm_enabled"), False),
            prewarm_capacity=_coerce_int(flat.get("prewarm_capacity"), 6, minimum=1),
            prewarm_startup=_process_entries(flat.get("prewarm_startup")),
            prewarm_excluded=_process_entries(flat.get("prewarm_excluded")),
            max_concurrent_requests=_coerce_int(flat.get("max_concurrent_requests"), 3, minimum=1),
            enable_url_read=_coerce_bool(flat.get("enable_url_read"), True),
            sandbox=_coerce_bool(flat.get("sandbox"), False),
            disable_slash_commands=_coerce_bool(flat.get("disable_slash_commands"), True),
            enabled_mcp_servers=_coerce_str_tuple(flat.get("enabled_mcp_servers")),
            rate_limit_cooldown_seconds=_coerce_int(
                flat.get("rate_limit_cooldown_seconds"), 60, minimum=0
            ),
            fatal_error_pause_seconds=_coerce_int(
                flat.get("fatal_error_pause_seconds"), 600, minimum=0
            ),
            media_cache_max_files=_coerce_int(flat.get("media_cache_max_files"), 400, minimum=1),
            media_cache_max_bytes_mb=_coerce_int(
                flat.get("media_cache_max_bytes_mb"), 300, minimum=1
            ),
            empty_reply_retry=_coerce_bool(flat.get("empty_reply_retry"), True),
            send_pre_tool_progress=_coerce_bool(flat.get("send_pre_tool_progress"), True),
            bridge_enabled=_coerce_bool(flat.get("bridge_enabled"), False),
            enabled_bridge_tools=_bridge_tool_names(flat.get("enabled_bridge_tools")),
            bridge_allow_group_chat=_coerce_bool(flat.get("bridge_allow_group_chat"), False),
            enabled_group_bridge_tools=_bridge_tool_names(flat.get("enabled_group_bridge_tools")),
            bridge_tool_timeout_seconds=_coerce_int(
                flat.get("bridge_tool_timeout_seconds"), 60, minimum=5, maximum=300
            ),
            call_log_enabled=_coerce_bool(flat.get("call_log_enabled"), False),
            call_log_port=_coerce_int(
                flat.get("call_log_port"), 18765, minimum=1024, maximum=65535
            ),
            call_log_record_prompt=_coerce_bool(flat.get("call_log_record_prompt"), True),
            call_log_record_response=_coerce_bool(flat.get("call_log_record_response"), True),
            call_log_record_tools=_coerce_bool(flat.get("call_log_record_tools"), True),
            call_log_record_thinking=_coerce_bool(flat.get("call_log_record_thinking"), True),
            call_log_record_raw_contexts=_coerce_bool(
                flat.get("call_log_record_raw_contexts"), False
            ),
            call_log_max_records=_coerce_int(flat.get("call_log_max_records"), 2000, minimum=50),
            call_log_retention_days=_coerce_int(flat.get("call_log_retention_days"), 14, minimum=0),
        )


class RuntimeConfigStore:
    """Thread-safe atomic store tracking plugin runtime config and reload generation."""

    def __init__(self, initial: PluginRuntimeConfig | None = None) -> None:
        from .prewarm import StandbyPool

        self.standby = StandbyPool()
        self.schedule: ScheduleStore | None = None
        self.bridge_service = None
        self.permissions: PermissionRuntime | None = None
        self._lock = threading.Lock()
        self._config = initial or PluginRuntimeConfig()
        self._generation = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def get(self) -> PluginRuntimeConfig:
        with self._lock:
            return self._config

    def snapshot(self) -> tuple[PluginRuntimeConfig, int]:
        with self._lock:
            return self._config, self._generation

    def update(self, raw: PluginRuntimeConfig | Mapping[str, Any] | None) -> PluginRuntimeConfig:
        new_cfg = (
            raw if isinstance(raw, PluginRuntimeConfig) else PluginRuntimeConfig.from_mapping(raw)
        )
        with self._lock:
            self._config = new_cfg
            self._generation += 1
            return self._config


def clamp_modalities(raw: object) -> list[str]:
    """Clamp WebUI-populated modalities to what V1 agy CLI provider supports."""
    if not isinstance(raw, list) or not raw:
        return list(SUPPORTED_MODALITIES)

    allowed: list[str] = []
    for item in raw:
        if isinstance(item, str) and item in SUPPORTED_MODALITIES and item not in allowed:
            allowed.append(item)

    if "text" not in allowed:
        allowed.insert(0, "text")
    return allowed


def prepare_provider_config(provider_config: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-copy provider_config and clamp modalities without mutating caller dicts."""
    safe_config = copy.deepcopy(dict(provider_config))
    extra = safe_config.get("custom_extra_body")
    if isinstance(extra, Mapping) and "agent" in extra:
        _warn_removed_agent("custom_extra_body.agent", extra["agent"])
        safe_config["custom_extra_body"] = {k: v for k, v in extra.items() if k != "agent"}
    safe_config["modalities"] = clamp_modalities(safe_config.get("modalities"))
    return safe_config


def strip_model_effort_suffix(model: str) -> tuple[str, str]:
    """Split a model slug like 'gemini-4-neon-high' into ('gemini-4-neon', 'high')."""
    raw = (model or "").strip()
    lower = raw.lower()
    for suffix in sorted(_EFFORT_SUFFIXES, key=len, reverse=True):
        if lower.endswith(suffix) and len(raw) > len(suffix):
            return raw[: -len(suffix)], suffix[1:]
    return raw, ""


@dataclass(frozen=True, slots=True)
class ResolvedCliModelEffort:
    """Resolved --model and --effort arguments for agy CLI invocation."""

    cli_model: str
    cli_effort: str
    from_global_default: bool


def _extract_override_effort(custom_extra_body: Mapping[str, Any] | None) -> str:
    if not isinstance(custom_extra_body, Mapping):
        return ""
    for key in ("effort", "reasoning_effort"):
        effort = _coerce_effort(custom_extra_body.get(key))
        if effort:
            return effort
    return ""


def resolve_cli_model_and_effort(
    effective_model: str,
    *,
    default_effort: str = "",
    custom_extra_body: Mapping[str, Any] | None = None,
    models_without_effort: AbstractSet[str] = frozenset(),
) -> ResolvedCliModelEffort:
    """Resolve CLI --model and --effort avoiding suffix conflicts and unsupported models."""
    effective = (effective_model or "").strip()
    base_model, suffix_effort = strip_model_effort_suffix(effective)
    override_effort = _extract_override_effort(custom_extra_body)

    if override_effort:
        return ResolvedCliModelEffort(
            cli_model=base_model,
            cli_effort=override_effort,
            from_global_default=False,
        )

    global_effort = _coerce_effort(default_effort)
    cache_key = base_model or DEFAULT_MODEL_EFFORT_SENTINEL
    if not global_effort or suffix_effort or cache_key in models_without_effort:
        return ResolvedCliModelEffort(
            cli_model=effective,
            cli_effort="",
            from_global_default=False,
        )

    return ResolvedCliModelEffort(
        cli_model=effective,
        cli_effort=global_effort,
        from_global_default=True,
    )


@dataclass(frozen=True, slots=True)
class EffectiveProviderOptions:
    """Merged per-provider and plugin-level execution options."""

    effort: str
    agent: str
    enable_url_read: bool
    proxy: str
    timeout: float
    enabled_mcp_servers: tuple[str, ...] = ()
    mcp_servers_overridden: bool = False
    enabled_bridge_tools: tuple[str, ...] = ()
    bridge_tools_override: tuple[str, ...] | None = None
    enabled_group_bridge_tools: tuple[str, ...] = ()
    group_bridge_tools_override: tuple[str, ...] | None = None

    @property
    def bridge_tools_overridden(self) -> bool:
        return self.bridge_tools_override is not None

    @property
    def group_bridge_tools_overridden(self) -> bool:
        return self.group_bridge_tools_override is not None


def resolve_effective_provider_options(
    provider_config: Mapping[str, Any],
    runtime_config: PluginRuntimeConfig,
) -> EffectiveProviderOptions:
    """Merge per-provider custom_extra_body overrides with plugin runtime defaults."""
    raw_extra = provider_config.get("custom_extra_body")
    extra: Mapping[str, Any] = raw_extra if isinstance(raw_extra, Mapping) else {}

    effort = _extract_override_effort(extra)
    enable_url_read = (
        extra["enable_url_read"]
        if isinstance(extra.get("enable_url_read"), bool)
        else runtime_config.enable_url_read
    )
    raw_mcp = extra.get("enabled_mcp_servers")
    if "enabled_mcp_servers" in extra and isinstance(raw_mcp, (str, list, tuple, set, frozenset)):
        enabled_mcp_servers = _coerce_str_tuple(raw_mcp)
        mcp_servers_overridden = True
    else:
        enabled_mcp_servers = runtime_config.enabled_mcp_servers
        mcp_servers_overridden = False
    private_override = (
        _bridge_tool_names(extra["enabled_bridge_tools"])
        if "enabled_bridge_tools" in extra
        else None
    )
    group_override = (
        _bridge_tool_names(extra["enabled_group_bridge_tools"])
        if "enabled_group_bridge_tools" in extra
        else None
    )
    enabled_bridge_tools = ()
    enabled_group_bridge_tools = ()
    if runtime_config.bridge_enabled:
        enabled_bridge_tools = (
            private_override
            if private_override is not None
            else runtime_config.enabled_bridge_tools
        )
        if runtime_config.bridge_allow_group_chat:
            enabled_group_bridge_tools = (
                group_override
                if group_override is not None
                else runtime_config.enabled_group_bridge_tools
            )
    proxy = _coerce_str(provider_config.get("proxy"), "")

    raw_timeout = provider_config.get("timeout")
    timeout = 180.0
    if not isinstance(raw_timeout, bool):
        try:
            parsed_timeout = float(raw_timeout)  # type: ignore[arg-type]
            if math.isfinite(parsed_timeout) and parsed_timeout > 0:
                timeout = parsed_timeout
        except (TypeError, ValueError):
            pass

    return EffectiveProviderOptions(
        effort=effort,
        agent="",  # Reserved for a plugin-managed agent. Never accept a user override.
        enable_url_read=enable_url_read,
        proxy=proxy,
        timeout=timeout,
        enabled_mcp_servers=enabled_mcp_servers,
        mcp_servers_overridden=mcp_servers_overridden,
        enabled_bridge_tools=enabled_bridge_tools,
        bridge_tools_override=private_override,
        enabled_group_bridge_tools=enabled_group_bridge_tools,
        group_bridge_tools_override=group_override,
    )


def compute_config_sig(
    *,
    effective_model: str,
    cli_model: str,
    cli_effort: str,
    proxy: str,
    agent: str,
    sandbox: bool,
    disable_slash_commands: bool,
    settings_hash: str,
    mcp_sources_hash: str,
    disable_auto_update: bool = True,
    bridge_enabled_for_turn: bool = False,
    effective_bridge_tools: tuple[str, ...] = (),
) -> str:
    """Compute a deterministic SHA-256 signature for warm-process compatibility checks."""
    payload = {
        "effective_model": effective_model,
        "cli_model": cli_model,
        "cli_effort": cli_effort,
        "proxy": proxy,
        "agent": agent,
        "sandbox": sandbox,
        "disable_slash_commands": disable_slash_commands,
        "disable_auto_update": disable_auto_update,
        "settings_hash": settings_hash,
        "mcp_sources_hash": mcp_sources_hash,
        "bridge_enabled_for_turn": bridge_enabled_for_turn,
        "effective_bridge_tools": sorted(set(effective_bridge_tools)),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
