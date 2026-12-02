"""Paths our own operations just produced, so the watcher can skip them.

A move, upload or copy registers the destination's ``files`` row itself.
The watcher then sees a create event for the same path a moment later
(macOS delivers FSEvents with a delay of up to a few seconds). Without this
registry it would re-run the upsert and enqueue an extract — harmless for
an upload (the extract short-circuits on an unchanged hash) but for a
moved 300 MB PDF it means re-reading and hashing the whole file.

An entry only matches when size and mtime are unchanged, and expires after
``TTL_S``, so a real edit right after a move is still picked up.
"""

from __future__ import annotations

import threading
import time
from os import stat_result

TTL_S = 30.0

_lock = threading.Lock()
# (folder_id, rel_path) -> (size, mtime_ns, expires_at)
_entries: dict[tuple[int, str], tuple[int, int, float]] = {}


def expect(folder_id: int, rel: str, size: int, mtime_ns: int) -> None:
    now = time.monotonic()
    with _lock:
        _prune(now)
        _entries[(folder_id, rel)] = (size, mtime_ns, now + TTL_S)


def is_expected(folder_id: int, rel: str, st: stat_result) -> bool:
    """True when ``rel`` is a path we produced and it is unchanged since.

    The entry is kept until it expires: one rename can produce several
    events (created + modified, or moved-to) and each should be skipped.
    """
    now = time.monotonic()
    with _lock:
        entry = _entries.get((folder_id, rel))
        if entry is None:
            return False
        size, mtime_ns, expires_at = entry
        if expires_at < now:
            _entries.pop((folder_id, rel), None)
            return False
        return size == st.st_size and mtime_ns == st.st_mtime_ns


def forget(folder_id: int, rel: str) -> None:
    with _lock:
        _entries.pop((folder_id, rel), None)


def clear() -> None:
    """Test helper."""
    with _lock:
        _entries.clear()


def _prune(now: float) -> None:
    if len(_entries) < 1024:
        return
    for key in [k for k, (_, _, exp) in _entries.items() if exp < now]:
        _entries.pop(key, None)
