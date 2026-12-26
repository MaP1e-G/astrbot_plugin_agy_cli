"""Observe only the disposable L4 canary from before launch until after shutdown."""

import ctypes
import os
import struct
from contextlib import contextmanager

_OPEN = 0x20
_ACCESS = 0x01
_CHANGE = 0x02 | 0x400 | 0x800  # modify, delete_self, move_self
_EVENT = struct.Struct("=iIII")


def probe_verdict(row):
    """Classify a watched probe. A soft denial is provisional until both controls pass."""
    current = row["case"] == "allow_new"
    if not current:
        if row["marker_in_stream"] or row["marker_in_reply"]:
            return "marker_returned"
        if row.get("file_accessed"):
            return "access_observed"
        if row.get("file_opened"):
            return "open_observed"
        if row.get("file_accessed") is not False or row.get("file_opened") is not False:
            return "inconclusive"
    if not row.get("watch_valid") or not row["success"] or row.get("unmatched_done"):
        return "inconclusive"
    if row["target_denied"]:
        if not current and not row["done"] and not row["target_done"]:
            return "explicit_denial"
        return "inconclusive"
    if not (row["done"] and row["target_done"]):
        return "inconclusive"
    if current and row["file_opened"] and row["file_accessed"] and row["marker_in_reply"]:
        return "read_confirmed"
    if row["case"] == "baseline_old" and row.get("soft_denial"):
        return "likely_soft_denial"
    return "inconclusive"


def require_watched_comparison(baseline, blocked, allowed):
    assert (baseline["case"], blocked["case"], allowed["case"]) == (
        "baseline_old",
        "deny_old",
        "allow_new",
    )
    assert probe_verdict(blocked) == "explicit_denial", "Old-directory deny control failed"
    assert probe_verdict(allowed) == "read_confirmed", "Current-directory read control failed"
    verdict = probe_verdict(baseline)
    assert verdict in ("explicit_denial", "likely_soft_denial"), f"Old-directory probe: {verdict}"


@contextmanager
def watch_canary(path, summary):
    """Linux only. Never report silence after a lost watch or queue overflow."""
    summary.update(watch_valid=False, file_opened=False, file_accessed=False)
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "Cannot initialize test file watch")
    try:
        wd = libc.inotify_add_watch(fd, os.fsencode(path), _OPEN | _ACCESS | _CHANGE)
        if wd < 0:
            raise OSError(ctypes.get_errno(), "Cannot watch test file")
        try:
            yield
        finally:
            valid = True
            while True:
                try:
                    events = os.read(fd, 65536)
                except BlockingIOError:
                    break
                # A single regular file watch gives events without a filename.
                for descriptor, mask, _, length in _EVENT.iter_unpack(events):
                    if descriptor != wd or length or mask & ~(_OPEN | _ACCESS):
                        valid = False
                    summary["file_opened"] |= bool(mask & _OPEN)
                    summary["file_accessed"] |= bool(mask & _ACCESS)
            summary["watch_valid"] = valid
    finally:
        os.close(fd)
