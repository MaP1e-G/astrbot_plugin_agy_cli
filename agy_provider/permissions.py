"""Immutable permission documents and per-request decisions, independent of the host."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from .config import (
    EffectiveProviderOptions,
    MultimodalAttachmentConfig,
    PluginRuntimeConfig,
    clamp_modalities,
    is_valid_mcp_server_id,
    resolve_effective_provider_options,
)

_SWITCHES = (
    "read_url",
    "search_web",
    "enable_image_read",
    "enable_video_read",
    "enable_audio_read",
    "enable_file_read",
)
_LIMITS = {
    "max_video_mb": (1, 200),
    "max_audio_mb": (1, 100),
    "max_file_mb": (1, 50),
    "max_video_seconds": (0, 3600),
    "max_audio_seconds": (0, 3600),
    "max_attachments_per_turn": (1, 20),
    "max_images_per_turn": (1, None),
}
_LISTS = ("mcp_servers", "bridge_tools", "allowed_file_extensions")
type Rule = bool | int | tuple[str, ...]


def template_rules(template: str) -> dict[str, Any]:
    """Produce fresh initial values. The persisted document has no template dependency."""
    if template == "blank":
        return {}
    if template not in ("text", "image", "web"):
        raise ValueError("unknown template")
    rules: dict[str, Any] = {key: False for key in _SWITCHES}
    rules.update(mcp_servers=[], bridge_tools=[])
    if template == "image":
        del rules["enable_image_read"]
    if template == "web":
        del rules["read_url"], rules["search_web"]
    return rules


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError("invalid name or identifier")
    return value.strip()


def _identifier(raw: Any) -> str:
    value = _text(raw)
    if value != raw:
        raise ValueError("whitespace around identifier")
    return value


def _item(key: str, raw: Any) -> str:
    name = _identifier(raw)
    if key == "allowed_file_extensions":
        name = name.lower().lstrip(".")
        if not re.fullmatch("[a-z0-9]+", name):
            raise ValueError("invalid extension")
    elif key == "mcp_servers":
        if name == "astrbot_bridge" or not is_valid_mcp_server_id(name):
            raise ValueError("invalid MCP server")
    elif not re.fullmatch(r"[\w.-]+", name):
        raise ValueError("invalid Bridge tool")
    return name


def _rule(key: str, raw: Any) -> Rule:
    if key in _SWITCHES and raw is False:
        return False
    if key in _LIMITS and type(raw) is int:
        low, high = _LIMITS[key]
        if raw >= low and (high is None or raw <= high):
            return raw
    if key in _LISTS and isinstance(raw, list):
        names = tuple(sorted(_item(key, item) for item in raw))
        if len(set(names)) != len(names):
            raise ValueError("duplicate list item")
        return names
    raise ValueError("unknown or invalid permission rule")


@dataclass(frozen=True, slots=True)
class Profile:
    id: str
    name: str
    rules: tuple[tuple[str, Rule], ...]
    sources: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        fields = {k: list(v) if isinstance(v, tuple) else v for k, v in self.rules}
        result = {"id": self.id, "name": self.name, "rules": fields}
        if self.sources:
            result["sources"] = dict(self.sources)
        return result


@dataclass(frozen=True, slots=True)
class PermissionSet:
    revision: int = 0
    profiles: tuple[Profile, ...] = ()
    bindings: tuple[tuple[str, str], ...] = ()
    fallback_id: str | None = None

    def select(self, config_id: str | None) -> Profile | None:
        target = next((p for c, p in self.bindings if c == config_id), self.fallback_id)
        if target is None:
            return None
        for profile in self.profiles:
            if profile.id == target:
                return profile
        raise ValueError("dangling policy reference")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "revision": self.revision,
            "profiles": [p.to_dict() for p in self.profiles],
            "bindings": dict(self.bindings),
            "fallback_id": self.fallback_id,
        }


def decode_profiles(payload: str | bytes) -> PermissionSet:
    doc = json.loads(payload, object_pairs_hook=_unique)
    if not isinstance(doc, dict) or doc.keys() != PermissionSet().to_dict().keys():
        raise ValueError("invalid permission document")
    version, rev = doc["schema_version"], doc["revision"]
    if type(version) is not int or version != 1 or type(rev) is not int or rev < 0:
        raise ValueError("invalid schema version or revision")
    if not isinstance(doc["profiles"], list) or not isinstance(doc["bindings"], dict):
        raise ValueError("invalid profiles or bindings")
    ids: set[str] = set()
    names: set[str] = set()
    profiles = []
    for obj in doc["profiles"]:
        if not isinstance(obj, dict) or obj.keys() - {"sources"} != {"id", "name", "rules"}:
            raise ValueError("invalid profile")
        pid, name = _identifier(obj["id"]), _text(obj["name"])
        if pid in ids or name in names or not isinstance(obj["rules"], dict):
            raise ValueError("duplicate profile or invalid rules")
        ids.add(pid)
        names.add(name)
        rules = tuple(sorted((key, _rule(key, raw)) for key, raw in obj["rules"].items()))
        source = obj.get("sources", {})
        if not isinstance(source, dict):
            raise ValueError("invalid sources")
        valid = {
            key + ":" + item
            for key, val in rules
            if key in ("bridge_tools", "mcp_servers") and isinstance(val, tuple)
            for item in val
        }
        if source.keys() - valid:
            raise ValueError("unexpected source")
        profiles.append(
            Profile(pid, name, rules, tuple(sorted((k, _identifier(v)) for k, v in source.items())))
        )
    bindings = tuple(sorted((_identifier(k), _identifier(v)) for k, v in doc["bindings"].items()))
    fallback = doc["fallback_id"]
    if (fallback is not None and _identifier(fallback) not in ids) or any(
        pid not in ids for _, pid in bindings
    ):
        raise ValueError("dangling policy reference")
    return PermissionSet(rev, tuple(profiles), bindings, fallback)


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    """Static upper bounds. A decision never replaces current host tool authorization."""

    revision: int
    profile_id: str | None
    options: EffectiveProviderOptions
    attachments: MultimodalAttachmentConfig
    image_read: bool
    max_images_per_turn: int | None
    search_web: bool
    bridge_tools: tuple[str, ...]
    restricted_fields: tuple[str, ...]


def bridge_candidates(options: EffectiveProviderOptions, is_group: bool | None) -> tuple[str, ...]:
    if is_group is None:
        return ()
    return options.enabled_group_bridge_tools if is_group else options.enabled_bridge_tools


def resolve_permissions(
    provider: Mapping[str, Any],
    runtime: PluginRuntimeConfig,
    policies: PermissionSet,
    *,
    config_id: str | None,
    is_group: bool | None,
    summary_only: bool = False,
) -> PermissionDecision:
    """Apply at most one profile, retaining the order of the model's capabilities."""
    profile = policies.select(config_id)
    rules = dict(profile.rules) if profile else {}
    if summary_only:
        # A per-request ceiling. Never mutate the selected profile or the shared store.
        rules.update(dict.fromkeys(_SWITCHES, False))
        rules.update(mcp_servers=(), bridge_tools=())
    options = resolve_effective_provider_options(provider, runtime)
    media = runtime.attachment_config()
    restricted = []

    def limit_list(key: str, source: tuple[str, ...]) -> tuple[str, ...]:
        choice = rules.get(key)
        if not isinstance(choice, tuple):
            return source
        selected = frozenset(choice)
        return tuple(x for x in source if x in selected)

    def bounded(key: str, base: int) -> int:
        cap = rules.get(key)
        if not isinstance(cap, int) or cap == 0:
            return base
        return min(base, cap) if base else cap

    private = limit_list("bridge_tools", options.enabled_bridge_tools)
    group = limit_list("bridge_tools", options.enabled_group_bridge_tools)
    filtered = replace(
        options,
        enable_url_read=options.enable_url_read and "read_url" not in rules,
        enabled_mcp_servers=limit_list("mcp_servers", options.enabled_mcp_servers),
        enabled_bridge_tools=private,
        enabled_group_bridge_tools=group,
    )
    extensions = limit_list("allowed_file_extensions", media.allowed_file_extensions)
    attachments = replace(
        media,
        enable_video_read=media.enable_video_read and "enable_video_read" not in rules,
        enable_audio_read=media.enable_audio_read and "enable_audio_read" not in rules,
        enable_file_read=media.enable_file_read
        and "enable_file_read" not in rules
        and (bool(extensions) or "allowed_file_extensions" not in rules),
        allowed_file_extensions=extensions,
        max_video_mb=bounded("max_video_mb", media.max_video_mb),
        max_audio_mb=bounded("max_audio_mb", media.max_audio_mb),
        max_file_mb=bounded("max_file_mb", media.max_file_mb),
        max_video_seconds=bounded("max_video_seconds", media.max_video_seconds),
        max_audio_seconds=bounded("max_audio_seconds", media.max_audio_seconds),
        max_attachments_per_turn=bounded(
            "max_attachments_per_turn", media.max_attachments_per_turn
        ),
    )
    supports_image = "image" in clamp_modalities(provider.get("modalities"))
    max_images = rules.get("max_images_per_turn")
    for key in rules:
        if hasattr(media, key):
            changed = getattr(attachments, key) != getattr(media, key)
        elif key == "read_url":
            changed = options.enable_url_read
        elif key == "enable_image_read":
            changed = supports_image
        elif key == "mcp_servers":
            changed = filtered.enabled_mcp_servers != options.enabled_mcp_servers
        elif key == "bridge_tools":
            changed = bridge_candidates(filtered, is_group) != bridge_candidates(options, is_group)
        else:
            changed = True
        if changed:
            restricted.append(key)
    return PermissionDecision(
        revision=policies.revision,
        profile_id=profile.id if profile else None,
        options=filtered,
        attachments=attachments,
        image_read=supports_image and "enable_image_read" not in rules,
        max_images_per_turn=max_images if isinstance(max_images, int) else None,
        search_web="search_web" not in rules,
        bridge_tools=bridge_candidates(filtered, is_group),
        restricted_fields=tuple(restricted),
    )
