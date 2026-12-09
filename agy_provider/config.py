"""Configuration contracts, modalities clamping, and CLI effort resolution."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
from collections.abc import Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

PROVIDER_TYPE_NAME = "agy_cli_chat_completion"
SUPPORTED_MODALITIES: tuple[str, ...] = ("text", "image")
EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_EFFORT_SUFFIXES: tuple[str, ...] = tuple(f"-{level}" for level in EFFORT_LEVELS)
DEFAULT_MODEL_EFFORT_SENTINEL = "__default__"
_INVALID_MCP_ID_CHARS: frozenset[str] = frozenset({"*", "/", "(", ")", "\x00", "\r", "\n"})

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


@dataclass(frozen=True, slots=True)
class PluginRuntimeConfig:
    """Validated plugin-level runtime and security configuration."""

    executable: str = "auto"
    workspace_dir: str = ""
    default_effort: str = ""
    agent: str = ""
    max_warm_processes: int = 6
    max_turns_per_session: int = 80
    idle_ttl_seconds: int = 1800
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

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> PluginRuntimeConfig:
        """Build a validated config from a raw mapping, applying safe defaults."""
        if not isinstance(raw, Mapping):
            return cls()

        executable = _coerce_str(raw.get("executable"), "auto") or "auto"
        return cls(
            executable=executable,
            workspace_dir=_coerce_str(raw.get("workspace_dir"), ""),
            default_effort=_coerce_effort(raw.get("default_effort")),
            agent=_coerce_str(raw.get("agent"), ""),
            max_warm_processes=_coerce_int(raw.get("max_warm_processes"), 6, minimum=1),
            max_turns_per_session=_coerce_int(raw.get("max_turns_per_session"), 80, minimum=1),
            idle_ttl_seconds=_coerce_int(raw.get("idle_ttl_seconds"), 1800, minimum=0),
            max_concurrent_requests=_coerce_int(raw.get("max_concurrent_requests"), 3, minimum=1),
            enable_url_read=_coerce_bool(raw.get("enable_url_read"), True),
            sandbox=_coerce_bool(raw.get("sandbox"), False),
            disable_slash_commands=_coerce_bool(raw.get("disable_slash_commands"), True),
            enabled_mcp_servers=_coerce_str_tuple(raw.get("enabled_mcp_servers")),
            rate_limit_cooldown_seconds=_coerce_int(
                raw.get("rate_limit_cooldown_seconds"), 60, minimum=0
            ),
            fatal_error_pause_seconds=_coerce_int(
                raw.get("fatal_error_pause_seconds"), 600, minimum=0
            ),
            media_cache_max_files=_coerce_int(raw.get("media_cache_max_files"), 400, minimum=1),
            media_cache_max_bytes_mb=_coerce_int(
                raw.get("media_cache_max_bytes_mb"), 300, minimum=1
            ),
            empty_reply_retry=_coerce_bool(raw.get("empty_reply_retry"), True),
            send_pre_tool_progress=_coerce_bool(raw.get("send_pre_tool_progress"), True),
            bridge_enabled=_coerce_bool(raw.get("bridge_enabled"), False),
            enabled_bridge_tools=_bridge_tool_names(raw.get("enabled_bridge_tools")),
            bridge_allow_group_chat=_coerce_bool(raw.get("bridge_allow_group_chat"), False),
            enabled_group_bridge_tools=_bridge_tool_names(raw.get("enabled_group_bridge_tools")),
            bridge_tool_timeout_seconds=_coerce_int(
                raw.get("bridge_tool_timeout_seconds"), 60, minimum=5, maximum=300
            ),
            call_log_enabled=_coerce_bool(raw.get("call_log_enabled"), False),
            call_log_port=_coerce_int(raw.get("call_log_port"), 18765, minimum=1024, maximum=65535),
            call_log_record_prompt=_coerce_bool(raw.get("call_log_record_prompt"), True),
            call_log_record_response=_coerce_bool(raw.get("call_log_record_response"), True),
            call_log_record_tools=_coerce_bool(raw.get("call_log_record_tools"), True),
            call_log_record_thinking=_coerce_bool(raw.get("call_log_record_thinking"), True),
            call_log_record_raw_contexts=_coerce_bool(
                raw.get("call_log_record_raw_contexts"), False
            ),
            call_log_max_records=_coerce_int(raw.get("call_log_max_records"), 2000, minimum=50),
            call_log_retention_days=_coerce_int(raw.get("call_log_retention_days"), 14, minimum=0),
        )


class RuntimeConfigStore:
    """Thread-safe atomic store tracking plugin runtime config and reload generation."""

    def __init__(self, initial: PluginRuntimeConfig | None = None) -> None:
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
    agent = _coerce_str(extra.get("agent"), "") or runtime_config.agent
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
        agent=agent,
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
        "settings_hash": settings_hash,
        "mcp_sources_hash": mcp_sources_hash,
        "bridge_enabled_for_turn": bridge_enabled_for_turn,
        "effective_bridge_tools": sorted(set(effective_bridge_tools)),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
