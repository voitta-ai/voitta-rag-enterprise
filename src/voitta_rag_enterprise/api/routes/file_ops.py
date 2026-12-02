"""File management inside folders: move, copy, bulk delete, lookup, archive.

Thin HTTP layer over ``services/file_ops``. Upload, mkdir, the file
listing and the single-file / subdirectory deletes live in ``folders.py``
(they predate this module) and share the same services.

Access rules (same as the rest of the folder API):

* reads (lookup, archive, copy source) — anyone who can see the folder;
* writes — the owner, or an admin the folder is shared with, and only in
  regular folders (synced and in-place folders answer 409);
* invisible folders answer 404, never 403.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ...db.models import Folder, FolderSyncSource
from ...services.acl import CurrentUser, user_can_see_folder
from ...services.file_ops import FileOpError
from ...services.in_place import indexes_in_place
from ..deps import current_user, db_session
from .folders import FileOut, _require_regular, _require_writer, _to_file_out

router = APIRouter(prefix="/folders", tags=["files"])


def _http(e: FileOpError) -> HTTPException:
    return HTTPException(e.status, e.detail)


def _visible_folder(db: Session, folder_id: int, user: CurrentUser) -> Folder:
    folder = db.get(Folder, folder_id)
    if folder is None or not user_can_see_folder(db, folder_id, user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    return folder


def _writable_folder(db: Session, folder_id: int, user: CurrentUser, action: str) -> Folder:
    folder = _require_writer(db, folder_id, user)
    _require_regular(folder, db.get(FolderSyncSource, folder_id), action)
    return folder


def _readable_on_disk(folder: Folder, action: str) -> None:
    """In-place folders point at a user's Drive mount or linked tree; reading
    a cloud placeholder there would make the provider download it."""
    if indexes_in_place(folder):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Cannot {action} an in-place folder (Google Drive mount or linked directory).",
        )


# --------------------------------------------------------------------------
# Move / rename
# --------------------------------------------------------------------------


class MoveIn(BaseModel):
    sources: list[str] = Field(..., min_length=1, description="Paths (files or directories) in this folder.")
    dest_folder_id: int | None = Field(None, description="Target folder; default: this folder.")
    dest_dir: str = Field("", description="Target directory, relative to the target folder ('' = its root).")
    new_name: str | None = Field(None, description="Rename the single source on the way.")
    on_conflict: Literal["fail", "skip", "rename"] = "fail"


class MoveItemOut(BaseModel):
    source: str
    status: Literal["moved", "skipped", "unchanged", "copied"] = Field(
        ...,
        description=(
            "``copied``: a move across filesystems copied the item but kept the "
            "original, because some files inside could not be copied."
        ),
    )
    path: str
    is_dir: bool
    file_ids: list[int]
    reindexed: list[int] = Field(
        default_factory=list,
        description="Files re-parsed: extension changed, or the move went via copy.",
    )
    via_copy: bool = Field(
        False,
        description="Source and destination were on different filesystems, so the "
        "item was copied (new file ids) and the original deleted.",
    )


class MoveOut(BaseModel):
    items: list[MoveItemOut]


@router.post("/{folder_id}/move", response_model=MoveOut)
def move_items(
    folder_id: int,
    body: MoveIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> MoveOut:
    """Move or rename files and directories, keeping their index.

    File ids, chunks and vectors are kept; only locations change. A rename
    is a move within the same directory with ``new_name``. Changing a
    file's extension re-parses it (listed in ``reindexed``).
    """
    from ...services.file_ops.move import move

    src = _writable_folder(db, folder_id, user, "move files out of")
    dst_id = body.dest_folder_id if body.dest_folder_id is not None else folder_id
    dst = src if dst_id == folder_id else _writable_folder(db, dst_id, user, "move files into")
    try:
        results = move(
            src_folder=src,
            dst_folder=dst,
            sources=body.sources,
            dest_dir=body.dest_dir,
            new_name=body.new_name,
            on_conflict=body.on_conflict,
        )
    except FileOpError as e:
        raise _http(e) from e
    return MoveOut(items=[MoveItemOut(**r.as_dict()) for r in results])


# --------------------------------------------------------------------------
# Copy
# --------------------------------------------------------------------------


class CopyIn(BaseModel):
    sources: list[str] = Field(..., min_length=1)
    dest_folder_id: int | None = None
    dest_dir: str = ""
    new_name: str | None = None
    on_conflict: Literal["fail", "skip", "rename"] = "rename"


class CopyItemOut(BaseModel):
    source: str
    status: Literal["copied", "skipped"]
    path: str
    is_dir: bool
    file_ids: list[int]
    skipped: list[str] = Field(default_factory=list, description="Files inside a directory that were not copied.")


class CopyOut(BaseModel):
    items: list[CopyItemOut]


@router.post("/{folder_id}/copy", response_model=CopyOut)
def copy_items(
    folder_id: int,
    body: CopyIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> CopyOut:
    """Copy files and directories. Copies are indexed from scratch.

    The source may be any folder you can see except an in-place one; the
    destination must be a regular folder you can write to.
    """
    from ...services.file_ops.copy import copy

    src = _visible_folder(db, folder_id, user)
    _readable_on_disk(src, "copy files out of")
    dst_id = body.dest_folder_id if body.dest_folder_id is not None else folder_id
    dst = _writable_folder(db, dst_id, user, "copy files into")
    try:
        results = copy(
            src_folder=src,
            dst_folder=dst,
            sources=body.sources,
            dest_dir=body.dest_dir,
            new_name=body.new_name,
            on_conflict=body.on_conflict,
        )
    except FileOpError as e:
        raise _http(e) from e
    return CopyOut(items=[CopyItemOut(**r.as_dict()) for r in results])


# --------------------------------------------------------------------------
# Bulk delete
# --------------------------------------------------------------------------


class DeleteIn(BaseModel):
    paths: list[str] = Field(..., min_length=1, description="Files or directories to delete.")


class DeleteItemOut(BaseModel):
    path: str
    status: Literal["deleted", "not_found"]
    file_ids: list[int]


class DeleteOut(BaseModel):
    items: list[DeleteItemOut]


@router.post("/{folder_id}/delete", response_model=DeleteOut)
def delete_items(
    folder_id: int,
    body: DeleteIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> DeleteOut:
    """Delete several files and directories in one call.

    Paths that don't exist are reported as ``not_found`` rather than
    failing the request, so a retry after a partial failure converges.
    """
    from ...services.file_ops.delete import delete_paths

    folder = _writable_folder(db, folder_id, user, "delete files from")
    try:
        results = delete_paths(folder, body.paths)
    except FileOpError as e:
        raise _http(e) from e
    return DeleteOut(items=[DeleteItemOut(**r.as_dict()) for r in results])


# --------------------------------------------------------------------------
# Lookup by path
# --------------------------------------------------------------------------


@router.get("/{folder_id}/files/lookup", response_model=FileOut)
def lookup_file(
    folder_id: int,
    path: str = Query(..., description="File path relative to the folder root."),
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> FileOut:
    """Get a file's metadata (including its id) by path."""
    from ...services.file_ops.listing import lookup

    _visible_folder(db, folder_id, user)
    try:
        row = lookup(db, folder_id, path)
    except FileOpError as e:
        raise _http(e) from e
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    return _to_file_out(row)


# --------------------------------------------------------------------------
# Zip download
# --------------------------------------------------------------------------


@router.get("/{folder_id}/archive", response_class=StreamingResponse)
def download_archive(
    folder_id: int,
    dir: str = Query("", description="Directory to download ('' = the whole folder)."),
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> StreamingResponse:
    """Download a directory as a zip (streamed).

    Contains the folder's indexed files under that directory. Limited by
    ``VOITTA_ARCHIVE_MAX_BYTES`` (413 when exceeded) and to two concurrent
    downloads (429).
    """
    from urllib.parse import quote

    from ...services.file_ops.archive import plan_archive, stream_archive

    folder = _visible_folder(db, folder_id, user)
    _readable_on_disk(folder, "download an archive of")
    try:
        name, entries = plan_archive(folder, dir)
        body = stream_archive(folder, entries)
    except FileOpError as e:
        raise _http(e) from e
    return StreamingResponse(
        body,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )
