"""Folder registration + reconciliation endpoints."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ...config import get_settings
from ...db.models import File, Folder, FolderDirMeta, FolderSyncSource, Image, Job, User
from ...services import events, job_queue
from ...services.indexing import file_event_payload, publish_file_upserted
from ...services.indexing import folder_cards
from ...services.acl import (
    CurrentUser,
    can_write_folder,
    folder_active_for_user,
    grant_folder,
    is_folder_owner,
    person_is_admin,
    revoke_folder,
    set_folder_active,
    user_can_see_folder,
    visible_folder_ids,
)
from ...services.file_ops import FileOpError
from ...services.in_place import indexes_in_place
from ...services.scanner import scan_folder
from ...services.watcher import unwatch_folder_in_default, watch_folder_in_default
from ..deps import current_user, db_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/folders", tags=["folders"])


class FolderIn(BaseModel):
    """Create a folder under ``$VOITTA_ROOT_PATH``.

    Pass ``name`` (single path segment); the server creates
    ``$VOITTA_ROOT_PATH/<name>`` if missing. Sync connectors can later be
    attached. External-path registration was removed — see commit log.
    """

    name: str = Field(description="Folder name under VOITTA_ROOT_PATH")
    display_name: str | None = None


class FolderOut(BaseModel):
    id: int
    path: str
    display_name: str
    source_type: str
    enabled: bool
    created_at: int
    has_sync_source: bool = False
    # UI-facing data-source identifier. Folded down from the joined
    # FolderSyncSource row so the frontend doesn't need to know about
    # gh_auth_method / gd_client_id / etc. One of:
    #   "regular"         — no sync source
    #   "github_public"   — GitHub mirror with no credentials
    #   "github_private"  — GitHub mirror with SSH or token auth
    #   "google_drive"    — Drive folder sync
    # Future connectors append new values; the frontend falls back
    # to the "regular" upload-folder icon for anything unknown.
    sync_source_kind: str = "regular"
    # Live sync-source state ("idle" | "syncing" | "error"), folded down from
    # the FolderSyncSource row so the tree pill can show "syncing" from boot
    # truth; live transitions arrive as folder.sync_source_changed WS events.
    sync_status: str = "idle"
    # Ownership / sharing — see services/acl.py docstring.
    owner_id: int | None = None
    # Owner display label (display_name, else email) — shown on folders
    # shared TO the viewer ("Shared with you by …"). Every FolderOut
    # publisher must fill it: client folder.upserted merges overwrite
    # fields, so a defaulted None would wipe the name off the row.
    owner_name: str | None = None
    owned: bool = False  # True if the calling user owns this folder
    # True when the caller may modify FILES here: the owner, or an admin
    # the folder is shared with (services/acl can_write_folder). Gates the
    # SPA's upload / mkdir / reindex / delete-content affordances; the
    # owner-only affordances (share, rename, delete folder, sync) keep
    # keying off ``owned``.
    writable: bool = False
    shared: bool = False  # True if owner has flipped the shared switch on
    # Targeted-share counts for the tree's share pill: groups granted via
    # folder_group_acl, people = distinct emails across folder_email_acl
    # and legacy folder_acl grants. Every _to_folder_out call site passes
    # real values — client folder.upserted merges overwrite fields, so a
    # defaulted 0 would visibly zero the pill.
    share_groups: int = 0
    share_people: int = 0
    # Per-user MCP-search opt-out (default-on, missing row = True).
    active: bool = True


class RootInfo(BaseModel):
    root_path: str | None
    configured: bool


class FileOut(BaseModel):
    id: int
    folder_id: int
    rel_path: str
    state: str
    size_bytes: int | None
    mtime_ns: int | None
    last_indexed_at: int | None
    pending_embeds: int
    source_url: str | None


def _sync_source_kind(source: FolderSyncSource | None) -> str:
    """Reduce the FolderSyncSource row to a single UI-facing string.

    ``regular`` covers both "no row" and any row whose ``source_type``
    we don't yet have a frontend icon for — the UI falls back to the
    generic upload-folder icon, so it's safe to treat as default.
    """
    if source is None:
        return "regular"
    if source.source_type == "github":
        # The repo URL is the only reliable signal:
        #   * ``git@host:org/repo`` or ``ssh://...``  — SSH URL, only
        #     works with auth (either a stored SSH key OR the host's
        #     own SSH agent / default key). Either way: private.
        #   * ``https://`` with a stored PAT — explicitly private.
        #   * everything else (plain ``https://github.com/...`` without
        #     a PAT) — anonymous clone, treat as public.
        # The previous heuristic looked at ``gh_auth_method`` which the
        # form populates by default ("ssh" radio selection), so it
        # lit up the lock on every github row.
        url = (source.gh_repo or "").strip()
        is_ssh_url = url.startswith("git@") or url.startswith("ssh://")
        has_https_pat = (
            url.startswith("https://")
            and source.gh_auth_method == "token"
            and bool(source.gh_pat)
        )
        return "github_private" if (is_ssh_url or has_https_pat) else "github_public"
    if source.source_type in ("google_drive", "google_drive_local"):
        # Both wear the Google Drive brand mark — same content origin, just
        # API-synced vs. indexed-in-place from the local Drive app.
        return "google_drive"
    if source.source_type == "nfs":
        return "nfs"
    if source.source_type == "local_link":
        return "local_link"
    if source.source_type == "sharepoint":
        return "sharepoint"
    if source.source_type == "teams":
        return "teams"
    if source.source_type == "jira":
        return "jira"
    if source.source_type == "confluence":
        return "confluence"
    return "regular"


def _to_folder_out(
    f: Folder,
    *,
    has_sync_source: bool = False,
    sync_source_kind: str = "regular",
    sync_status: str = "idle",
    owned: bool = False,
    active: bool = True,
    share_counts: tuple[int, int] = (0, 0),
    owner_name: str | None = None,
    # None = "same as owned" — the right default everywhere the viewer is
    # the owner (create/rename/share responses). List/snapshot builders
    # pass the real admin-aware value.
    writable: bool | None = None,
) -> FolderOut:
    return FolderOut(
        id=f.id,
        path=f.path,
        display_name=f.display_name,
        source_type=f.source_type,
        enabled=f.enabled,
        created_at=f.created_at,
        has_sync_source=has_sync_source,
        sync_source_kind=sync_source_kind,
        sync_status=sync_status,
        owner_id=f.owner_id,
        owner_name=owner_name,
        owned=owned,
        writable=owned if writable is None else writable,
        shared=bool(f.shared),
        share_groups=share_counts[0],
        share_people=share_counts[1],
        active=active,
    )


def owner_label(db: Session, owner_id: int | None) -> str | None:
    """Display label for one folder owner (display_name, else email)."""
    if owner_id is None:
        return None
    u = db.get(User, owner_id)
    if u is None:
        return None
    return (u.display_name or "").strip() or u.email


def bulk_owner_labels(db: Session, folders: list[Folder]) -> dict[int, str]:
    """owner user_id → display label, one query for a whole listing."""
    owner_ids = {f.owner_id for f in folders if f.owner_id is not None}
    if not owner_ids:
        return {}
    rows = db.execute(
        select(User.id, User.display_name, User.email).where(User.id.in_(owner_ids))
    ).all()
    return {uid: ((name or "").strip() or email) for uid, name, email in rows}


def share_counts_for_folder(db: Session, folder_id: int) -> tuple[int, int]:
    """(groups, people) targeted-share counts for one folder.

    People = distinct lowercased emails across ``folder_email_acl`` and
    the emails behind legacy ``folder_acl`` user grants, so the pill and
    the modal agree on what "N people" means.
    """
    return bulk_share_counts(db, [folder_id]).get(folder_id, (0, 0))


def bulk_share_counts(
    db: Session, folder_ids: list[int] | None = None
) -> dict[int, tuple[int, int]]:
    """folder_id → (groups, people) for many folders in three queries.

    ``folder_ids=None`` means "all folders" — used by the WS snapshot
    builder, which must not run per-folder queries.
    """
    from sqlalchemy import func

    from ...db.models import FolderAcl, FolderEmailAcl, FolderGroupAcl, User

    def _scope(stmt, col):
        return stmt if folder_ids is None else stmt.where(col.in_(folder_ids))

    groups: dict[int, int] = dict(
        db.execute(
            _scope(
                select(
                    FolderGroupAcl.folder_id, func.count(FolderGroupAcl.group_id)
                ).group_by(FolderGroupAcl.folder_id),
                FolderGroupAcl.folder_id,
            )
        ).all()
    )
    # Owner emails per folder — the owner's own email never counts as a
    # "person" (folder registration self-grants the owner in folder_acl;
    # "shared with yourself" is noise). Mirrors _people_shares.
    owner_email: dict[int, str] = {
        fid: (email or "").lower()
        for fid, email in db.execute(
            _scope(
                select(Folder.id, User.email).join(
                    User, User.id == Folder.owner_id
                ),
                Folder.id,
            )
        ).all()
    }
    # People: union emails from the email store and legacy user grants.
    people_emails: dict[int, set[str]] = {}
    for fid, email in db.execute(
        _scope(
            select(FolderEmailAcl.folder_id, FolderEmailAcl.email),
            FolderEmailAcl.folder_id,
        )
    ).all():
        if email.lower() != owner_email.get(fid, ""):
            people_emails.setdefault(fid, set()).add(email.lower())
    for fid, email in db.execute(
        _scope(
            select(FolderAcl.folder_id, User.email).join(
                User, User.id == FolderAcl.user_id
            ),
            FolderAcl.folder_id,
        )
    ).all():
        low = (email or "").lower()
        if low != owner_email.get(fid, ""):
            people_emails.setdefault(fid, set()).add(low)
    out: dict[int, tuple[int, int]] = {}
    for fid in set(groups) | set(people_emails):
        out[fid] = (groups.get(fid, 0), len(people_emails.get(fid, set())))
    return out



def _with_folder_lock(fn):
    """Run a folder-level handler under the per-folder file-ops lock, so a
    folder rename/delete can't interleave with a move, copy or delete
    inside it. Answers 409 if the folder stays busy."""
    import functools

    from ...services.file_ops.locks import folder_locks

    @functools.wraps(fn)
    def wrapper(folder_id: int, *args, **kwargs):
        try:
            with folder_locks(folder_id):
                return fn(folder_id, *args, **kwargs)
        except FileOpError as e:
            raise HTTPException(e.status, e.detail) from e

    return wrapper


def _require_owner(
    db: Session, folder_id: int, user: CurrentUser
) -> Folder:
    """Authorize an owner-only mutation.

    Visible-but-not-owner gets a 403 so the SPA can render the right
    "read-only" message; folder-not-found / folder-not-visible get a 404
    so the existence of someone else's folder isn't probeable.
    """
    folder = db.get(Folder, folder_id)
    if folder is None or not user_can_see_folder(db, folder_id, user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    if not is_folder_owner(db, folder_id, user.id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only the folder owner can perform this action.",
        )
    return folder


def _require_writer(
    db: Session, folder_id: int, user: CurrentUser
) -> Folder:
    """Authorize a FILE-content mutation (upload / mkdir / dir-meta /
    reindex / delete file or subdir): the owner, or an admin the folder
    is shared with — see ``can_write_folder``. Folder lifecycle and sync
    config stay behind ``_require_owner`` / ``check_owner``. Same 404
    non-probeability contract as ``_require_owner``.
    """
    from ...services.file_ops.access import WriteDenied, write_denial

    folder = db.get(Folder, folder_id)
    denied = write_denial(db, folder, user.id)
    if denied is WriteDenied.NOT_FOUND:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    if denied is WriteDenied.READ_ONLY:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only the folder owner or an admin can modify files here.",
        )
    # IN_PLACE / SYNCED are reported by _require_regular with the action.
    return folder


def _resolve_managed(name: str) -> Path:
    """Validate ``name`` and return the absolute path it should occupy.

    Raises ``HTTPException`` on misconfig or unsafe input.
    """
    settings = get_settings()
    if settings.root_path is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Managed folders require VOITTA_ROOT_PATH to be configured.",
        )
    name = (name or "").strip()
    if not name or "/" in name or "\\" in name or name in (".", "..") or name.startswith("."):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Invalid folder name: {name!r}",
        )
    root = Path(settings.root_path).expanduser().resolve()
    target = (root / name).resolve()
    # Defence in depth against ``../`` slipping past the substring check.
    if root != target.parent:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Folder name escapes root: {name!r}",
        )
    return target


def _folder_has_active_job(db: Session, folder_id: int) -> bool:
    """True if any indexing/sync work is in flight for ``folder_id``.

    Used to gate a *physical* rename: a queued/running job captured the
    folder's OLD path (or operates on files under it), so renaming the
    directory out from under it would orphan whatever it writes. Jobs
    carry no ``folder_id`` column — the linkage lives in the JSON payload
    (``folder_id`` for folder-level jobs like ``reindex_folder`` / ``sync``;
    ``file_id`` / ``image_id`` for per-file jobs). We resolve those the
    same way the reindex endpoint does. A ``sync_status='syncing'`` source
    counts too, since a connector run may be mid-write.
    """
    src = db.execute(
        select(FolderSyncSource).where(FolderSyncSource.folder_id == folder_id)
    ).scalar_one_or_none()
    if src is not None and src.sync_status == "syncing":
        return True

    from ...services.folder_active import UNTRACKED_KINDS

    inflight = db.execute(
        select(Job).where(Job.state.in_(("queued", "running")))
    ).scalars()
    for j in inflight:
        # Bookkeeping jobs (folder-card rebuilds) never touch the folder's
        # absolute path, so a physical rename can't orphan their output —
        # don't let them block the rename.
        if j.kind in UNTRACKED_KINDS:
            continue
        try:
            payload = json.loads(j.payload)
        except (TypeError, ValueError):
            continue
        if payload.get("folder_id") == folder_id:
            return True
        fid = payload.get("file_id")
        if not isinstance(fid, int) and "image_id" in payload:
            row = db.execute(
                select(Image.file_id).where(Image.id == int(payload["image_id"]))
            ).first()
            fid = row[0] if row is not None else None
        if isinstance(fid, int):
            f = db.get(File, fid)
            if f is not None and f.folder_id == folder_id:
                return True
    return False


def _to_file_out(f: File) -> FileOut:
    return FileOut(
        id=f.id,
        folder_id=f.folder_id,
        rel_path=f.rel_path,
        state=f.state,
        size_bytes=f.size_bytes,
        mtime_ns=f.mtime_ns,
        last_indexed_at=f.last_indexed_at,
        pending_embeds=f.pending_embeds,
        source_url=f.source_url,
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=FolderOut)
def create_folder(
    body: FolderIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> FolderOut:
    abs_path = _resolve_managed(body.name)
    abs_path.mkdir(parents=True, exist_ok=True)

    existing = db.execute(
        select(Folder).where(Folder.path == str(abs_path))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"Folder already registered (id={existing.id})"
        )

    folder = Folder(
        path=str(abs_path),
        display_name=body.display_name or abs_path.name or str(abs_path),
        source_type="filesystem",
        owner_id=user.id,
    )
    db.add(folder)
    db.flush()
    grant_folder(db, folder.id, user.id)
    scan = scan_folder(db, folder)
    folder_cards.enqueue_rebuild(db, folder.id)
    db.commit()
    watch_folder_in_default(folder)
    out = _to_folder_out(
        folder, owned=True, active=True,
        owner_name=owner_label(db, folder.owner_id),
    )
    events.publish("folders", {"type": "folder.added", "folder": out.model_dump()})
    # The scan may have INSERTed File rows for files that already lived
    # at this path (folder pre-existed on disk). Publish file.upserted
    # for each so the SPA's files store reflects them without waiting
    # on the next reconnect-driven listAllFiles refresh.
    for fid in scan.touched_ids:
        publish_file_upserted(fid)
    for fid in scan.vanished_ids:
        events.publish(
            "files",
            {"type": "file.deleted", "file_id": fid, "folder_id": folder.id},
        )
    return out


@router.get("/root", response_model=RootInfo)
def folder_root(
    user: CurrentUser = Depends(current_user),
) -> RootInfo:
    """Where managed folders are created, or null if not configured."""
    settings = get_settings()
    if settings.root_path is None:
        return RootInfo(root_path=None, configured=False)
    return RootInfo(root_path=str(settings.root_path), configured=True)


@router.get("/active-ids", response_model=list[int])
def active_folder_ids(
    user: CurrentUser = Depends(current_user),
) -> list[int]:
    """Folder ids that currently have at least one queued/running job.

    The SPA calls this once on bootstrap to seed its ``activeFolders``
    set; subsequent updates arrive as ``folder.active_changed`` WS
    events. We intentionally ship a flat id list (not stats) — the only
    consumer is the tree pill ("indexing" vs "indexed"), and a 19-int
    JSON array stays under 200 bytes regardless of queue depth.

    No ACL filtering: the active set is a property of the indexer
    pipeline, not of any user's view, and a folder id alone leaks no
    content. The same id would already be in the caller's
    ``GET /api/folders`` response or not — either way the visibility
    decision lives there.
    """
    from ...services.folder_active import get_active_ids

    return get_active_ids()


class UploadOut(BaseModel):
    rel_path: str
    size_bytes: int
    # Added for the file-management API; older clients ignore them.
    outcome: str = "created"  # created | replaced | renamed | skipped
    file_id: int | None = None
    state: str | None = None


class UploadBatchOut(BaseModel):
    files: list[UploadOut]
    count: int
    size_bytes: int


def _safe_rel_path(rel_path: str) -> Path:
    """Reject path-traversal in user-supplied rel_paths."""
    candidate = Path(rel_path.lstrip("/"))
    if candidate.is_absolute() or any(part in ("..", "") for part in candidate.parts):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid rel_path: {rel_path!r}")
    return candidate


def _safe_filename(filename: str | None) -> str:
    name = filename or "uploaded.bin"
    if "/" in name or "\\" in name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid filename: {filename!r}")
    if not name or name in (".", ".."):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid filename: {filename!r}")
    return name


@router.post(
    "/{folder_id}/upload",
    status_code=status.HTTP_201_CREATED,
    response_model=UploadBatchOut,
)
async def upload_file(
    folder_id: int,
    request: Request,
    rel_path: str | None = None,
    rel_dir: str | None = None,
    on_conflict: str = Query(
        "replace",
        description="When a file with the same name exists: replace | skip | rename | fail.",
    ),
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> UploadBatchOut:
    """Upload files into a folder, streaming each one to disk as it arrives.

    Bytes flow ``request.stream() → multipart parser → target_dir/.<name>.tmp``,
    then the finished file is put in place according to ``on_conflict``:
    ``replace`` (default) overwrites atomically; ``skip`` keeps the existing
    file; ``rename`` stores ``name (2).ext``; ``fail`` answers 409 (files
    already placed by the same request stay, listed in the error). The
    handler never buffers a whole file in memory or in ``/tmp``: peak RSS
    is one chunk (~64 KiB) regardless of upload size.

    Each file is registered as it lands, so the response carries its
    ``file_id`` and indexing ``state``.
    """
    from ...services.file_ops.place import POLICIES as UPLOAD_POLICIES

    if on_conflict not in UPLOAD_POLICIES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"on_conflict must be one of {', '.join(UPLOAD_POLICIES)}",
        )
    folder = _require_writer(db, folder_id, user)
    _require_regular(folder, db.get(FolderSyncSource, folder_id), "upload into")
    folder_root = Path(folder.path).resolve()

    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "expected multipart/form-data",
        )

    rel_base = _safe_rel_path(rel_dir) if rel_dir else Path()
    uploaded = await _stream_multipart_to_folder(
        request=request,
        folder_id=folder_id,
        folder_root=folder_root,
        rel_base=rel_base,
        rel_path_override=rel_path,
        on_conflict=on_conflict,
    )
    if uploaded:
        logger.info(
            "upload: folder %d, %d file(s), %d bytes, rel_dir=%r",
            folder_id,
            len(uploaded),
            sum(item.size_bytes for item in uploaded),
            rel_dir,
        )
        # New paths may introduce subdirectories — refresh the folder cards.
        # The rebuild job runs behind the extract queue and no-ops if
        # nothing changed.
        folder_cards.enqueue_rebuild(db, folder_id)
        db.commit()
    return UploadBatchOut(
        files=uploaded,
        count=len(uploaded),
        size_bytes=sum(item.size_bytes for item in uploaded),
    )


def _register_upload(folder_id: int, folder_root: Path, item: UploadOut) -> None:
    """Create the row for a placed upload; fill ``file_id`` / ``state``.

    Marks the path as expected first, so the watcher's echo of this write
    is skipped instead of re-hashing the file.
    """
    from ...services.file_ops import expected
    from ...services.file_ops.registry import register_path

    abs_path = folder_root / item.rel_path
    try:
        st = abs_path.stat()
    except OSError:
        return
    expected.expect(folder_id, item.rel_path, st.st_size, st.st_mtime_ns)
    reg = register_path(folder_id, item.rel_path, abs_path)
    if reg is not None:
        item.file_id = reg.file_id
        item.state = reg.state


async def _stream_multipart_to_folder(
    *,
    request: Request,
    folder_id: int,
    folder_root: Path,
    rel_base: Path,
    rel_path_override: str | None,
    on_conflict: str = "replace",
) -> list[UploadOut]:
    """Drive python-multipart's streaming parser against ``request.stream()``.

    For each file part we open a hidden ``.<name>.<rand>`` sidecar in the
    target directory, write chunks straight in, and ``os.replace`` it on
    part end. Anything other than file parts (rare — the SPA passes
    ``rel_path``/``rel_dir`` as query params) is read and discarded so a
    misconfigured client can't smuggle bytes past the rel_path safety
    check.
    """
    from python_multipart.multipart import (
        MultipartParser,
        parse_options_header,
    )

    content_type = request.headers["content-type"]
    _, options = parse_options_header(content_type)
    boundary = options.get(b"boundary")
    if not boundary:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "multipart body missing boundary",
        )

    uploaded: list[UploadOut] = []

    # Mutable per-part state. We can't bind these as closures of the
    # callbacks (parser callbacks fire from the same thread as feed(),
    # so a plain dict works) — keeping them in one scope makes the
    # cleanup-on-error path tractable.
    state: dict = {
        "header_field": bytearray(),
        "header_value": bytearray(),
        "headers": [],
        "filename": None,
        "field_name": None,
        "out": None,           # open file handle for the active file part
        "tmp_path": None,      # sidecar path for cleanup-on-error
        "target_path": None,   # final path the sidecar will be renamed to
        "target_rel": None,    # rel-path string for the response
        "bytes_written": 0,
        "is_file_part": False,
    }

    def _close_partial_part() -> None:
        out = state.get("out")
        tmp = state.get("tmp_path")
        if out is not None:
            try:
                out.close()
            except OSError:
                pass
        if tmp is not None and Path(tmp).exists():
            with contextlib.suppress(OSError):
                Path(tmp).unlink()
        state["out"] = None
        state["tmp_path"] = None

    def on_part_begin() -> None:
        state["headers"] = []
        state["filename"] = None
        state["field_name"] = None
        state["bytes_written"] = 0
        state["is_file_part"] = False

    def on_header_field(data: bytes, start: int, end: int) -> None:
        state["header_field"] += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        state["header_value"] += data[start:end]

    def on_header_end() -> None:
        state["headers"].append(
            (bytes(state["header_field"]), bytes(state["header_value"]))
        )
        state["header_field"] = bytearray()
        state["header_value"] = bytearray()

    def on_headers_finished() -> None:
        for name, value in state["headers"]:
            if name.lower() != b"content-disposition":
                continue
            _, opts = parse_options_header(value)
            fn = opts.get(b"filename")
            fname = opts.get(b"name")
            if fn is not None:
                state["filename"] = fn.decode("utf-8", "replace")
            if fname is not None:
                state["field_name"] = fname.decode("utf-8", "replace")
            break
        # Only ``name="file"`` parts that carry a filename are uploads.
        if state["field_name"] == "file" and state["filename"] is not None:
            target_rel = (
                _safe_rel_path(rel_path_override)
                if rel_path_override is not None
                else rel_base / _safe_filename(state["filename"])
            )
            target = (folder_root / target_rel).resolve()
            if folder_root not in target.parents and target.parent != folder_root:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "rel_path escapes folder"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            # delete=False: we manage the lifetime ourselves so we can
            # rename on success or unlink on failure.
            tmp = tempfile.NamedTemporaryFile(
                "wb",
                dir=target.parent,
                prefix=f".{target.name}.",
                delete=False,
            )
            state["out"] = tmp
            state["tmp_path"] = tmp.name
            state["target_path"] = target
            state["target_rel"] = target_rel.as_posix()
            state["is_file_part"] = True

    def on_part_data(data: bytes, start: int, end: int) -> None:
        if not state["is_file_part"]:
            return  # silently drop non-file fields
        chunk = data[start:end]
        state["out"].write(chunk)
        state["bytes_written"] += len(chunk)

    def on_part_end() -> None:
        if not state["is_file_part"]:
            return
        from ...services.file_ops.place import place

        out = state["out"]
        out.flush()
        out.close()
        tmp_path = state["tmp_path"]
        state["out"] = None
        state["tmp_path"] = None
        # ``place`` consumes the temp file in every outcome, and raises
        # FileOpError(409) for on_conflict=fail — caught by the stream loop.
        final, outcome = place(Path(tmp_path), state["target_path"], on_conflict)
        rel_out = (
            final.relative_to(folder_root).as_posix() if final is not None else state["target_rel"]
        )
        uploaded.append(
            UploadOut(
                rel_path=rel_out,
                size_bytes=state["bytes_written"],
                outcome=outcome,
            )
        )
        # The second-file guard below uses ``is_file_part`` to detect a
        # part that's mid-flight — once we've committed this one, clear
        # the flag so trailing boundary bytes don't look like a new part.
        state["is_file_part"] = False

    def on_end() -> None:
        pass

    parser = MultipartParser(
        boundary,
        callbacks={
            "on_part_begin": on_part_begin,
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
            "on_headers_finished": on_headers_finished,
            "on_part_data": on_part_data,
            "on_part_end": on_part_end,
            "on_end": on_end,
        },
    )

    # rel_path is single-file only (matches the pre-streaming contract).
    # In streaming mode we can't know the count up front, so detect a
    # second file part as soon as it's announced and bail out before its
    # bytes start landing on disk.
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            parser.write(chunk)
            if rel_path_override is not None and len(uploaded) + (
                1 if state["is_file_part"] else 0
            ) > 1:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "rel_path can only be used when uploading one file; "
                    "use rel_dir for batches.",
                )
        parser.finalize()
    except HTTPException:
        _close_partial_part()
        await _register_uploads(folder_id, folder_root, uploaded)
        raise
    except FileOpError as e:
        # on_conflict=fail hit an existing name. Files placed before it
        # stay (they are complete and valid) and are listed for the caller.
        _close_partial_part()
        await _register_uploads(folder_id, folder_root, uploaded)
        raise HTTPException(
            e.status,
            {
                "message": e.detail,
                "committed": [u.model_dump() for u in uploaded if u.outcome != "skipped"],
            },
        ) from e
    except Exception as e:
        _close_partial_part()
        await _register_uploads(folder_id, folder_root, uploaded)
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"upload failed: {e}"
        ) from e

    # Sidecar lingering past the loop means the client cut us off
    # mid-part. Unlink so we don't leave dotfiles around.
    _close_partial_part()
    await _register_uploads(folder_id, folder_root, uploaded)
    return uploaded


async def _register_uploads(folder_id: int, folder_root: Path, items: list[UploadOut]) -> None:
    """Register placed files off the event loop (SQLite may wait on a busy
    writer; that must not stall every other request)."""
    import asyncio

    placed = [i for i in items if i.outcome != "skipped"]
    if not placed:
        return

    def _run() -> None:
        for item in placed:
            try:
                _register_upload(folder_id, folder_root, item)
            except Exception:
                # The watcher still registers it; the response just lacks the id.
                logger.exception("upload: registering %s failed", item.rel_path)

    await asyncio.to_thread(_run)


class MkdirIn(BaseModel):
    path: str = Field(..., description="Relative path under the folder root.")


class MkdirOut(BaseModel):
    rel_path: str


@router.post(
    "/{folder_id}/mkdir",
    status_code=status.HTTP_201_CREATED,
    response_model=MkdirOut,
)
def mkdir(
    folder_id: int,
    body: MkdirIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> MkdirOut:
    """Create an empty subdirectory inside a folder.

    Useful for organising uploads ahead of dropping files. Watcher won't see
    the empty directory (no file events), so the directory exists on disk
    but no DB rows are created.
    """
    folder = _require_writer(db, folder_id, user)
    _require_regular(folder, db.get(FolderSyncSource, folder_id), "create directories in")
    rel = _safe_rel_path(body.path)
    target = (Path(folder.path) / rel).resolve()
    folder_root = Path(folder.path).resolve()
    if folder_root not in target.parents and target != folder_root:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "rel path escapes folder")
    target.mkdir(parents=True, exist_ok=True)
    return MkdirOut(rel_path=str(rel))


class ExtensionStats(BaseModel):
    files: int = 0
    indexed: int = 0
    error: int = 0
    unsupported: int = 0
    in_progress: int = 0
    pending: int = 0
    chunks: int = 0


class IndexHealth(BaseModel):
    """Cross-store sanity check: SQLite says these files are indexed, does
    Qdrant agree?

    ``status`` values:
    - ``"ok"``      — every chunk of an indexed file has its Qdrant point
    - ``"empty"``   — nothing indexed yet (no expectation either way)
    - ``"out_of_sync"`` — fewer points than the indexed files have chunks
                        (``expected_chunk_points``); search skips the
                        missing ones, Reindex repopulates them
    """

    status: str
    qdrant_chunk_points: int
    expected_chunk_points: int


class FolderStats(BaseModel):
    folder_id: int
    files_total: int
    files_indexed: int
    files_error: int
    files_unsupported: int
    # In-progress: chunks / images already committed but the file hasn't
    # finished embedding (state in ('extracted', 'embedding')). Pending: not
    # started yet (state == 'pending'). Distinguishing the two stops the
    # sidebar from reading "Pending: 329, Chunks: 1943" — which made it
    # look like nothing had happened despite half the work being done.
    files_in_progress: int
    files_pending: int
    # Cloud placeholders parked by the extract worker (subset of unsupported);
    # default keeps old serialized payloads valid.
    files_cloud_only: int = 0
    # Echo of the ?dir= scope this snapshot was computed for (None = folder).
    dir: str | None = None
    chunks_total: int
    images_total: int
    images_unique: int  # distinct image SHAs (Qdrant point count after dedup)
    bytes_total: int
    by_extension: dict[str, ExtensionStats]
    index_health: IndexHealth


@router.get("/{folder_id}/stats", response_model=FolderStats)
def folder_stats(
    folder_id: int,
    dir: str | None = None,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> FolderStats:
    """Per-folder snapshot consumed by the SPA's Details panel.

    The same payload shape is also published over the ``folders`` WS
    topic as ``folder.stats_changed`` whenever the indexer commits any
    artifact under a folder. SPAs use this REST endpoint for first-load
    only; subsequent updates flow over the WS so chunks / images counts
    stay in lockstep with the live file states.

    ``?dir=`` scopes every count to that subdirectory (the WS push is
    always folder-level; the SPA refetches scoped stats when a subtree
    is selected).
    """
    from ...services.folder_stats import compute_folder_stats

    folder = db.get(Folder, folder_id)
    if folder is None or not user_can_see_folder(db, folder_id, user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    rel_prefix = str(_safe_rel_path(dir)) if dir else None
    return FolderStats(**compute_folder_stats(db, folder, rel_prefix=rel_prefix))


class GrantBody(BaseModel):
    user_id: int


def _grantee_account_ids(db: Session, user_id: int) -> list[int]:
    """Expand one account id to ALL accounts of that email.

    Sharing is person-directed: "share with ivan@…" should reach Ivan no
    matter which company account he's switched to. Snapshot semantics —
    accounts created by later logins don't inherit past grants.
    """
    from ...db.models import User as _User
    from ...services.acl import accounts_for_email

    row = db.get(_User, user_id)
    if row is None:
        return [user_id]
    return [a.id for a in accounts_for_email(db, row.email)]


@router.post("/{folder_id}/grant", status_code=status.HTTP_204_NO_CONTENT)
def grant(
    folder_id: int,
    body: GrantBody,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> None:
    _require_owner(db, folder_id, user)
    for uid in _grantee_account_ids(db, body.user_id):
        grant_folder(db, folder_id, uid)
    db.commit()
    # Visibility changed for the grantee — make live WS connections recompute.
    events.bump_acl_version()


@router.post("/{folder_id}/revoke", status_code=status.HTTP_204_NO_CONTENT)
def revoke(
    folder_id: int,
    body: GrantBody,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> None:
    _require_owner(db, folder_id, user)
    for uid in _grantee_account_ids(db, body.user_id):
        revoke_folder(db, folder_id, uid)
    db.commit()
    # Visibility changed for the revokee — make live WS connections recompute.
    events.bump_acl_version()


class ShareIn(BaseModel):
    shared: bool


class ActiveIn(BaseModel):
    active: bool


@router.patch("/{folder_id}/share", response_model=FolderOut)
def set_share(
    folder_id: int,
    body: ShareIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> FolderOut:
    """Owner-only toggle. Sharing is COMMUNITY-scoped: the folder becomes
    visible (read-only) to accounts in the owner account's community — the
    same Clerk company for a company account, or the native userbase for a
    natively-allowed Personal account. Personal accounts of Clerk-only
    users have no community and cannot share (grants still work).
    """
    from ...services.acl import account_community

    folder = _require_owner(db, folder_id, user)
    if body.shared and account_community(db, user.id) is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "This account has no sharing community. Switch to a company "
            "account to share with that company.",
        )
    folder.shared = bool(body.shared)
    db.commit()
    db.refresh(folder)
    sync_src = db.execute(
        select(FolderSyncSource).where(FolderSyncSource.folder_id == folder_id)
    ).scalar_one_or_none()
    out = _to_folder_out(
        folder,
        has_sync_source=sync_src is not None,
        sync_source_kind=_sync_source_kind(sync_src),
        sync_status=(sync_src.sync_status if sync_src else "idle"),
        owned=True,
        active=folder_active_for_user(db, folder_id, user.id),
        share_counts=share_counts_for_folder(db, folder_id),
        owner_name=owner_label(db, folder.owner_id),
    )
    # A shared-flag flip changes visibility for *every* user — recompute all
    # connections' visible sets, then push the new state.
    events.bump_acl_version()
    # Push so other connected SPAs see the new sharing state without polling.
    events.publish("folders", {"type": "folder.upserted", "folder": out.model_dump()})
    return out


@router.patch("/{folder_id}/active", response_model=FolderOut)
def set_active_endpoint(
    folder_id: int,
    body: ActiveIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> FolderOut:
    """Per-user toggle: when ``active=false`` this folder is excluded from
    the user's MCP search calls. Visible to anyone who can see the folder
    (including read-only viewers of a shared folder).
    """
    folder = db.get(Folder, folder_id)
    if folder is None or not user_can_see_folder(db, folder_id, user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    set_folder_active(db, folder_id, user.id, bool(body.active))
    db.commit()
    sync_src = db.execute(
        select(FolderSyncSource).where(FolderSyncSource.folder_id == folder_id)
    ).scalar_one_or_none()
    return _to_folder_out(
        folder,
        has_sync_source=sync_src is not None,
        sync_source_kind=_sync_source_kind(sync_src),
        sync_status=(sync_src.sync_status if sync_src else "idle"),
        owned=is_folder_owner(db, folder_id, user.id),
        writable=can_write_folder(db, folder_id, user.id),
        active=bool(body.active),
        share_counts=share_counts_for_folder(db, folder_id),
        owner_name=owner_label(db, folder.owner_id),
    )


class DirMetaIn(BaseModel):
    """Set (or clear) the description of a folder root or subfolder.

    ``subpath=''`` targets the folder itself; otherwise a POSIX rel-dir
    path inside it. An empty/whitespace description deletes the row.
    """

    subpath: str = ""
    description: str = Field(default="", max_length=2000)


class DirMetaOut(BaseModel):
    folder_id: int
    subpath: str
    description: str
    updated_at: int


@router.get("/{folder_id}/dir-meta", response_model=list[DirMetaOut])
def list_dir_meta(
    folder_id: int,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> list[DirMetaOut]:
    """All folder/subfolder descriptions for a folder. Viewer-visible —
    read access mirrors folder visibility, not ownership."""
    folder = db.get(Folder, folder_id)
    if folder is None or not user_can_see_folder(db, folder_id, user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    rows = db.execute(
        select(FolderDirMeta)
        .where(FolderDirMeta.folder_id == folder_id)
        .order_by(FolderDirMeta.subpath)
    ).scalars()
    return [
        DirMetaOut(
            folder_id=folder_id,
            subpath=r.subpath,
            description=r.description,
            updated_at=r.updated_at,
        )
        for r in rows
    ]


@router.put("/{folder_id}/dir-meta", response_model=DirMetaOut)
def put_dir_meta(
    folder_id: int,
    body: DirMetaIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> DirMetaOut:
    """Owner-only upsert of a folder/subfolder description.

    The description is embedded into the folder's search cards, so a save
    enqueues a (deduped, no-op-when-unchanged) card rebuild.
    """
    _require_writer(db, folder_id, user)

    subpath = (body.subpath or "").strip().strip("/")
    if subpath:
        # Same traversal rules as every other rel-path input.
        _safe_rel_path(subpath)
    description = body.description.strip()

    row = db.get(FolderDirMeta, (folder_id, subpath))
    now = int(time.time())
    if not description:
        if row is not None:
            db.delete(row)
    elif row is None:
        row = FolderDirMeta(
            folder_id=folder_id, subpath=subpath, description=description
        )
        db.add(row)
    else:
        row.description = description

    folder_cards.enqueue_rebuild(db, folder_id)
    db.commit()
    return DirMetaOut(
        folder_id=folder_id,
        subpath=subpath,
        description=description,
        updated_at=now,
    )


class RenameIn(BaseModel):
    """Rename a managed folder.

    ``display_name`` updates the sidebar label only — cosmetic, zero
    cascade. ``name`` additionally renames the physical directory under
    ``$VOITTA_ROOT_PATH`` and rewrites ``folders.path``. Everything heavy
    is rename-invariant: Qdrant points are keyed by ``folder_id`` + the
    file's *relative* path, CAS entries by content hash, and ``files``
    rows by ``(folder_id, rel_path)`` — none embed the top-level name, so
    a physical rename needs no re-index or vector migration. Pass either
    field or both; at least one is required.
    """

    display_name: str | None = None
    name: str | None = None


@router.patch("/{folder_id}/rename", response_model=FolderOut)
@_with_folder_lock
def rename_folder(
    folder_id: int,
    body: RenameIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> FolderOut:
    """Owner-only. Update the display label and/or rename the dir on disk.

    The physical-rename path mirrors ``delete_folder``'s load-bearing
    order: validate + collision-check, refuse while jobs are in flight,
    unwatch BEFORE the move (so the watcher doesn't fire delete+create
    churn for every file as the tree moves), ``os.rename``, rewrite
    ``folders.path``, then re-anchor the watcher to the new path.
    """
    folder = _require_owner(db, folder_id, user)

    new_display = body.display_name.strip() if body.display_name is not None else None
    new_name = body.name.strip() if body.name is not None else None
    if not new_display and not new_name:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Nothing to rename: provide display_name and/or name.",
        )

    current_name = Path(folder.path).name
    physically_renamed = False

    if new_name and new_name != current_name:
        new_path = _resolve_managed(new_name)  # validates + abs path under root

        clash = db.execute(
            select(Folder).where(Folder.path == str(new_path))
        ).scalar_one_or_none()
        if clash is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"A folder named {new_name!r} is already registered (id={clash.id}).",
            )
        if new_path.exists():
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"A directory named {new_name!r} already exists under the root.",
            )

        # Defensive: only rename folders that genuinely live under the root
        # (same guard delete_folder uses before touching disk). A hand-edited
        # DB row pointing elsewhere must not be moved.
        settings = get_settings()
        old_path = Path(folder.path)
        if settings.root_path is not None:
            resolved_root = Path(settings.root_path).expanduser().resolve()
            if not old_path.resolve().is_relative_to(resolved_root):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "Folder lives outside VOITTA_ROOT_PATH; refusing to rename on disk.",
                )

        # A running/queued job captured the OLD path — renaming now would
        # orphan its output. Make the user wait for a quiescent folder.
        if _folder_has_active_job(db, folder_id):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Folder has indexing or sync jobs in progress; wait for them "
                "to finish before renaming the directory.",
            )

        unwatch_folder_in_default(folder_id)
        try:
            os.rename(old_path, new_path)
        except OSError as e:
            # Re-attach the watcher to the still-valid old path and surface.
            watch_folder_in_default(folder)
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR, f"Rename failed: {e}"
            )
        folder.path = str(new_path)
        physically_renamed = True

    if new_display:
        folder.display_name = new_display
    elif physically_renamed and folder.display_name in ("", current_name):
        # Label was just the old dir name (the create-time default) — keep
        # it tracking the physical name so it doesn't read stale.
        folder.display_name = new_name

    # The display name is part of every folder-card's text — refresh them.
    # (Idempotent no-op when only the physical dir was renamed.)
    folder_cards.enqueue_rebuild(db, folder_id)
    db.commit()
    db.refresh(folder)

    # Re-anchor the watcher AFTER commit so it picks up the new folder.path.
    if physically_renamed:
        watch_folder_in_default(folder)

    sync_src = db.execute(
        select(FolderSyncSource).where(FolderSyncSource.folder_id == folder_id)
    ).scalar_one_or_none()
    out = _to_folder_out(
        folder,
        has_sync_source=sync_src is not None,
        sync_source_kind=_sync_source_kind(sync_src),
        sync_status=(sync_src.sync_status if sync_src else "idle"),
        owned=True,
        active=folder_active_for_user(db, folder_id, user.id),
        share_counts=share_counts_for_folder(db, folder_id),
        owner_name=owner_label(db, folder.owner_id),
    )
    events.publish("folders", {"type": "folder.upserted", "folder": out.model_dump()})
    return out


@router.get("", response_model=list[FolderOut])
def list_folders(
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> list[FolderOut]:
    rows = db.execute(select(Folder).order_by(Folder.id)).scalars().all()
    sync_rows = db.execute(select(FolderSyncSource)).scalars().all()
    sync_by_folder: dict[int, FolderSyncSource] = {
        s.folder_id: s for s in sync_rows
    }
    share_by_folder = bulk_share_counts(db)
    owner_labels = bulk_owner_labels(db, rows)
    if get_settings().single_user:
        return [
            _to_folder_out(
                f,
                has_sync_source=f.id in sync_by_folder,
                sync_source_kind=_sync_source_kind(sync_by_folder.get(f.id)),
                sync_status=(
                    sync_by_folder[f.id].sync_status
                    if f.id in sync_by_folder
                    else "idle"
                ),
                owned=True,
                active=folder_active_for_user(db, f.id, user.id),
                share_counts=share_by_folder.get(f.id, (0, 0)),
                owner_name=owner_labels.get(f.owner_id),
            )
            for f in rows
        ]
    visible = set(visible_folder_ids(db, user.id))
    # One person-level admin lookup for the whole listing: every folder in
    # ``visible`` is by definition shared with (or owned by) the caller,
    # so admin ⇒ writable on each of them.
    admin_writer = person_is_admin(db, user.email)
    out: list[FolderOut] = []
    for f in rows:
        if f.id not in visible:
            continue
        owned = is_folder_owner(db, f.id, user.id)
        out.append(
            _to_folder_out(
                f,
                has_sync_source=f.id in sync_by_folder,
                sync_source_kind=_sync_source_kind(sync_by_folder.get(f.id)),
                sync_status=(
                    sync_by_folder[f.id].sync_status
                    if f.id in sync_by_folder
                    else "idle"
                ),
                owned=owned,
                writable=owned or admin_writer,
                active=folder_active_for_user(db, f.id, user.id),
                share_counts=share_by_folder.get(f.id, (0, 0)),
                owner_name=owner_labels.get(f.owner_id),
            )
        )
    return out


# States a reindex may target. ``deleted`` is deliberately absent — those
# rows are tombstones owned by the delete pipeline.
_REINDEXABLE_STATES = frozenset(
    {"error", "unsupported", "pending", "extracted", "embedding", "indexed"}
)


# One extension as accepted by the reindex filter, without its leading dot
# ("epub", "tar.gz"). No LIKE wildcards, so it can be matched unescaped.
_EXTENSION_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*")


class ReindexIn(BaseModel):
    rel_dir: str | None = Field(
        default=None,
        description=(
            "Optional path prefix relative to the folder root. None or empty "
            "string reindexes the entire folder; otherwise reindex applies "
            "recursively to every file under that subdirectory."
        ),
    )
    states: list[str] | None = Field(
        default=None,
        description=(
            "Optional file-state filter: only files currently in one of "
            "these states are reindexed ('reindex light' — e.g. "
            "['error', 'unsupported'] retries failures without re-parsing "
            "the healthy corpus). None reindexes every non-deleted file."
        ),
    )


    extensions: list[str] | None = Field(
        default=None,
        description=(
            "Optional file-extension filter (e.g. ['.epub', '.azw3']; the "
            "leading dot is optional, case is ignored): only files with one "
            "of these extensions are reindexed. Use it after a parser gains "
            "a capability, to re-parse that format without touching the "
            "rest of the corpus. None applies no extension filter."
        ),
    )

class ReindexOut(BaseModel):
    folder_id: int
    rel_dir: str
    scheduled: int
    job_id: int


@router.post("/{folder_id}/reindex", response_model=ReindexOut)
@_with_folder_lock  # its file_ids/subtree must not shift under a running move
def reindex_folder(
    folder_id: int,
    body: ReindexIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> ReindexOut:
    """Hard-reindex every file under a folder (or a subdirectory of it).

    Returns immediately after enqueuing a single ``reindex_folder`` job at
    high priority. The worker picks it up after its current job finishes
    (one file, max), then wipes every matched file's chunks / images /
    CAS refs / Qdrant points, resets the file rows to
    ``state='pending', file_cas_id=NULL``, and enqueues fresh extracts.

    Doing the wipe in the worker (instead of in this request thread) means
    we don't fight ``_EXTRACT_LOCK`` against an in-flight extract — by the
    time the handler runs, *we* are the extract worker, so wipes are
    uncontended. Pre-redesign this endpoint blocked under the lock for
    the duration of the running extract, with the browser timing out and
    the user seeing nothing happen.
    """
    _require_writer(db, folder_id, user)

    rel_dir = (body.rel_dir or "").strip().strip("/")
    # Block path traversal — relative paths only, no ``..`` segments. Empty
    # ``rel_dir`` is allowed and means "match the whole folder".
    if rel_dir and any(p in ("..", "") for p in rel_dir.split("/")):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Invalid rel_dir: {body.rel_dir!r}"
        )

    states = sorted(set(body.states)) if body.states else None
    if states is not None:
        bad = [s for s in states if s not in _REINDEXABLE_STATES]
        if bad:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Invalid states: {bad!r} (allowed: {sorted(_REINDEXABLE_STATES)})",
            )

    extensions: list[str] | None = None
    if body.extensions:
        norm = {e.strip().lower().lstrip(".") for e in body.extensions}
        bad_ext = sorted(e for e in norm if not e or not _EXTENSION_RE.fullmatch(e))
        if bad_ext:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"Invalid extensions: {bad_ext!r}"
            )
        extensions = sorted("." + e for e in norm)

    q = select(File.id).where(File.folder_id == folder_id, File.state != "deleted")
    if states is not None:
        q = q.where(File.state.in_(states))
    if extensions is not None:
        # ``_`` and ``%`` cannot occur (see _EXTENSION_RE), so no LIKE escaping.
        q = q.where(
            or_(*(func.lower(File.rel_path).like("%" + e) for e in extensions))
        )
    if rel_dir:
        like_prefix = (
            rel_dir.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            + "/%"
        )
        q = q.where(File.rel_path.like(like_prefix, escape="\\"))

    file_ids = [fid for (fid,) in db.execute(q).all()]

    # Pre-emptive state flip: every targeted file goes to ``pending``
    # immediately so the SPA's per-file state pill stops saying ``indexed``
    # the moment the click lands. Without this, files stay visually
    # ``indexed`` until the worker reaches phase 3 of ``_run_reindex_sync``
    # — which can be minutes when ``_EXTRACT_LOCK`` is held by an in-flight
    # PDF — and the user has no per-file signal that anything changed.
    #
    # ``embed_round`` is bumped here so any in-flight embed completion
    # racing against the wipe takes the stale-round path in
    # ``_decrement_pending_embeds`` and doesn't accidentally heal the file
    # back to ``indexed``. ``file_cas_id`` is left untouched on purpose:
    # phase 2's CAS decref reads it back to release the file blob, and
    # nulling it here would leak a CAS ref. Phase 3 nulls it itself.
    if file_ids:
        from sqlalchemy import bindparam, update

        # Batched: the expanding IN binds one SQL variable per id, and
        # SQLite hard-caps a statement at 32,766 — a full reindex of a
        # bigger folder would otherwise die right here.
        _FLIP_BATCH = 10_000
        for start in range(0, len(file_ids), _FLIP_BATCH):
            db.execute(
                update(File)
                .where(File.id.in_(bindparam("ids", expanding=True)))
                .values(
                    state="pending",
                    error=None,
                    pending_embeds=0,
                    embed_round=File.embed_round + 1,
                ),
                {"ids": file_ids[start : start + _FLIP_BATCH]},
            )
        db.flush()

    # The state filter is part of the dedup key: a full reindex clicked
    # while a retry-failed job is still queued must not coalesce into the
    # smaller job (it would silently never run).
    scope = "+".join(states) if states is not None else "all"
    if extensions is not None:
        scope += ":" + "+".join(extensions)
    job_id = job_queue.enqueue(
        db,
        "reindex_folder",
        {"folder_id": folder_id, "rel_dir": rel_dir, "file_ids": file_ids},
        dedup_key=f"reindex:{folder_id}:{rel_dir}:{scope}",
        priority=100,  # ahead of routine extracts so wipe runs ASAP
    )

    # Surface the queued state to the SPA the moment the click lands —
    # the worker will only emit ``phase='cancelling'`` once it actually
    # picks the job up, which can be minutes away if a long PDF is mid-
    # extract under _EXTRACT_LOCK. ``behind`` carries the rel_path of
    # the file we're waiting on (if any) so the pill can render
    # "Queued behind big.pdf" instead of just spinning.
    behind_rel: str | None = None
    running_q = db.execute(
        select(Job).where(
            Job.state == "running",
            Job.kind.in_(("extract", "embed_text", "embed_image")),
        )
    ).scalars()
    for j in running_q:
        try:
            payload = json.loads(j.payload)
        except (TypeError, ValueError):
            continue
        running_file_id = payload.get("file_id")
        if not isinstance(running_file_id, int) and "image_id" in payload:
            row = db.execute(
                select(Image.file_id).where(Image.id == int(payload["image_id"]))
            ).first()
            running_file_id = row[0] if row is not None else None
        if isinstance(running_file_id, int):
            f = db.get(File, running_file_id)
            if f is not None:
                behind_rel = f.rel_path
                break
    db.commit()

    events.publish(
        "folders",
        {
            "type": "folder.reindex_progress",
            "folder_id": folder_id,
            "phase": "queued",
            "done": 0,
            "total": len(file_ids),
            "detail": {"behind": behind_rel} if behind_rel else None,
        },
    )

    # Emit a ``file.upserted`` per targeted row so the SPA's per-file
    # state pill flips from ``indexed`` to ``pending`` without waiting
    # on a poll. The bulk UPDATE above is already committed; we reuse
    # the request session to fetch each row for its event payload.
    for fid in file_ids:
        row = db.get(File, fid)
        if row is not None:
            events.publish(
                "files",
                {"type": "file.upserted", "file": file_event_payload(row)},
            )

    return ReindexOut(
        folder_id=folder_id,
        rel_dir=rel_dir,
        scheduled=len(file_ids),
        job_id=job_id,
    )


@router.delete("/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
@_with_folder_lock
def delete_folder(
    folder_id: int,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> None:
    """Unregister a managed folder and delete its content from disk.

    Order of operations is load-bearing: unwatch FIRST so the disk wipe
    doesn't fan a thousand ``file.deleted`` events through the watcher,
    then rmtree, then DB delete. The DB delete cascades file/chunk/image
    rows; CAS refcounts and Qdrant points belonging to the folder go
    stale but the GC sweeper / search-time ACL cover that. (Reindex
    folder uses the same shape.)

    Disk deletion is gated on the folder living under
    ``VOITTA_ROOT_PATH`` — a defensive check that should always hold
    for managed folders since external-path registration was removed,
    but if someone hand-edits the DB to point a folder at ``/`` we
    refuse to rm there. Any rmtree failure (broken symlink, perms) is
    logged but does NOT block the unregister, so the user isn't stuck
    with a dead row whose path they can't fix from the UI.
    """
    folder = _require_owner(db, folder_id, user)
    folder_path_str = folder.path

    # Stop the watcher before we touch the directory so we don't
    # broadcast a ``file.deleted`` per file as rmtree walks them.
    unwatch_folder_in_default(folder_id)

    settings = get_settings()
    root = settings.root_path
    folder_path = Path(folder_path_str)
    # In-place folders (a Drive mount, a linked directory) are indexed where
    # they are — their path is NOT app-managed storage. Never wipe it from
    # disk: a delete inside ~/Library/CloudStorage would propagate UP to
    # Google Drive via File Provider, and a linked directory belongs to
    # whoever produces it. This explicit guard is path-independent (does not
    # rely on the tree happening to fall outside VOITTA_ROOT_PATH), removing
    # only the DB rows.
    if indexes_in_place(folder):
        logger.info(
            "delete_folder %d indexes %s in place (%s) — removing index rows "
            "only, leaving the directory untouched",
            folder_id, folder_path_str, folder.source_type,
        )
    elif root is not None and folder_path.exists():
        try:
            resolved_root = root.resolve()
            resolved_folder = folder_path.resolve()
            # ``Path.is_relative_to`` is 3.9+; safe for our 3.11+ floor.
            if resolved_folder == resolved_root:
                logger.warning(
                    "delete_folder %d refusing to wipe root: %s",
                    folder_id,
                    resolved_folder,
                )
            elif not resolved_folder.is_relative_to(resolved_root):
                logger.warning(
                    "delete_folder %d path %s is outside %s — skipping disk wipe",
                    folder_id,
                    resolved_folder,
                    resolved_root,
                )
            else:
                shutil.rmtree(resolved_folder, ignore_errors=False)
                logger.info("delete_folder %d wiped %s", folder_id, resolved_folder)
        except OSError as e:
            logger.warning(
                "delete_folder %d rmtree failed for %s: %s",
                folder_id,
                folder_path_str,
                e,
            )

    db.delete(folder)
    db.commit()
    # Folder-card points are cheap to drop inline (one filter-delete) and
    # nothing else would clean them until the next startup sweep. Best-effort:
    # a Qdrant hiccup here is healed by sweep_orphan_cards on next boot.
    try:
        from ...services.vector_store import delete_cards_for_folder

        delete_cards_for_folder(folder_id)
    except Exception:
        logger.warning("delete_folder %d: card cleanup failed", folder_id, exc_info=True)
    events.publish("folders", {"type": "folder.removed", "folder_id": folder_id})


def _require_regular(folder: Folder, source: FolderSyncSource | None, action: str) -> None:
    """Raise 409 unless the folder's content is ours to write.

    Synced folders mirror a remote; in-place folders (Drive mount, linked
    directory) ARE someone's real tree, which Voitta must never modify.
    In-place folders also have a sync-source row today, but the explicit
    check keeps that guarantee independent of how they are stored.
    """
    # Same rules as services/file_ops/access.write_denial (MCP uses that).
    if indexes_in_place(folder):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Cannot {action} an in-place folder — it indexes a directory "
            "Voitta does not own (Google Drive mount or linked folder).",
        )
    if source is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Cannot {action} a synced folder — its contents are managed by "
            "the configured sync source (Git, Google Drive, …).",
        )


@router.delete("/{folder_id}/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_file(
    folder_id: int,
    file_id: int,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> None:
    """Delete a single file (and its .voitta.meta sidecar if present) from a regular folder."""
    folder = _require_writer(db, folder_id, user)
    source = db.get(FolderSyncSource, folder_id)
    _require_regular(folder, source, "delete files from")

    file = db.get(File, file_id)
    if file is None or file.folder_id != folder_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")

    # Disk (+ .voitta.meta sidecar), then the row is marked deleted and a
    # delete_file job wipes its data; a card rebuild follows it (FIFO).
    from ...services.file_ops import FileOpError
    from ...services.file_ops.delete import delete_file_row

    try:
        delete_file_row(folder, file)
    except FileOpError as e:
        raise HTTPException(e.status, e.detail) from e


@router.delete("/{folder_id}/dirs", status_code=status.HTTP_204_NO_CONTENT)
def delete_subdir(
    folder_id: int,
    rel: str,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> None:
    """Delete a subdirectory and all its contents from a regular folder."""
    folder = _require_writer(db, folder_id, user)
    source = db.get(FolderSyncSource, folder_id)
    _require_regular(folder, source, "delete directories from")

    # Shared with the bulk delete route. Its path filter escapes LIKE
    # wildcards: the old unescaped ``a_b/%`` also matched ``aXb/…`` and
    # wiped the index of files that were still on disk.
    from ...services.file_ops import FileOpError
    from ...services.file_ops.delete import delete_paths

    try:
        delete_paths(folder, [rel])
    except FileOpError as e:
        if e.status == status.HTTP_400_BAD_REQUEST and "folder root" in e.detail:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Cannot delete the root directory."
            ) from e
        raise HTTPException(e.status, e.detail) from e


@router.get("/{folder_id}/dirs")
def list_folder_dirs(
    folder_id: int,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> list[str]:
    """Return all subdirectory rel-paths present on disk for a regular folder.

    Used by the frontend to seed empty dirs into the tree so they appear
    even before any files are indexed into them.
    """
    folder = db.get(Folder, folder_id)
    if folder is None or not user_can_see_folder(db, folder_id, user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    # In-place folders (Drive mount, linked directory): ghost dirs only make
    # sense for upload folders (mkdir → upload into), which these can never be.
    # Walking a Drive mount would also return EVERY directory in the Drive, and
    # a linked tree can hold tens of thousands. Seed nothing: the tree is built
    # purely from indexed file paths, so only directories with content appear.
    if indexes_in_place(folder):
        return []
    root = Path(folder.path)
    if not root.is_dir():
        return []
    result: list[str] = []
    for dirpath, dirnames, _ in os.walk(root):
        # Prune hidden dirs in-place so os.walk skips their subtrees too.
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for d in dirnames:
            full = Path(dirpath) / d
            try:
                rel = full.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                continue
            result.append(rel)
    return result


@router.get("/{folder_id}/files", response_model=list[FileOut])
def list_folder_files(
    folder_id: int,
    response: Response,
    dir: str | None = Query(None, description="Only files under this directory."),
    recursive: bool = Query(True, description="With dir: include subdirectories."),
    state: list[str] | None = Query(None, description="Only files in these states (repeatable)."),
    limit: int | None = Query(None, description="Page size (1–5000). Omit for all rows."),
    after: str | None = Query(None, description="Cursor: the last rel_path of the previous page."),
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> list[FileOut]:
    """List a folder's files, ordered by path.

    Without parameters this returns every row (the original behaviour).
    The total number of matching rows is in the ``X-Total-Count`` header;
    page with ``limit`` and ``after`` (keyset on ``rel_path``).
    """
    from ...services.file_ops import FileOpError
    from ...services.file_ops.listing import list_files

    folder = db.get(Folder, folder_id)
    if folder is None or not user_can_see_folder(db, folder_id, user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    try:
        rows, total = list_files(
            db, folder_id, dir=dir, recursive=recursive, states=state, limit=limit, after=after
        )
    except FileOpError as e:
        raise HTTPException(e.status, e.detail) from e
    response.headers["X-Total-Count"] = str(total)
    return [_to_file_out(f) for f in rows]
