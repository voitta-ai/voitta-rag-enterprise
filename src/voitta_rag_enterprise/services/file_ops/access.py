"""Who may write a folder's content — shared by the REST routes and MCP.

Content writes (upload, mkdir, move, copy-into, delete) need BOTH:

* write access: the folder's owner, or an admin the folder is shared with
  (``services.acl.can_write_folder``);
* a regular folder: not synced (contents mirror a remote) and not in place
  (a Drive mount or linked directory Voitta must never modify).

The REST routes answer with distinct 403/404/409s; MCP collapses every
refusal into "Unknown folder" (see ``mcp_tools.files``).
"""

from __future__ import annotations

from enum import Enum

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...db.models import Folder, FolderSyncSource
from ..acl import can_write_folder, user_can_see_folder
from ..in_place import indexes_in_place


class WriteDenied(Enum):
    NOT_FOUND = "not_found"  # missing, or not visible to the user
    READ_ONLY = "read_only"  # visible, but the user can't write it
    IN_PLACE = "in_place"  # Drive mount / linked directory
    SYNCED = "synced"  # contents managed by a sync source


def write_denial(db: Session, folder: Folder | None, user_id: int | None) -> WriteDenied | None:
    """Why ``user_id`` may NOT write ``folder``'s content, or None if it may.

    ``user_id=None`` is the unrestricted single-user identity.
    """
    if folder is None:
        return WriteDenied.NOT_FOUND
    if user_id is not None:
        if not user_can_see_folder(db, folder.id, user_id):
            return WriteDenied.NOT_FOUND
        if not can_write_folder(db, folder.id, user_id):
            return WriteDenied.READ_ONLY
    if indexes_in_place(folder):
        return WriteDenied.IN_PLACE
    if db.get(FolderSyncSource, folder.id) is not None:
        return WriteDenied.SYNCED
    return None


def writable_regular_folder_ids(db: Session, user_id: int | None) -> set[int]:
    """Every folder ``user_id`` may write content into (the key-settings picker)."""
    from ..acl import visible_folder_ids

    if user_id is None:
        ids = list(db.execute(select(Folder.id)).scalars())
    else:
        ids = list(visible_folder_ids(db, user_id))
    out: set[int] = set()
    for fid in ids:
        if write_denial(db, db.get(Folder, fid), user_id) is None:
            out.add(fid)
    return out
