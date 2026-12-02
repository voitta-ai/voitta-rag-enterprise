"""Delete files and directories from a regular folder.

Disk first, then the rows: each affected row is marked ``deleted`` and a
``delete_file`` job wipes its chunks, images and vectors. Marking the row
right away (the single-file route used to leave it live until the job ran)
means search hydration drops it immediately.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import or_, select

from ...db.database import session_scope
from ...db.models import File, Folder, FolderDirMeta
from .. import job_queue
from . import FileOpError
from .locks import folder_locks
from .move import MAX_SOURCES
from .paths import normalize_rel, resolve_in_folder, under_prefix

logger = logging.getLogger(__name__)


@dataclass
class DeleteResult:
    path: str
    status: str  # deleted | not_found
    file_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"path": self.path, "status": self.status, "file_ids": self.file_ids}


def delete_paths(folder: Folder, paths: list[str]) -> list[DeleteResult]:
    """Delete each path (file or directory). Missing paths are reported,
    not fatal — a retry after a partial failure should converge."""
    if not paths:
        raise FileOpError(400, "No paths given")
    if len(paths) > MAX_SOURCES:
        raise FileOpError(413, f"At most {MAX_SOURCES} paths per request")
    root = Path(folder.path).resolve()
    rels = [normalize_rel(p) for p in paths]
    targets = [(rel, resolve_in_folder(root, rel)) for rel in rels]

    results: list[DeleteResult] = []
    with folder_locks(folder.id):
        for rel, abs_path in targets:
            results.append(_delete_one(folder.id, rel, abs_path))
        with session_scope() as s:
            from ..indexing.folder_cards import enqueue_rebuild

            enqueue_rebuild(s, folder.id)
    return results


def delete_file_row(folder: Folder, file: File) -> DeleteResult:
    """The single-file route: delete by id (the path comes from the row)."""
    root = Path(folder.path).resolve()
    with folder_locks(folder.id):
        res = _delete_one(folder.id, file.rel_path, resolve_in_folder(root, file.rel_path))
        with session_scope() as s:
            from ..indexing.folder_cards import enqueue_rebuild

            enqueue_rebuild(s, folder.id)
    return res


def _delete_one(folder_id: int, rel: str, abs_path: Path) -> DeleteResult:
    is_dir = abs_path.is_dir() and not abs_path.is_symlink()
    existed = os.path.lexists(abs_path)
    if is_dir:
        shutil.rmtree(abs_path, ignore_errors=True)
    elif existed:
        with contextlib.suppress(OSError):
            abs_path.unlink()
        with contextlib.suppress(OSError):
            abs_path.with_name(abs_path.name + ".voitta.meta").unlink(missing_ok=True)

    with session_scope() as s:
        cond = or_(File.rel_path == rel, under_prefix(File.rel_path, rel))
        rows = s.execute(
            select(File).where(File.folder_id == folder_id, cond, File.state != "deleted")
        ).scalars().all()
        ids: list[int] = []
        for f in rows:
            f.state = "deleted"
            job_queue.enqueue(s, "delete_file", {"file_id": f.id}, dedup_key=f"delete:{f.id}")
            ids.append(f.id)
        if is_dir:
            # Descriptions of the removed subtree would otherwise reappear
            # if a directory with the same name is created later.
            for meta in s.execute(
                select(FolderDirMeta).where(
                    FolderDirMeta.folder_id == folder_id,
                    or_(FolderDirMeta.subpath == rel, under_prefix(FolderDirMeta.subpath, rel)),
                )
            ).scalars():
                s.delete(meta)
    if not existed and not ids:
        return DeleteResult(path=rel, status="not_found")
    logger.info("delete: %s in folder %d (%d file row(s))", rel, folder_id, len(ids))
    return DeleteResult(path=rel, status="deleted", file_ids=ids)
