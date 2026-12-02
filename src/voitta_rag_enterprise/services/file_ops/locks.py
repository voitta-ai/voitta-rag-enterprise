"""Per-folder lock for structural operations.

Move, copy, bulk delete and the folder-level delete / rename / reindex
routes take this lock, so two of them can't interleave on the same tree
(e.g. a move reading a directory while a delete removes it). A move across
folders takes both locks in folder-id order, which rules out deadlock.

The locks are in-process. The supported deployment is a single uvicorn
process (embedded Qdrant and SQLite can't be shared across processes), so
that is enough; the conditional SQL updates in the watcher and extract
paths are what keep correctness if anything slips past.

Uploads deliberately don't take it: they stream on the event loop, where
blocking on a threading lock would stall every other request. Their
no-clobber finish (``os.link``) is atomic on its own.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from . import FileOpError

# How long a request waits for a busy folder before answering 409.
WAIT_S = 30.0

_guard = threading.Lock()
_locks: dict[int, threading.Lock] = {}


def _lock_for(folder_id: int) -> threading.Lock:
    with _guard:
        lock = _locks.get(folder_id)
        if lock is None:
            lock = _locks[folder_id] = threading.Lock()
        return lock


@contextmanager
def folder_locks(*folder_ids: int, wait_s: float | None = None) -> Iterator[None]:
    """Hold the locks for ``folder_ids`` (deduplicated, lowest id first).

    ``wait_s`` defaults to the module's ``WAIT_S``, read at call time.
    """
    timeout = WAIT_S if wait_s is None else wait_s
    held: list[threading.Lock] = []
    try:
        for fid in sorted(set(folder_ids)):
            lock = _lock_for(fid)
            if not lock.acquire(timeout=timeout):
                raise FileOpError(
                    409,
                    "Another file operation is running in this folder; "
                    "try again in a moment.",
                )
            held.append(lock)
        yield
    finally:
        for lock in reversed(held):
            lock.release()
