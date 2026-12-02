"""Move and rename files and directories without re-indexing.

The chunks, images and vectors of a file don't depend on where it lives,
only the location copies do. A move therefore:

1. validates everything up front (nothing is touched if any source fails);
2. opens a transaction and rewrites ``files.rel_path`` / ``folder_id`` and
   the ``folder_dir_meta`` keys under moved directories;
3. renames on disk, then commits — rolling the disk back if the commit
   fails, and the transaction back if a rename fails;
4. enqueues ``relocate_vectors`` to fix the Qdrant payload copies, and a
   partial reindex for files whose extension changed (the parser and
   chunker are chosen by extension).

Races with the indexer are closed by conditional SQL in the watcher and the
extract job (see ``registry.mark_deleted_if_at``): a delete aimed at a
moved file's old path waits for our commit and then matches nothing.
"""

from __future__ import annotations

import errno
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from sqlalchemy import String, delete, func, literal, or_, select, update

from ...db.database import session_scope
from ...db.models import File, Folder, FolderDirMeta, Job
from .. import events, job_queue
from ..ignore import from_settings as ignore_from_settings
from . import FileOpError, expected
from .locks import folder_locks
from .paths import (
    check_writable_name,
    join_rel,
    normalize_name,
    normalize_rel,
    numbered_name,
    resolve_in_folder,
    split_rel,
    under_prefix,
)

logger = logging.getLogger(__name__)

MAX_SOURCES = 1000
MAX_FILES = 10_000
CONFLICT_POLICIES = ("fail", "skip", "rename")
# relocate_vectors jumps the extract queue: it is a few payload writes,
# and until it runs the destination audience can miss the file in search.
RELOCATE_PRIORITY = 10


@dataclass
class _Item:
    src_rel: str
    dst_rel: str
    is_dir: bool
    src_abs: Path
    dst_abs: Path
    file_ids: list[int] = field(default_factory=list)
    status: str = "moved"  # moved | skipped | unchanged


@dataclass
class MoveResult:
    source: str
    status: str  # moved | skipped | unchanged | copied (fallback kept the original)
    path: str
    is_dir: bool
    file_ids: list[int]
    reindexed: list[int]
    via_copy: bool = False

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "status": self.status,
            "path": self.path,
            "is_dir": self.is_dir,
            "file_ids": self.file_ids,
            "reindexed": self.reindexed,
            "via_copy": self.via_copy,
        }


class _CrossDevice(Exception):
    """A rename hit EXDEV: source and destination are on different filesystems."""


def move(
    *,
    src_folder: Folder,
    dst_folder: Folder,
    sources: list[str],
    dest_dir: str,
    new_name: str | None = None,
    on_conflict: str = "fail",
) -> list[MoveResult]:
    """Move ``sources`` (paths in ``src_folder``) into ``dest_dir`` of ``dst_folder``.

    ``new_name`` renames the single source on the way (that is how a plain
    rename is expressed: same folder, same parent, new name).
    """
    if on_conflict not in CONFLICT_POLICIES:
        raise FileOpError(400, f"on_conflict must be one of {', '.join(CONFLICT_POLICIES)}")
    if not sources:
        raise FileOpError(400, "No sources given")
    if len(sources) > MAX_SOURCES:
        raise FileOpError(413, f"At most {MAX_SOURCES} sources per request")
    if new_name is not None and len(sources) != 1:
        raise FileOpError(400, "new_name needs exactly one source")

    src_root = Path(src_folder.path).resolve()
    dst_root = Path(dst_folder.path).resolve()
    dest_dir = normalize_rel(dest_dir, allow_root=True)
    name = normalize_name(new_name) if new_name is not None else None
    ignore = ignore_from_settings()

    cross_device = False
    with folder_locks(src_folder.id, dst_folder.id):
        items = _plan(
            src_folder.id, dst_folder.id, src_root, dst_root,
            sources, dest_dir, name, on_conflict, ignore,
        )
        movable = [it for it in items if it.status == "moved"]
        reindexed: set[int] = set()
        if movable:
            try:
                reindexed = _execute(src_folder.id, dst_folder.id, dst_root, dest_dir, movable)
            except _CrossDevice:
                # Rolled back on disk and in SQL. The fallback takes the
                # folder locks itself (copy, then delete), so run it after
                # releasing ours — they are not re-entrant.
                cross_device = True

    if cross_device:
        return _move_by_copy(src_folder, dst_folder, items)
    if movable:
        _after_commit(src_folder.id, dst_folder.id, movable, reindexed)

    return [
        MoveResult(
            source=it.src_rel,
            status=it.status,
            path=it.dst_rel,
            is_dir=it.is_dir,
            file_ids=it.file_ids,
            reindexed=sorted(set(it.file_ids) & reindexed),
        )
        for it in items
    ]


def _move_by_copy(src_folder: Folder, dst_folder: Folder, items: list[_Item]) -> list[MoveResult]:
    """Fallback when ``rename`` can't cross filesystems: copy, then delete.

    The copies are new files (new ids, indexed from scratch), so every
    moved file is listed in ``reindexed``. The original is deleted only when
    every file under it was copied; otherwise it is kept and the item
    reports ``copied``. Destination names were already resolved by the plan
    (including ``on_conflict``), so the copy itself must not rename again.
    """
    from .copy import copy as copy_items
    from .delete import delete_paths

    results: list[MoveResult] = []
    for it in items:
        if it.status != "moved":
            results.append(
                MoveResult(it.src_rel, it.status, it.dst_rel, it.is_dir, it.file_ids, [])
            )
            continue
        parent, base = split_rel(it.dst_rel)
        (res,) = copy_items(
            src_folder=src_folder,
            dst_folder=dst_folder,
            sources=[it.src_rel],
            dest_dir=parent,
            new_name=base,
            on_conflict="fail",
        )
        complete = res.status == "copied" and not res.skipped
        if complete:
            delete_paths(src_folder, [it.src_rel])
        results.append(
            MoveResult(
                source=it.src_rel,
                status="moved" if complete else "copied",
                path=res.path,
                is_dir=it.is_dir,
                file_ids=res.file_ids,
                reindexed=list(res.file_ids),
                via_copy=True,
            )
        )
    logger.info(
        "move: %d item(s) folder %d -> %d crossed filesystems; copied then deleted",
        len(items), src_folder.id, dst_folder.id,
    )
    return results


# --------------------------------------------------------------------------
# Planning — read-only, raises on the first problem.
# --------------------------------------------------------------------------


def _plan(
    src_id: int,
    dst_id: int,
    src_root: Path,
    dst_root: Path,
    sources: list[str],
    dest_dir: str,
    name: str | None,
    on_conflict: str,
    ignore,
) -> list[_Item]:
    same_folder = src_id == dst_id
    dest_abs = resolve_in_folder(dst_root, dest_dir)
    if dest_dir and dest_abs.exists() and not dest_abs.is_dir():
        raise FileOpError(409, f"Destination {dest_dir!r} is a file, not a directory")

    items: list[_Item] = []
    claimed: set[str] = set()  # destination paths taken within this request
    seen_sources: set[str] = set()
    for raw in sources:
        src_rel = normalize_rel(raw)
        if src_rel in seen_sources:
            raise FileOpError(400, f"Source listed twice: {src_rel!r}")
        seen_sources.add(src_rel)
        src_abs = resolve_in_folder(src_root, src_rel)
        if not os.path.lexists(src_abs):
            raise FileOpError(404, f"Not found: {src_rel!r}")
        is_dir = src_abs.is_dir() and not src_abs.is_symlink()

        if is_dir and same_folder and (dest_dir == src_rel or dest_dir.startswith(src_rel + "/")):
            raise FileOpError(400, f"Cannot move {src_rel!r} into itself")

        target_name = name or split_rel(src_rel)[1]
        dst_rel = join_rel(dest_dir, target_name)
        check_writable_name(dst_rel, ignore)
        dst_abs = resolve_in_folder(dst_root, dst_rel)

        it = _Item(src_rel=src_rel, dst_rel=dst_rel, is_dir=is_dir, src_abs=src_abs, dst_abs=dst_abs)

        if same_folder and dst_rel == src_rel:
            it.status = "unchanged"
            items.append(it)
            continue

        case_only = (
            same_folder
            and dst_rel.lower() == src_rel.lower()
            and os.path.lexists(dst_abs)
            and _samefile(src_abs, dst_abs)
        )
        if not case_only and (os.path.lexists(dst_abs) or dst_rel in claimed):
            if on_conflict == "fail":
                raise FileOpError(409, f"Destination exists: {dst_rel!r}")
            if on_conflict == "skip":
                it.status = "skipped"
                items.append(it)
                continue
            it.dst_rel = _free_name(dst_id, dst_root, dest_dir, target_name, claimed)
            it.dst_abs = resolve_in_folder(dst_root, it.dst_rel)
        claimed.add(it.dst_rel)
        items.append(it)

    movable = [it for it in items if it.status == "moved"]
    # A source inside another moved source would be moved twice.
    dir_srcs = [it.src_rel for it in movable if it.is_dir]
    for it in movable:
        for d in dir_srcs:
            if it.src_rel != d and it.src_rel.startswith(d + "/"):
                raise FileOpError(400, f"{it.src_rel!r} is inside {d!r}, which is also being moved")

    with session_scope() as s:
        total = 0
        for it in movable:
            it.file_ids = _rows_under(s, src_id, it.src_rel, it.is_dir)
            total += len(it.file_ids)
        if total > MAX_FILES:
            raise FileOpError(413, f"At most {MAX_FILES} files per move ({total} requested)")
        _check_no_running_job(s, [fid for it in movable for fid in it.file_ids])
        for it in movable:
            if not (same_folder and it.dst_rel.lower() == it.src_rel.lower()):
                _check_destination_rows(s, dst_id, it.dst_rel)
    return items


def _samefile(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _free_name(dst_id: int, dst_root: Path, dest_dir: str, name: str, claimed: set[str]) -> str:
    """First ``name (n)`` free on disk, in the DB and in this request."""
    with session_scope() as s:
        for n in range(2, 10_000):
            rel = join_rel(dest_dir, numbered_name(name, n))
            if rel in claimed or os.path.lexists(dst_root / rel):
                continue
            taken = s.execute(
                select(File.id).where(
                    File.folder_id == dst_id,
                    or_(File.rel_path == rel, under_prefix(File.rel_path, rel)),
                ).limit(1)
            ).first()
            if taken is None:
                return rel
    raise FileOpError(409, f"No free name for {name!r}")


def _rows_under(s, folder_id: int, rel: str, is_dir: bool) -> list[int]:
    cond = under_prefix(File.rel_path, rel) if is_dir else File.rel_path == rel
    return list(
        s.execute(
            select(File.id).where(File.folder_id == folder_id, cond, File.state != "deleted")
        ).scalars()
    )


def _check_no_running_job(s, file_ids: list[int]) -> None:
    """409 if any affected file is being processed right now.

    Queued jobs are fine — they look the path up by id when they start.
    A RUNNING extract may still be reading the old path (MinerU reopens
    the file), so we make the caller wait for it.
    """
    if not file_ids:
        return
    wanted = set(file_ids)
    for (payload,) in s.execute(select(Job.payload).where(Job.state == "running")).all():
        try:
            fid = json.loads(payload).get("file_id")
        except (ValueError, AttributeError):
            continue
        if fid in wanted:
            raise FileOpError(
                409, "A file being moved is being indexed right now; try again in a moment."
            )


def _check_destination_rows(s, dst_id: int, dst_rel: str) -> None:
    """The disk has nothing at ``dst_rel``; make sure no row claims it either.

    A row can linger after its file vanished: a delete job not yet run
    (state='deleted'), or a file removed while the watcher was down. Rows
    are unique per (folder, path), so the move would fail on commit. Stale
    live rows are marked deleted here so the next attempt succeeds.
    """
    rows = s.execute(
        select(File).where(
            File.folder_id == dst_id,
            or_(File.rel_path == dst_rel, under_prefix(File.rel_path, dst_rel)),
        )
    ).scalars().all()
    if not rows:
        return
    for f in rows:
        if f.state != "deleted":
            f.state = "deleted"
            job_queue.enqueue(s, "delete_file", {"file_id": f.id}, dedup_key=f"delete:{f.id}")
    s.commit()
    raise FileOpError(
        409, f"An earlier file at {dst_rel!r} is still being removed; try again in a few seconds."
    )


# --------------------------------------------------------------------------
# Execution — transaction + renames.
# --------------------------------------------------------------------------


def _execute(src_id: int, dst_id: int, dst_root: Path, dest_dir: str, items: list[_Item]) -> set[int]:
    """Apply the plan. Returns the ids of files that need a reindex."""
    reindex: set[int] = set()
    if dest_dir:
        resolve_in_folder(dst_root, dest_dir).mkdir(parents=True, exist_ok=True)

    # Tell the watcher which destination paths are ours (rename keeps size
    # and mtime, so the stat taken now matches what the event will see).
    for it in items:
        _expect_destinations(dst_id, it)

    done: list[_Item] = []
    with session_scope() as s:
        for it in items:
            _rewrite_rows(s, src_id, dst_id, it)
            if not it.is_dir and _ext(it.src_rel) != _ext(it.dst_rel):
                reindex.update(it.file_ids)
        s.flush()
        try:
            for it in items:
                _rename(it)
                done.append(it)
        except OSError as e:
            _undo(done)
            if e.errno == errno.EXDEV:
                raise _CrossDevice from e
            raise FileOpError(500, f"Rename failed: {e}") from e
        try:
            s.commit()
        except Exception:
            _undo(done)
            raise
    return reindex


def _expect_destinations(dst_id: int, it: _Item) -> None:
    if not it.is_dir:
        try:
            st = it.src_abs.stat()
        except OSError:
            return
        expected.expect(dst_id, it.dst_rel, st.st_size, st.st_mtime_ns)
        return
    for dirpath, _dirs, filenames in os.walk(it.src_abs):
        for fn in filenames:
            p = Path(dirpath) / fn
            try:
                st = p.stat()
            except OSError:
                continue
            rest = p.relative_to(it.src_abs).as_posix()
            expected.expect(dst_id, f"{it.dst_rel}/{rest}", st.st_size, st.st_mtime_ns)


def _rewrite_rows(s, src_id: int, dst_id: int, it: _Item) -> None:
    if it.is_dir:
        cut = len(it.src_rel) + 1  # SQL substr is 1-based; keeps the "/"
        new_path = literal(it.dst_rel, String) + func.substr(File.rel_path, cut)
        s.execute(
            update(File)
            .where(
                File.folder_id == src_id,
                under_prefix(File.rel_path, it.src_rel),
                File.state != "deleted",
            )
            .values(folder_id=dst_id, rel_path=new_path)
            .execution_options(synchronize_session=False)
        )
        _rekey_dir_meta(s, src_id, dst_id, it.src_rel, it.dst_rel)
    else:
        s.execute(
            update(File)
            .where(File.folder_id == src_id, File.rel_path == it.src_rel, File.state != "deleted")
            .values(folder_id=dst_id, rel_path=it.dst_rel)
            .execution_options(synchronize_session=False)
        )


def _rekey_dir_meta(s, src_id: int, dst_id: int, src_rel: str, dst_rel: str) -> None:
    """Carry subdirectory descriptions along with the directory."""
    match = or_(FolderDirMeta.subpath == src_rel, under_prefix(FolderDirMeta.subpath, src_rel))
    rows = s.execute(
        select(FolderDirMeta.subpath).where(FolderDirMeta.folder_id == src_id, match)
    ).scalars().all()
    if not rows:
        return
    new_paths = [dst_rel + sub[len(src_rel):] for sub in rows]
    # Descriptions left behind at the destination by a directory that no
    # longer exists would collide with the primary key; the moved ones win.
    s.execute(
        delete(FolderDirMeta).where(
            FolderDirMeta.folder_id == dst_id, FolderDirMeta.subpath.in_(new_paths)
        )
    )
    cut = len(src_rel) + 1
    s.execute(
        update(FolderDirMeta)
        .where(FolderDirMeta.folder_id == src_id, match)
        .values(
            folder_id=dst_id,
            subpath=literal(dst_rel, String) + func.substr(FolderDirMeta.subpath, cut),
        )
        .execution_options(synchronize_session=False)
    )


def _rename(it: _Item) -> None:
    it.dst_abs.parent.mkdir(parents=True, exist_ok=True)
    os.rename(it.src_abs, it.dst_abs)
    if not it.is_dir:
        # The sync connectors' per-file metadata sidecar travels along.
        side_src = it.src_abs.with_name(it.src_abs.name + ".voitta.meta")
        if side_src.exists():
            side_dst = it.dst_abs.with_name(it.dst_abs.name + ".voitta.meta")
            try:
                os.rename(side_src, side_dst)
            except OSError:
                logger.warning("move: could not move sidecar %s", side_src, exc_info=True)


def _undo(done: list[_Item]) -> None:
    for it in reversed(done):
        try:
            os.rename(it.dst_abs, it.src_abs)
            side_dst = it.dst_abs.with_name(it.dst_abs.name + ".voitta.meta")
            if not it.is_dir and side_dst.exists():
                os.rename(side_dst, it.src_abs.with_name(it.src_abs.name + ".voitta.meta"))
        except OSError:
            logger.exception("move: could not roll back %s -> %s", it.dst_abs, it.src_abs)


def _ext(rel: str) -> str:
    return PurePosixPath(rel).suffix.lower()


# --------------------------------------------------------------------------
# After commit — jobs, cards, events.
# --------------------------------------------------------------------------


# Moves per ``files.moved`` event; a 10,000-file directory rename is 5 events.
MOVED_EVENT_BATCH = 2000


def _publish_moves(src_id: int, dst_id: int, file_ids: list[int]) -> None:
    """Tell the SPAs where the files went.

    Within one folder: ``files.moved`` events carrying ``{file_id, rel_path}``
    pairs — one event per 2000 files instead of one ``file.upserted`` each.
    Everything else about the rows is unchanged, and every viewer of the
    folder already has them.

    Across folders a viewer of the destination may never have seen these
    files, so each gets a full ``file.upserted`` (routed by the destination
    folder), plus a ``file.deleted`` for the source folder's audience
    (dropped for anyone who can also see the destination — see
    ``events.moved_delete_visible``).
    """
    from ..indexing import file_event_payload

    with session_scope() as s:
        for start in range(0, len(file_ids), MOVED_EVENT_BATCH):
            batch = file_ids[start : start + MOVED_EVENT_BATCH]
            rows = list(s.execute(select(File).where(File.id.in_(batch))).scalars())
            if src_id == dst_id:
                events.publish(
                    "files",
                    {
                        "type": "files.moved",
                        "folder_id": dst_id,
                        "moves": [{"file_id": f.id, "rel_path": f.rel_path} for f in rows],
                    },
                )
                continue
            for f in rows:
                events.publish("files", {"type": "file.upserted", "file": file_event_payload(f)})
                events.publish(
                    "files",
                    {
                        "type": "file.deleted",
                        "file_id": f.id,
                        "folder_id": src_id,
                        "moved_to_folder_id": dst_id,
                    },
                )


def _after_commit(src_id: int, dst_id: int, items: list[_Item], reindex: set[int]) -> None:
    from ..folder_stats import mark_folder_stats_dirty
    from ..indexing.folder_cards import enqueue_rebuild

    file_ids = [fid for it in items for fid in it.file_ids]
    cross = src_id != dst_id
    with session_scope() as s:
        if file_ids:
            job_queue.enqueue(
                s,
                "relocate_vectors",
                {"file_ids": file_ids, "folder_id": dst_id},
                priority=RELOCATE_PRIORITY,
            )
        if reindex:
            job_queue.enqueue(
                s,
                "reindex_folder",
                {"folder_id": dst_id, "file_ids": sorted(reindex)},
                dedup_key=None,
            )
        enqueue_rebuild(s, dst_id)
        if cross:
            enqueue_rebuild(s, src_id)

    if cross:
        # Queued jobs for the moved files now count toward the destination.
        from .. import folder_active

        folder_active.resync()

    _publish_moves(src_id, dst_id, file_ids)
    mark_folder_stats_dirty(dst_id)
    if cross:
        mark_folder_stats_dirty(src_id)
    logger.info(
        "move: %d item(s), %d file(s) folder %d -> %d, %d to reindex",
        len(items), len(file_ids), src_id, dst_id, len(reindex),
    )
