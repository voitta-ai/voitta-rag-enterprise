"""Filtered, paginated file listing and lookup by path."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...db.models import File
from . import FileOpError
from .paths import nfc_nfd_variants, normalize_rel, under_prefix

MAX_LIMIT = 5000
FILE_STATES = ("pending", "extracted", "embedding", "indexed", "error", "unsupported", "deleted")


def lookup(db: Session, folder_id: int, path: str) -> File | None:
    """The row at ``path`` (NFC or NFD spelling — macOS stores NFD names)."""
    rel = normalize_rel(path)
    return db.execute(
        select(File).where(
            File.folder_id == folder_id,
            File.rel_path.in_(nfc_nfd_variants(rel)),
            File.state != "deleted",
        ).limit(1)
    ).scalar_one_or_none()


def list_files(
    db: Session,
    folder_id: int,
    *,
    dir: str | None = None,
    recursive: bool = True,
    states: list[str] | None = None,
    limit: int | None = None,
    after: str | None = None,
) -> tuple[list[File], int]:
    """Rows ordered by ``rel_path``, plus the total matching count.

    ``dir`` restricts to that directory (all descendants, or only direct
    children when ``recursive`` is false). ``after`` is a keyset cursor: the
    ``rel_path`` of the last row of the previous page.
    """
    conds = [File.folder_id == folder_id, ~File.rel_path.like("%.voitta.meta")]
    if dir is not None:
        rel = normalize_rel(dir, allow_root=True)
        if rel:
            conds.append(under_prefix(File.rel_path, rel))
        if not recursive:
            depth = rel.count("/") + 1 if rel else 0
            # Direct children have exactly ``depth`` slashes.
            slashes = func.length(File.rel_path) - func.length(func.replace(File.rel_path, "/", ""))
            conds.append(slashes == depth)
    if states:
        bad = [s for s in states if s not in FILE_STATES]
        if bad:
            raise FileOpError(400, f"Unknown state(s): {', '.join(bad)}")
        conds.append(File.state.in_(states))
    total = db.execute(select(func.count()).select_from(File).where(*conds)).scalar_one()
    q = select(File).where(*conds)
    if after is not None:
        q = q.where(File.rel_path > after)
    q = q.order_by(File.rel_path)
    if limit is not None:
        if not 1 <= limit <= MAX_LIMIT:
            raise FileOpError(400, f"limit must be between 1 and {MAX_LIMIT}")
        q = q.limit(limit)
    return list(db.execute(q).scalars()), total


__all__ = ["FILE_STATES", "list_files", "lookup"]
