"""Index status tools: is the index complete, what failed, what is queued.

Read-only, available to every key, limited to folders the caller can see
(the ``active`` MCP flag does not hide a folder here — status is about
the index, not the search rotation). Built on ``services/sync_overview``,
the same functions the in-app assistant and the Jobs panel use, so the
three can't disagree.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..db.database import session_scope
from ..services import sync_overview as so

#: wait_for_indexing caps. 45 s stays under the 60 s read timeout of common
#: proxies (nginx's default), so a long wait is never cut off mid-call.
WAIT_DEFAULT_S = 20
WAIT_MAX_S = 45
_POLL_S = 1.0


def register(mcp, viewer_fn) -> None:
    """Register the status tools on ``mcp``. ``viewer_fn()`` → the caller's Viewer."""

    @mcp.tool(tags={"index_status"})
    def get_index_status(folder_id: int | None = None) -> dict[str, Any]:
        """Indexing status of your folders — is the index complete?

        * No ``folder_id``: one row per folder you can see, with file counts
          by state (``indexed`` / ``pending`` / ``in_progress`` / ``error``
          / ``unsupported``), ``indexing_active`` (work queued or running),
          and sync status for synced folders.
        * With ``folder_id``: that folder in depth — counts by file
          extension, chunk/image totals, index health (files whose vectors
          are missing), and recent sync runs (owner only).

        Call this when search results look incomplete: a folder may still be
        indexing, or files may have failed (see ``list_index_problems``).
        """
        with session_scope() as s:
            if folder_id is None:
                return so.sync_overview(s, viewer_fn()).model_dump()
            return so.folder_sync_detail(s, viewer_fn(), folder_id, runs=3).model_dump()

    @mcp.tool(tags={"index_status"})
    def get_file_status(
        file_ids: list[int] | None = None,
        folder_id: int | None = None,
        paths: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Indexing status of specific files (at most 200 per call).

        Identify files EITHER by ``file_ids`` OR by ``folder_id`` + ``paths``
        (paths relative to the folder root). Each row has ``state``
        (``pending`` / ``extracted`` / ``embedding`` → in progress;
        ``indexed`` / ``error`` / ``unsupported`` → final), ``error`` (why
        it failed), ``done`` (final and nothing more queued), and ``job``
        while work is pending: ``{kind, state: queued|running,
        queued_ahead}`` — ``queued_ahead`` is how many queued jobs run
        first, a rough wait estimate. Unknown files: ``status="not_found"``.

        To wait until files are indexed, use ``wait_for_indexing`` instead
        of calling this in a loop.
        """
        with session_scope() as s:
            rows = so.file_status(
                s, viewer_fn(), file_ids=file_ids, folder_id=folder_id, paths=paths
            )
            return [r.model_dump() for r in rows]

    @mcp.tool(tags={"index_status"})
    def list_index_problems(
        folder_id: int,
        dir: str | None = None,
        include_unsupported: bool = True,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Files in a folder that did not index, with the reason.

        ``state="error"`` is a failure (parser crash, unreadable file);
        ``state="unsupported"`` is a file type or size the indexer skips —
        set ``include_unsupported=False`` to see failures only. ``dir``
        limits to a subtree. At most ``limit`` rows (1-200), by path.
        """
        states = ("error", "unsupported") if include_unsupported else ("error",)
        with session_scope() as s:
            rows = so.file_problems(
                s, viewer_fn(), folder_id, states=states,
                limit=max(1, min(int(limit), 200)), dir=dir,
            )
            return [r.model_dump() for r in rows]

    @mcp.tool(tags={"index_status"})
    def list_recent_jobs(folder_id: int | None = None, limit: int = 30) -> list[dict[str, Any]]:
        """Running and recent indexing / sync jobs on your folders.

        Each row: ``job_id``, ``kind`` (``extract``, ``sync``,
        ``reindex_folder``, …), ``state`` (``queued`` / ``running`` /
        ``done`` / ``error``), ``file`` (path, for file jobs), ``error``
        and timestamps. ``folder_id`` limits to one folder. Running jobs are
        always included; ``limit`` (1-100) caps the rest.
        """
        with session_scope() as s:
            return so.recent_jobs_view(
                s, viewer_fn(), limit=max(1, min(int(limit), 100)), folder_id=folder_id
            )

    @mcp.tool(tags={"index_status"})
    async def wait_for_indexing(file_ids: list[int], timeout_s: int = WAIT_DEFAULT_S) -> dict[str, Any]:
        """Wait until files finish indexing (or the timeout passes).

        Returns ``{done, files}`` as soon as every file is final (indexed,
        error, unsupported or gone), else after ``timeout_s`` seconds
        (default 20, max 45) with ``done: false`` and the current status —
        call again to keep waiting. ``files`` rows are the same as
        ``get_file_status``. At most 200 files.
        """
        if not file_ids:
            return {"done": True, "files": []}
        timeout = max(0, min(int(timeout_s), WAIT_MAX_S))
        viewer = viewer_fn()  # resolve once: the request context is ours now
        deadline = time.monotonic() + timeout

        def _check() -> list[so.FileStatus]:
            with session_scope() as s:
                return so.file_status(s, viewer, file_ids=file_ids)

        while True:
            rows = await asyncio.to_thread(_check)
            done = all(r.done for r in rows)
            if done or time.monotonic() >= deadline:
                return {"done": done, "files": [r.model_dump() for r in rows]}
            await asyncio.sleep(min(_POLL_S, max(0.0, deadline - time.monotonic())))
