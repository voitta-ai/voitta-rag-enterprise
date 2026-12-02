"""Write one file into a regular folder: temp file → place → register.

Shared by copy and the MCP ``upload_file`` tool. The temp file is hidden
(``.name.xxxx``) and lives next to the target, so the final step is an
atomic rename/link on the same filesystem; the watcher ignores hidden
names. The result is registered as a ``files`` row at once (so the caller
gets an id) and marked expected so the watcher's echo of the write is
skipped.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import expected
from .paths import resolve_in_folder
from .place import place
from .registry import register_path


@dataclass(frozen=True)
class Written:
    path: str  # final rel path (may differ from the request under "rename")
    outcome: str  # created | replaced | renamed | skipped
    file_id: int | None
    state: str | None


def write_file(
    folder_id: int,
    folder_root: Path,
    rel: str,
    fill: Callable[[BinaryIO], None],
    on_conflict: str,
) -> Written:
    """Create ``rel`` from ``fill(fh)`` (which writes the bytes) under ``on_conflict``.

    ``rel`` must already be normalised and checked (``paths.normalize_rel`` +
    ``check_writable_name``). Raises ``FileOpError`` for ``fail`` on a clash.
    """
    target = resolve_in_folder(folder_root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fill(fh)
        final, outcome = place(tmp, target, on_conflict)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    if final is None:
        return Written(path=rel, outcome=outcome, file_id=None, state=None)
    root = folder_root.resolve()
    final_rel = final.relative_to(root).as_posix()
    st = final.stat()
    expected.expect(folder_id, final_rel, st.st_size, st.st_mtime_ns)
    reg = register_path(folder_id, final_rel, final)
    return Written(
        path=final_rel,
        outcome=outcome,
        file_id=reg.file_id if reg else None,
        state=reg.state if reg else None,
    )


def copy_from(src: Path) -> Callable[[BinaryIO], None]:
    """A ``fill`` that copies ``src``'s bytes."""

    def _fill(fh: BinaryIO) -> None:
        with open(src, "rb") as s:
            shutil.copyfileobj(s, fh, 1024 * 1024)

    return _fill


def from_bytes(data: bytes) -> Callable[[BinaryIO], None]:
    """A ``fill`` that writes ``data``."""

    def _fill(fh: BinaryIO) -> None:
        fh.write(data)

    return _fill
