"""Copy files and directories into a regular folder.

The copy is an independent file: it gets its own row and is parsed and
embedded from scratch (cost equals uploading the same bytes). Directories
are copied file by file from the source's ``files`` rows — what the tree
shows — not by walking the disk, so ignored and hidden files stay behind.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select

from ...db.database import session_scope
from ...db.models import File, Folder
from ..ignore import from_settings as ignore_from_settings
from . import FileOpError, expected
from .locks import folder_locks
from .move import MAX_FILES, MAX_SOURCES
from .paths import (
    check_writable_name,
    join_rel,
    normalize_name,
    normalize_rel,
    resolve_in_folder,
    split_rel,
    under_prefix,
)
from .place import place
from .registry import register_path

logger = logging.getLogger(__name__)

POLICIES = ("fail", "skip", "rename")


@dataclass
class CopyResult:
    source: str
    status: str  # copied | skipped
    path: str
    is_dir: bool
    file_ids: list[int] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "status": self.status,
            "path": self.path,
            "is_dir": self.is_dir,
            "file_ids": self.file_ids,
            "skipped": self.skipped,
        }


def copy(
    *,
    src_folder: Folder,
    dst_folder: Folder,
    sources: list[str],
    dest_dir: str,
    new_name: str | None = None,
    on_conflict: str = "rename",
) -> list[CopyResult]:
    if on_conflict not in POLICIES:
        raise FileOpError(400, f"on_conflict must be one of {', '.join(POLICIES)}")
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
    dest_abs = resolve_in_folder(dst_root, dest_dir)
    if dest_dir and dest_abs.exists() and not dest_abs.is_dir():
        raise FileOpError(409, f"Destination {dest_dir!r} is a file, not a directory")

    # Plan: (source rel, is_dir, [(src file rel, dst-relative suffix)]).
    plans: list[tuple[str, bool, list[str]]] = []
    total = 0
    with session_scope() as s:
        for raw in sources:
            src_rel = normalize_rel(raw)
            src_abs = resolve_in_folder(src_root, src_rel)
            if not os.path.lexists(src_abs):
                raise FileOpError(404, f"Not found: {src_rel!r}")
            is_dir = src_abs.is_dir() and not src_abs.is_symlink()
            if is_dir and src_folder.id == dst_folder.id and (
                dest_dir == src_rel or dest_dir.startswith(src_rel + "/")
            ):
                raise FileOpError(400, f"Cannot copy {src_rel!r} into itself")
            if is_dir:
                rels = list(
                    s.execute(
                        select(File.rel_path)
                        .where(
                            File.folder_id == src_folder.id,
                            under_prefix(File.rel_path, src_rel),
                            File.state != "deleted",
                        )
                        .order_by(File.rel_path)
                    ).scalars()
                )
            else:
                rels = [src_rel]
            total += len(rels)
            plans.append((src_rel, is_dir, rels))
    if total > MAX_FILES:
        raise FileOpError(413, f"At most {MAX_FILES} files per copy ({total} requested)")

    results: list[CopyResult] = []
    with folder_locks(dst_folder.id):
        for src_rel, is_dir, rels in plans:
            top = join_rel(dest_dir, name or split_rel(src_rel)[1])
            check_writable_name(top, ignore)
            if is_dir:
                results.append(
                    _copy_dir(src_root, dst_root, dst_folder.id, src_rel, top, rels, on_conflict)
                )
            else:
                results.append(
                    _copy_file(src_root, dst_root, dst_folder.id, src_rel, top, on_conflict)
                )
    return results


def _copy_file(
    src_root: Path, dst_root: Path, dst_id: int, src_rel: str, dst_rel: str, policy: str
) -> CopyResult:
    final_rel, outcome, fid = _copy_one(
        src_root / src_rel, dst_root, dst_id, dst_rel, policy
    )
    if outcome == "skipped":
        return CopyResult(source=src_rel, status="skipped", path=dst_rel, is_dir=False)
    return CopyResult(
        source=src_rel,
        status="copied",
        path=final_rel,
        is_dir=False,
        file_ids=[fid] if fid is not None else [],
    )


def _copy_dir(
    src_root: Path,
    dst_root: Path,
    dst_id: int,
    src_rel: str,
    top: str,
    rels: list[str],
    policy: str,
) -> CopyResult:
    """Copy a directory. A name clash on the directory itself follows the
    policy (``rename`` picks ``name (2)``); clashes inside a fresh target
    can't happen, so files inside are placed with ``fail`` semantics."""
    top_abs = resolve_in_folder(dst_root, top)
    if os.path.lexists(top_abs):
        if policy == "fail":
            raise FileOpError(409, f"Destination exists: {top!r}")
        if policy == "skip":
            return CopyResult(source=src_rel, status="skipped", path=top, is_dir=True)
        from .paths import numbered_name

        parent, base = split_rel(top)
        for n in range(2, 10_000):
            cand = join_rel(parent, numbered_name(base, n))
            if not os.path.lexists(resolve_in_folder(dst_root, cand)):
                top, top_abs = cand, resolve_in_folder(dst_root, cand)
                break
        else:
            raise FileOpError(409, f"No free name for {base!r}")
    top_abs.mkdir(parents=True, exist_ok=False)

    res = CopyResult(source=src_rel, status="copied", path=top, is_dir=True)
    for rel in rels:
        dst_rel = top + rel[len(src_rel):]
        src_abs = src_root / rel
        if not src_abs.is_file():
            res.skipped.append(rel)
            continue
        _, outcome, fid = _copy_one(src_abs, dst_root, dst_id, dst_rel, "skip")
        if outcome == "skipped" or fid is None:
            res.skipped.append(rel)
        else:
            res.file_ids.append(fid)
    return res


def _copy_one(
    src_abs: Path, dst_root: Path, dst_id: int, dst_rel: str, policy: str
) -> tuple[str, str, int | None]:
    """Copy one file via a hidden temp file. Returns (final rel, outcome, file id)."""
    target = resolve_in_folder(dst_root, dst_rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        shutil.copy2(src_abs, tmp)
        final, outcome = place(tmp, target, policy)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    if final is None:
        return dst_rel, outcome, None
    final_rel = final.relative_to(dst_root).as_posix()
    st = final.stat()
    expected.expect(dst_id, final_rel, st.st_size, st.st_mtime_ns)
    reg = register_path(dst_id, final_rel, final)
    return final_rel, outcome, (reg.file_id if reg else None)
