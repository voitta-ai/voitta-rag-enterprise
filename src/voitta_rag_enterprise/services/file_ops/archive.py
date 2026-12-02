"""Stream a directory as a zip.

Entries come from the folder's live ``files`` rows (what the tree shows),
each checked on disk at write time. The zip is written by a worker thread
into a bounded queue that the response iterates, so memory stays flat and
a slow client applies back-pressure instead of buffering the archive.
"""

from __future__ import annotations

import logging
import queue
import threading
import zipfile
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import func, select

from ...config import get_settings
from ...db.database import session_scope
from ...db.models import File, Folder
from . import FileOpError
from .paths import normalize_rel, resolve_in_folder, under_prefix

logger = logging.getLogger(__name__)

MAX_CONCURRENT = 2
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
_CHUNK = 1024 * 1024
_STALL_S = 120.0
_DONE = object()


class _QueueWriter:
    """File-like sink that hands bytes to the response iterator."""

    def __init__(self, q: queue.Queue, cancelled: threading.Event) -> None:
        self._q = q
        self._cancelled = cancelled
        self._pos = 0

    def write(self, b: bytes) -> int:
        if self._cancelled.is_set():
            raise OSError("client went away")
        if b:
            try:
                # Bounded wait: if the response iterator never starts (client
                # gone before the first byte) nothing drains the queue, and
                # the producer must not hold its slot forever.
                self._q.put(bytes(b), timeout=_STALL_S)
            except queue.Full as e:
                raise OSError("archive consumer stalled") from e
            self._pos += len(b)
        return len(b)

    def tell(self) -> int:
        return self._pos

    def flush(self) -> None:
        pass


def plan_archive(folder: Folder, rel_dir: str | None) -> tuple[str, list[tuple[str, str]]]:
    """Validate and list entries: ``(archive name, [(rel_path, arcname)])``.

    Raises 404 for a missing directory and 413 when the total size exceeds
    ``VOITTA_ARCHIVE_MAX_BYTES``.
    """
    root = Path(folder.path).resolve()
    rel = normalize_rel(rel_dir, allow_root=True)
    abs_dir = resolve_in_folder(root, rel)
    if not abs_dir.is_dir():
        raise FileOpError(404, f"Directory not found: {rel!r}")
    cap = get_settings().archive_max_bytes
    with session_scope() as s:
        cond = (File.folder_id == folder.id, under_prefix(File.rel_path, rel), File.state != "deleted")
        total = s.execute(select(func.coalesce(func.sum(File.size_bytes), 0)).where(*cond)).scalar_one()
        if cap > 0 and total > cap:
            raise FileOpError(
                413, f"Directory is {total} bytes; the archive limit is {cap} (VOITTA_ARCHIVE_MAX_BYTES)"
            )
        rels = list(s.execute(select(File.rel_path).where(*cond).order_by(File.rel_path)).scalars())
    base = rel.rsplit("/", 1)[-1] if rel else (Path(folder.path).name or "folder")
    strip = len(rel) + 1 if rel else 0
    entries = [(r, f"{base}/{r[strip:]}") for r in rels]
    return f"{base}.zip", entries


def stream_archive(folder: Folder, entries: list[tuple[str, str]]) -> Iterator[bytes]:
    """Yield the zip bytes. Raises 429 when too many archives are running."""
    if not _slots.acquire(blocking=False):
        raise FileOpError(429, "Too many archive downloads in progress; try again shortly")
    root = Path(folder.path).resolve()
    q: queue.Queue = queue.Queue(maxsize=8)
    cancelled = threading.Event()

    def _produce() -> None:
        try:
            with zipfile.ZipFile(
                _QueueWriter(q, cancelled), "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
            ) as zf:
                for rel, arc in entries:
                    if cancelled.is_set():
                        return
                    p = root / rel
                    if not p.is_file():
                        continue
                    try:
                        with open(p, "rb") as src, zf.open(arc, "w", force_zip64=True) as dst:
                            while chunk := src.read(_CHUNK):
                                dst.write(chunk)
                    except OSError:
                        logger.warning("archive: skipped unreadable %s", p, exc_info=True)
        except OSError:
            pass  # client went away
        except Exception:
            logger.exception("archive: failed for folder %d", folder.id)
        finally:
            q.put(_DONE)
            _slots.release()

    threading.Thread(target=_produce, name="zip-archive", daemon=True).start()

    def _iter() -> Iterator[bytes]:
        try:
            while True:
                item = q.get()
                if item is _DONE:
                    return
                yield item
        finally:
            cancelled.set()
            # Unblock a producer stuck on a full queue.
            while not q.empty():
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    return _iter()
