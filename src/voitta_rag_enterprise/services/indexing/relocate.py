"""The ``relocate_vectors`` job: bring Qdrant payloads in line after a move.

A move rewrites ``files.rel_path`` / ``folder_id`` in SQL and renames on
disk; the vectors themselves are unchanged, only their payload copies of
the location are stale. This job re-reads each file's CURRENT row and
rewrites ``folder_id``, ``file_path`` and ``allowed_users`` on its points,
so re-running it (or running it after a second move) is harmless.

Search does not wait for this job — it hydrates locations from SQL (see
retrieval/hydrate.py). Until it runs, the main effect is recall: the
destination folder's audience can miss the moved file, because Qdrant's
prefilter still uses the old ``folder_id`` / ``allowed_users``.
"""

from __future__ import annotations

import asyncio
import logging

from ...db.database import session_scope
from ...db.models import File
from ..acl import folder_user_ids

logger = logging.getLogger(__name__)


async def run_relocate_vectors(payload: dict) -> dict:
    file_ids = [int(f) for f in payload.get("file_ids") or []]
    return await asyncio.to_thread(_relocate_sync, file_ids)


def _relocate_sync(file_ids: list[int]) -> dict:
    from .. import vector_store

    # One SQL read for every row; folder ACLs cached per folder.
    with session_scope() as s:
        rows = {
            f.id: (f.folder_id, f.rel_path)
            for f in s.query(File).filter(File.id.in_(file_ids), File.state != "deleted")
        }
        acl = {fid: folder_user_ids(s, fid) for fid in {r[0] for r in rows.values()}}

    done = 0
    for file_id, (folder_id, rel_path) in rows.items():
        vector_store.relocate_file_points(
            file_id, folder_id=folder_id, file_path=rel_path, allowed_users=acl[folder_id]
        )
        done += 1
    logger.info("relocate_vectors: %d of %d file(s) updated", done, len(file_ids))
    return {"files": done}
