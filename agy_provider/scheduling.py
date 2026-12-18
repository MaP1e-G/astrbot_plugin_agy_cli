"""Fixed-delay scheduling for native AstrBot chat turns."""

import hashlib
import json
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from astrbot.api import logger

from .permission_store import Conflict
from .permissions import _unique
from .security import atomic_write_bytes

_WRITE_LOCK = threading.Lock()


@dataclass(frozen=True)
class Delay:
    enabled: bool = False
    wait_ms: int = 3000
    max_wait_ms: int = 10000

    @classmethod
    def parse(cls, data):
        if not isinstance(data, dict) or data.keys() != {"enabled", "wait_ms", "max_wait_ms"}:
            raise ValueError
        rule = cls(**data)
        if type(rule.enabled) is not bool:
            raise ValueError
        for value in (rule.wait_ms, rule.max_wait_ms):
            if type(value) is not int or value % 100:
                raise ValueError
        if not 100 <= rule.wait_ms <= 30000 or not rule.wait_ms <= rule.max_wait_ms <= 60000:
            raise ValueError
        return rule


@dataclass(frozen=True)
class Schedule:
    revision: int = 0
    default: Delay = Delay()
    overrides: dict[str, Delay] = field(default_factory=dict)

    @classmethod
    def parse(cls, data):
        if not isinstance(data, dict) or data.keys() != {"revision", "default", "overrides"}:
            raise ValueError
        rev, entries = data["revision"], data["overrides"]
        if type(rev) is not int or rev < 0 or not isinstance(entries, dict):
            raise ValueError
        if any(not key or not key.isprintable() or key != key.strip() for key in entries):
            raise ValueError
        return cls(
            rev, Delay.parse(data["default"]), {k: Delay.parse(v) for k, v in entries.items()}
        )


class ScheduleStore:
    def __init__(self, folder: Path):
        self.path = folder / "scheduling.json"
        self.state = Schedule()
        try:
            self.refresh()
        except OSError:
            logger.warning("AGY CLI 会话调度配置读取失败，暂时关闭防抖，请检查 scheduling.json")

    def _load(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return Schedule(), "new", None
        generation = hashlib.sha256(raw).hexdigest()
        try:
            return Schedule.parse(json.loads(raw, object_pairs_hook=_unique)), generation, None
        except (ValueError, RecursionError):
            return Schedule(), generation, raw

    def refresh(self):
        with _WRITE_LOCK:
            state, generation, damaged = self._load()
            if damaged is not None:
                logger.warning("AGY CLI 会话调度配置损坏，已关闭防抖，可在会话调度页备份并修复")
            self.state = state
            return {**asdict(state), "generation": generation, "damaged": damaged is not None}

    def save(self, body, configs, owner):
        if not isinstance(body, dict):
            raise ValueError
        data = body.copy()
        generation = data.pop("generation", None)
        data.pop("damaged", None)
        repair = data.pop("confirm_repair", False)
        proposed = Schedule.parse(data)
        with _WRITE_LOCK:
            old, current, damaged = self._load()
            if owner.closed or generation != current or proposed.revision != old.revision:
                raise Conflict()
            if repair is not (damaged is not None):
                raise Conflict()
            for key, entry in proposed.overrides.items():
                if key not in configs and old.overrides.get(key) != entry:
                    raise ValueError
            if damaged is not None:
                backup = self.path.with_name(f"scheduling.{uuid.uuid4().hex}.bak")
                atomic_write_bytes(backup, damaged)
                if self._load()[1] != current:
                    raise Conflict()
            if proposed != old or damaged is not None:
                old = Schedule(old.revision + 1, proposed.default, proposed.overrides)
                payload = json.dumps(asdict(old), ensure_ascii=False).encode()
                atomic_write_bytes(self.path, payload)
                current = hashlib.sha256(payload).hexdigest()
            self.state = old
            return {**asdict(old), "generation": current, "damaged": False}


@dataclass
class TurnWindow:
    """Only the first request and new steering sequences may add a delay."""

    last_seq: int = -1
    deadline: float | None = None

    def delay(self, seq: int, rule: Delay, now: float) -> float:
        if seq <= self.last_seq:
            return 0
        self.last_seq = seq
        if not rule.enabled:
            return 0
        if self.deadline is None:
            self.deadline = now + rule.max_wait_ms / 1000
        return max(0, min(rule.wait_ms / 1000, self.deadline - now))
