"""Dashboard process controls, persisted in the regular AstrBot plugin config."""

import asyncio
import hashlib
import json
from dataclasses import replace

from astrbot.api import logger

from .permission_store import Conflict

SECTION = "pool_and_reliability"
NUMBERS = {
    "max_warm_processes": 1,
    "idle_ttl_seconds": 0,
    "prewarm_capacity": 1,
    "prewarm_idle_ttl_seconds": 0,
}
LISTS = ("prewarm_startup", "prewarm_excluded")


def settings(cfg):
    return {
        **{k: getattr(cfg, k) for k in NUMBERS},
        **{k: list(getattr(cfg, k)) for k in LISTS},
        "prewarm_enabled": cfg.prewarm_enabled,
    }


def revision(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def snapshot(runtime, providers):
    values = settings(runtime.get())
    totals = dict(warm=0, ready=0, starting=0)
    for provider in providers:
        pool = getattr(provider, "pool", None)
        if pool is not None:
            status = pool.get_status()
            totals["warm"] += status["warm_count"]
            for key in ("ready", "starting"):
                totals[key] += status["standby"][key]
    return {"settings": values, "revision": revision(values), "counts": totals}


def validate(values, current, models, configs):
    if not isinstance(values, dict) or values.keys() != current.keys():
        raise ValueError
    for key, minimum in NUMBERS.items():
        if type(values[key]) is not int or not minimum <= values[key] <= 2**31 - 1:
            raise ValueError
    if type(values["prewarm_enabled"]) is not bool:
        raise ValueError
    for key in LISTS:
        items = values[key]
        if (
            not isinstance(items, list)
            or not all(isinstance(s, str) and s and s == s.strip() for s in items)
            or len(set(items)) != len(items)
        ):
            raise ValueError
    excluded = set(values["prewarm_excluded"])
    if excluded.difference(current["prewarm_excluded"], models):
        raise ValueError
    rows = values["prewarm_startup"]
    if values["prewarm_enabled"] and len(rows) > values["prewarm_capacity"]:
        raise ValueError
    for row in rows:
        kind, cid, pid = row.split("|", 2)
        if kind not in {"group", "private"} or pid in excluded:
            raise ValueError
        if row not in current["prewarm_startup"] and (
            pid not in models or (cid and cid not in configs)
        ):
            raise ValueError


async def save(config, runtime, body, models, configs):
    old = runtime.get()
    current = settings(old)
    if not isinstance(body, dict) or body.keys() != {"revision", "settings"}:
        raise ValueError
    if body["revision"] != revision(current):
        raise Conflict()
    values = body["settings"]
    validate(values, current, models, configs)
    if current == values:
        return False
    original = config.get(SECTION, {})
    merged = {**original, **values}
    try:
        if hasattr(config, "save_config_async"):
            await config.save_config_async({SECTION: merged})
        else:
            await asyncio.to_thread(config.save_config, {SECTION: merged})
    except Exception:
        if config.get(SECTION) == merged:
            config[SECTION] = original
        raise
    runtime.update(replace(old, **{**values, **{k: tuple(values[k]) for k in LISTS}}))
    return True


async def refresh(providers, *, limits=False):
    async def apply(provider):
        pool = getattr(provider, "pool", None)
        if pool is None:
            return
        try:
            await pool.clear_standby()
            if limits:
                await pool.apply_warm_limits()
            pool.schedule_startup(provider.provider_config)
        except Exception as exc:
            logger.warning("AGY 进程配置已保存，刷新预热失败 (%s)", type(exc).__name__)

    await asyncio.gather(*(apply(p) for p in providers))
