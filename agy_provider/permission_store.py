"""Single-writer policy snapshots. The external marker is the only commit point."""

import hashlib
import json
import secrets
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from .permissions import PermissionSet, _unique, decode_profiles
from .security import atomic_write_bytes

_WRITE_LOCK = threading.RLock()


class Conflict(RuntimeError):
    """The editor or the owning plugin instance is stale."""


@dataclass(frozen=True, slots=True)
class State:
    policies: PermissionSet
    status: str
    generation: str | None = None
    repair_token: str | None = None

    def check_base(self, revision: int, generation: str | None, repair_token: str | None) -> None:
        if (revision, generation, repair_token) != (
            self.policies.revision,
            self.generation,
            self.repair_token,
        ):
            raise Conflict()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write_verified(path: Path, data: bytes) -> None:
    atomic_write_bytes(path, data)
    if _read(path) != data:
        raise OSError("Permission document failed read-back verification")


class PermissionStore:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "permissions" / "profiles.json"
        self.marker = data_dir / "permissions.commit"
        self.closed = False
        self._commit = None
        with _WRITE_LOCK:
            self.state = self._load()
            self._verified = (
                (self.state.policies.revision, self._commit)
                if self.state.status in {"ok", "backup"}
                else None
            )

    def backup(self, revision: int) -> Path:
        return self.path.with_name(f"profiles.{revision % 2}.bak")

    def refresh(self) -> State:
        """Recheck disk on dashboard reads and writes, never on the chat hot path."""
        with _WRITE_LOCK:
            if self.closed:
                raise Conflict()
            previous, marker = self.state, self._commit
            loaded = self._load()
            revision = previous.policies.revision
            # A live instance knows if it already had policies. Losing the entire
            # directory or restoring an older commit must not re-enable inheritance.
            if (
                loaded.status == "blocked"
                or loaded.policies.revision < revision
                or (loaded.status == "new" and previous.status == "blocked")
                or (
                    self._verified is not None
                    and loaded.policies.revision == self._verified[0]
                    and self._commit != self._verified[1]
                )
            ):
                token = previous.repair_token if self._commit == marker else None
                loaded = State(
                    PermissionSet(revision=max(revision, loaded.policies.revision)),
                    "blocked",
                    repair_token=token or secrets.token_hex(16),
                )
            else:
                if loaded.status in {"ok", "backup"}:
                    self._verified = (loaded.policies.revision, self._commit)
                if (
                    previous.status == "write_error"
                    and marker == self._commit
                    and loaded.status == "ok"
                ):
                    loaded = previous
            self.state = loaded
            return loaded

    def _load(self) -> State:
        revision = 0
        try:
            self._commit = _read(self.marker)
            if self._commit is None:
                if not self.path.parent.exists():
                    return State(PermissionSet(), "new")
                raise ValueError("incomplete first commit")
            meta = json.loads(self._commit, object_pairs_hook=_unique)
            if (
                not isinstance(meta, dict)
                or type(meta.get("revision")) is not int
                or meta["revision"] < 1
            ):
                raise ValueError("invalid marker")
            revision = meta["revision"]
            generation = meta.get("generation")
            if generation is not None and (not isinstance(generation, str) or not generation):
                raise ValueError("invalid generation")
            for path, status in ((self.path, "ok"), (self.backup(revision), "backup")):
                try:
                    data = _read(path)
                    if data and _digest(data) == meta.get("sha256"):
                        policies = decode_profiles(data)
                        if policies.revision == revision:
                            return State(policies, status, generation)
                except (ValueError, OSError, RecursionError):
                    continue
        except (ValueError, OSError, RecursionError):
            pass
        return State(
            PermissionSet(revision=revision), "blocked", repair_token=secrets.token_hex(16)
        )

    def save(
        self,
        draft: PermissionSet,
        *,
        repair_token: str | None = None,
        generation: str | None = None,
    ) -> PermissionSet:
        """Run in a worker thread. Readers never wait for disk and see one immutable generation."""
        with _WRITE_LOCK:
            marker = self._commit
            self.refresh()
            if marker != self._commit:
                raise Conflict()
            current = self.state.policies
            self.state.check_base(draft.revision, generation, repair_token)
            if self.closed or _read(self.marker) != self._commit:
                raise Conflict()
            if self.state.status == "new" and self.path.parent.exists():
                raise Conflict()
            new = replace(draft, revision=current.revision + 1)
            data = json.dumps(new.to_dict(), ensure_ascii=False, indent=2).encode()
            new = decode_profiles(data)
            if self.state.status in {"ok", "write_error"}:
                old = _read(self.path)
                if not old or _digest(old) != json.loads(self._commit)["sha256"]:
                    raise Conflict()
                if _read(self.backup(current.revision)) != old:
                    _write_verified(self.backup(current.revision), old)
            if self.state.status in {"backup", "blocked"}:
                damaged = _read(self.path)
                if damaged is not None:
                    atomic_write_bytes(self.path.with_suffix(".damaged"), damaged)
            # A damaged marker may reset revision to zero. Never reuse pre-repair editor bases.
            if repair_token is not None:
                generation = secrets.token_hex(16)
            meta = {"revision": new.revision, "sha256": _digest(data)}
            if generation:
                meta["generation"] = generation
            marker = json.dumps(meta).encode()
            try:
                _write_verified(self.backup(new.revision), data)
                _write_verified(self.path, data)
                atomic_write_bytes(self.marker, marker)
            except OSError:
                # A failed marker write can leave the new main file uncommitted.
                # Keep the old in-memory generation usable and allow a repair on retry.
                if self.state.status != "blocked":
                    self.state = State(current, "write_error", self.state.generation)
                raise
            self._commit = marker
            self._verified = (new.revision, marker)
            self.state = State(new, "ok", generation)
            return new

    def close(self) -> None:
        with _WRITE_LOCK:
            self.closed = True
