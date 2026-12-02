"""Check search hits against SQL before returning them.

The Qdrant payload carries ``folder_id`` and ``file_path`` copied at index
time. After a move those are stale until the ``relocate_vectors`` job
rewrites them — and that job can sit behind a long extract. Search
therefore takes both from the ``files`` row instead, and drops hits whose
row is gone, marked deleted, or now lives in a folder outside the search's
folder filter. That last check is what stops a file moved out of a shared
folder from staying findable by the old folder's audience.

Folder-card hits have no file behind them and pass through.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...db.models import File
from ..vector_store import SearchHit


def _rows(s: Session, file_ids: set[int]) -> dict[int, tuple[int, str, str]]:
    if not file_ids:
        return {}
    return {
        fid: (folder_id, rel_path, state)
        for fid, folder_id, rel_path, state in s.execute(
            select(File.id, File.folder_id, File.rel_path, File.state).where(
                File.id.in_(file_ids)
            )
        ).all()
    }


def _ok(row: tuple[int, str, str] | None, allowed: set[int] | None) -> bool:
    if row is None or row[2] == "deleted":
        return False
    return allowed is None or row[0] in allowed


def hydrate_chunk_hits(
    s: Session, hits: list[SearchHit], folder_filter: list[int] | None
) -> list[SearchHit]:
    """Drop stale chunk hits; overwrite ``folder_id`` / ``file_path`` from SQL."""
    allowed = set(folder_filter) if folder_filter is not None else None
    ids = {
        int(h.payload["file_id"])
        for h in hits
        if h.payload.get("kind") != "folder_card" and h.payload.get("file_id") is not None
    }
    rows = _rows(s, ids)
    out: list[SearchHit] = []
    for h in hits:
        p = h.payload
        if p.get("kind") == "folder_card":
            out.append(h)
            continue
        if p.get("file_id") is None:
            continue
        row = rows.get(int(p["file_id"]))
        if not _ok(row, allowed):
            continue
        p["folder_id"], p["file_path"] = row[0], row[1]
        out.append(h)
    return out


def hydrate_image_hits(
    s: Session, hits: list[SearchHit], folder_filter: list[int] | None
) -> list[SearchHit]:
    """Same for image hits.

    An image point can belong to several files (identical image bytes are
    stored once). ``file_ids`` is narrowed to the files the caller may see,
    in their original order, and ``file_path`` / ``folder_id`` follow the
    first of them; a hit with no visible file is dropped.
    """
    allowed = set(folder_filter) if folder_filter is not None else None
    ids: set[int] = set()
    for h in hits:
        ids.update(int(f) for f in (h.payload.get("file_ids") or []))
    rows = _rows(s, ids)
    out: list[SearchHit] = []
    for h in hits:
        p = h.payload
        visible = [int(f) for f in (p.get("file_ids") or []) if _ok(rows.get(int(f)), allowed)]
        if not visible:
            continue
        first = rows[visible[0]]
        p["file_ids"] = visible
        p["folder_id"], p["file_path"] = first[0], first[1]
        out.append(h)
    return out
