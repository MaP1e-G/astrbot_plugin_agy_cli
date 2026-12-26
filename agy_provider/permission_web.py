"""Dashboard-only policy editor. No raw model settings or launch configuration cross the API."""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path

from astrbot.api import logger

from . import bridge_tools, process_settings, search_guard
from .config import resolve_effective_provider_options
from .permission_store import Conflict
from .permissions import (
    PermissionSet,
    _unique,
    decode_profiles,
    resolve_permissions,
    template_rules,
)
from .security import McpDiscoveryRoots, discover_mcp_servers, filter_native_mcp

BASE = "/astrbot_plugin_agy_cli/permissions/"
MAX_BYTES = 2 * 1024 * 1024


def _values(decision):
    return {
        "read_url": decision.options.enable_url_read,
        "search_web": decision.search_web,
        "mcp_servers": decision.options.enabled_mcp_servers,
        "bridge_tools": decision.bridge_tools,
        "enable_image_read": decision.image_read,
        "max_images_per_turn": decision.max_images_per_turn,
        **asdict(decision.attachments),
    }


class PermissionAPI:
    def __init__(self, host, store, runtime, providers, data_dir: Path, *, plugin_config=None):
        self.plugin_config = plugin_config
        self.process_lock = asyncio.Lock()
        self.host = host
        self.store = store
        self.runtime = runtime
        self.providers = providers
        self.data_dir = data_dir

    def register(self):
        register = getattr(self.host, "register_web_api", None)
        if not callable(register):
            return
        try:
            from astrbot.api.web import json_response, request
        except ImportError:
            return

        def handler(action):
            async def invoke():
                data = (
                    await request.body()
                    if action in {"preview", "save", "process-save", "schedule-save"}
                    else b""
                )
                status, result = await self.handle(action, request.username, data)
                return json_response(
                    result, status_code=status, headers={"Cache-Control": "no-store"}
                )

            return invoke

        actions = ["state", "catalog", "preview", "save"]
        if self.runtime.schedule is not None:
            actions.extend(("schedule", "schedule-save"))
        if self.plugin_config is not None:
            actions.extend(("processes", "process-save"))
        for action in actions:
            method = "GET" if action in {"state", "catalog", "processes", "schedule"} else "POST"
            register(BASE + action, handler(action), [method], "AGY CLI permissions")

    def _models(self):
        return {
            p.provider_config["id"]: p.provider_config
            for p in self.providers()
            if isinstance(getattr(p, "provider_config", None), Mapping)
            and p.provider_config.get("id")
        }

    def _state(self):
        state = self.store.state
        return {
            "document": state.policies.to_dict(),
            "health": state.status,
            "repair_token": state.repair_token,
            "generation": state.generation,
            "templates": {k: template_rules(k) for k in ("blank", "text", "image", "web")},
            "search_support": {
                "tested_version": search_guard.tested_version(),
                "windows": search_guard.WINDOWS,
            },
        }

    async def _inventory(self):
        cfg = self.runtime.get()
        root = Path(cfg.workspace_dir) if cfg.workspace_dir else self.data_dir / "workspace"
        discovery = await asyncio.to_thread(discover_mcp_servers, McpDiscoveryRoots.default(root))
        mcp = discovery.native_origins()
        manager = self.host.get_llm_tool_manager()
        tools = bridge_tools.permission_origins(manager)
        return {"mcp_servers": mcp, "bridge_tools": tools}

    async def _catalog(self):
        models = self._models()
        options = [
            resolve_effective_provider_options(model, self.runtime.get())
            for model in models.values()
        ]
        allowed = {
            "mcp_servers": {name for opt in options for name in opt.enabled_mcp_servers},
            "bridge_tools": {
                name
                for opt in options
                for name in (*opt.enabled_bridge_tools, *opt.enabled_group_bridge_tools)
            },
        }
        profiles = self.host.astrbot_config_mgr.get_conf_list()
        result = {
            "models": list(models),
            "configs": [{"id": p["id"], "name": p.get("name") or p["id"]} for p in profiles],
        }
        for field, items in (await self._inventory()).items():
            result[field] = [
                {"name": key, "source": source, "available": bool(source) and key in allowed[field]}
                for key, source in sorted(items.items())
            ]
        return result

    def _bind_sources(self, draft, inventory):
        saved = self.store.state.policies
        previous = {p.id: p for p in saved.profiles}
        profiles = []
        for profile in draft.profiles:
            old = previous.get(profile.id)
            prior = dict(old.sources) if old else {}
            requested = dict(profile.sources)
            selected = dict(profile.rules)
            pins = {}
            for field, items in inventory.items():
                for name in selected.get(field, ()):
                    key = field + ":" + name
                    # Preserve a prior pin even when it is inert. Only an explicit
                    # selection of the current unique origin may replace it.
                    current = items.get(name)
                    source = requested.get(key, prior.get(key, current))
                    if not source or source not in (prior.get(key), current):
                        raise ValueError("unknown, changed or ambiguous tool")
                    pins[key] = source
            profiles.append(replace(profile, sources=tuple(sorted(pins.items()))))
        return replace(draft, profiles=tuple(profiles))

    async def _preview(self, body):
        if type(body.get("group")) is not bool:
            raise ValueError("chat type required")
        draft = decode_profiles(json.dumps(body["draft"]))
        inventory = await self._inventory()
        draft = self._bind_sources(draft, inventory)
        model = self._models()[body["provider"]]
        config = body.get("config")
        if config is not None and not isinstance(config, str):
            raise ValueError("invalid config")
        simulated = body.get("simulate")
        if simulated is not None:
            if simulated not in {p.id for p in draft.profiles}:
                raise ValueError("invalid simulation")
            draft = replace(draft, bindings=(), fallback_id=simulated)
        cfg = self.runtime.get()

        def decide(policies):
            return resolve_permissions(
                model, cfg, policies, config_id=config, is_group=body["group"]
            )

        decision = decide(draft)
        support = search_guard.support(
            decision, str(model.get("model") or "").strip(), sandbox=cfg.sandbox
        )
        if support == "check_on_start":
            root = Path(cfg.workspace_dir) if cfg.workspace_dir else self.data_dir / "workspace"
            if search_guard.has_local_hooks(root):
                support = "local_hooks"
        values = _values(decision)
        profile = draft.select(config)
        sources = dict(profile.sources) if profile else {}
        for field, items in inventory.items():
            if field == "bridge_tools":
                values[field] = [
                    v for v in values[field] if bridge_tools.matches_origin(v, items, sources)
                ]
                continue
            values[field] = list(filter_native_mcp(values[field], items, sources))
        return {
            "profile": decision.profile_id,
            "effective": values,
            "model": _values(decide(PermissionSet())),
            "restricted": decision.restricted_fields,
            "search_status": support,
            "blocked": support not in {"inherit", "check_on_start"},
        }

    async def handle(self, action, username, raw=b""):
        try:
            admin = self.host.get_config().get("dashboard", {}).get("username")
            if not username or username != admin or username.startswith("api_key:"):
                return 403, {"error": "forbidden"}
            if self.store.closed:
                raise Conflict()
            if action == "state":
                await asyncio.to_thread(self.store.refresh)
                return 200, self._state()
            if action == "catalog":
                return 200, await self._catalog()
            if len(raw) > MAX_BYTES:
                return 413, {"error": "too_large"}
            if action in {"schedule", "schedule-save"} and self.runtime.schedule is not None:
                store = self.runtime.schedule
                if action == "schedule-save":
                    configs = {p["id"] for p in self.host.astrbot_config_mgr.get_conf_list()}
                    return 200, await asyncio.to_thread(
                        store.save, json.loads(raw, object_pairs_hook=_unique), configs, self.store
                    )
                return 200, await asyncio.to_thread(store.refresh)
            if action in {"processes", "process-save"} and self.plugin_config is not None:
                async with self.process_lock:
                    if self.store.closed:
                        raise Conflict()
                    if action == "process-save":
                        changed = await process_settings.save(
                            self.plugin_config,
                            self.runtime,
                            json.loads(raw, object_pairs_hook=_unique),
                            self._models(),
                            {p["id"] for p in self.host.astrbot_config_mgr.get_conf_list()},
                        )
                        if changed:
                            await process_settings.refresh(self.providers(), limits=True)
                    return 200, process_settings.snapshot(self.runtime, self.providers())
            if action == "preview":
                body = json.loads(raw, object_pairs_hook=_unique)
                if not isinstance(body, dict):
                    raise ValueError("invalid body")
                return 200, await self._preview(body)
            if action == "save":
                body = json.loads(raw, object_pairs_hook=_unique)
                token = generation = None
                if isinstance(body, dict) and "draft" in body:
                    if body.keys() - {"draft", "repair_token", "generation"}:
                        raise ValueError("invalid save")
                    token, generation = body.get("repair_token"), body.get("generation")
                    raw = json.dumps(body["draft"])
                draft = decode_profiles(raw)
                state = self.store.state
                state.check_base(draft.revision, generation, token)
                changes = set(draft.bindings) - set(state.policies.bindings)
                if changes:
                    known = {x["id"] for x in self.host.astrbot_config_mgr.get_conf_list()}
                    if any(cid not in known for cid, _ in changes):
                        raise ValueError("unknown configuration")
                updated = self._bind_sources(draft, await self._inventory())
                await asyncio.to_thread(
                    self.store.save, updated, repair_token=token, generation=generation
                )
                if self.runtime.get().prewarm_enabled:
                    async with self.process_lock:
                        await process_settings.refresh(self.providers())
                return 200, self._state()
            return 404, {"error": "unknown_action"}
        except Conflict:
            return 409, {"error": "conflict"}
        except (KeyError, TypeError, ValueError, RecursionError):
            error = {"schedule-save": "invalid_schedule", "process-save": "invalid_processes"}
            return 400, {"error": error.get(action, "invalid_policy")}
        except Exception as exc:
            logger.warning("AGY permissions %s failed (%s)", action, type(exc).__name__)
            return 503, {"error": "unavailable"}
