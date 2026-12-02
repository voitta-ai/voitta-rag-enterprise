"""Turn a path on disk into a ``files`` row plus an extract job.

This is the body the watcher used to own. Upload and copy call it too, so
they can answer with a ``file_id`` instead of leaving the caller to poll
until the watcher catches up — and so uploads still register when the
watcher is down (degraded mode used to leave them invisible until the next
restart's scan).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select, update

from ...config import get_settings
from ...db.database import session_scope
from ...db.models import File

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Registered:
    file_id: int
    is_new_row: bool
    state: str


def register_path(
    folder_id: int,
    rel: str,
    abs_path: Path,
    *,
    max_file_bytes: int | None = None,
    rebuild_cards: bool = True,
) -> Registered | None:
    """Upsert the row for ``rel`` and enqueue its extract.

    Returns ``None`` when there is nothing to register: the path is gone, is
    not a regular file, or exceeds ``max_file_bytes`` (default: the
    ``VOITTA_MAX_FILE_BYTES`` setting). A row in ``state='deleted'`` is
    revived as ``pending`` — the file came back before its delete job ran.

    Publishes ``file.upserted`` after commit so the SPA shows the row at
    once, in ``pending``.
    """
    from .. import job_queue

    try:
        st = abs_path.stat()
    except OSError:
        return None
    if not abs_path.is_file():
        return None
    limit = get_settings().max_file_bytes if max_file_bytes is None else max_file_bytes
    if st.st_size > limit:
        logger.info(
            "register: skipping %s in folder %d — %d bytes exceeds max_file_bytes",
            rel,
            folder_id,
            st.st_size,
        )
        return None

    with session_scope() as s:
        file = s.execute(
            select(File).where(File.folder_id == folder_id, File.rel_path == rel)
        ).scalar_one_or_none()
        now = int(time.time())
        is_new_row = file is None or file.state == "deleted"
        if file is None:
            file = File(
                folder_id=folder_id,
                rel_path=rel,
                size_bytes=st.st_size,
                mtime_ns=st.st_mtime_ns,
                last_seen_at=now,
                state="pending",
            )
            s.add(file)
            s.flush()
        else:
            file.size_bytes = st.st_size
            file.mtime_ns = st.st_mtime_ns
            file.last_seen_at = now
            if file.state == "deleted":
                file.state = "pending"
        file_id = file.id
        state = file.state
        job_queue.enqueue(s, "extract", {"file_id": file.id}, dedup_key=f"extract:{file.id}")
        # A NEW file inside a subdirectory may have brought that subdirectory
        # into existence — refresh the folder's search cards so its name is
        # findable. Deduped per folder; a no-op diff when nothing changed.
        if rebuild_cards and is_new_row and "/" in rel:
            from ..indexing.folder_cards import enqueue_rebuild

            enqueue_rebuild(s, folder_id)

    logger.debug(
        "register: %s %s in folder %d (file_id=%s)",
        "registered" if is_new_row else "updated",
        rel,
        folder_id,
        file_id,
    )
    from ..indexing import publish_file_upserted

    publish_file_upserted(file_id)
    return Registered(file_id=file_id, is_new_row=is_new_row, state=state)


def mark_deleted_if_at(session, *, folder_id: int, rel: str) -> int | None:
    """Mark the row at ``(folder_id, rel)`` deleted — only if it is still there.

    One conditional UPDATE, so it can't race a move: if a move changed the
    row's path, SQLite makes this statement wait for the move's commit and
    it then matches nothing. Returns the file id it marked, or ``None``.
    """
    return session.execute(
        update(File)
        .where(
            File.folder_id == folder_id,
            File.rel_path == rel,
            File.state != "deleted",
        )
        .values(state="deleted")
        .returning(File.id)
        .execution_options(synchronize_session=False)
    ).scalar_one_or_none()


def mark_deleted_if_id_at(session, *, file_id: int, rel: str) -> bool:
    """Like :func:`mark_deleted_if_at`, keyed by id (the extract path)."""
    return (
        session.execute(
            update(File)
            .where(File.id == file_id, File.rel_path == rel, File.state != "deleted")
            .values(state="deleted")
            .returning(File.id)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()
        is not None
    )
