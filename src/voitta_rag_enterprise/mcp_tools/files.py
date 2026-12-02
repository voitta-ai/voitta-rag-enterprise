"""MCP file-management tools — opt-in per personal API key.

Hidden from everyone else: each tool carries a FastMCP ``auth`` check,
so for a key without "File access (MCP)" FastMCP leaves the tool out of
``tools/list`` and answers a direct call with its own "Unknown tool"
error — exactly what a nonexistent tool gets. Nothing in the shared
server instructions mentions these tools; their guidance lives in their
own descriptions, which only enabled keys see.

Every call is limited to the folders enabled for the key AND still
writable by its account AND regular (not synced / in-place), re-checked
on each call. Any refusal reads "Unknown folder", identical to a made-up
id, so a key can't probe for folders it may not touch.

The operations are the REST ones (services/file_ops): same path checks,
locks, conflict policies and index handling. No top-level folder
management (create / rename / delete / share) on purpose.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select

from ..config import get_settings
from ..db.database import session_scope
from ..db.models import ApiKey, ApiKeyFolder, Folder
from ..services.file_ops import FileOpError
from ..services.file_ops.access import write_denial

logger = logging.getLogger(__name__)

FILE_TOOL_TAG = "file_write"
UNKNOWN_FOLDER = "Unknown folder: {}"


class _Unknown(ValueError):
    pass


def register(
    mcp,
    *,
    account_id: Callable[[], int | None],
    key_id: Callable[[], int | None],
) -> None:
    """Register the file tools. ``account_id()`` / ``key_id()`` read the
    current request's caller (see ``mcp_server``)."""

    # ------------------------------------------------------------------
    # Gate + scope
    # ------------------------------------------------------------------

    def file_access_enabled(_ctx) -> bool:
        """FastMCP auth check: the calling personal key has file access on."""
        kid = key_id()
        if kid is None:
            return False
        with session_scope() as s:
            return bool(
                s.execute(select(ApiKey.mcp_file_access).where(ApiKey.id == kid)).scalar()
            )

    def _enabled_ids(s) -> set[int]:
        kid = key_id()
        if kid is None:
            return set()
        return set(
            s.execute(select(ApiKeyFolder.folder_id).where(ApiKeyFolder.key_id == kid)).scalars()
        )

    def _folder(s, folder_id: int, enabled: set[int]) -> Folder:
        """The folder, if this key may write it right now; else "Unknown folder"."""
        folder = s.get(Folder, folder_id) if folder_id in enabled else None
        if folder is None or write_denial(s, folder, account_id()) is not None:
            raise _Unknown(UNKNOWN_FOLDER.format(folder_id))
        s.expunge(folder)
        return folder

    def _readable_folder(s, folder_id: int) -> Folder:
        """A copy source: any folder the account can see, except in-place."""
        from ..services.acl import user_can_see_folder
        from ..services.in_place import indexes_in_place

        folder = s.get(Folder, folder_id)
        uid = account_id()
        if (
            folder is None
            or (uid is not None and not user_can_see_folder(s, folder_id, uid))
            or indexes_in_place(folder)
        ):
            raise _Unknown(UNKNOWN_FOLDER.format(folder_id))
        s.expunge(folder)
        return folder

    def _log(tool: str, folder_id: int, n: int, outcome: str) -> None:
        logger.info(
            "mcp.file_tool key=%s account=%s tool=%s folder=%s paths=%d outcome=%s",
            key_id(), account_id(), tool, folder_id, n, outcome,
        )

    async def _run(tool: str, folder_id: int, n: int, fn):
        """Run a blocking file operation off the event loop; map errors."""
        try:
            result = await asyncio.to_thread(fn)
        except _Unknown as e:
            _log(tool, folder_id, n, "unknown_folder")
            raise ValueError(str(e)) from None
        except FileOpError as e:
            _log(tool, folder_id, n, f"error_{e.status}")
            raise ValueError(e.detail) from None
        _log(tool, folder_id, n, "ok")
        return result

    tool = mcp.tool(tags={FILE_TOOL_TAG}, auth=file_access_enabled)

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------

    @tool
    def list_writable_folders() -> list[dict[str, Any]]:
        """Folders this API key may modify with the file tools.

        Use the ``folder_id`` values with ``upload_file``, ``move_items``,
        ``copy_items``, ``create_directory`` and ``delete_items``. Other
        folders are read-only for this key (search and read them as usual).
        Paths in every file tool are relative to the folder's root.
        """
        from ..db.models import File

        with session_scope() as s:
            out = []
            for fid in sorted(_enabled_ids(s)):
                folder = s.get(Folder, fid)
                if folder is None or write_denial(s, folder, account_id()) is not None:
                    continue
                count = s.query(File).filter(
                    File.folder_id == fid, File.state != "deleted"
                ).count()
                out.append({"folder_id": fid, "display_name": folder.display_name, "files": count})
            return out

    @tool
    async def upload_file(
        folder_id: int,
        path: str,
        content: str,
        encoding: Literal["text", "base64"] = "text",
        on_conflict: Literal["fail", "skip", "rename", "replace"] = "fail",
    ) -> dict[str, Any]:
        """Create a file (UTF-8 text, or binary as base64) and index it.

        ``path`` is relative to the folder root; missing directories are
        created. ``on_conflict`` when the name exists: ``fail`` (default),
        ``skip``, ``rename`` (stores ``name (2).ext``) or ``replace``.
        Returns ``{path, outcome, file_id, state}``; indexing runs in the
        background — call ``wait_for_indexing([file_id])`` before searching
        for the new content. Size limit: VOITTA_MCP_UPLOAD_MAX_BYTES (10 MB
        by default). Hidden names (``.x``) and ignored types (archives,
        media, binaries) are refused because they would not be indexed.
        """
        from ..services.file_ops.paths import check_writable_name, normalize_rel
        from ..services.file_ops.write import from_bytes, write_file
        from ..services.ignore import from_settings as ignore_from_settings

        if encoding == "base64":
            try:
                data = base64.b64decode(content, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("content is not valid base64") from None
        else:
            data = content.encode("utf-8")
        cap = get_settings().mcp_upload_max_bytes
        if cap > 0 and len(data) > cap:
            raise ValueError(
                f"File is {len(data)} bytes; the MCP upload limit is {cap} "
                "(VOITTA_MCP_UPLOAD_MAX_BYTES). Use the REST upload API for large files."
            )

        def _do() -> dict[str, Any]:
            rel = normalize_rel(path)
            check_writable_name(rel, ignore_from_settings())
            with session_scope() as s:
                folder = _folder(s, folder_id, _enabled_ids(s))
            w = write_file(folder.id, Path(folder.path), rel, from_bytes(data), on_conflict)
            return {"path": w.path, "outcome": w.outcome, "file_id": w.file_id, "state": w.state}

        return await _run("upload_file", folder_id, 1, _do)

    @tool
    async def create_directory(folder_id: int, path: str) -> dict[str, Any]:
        """Create an empty directory (and any missing parents) in a folder."""
        from ..services.file_ops.paths import check_writable_name, normalize_rel, resolve_in_folder
        from ..services.ignore import from_settings as ignore_from_settings

        def _do() -> dict[str, Any]:
            rel = normalize_rel(path)
            check_writable_name(rel, ignore_from_settings())
            with session_scope() as s:
                folder = _folder(s, folder_id, _enabled_ids(s))
            target = resolve_in_folder(Path(folder.path), rel)
            if target.exists() and not target.is_dir():
                raise FileOpError(409, f"A file exists at {rel!r}")
            target.mkdir(parents=True, exist_ok=True)
            return {"path": rel}

        return await _run("create_directory", folder_id, 1, _do)

    @tool
    async def move_items(
        folder_id: int,
        sources: list[str],
        dest_dir: str = "",
        dest_folder_id: int | None = None,
        new_name: str | None = None,
        on_conflict: Literal["fail", "skip", "rename"] = "fail",
    ) -> dict[str, Any]:
        """Move or rename files and directories. The index is kept.

        ``sources``: paths in ``folder_id``. ``dest_dir``: target directory
        ('' = folder root; created if missing), in ``dest_folder_id``
        (default: the same folder). ``new_name`` renames a single source —
        a rename is a move within the same directory. File ids and their
        search index are kept; only a changed file extension re-indexes.
        Both folders must be ones this key may modify.
        Returns ``items``: one row per source with ``status`` (moved /
        skipped / unchanged), the new ``path`` and the ``file_ids`` moved.
        """
        from ..services.file_ops.move import move

        def _do() -> dict[str, Any]:
            with session_scope() as s:
                enabled = _enabled_ids(s)
                src = _folder(s, folder_id, enabled)
                dst = src if dest_folder_id in (None, folder_id) else _folder(s, dest_folder_id, enabled)
            results = move(
                src_folder=src, dst_folder=dst, sources=sources, dest_dir=dest_dir,
                new_name=new_name, on_conflict=on_conflict,
            )
            return {"items": [r.as_dict() for r in results]}

        return await _run("move_items", folder_id, len(sources), _do)

    @tool
    async def copy_items(
        folder_id: int,
        sources: list[str],
        dest_dir: str = "",
        dest_folder_id: int | None = None,
        new_name: str | None = None,
        on_conflict: Literal["fail", "skip", "rename"] = "rename",
    ) -> dict[str, Any]:
        """Copy files and directories. Copies are indexed from scratch.

        The source folder may be any folder you can read; the destination
        (``dest_folder_id``, default the same folder) must be one this key
        may modify. ``on_conflict`` defaults to ``rename`` (``name (2).ext``).
        Returns ``items`` with the new ``file_ids`` — pass them to
        ``wait_for_indexing`` before searching the copies.
        """
        from ..services.file_ops.copy import copy

        def _do() -> dict[str, Any]:
            with session_scope() as s:
                enabled = _enabled_ids(s)
                src = _readable_folder(s, folder_id)
                dst = _folder(s, dest_folder_id if dest_folder_id is not None else folder_id, enabled)
            results = copy(
                src_folder=src, dst_folder=dst, sources=sources, dest_dir=dest_dir,
                new_name=new_name, on_conflict=on_conflict,
            )
            return {"items": [r.as_dict() for r in results]}

        return await _run("copy_items", folder_id, len(sources), _do)

    @tool
    async def delete_items(folder_id: int, paths: list[str]) -> dict[str, Any]:
        """Delete files and directories (with everything inside). Permanent.

        Removes them from disk and from the index. Paths that don't exist
        come back as ``not_found`` rather than failing the call.
        """
        from ..services.file_ops.delete import delete_paths

        def _do() -> dict[str, Any]:
            with session_scope() as s:
                folder = _folder(s, folder_id, _enabled_ids(s))
            return {"items": [r.as_dict() for r in delete_paths(folder, paths)]}

        return await _run("delete_items", folder_id, len(paths), _do)
