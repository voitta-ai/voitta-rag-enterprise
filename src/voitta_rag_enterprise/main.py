"""FastAPI app factory and lifespan."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from .api import api_router, assistant_ws_router, ws_router
from .config import get_settings
from .db.database import init_db, session_scope
from .db.models import Folder
from .logging_config import setup_logging
from .services import events
from .services.scanner import scan_folder

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
# ``VOITTA_STATIC_DIR`` overrides the SPA location. Needed by the frozen macOS
# .app bundle, where the package no longer sits two levels under the repo root
# (the desktop shim stages ``static/`` into the bundle and points us at it).
# Falls back to the in-repo ``static/`` for normal source / server runs.
import os as _os  # noqa: E402

STATIC_DIR = Path(_os.environ.get("VOITTA_STATIC_DIR") or (REPO_ROOT / "static"))


def _startup_scan() -> None:
    with session_scope() as s:
        folders = s.execute(select(Folder).where(Folder.enabled.is_(True))).scalars().all()
        for f in folders:
            r = scan_folder(s, f)
            logger.info("scan %s: +%d ~%d -%d", f.path, r.added, r.updated, r.vanished)


def _recovery_sync(set_phase):
    """The synchronous startup-recovery chain. Returns the started watcher.

    Runs on a worker thread (one ``asyncio.to_thread`` from
    ``_finish_startup``) because every step is blocking DB/HTTP work —
    inline on the event loop it starved the server for minutes on large
    corpora. ``set_phase`` mutates ``app.state.startup_status`` (a plain
    attribute write, thread-safe) so the UI shows live progress.

    Every step is individually non-fatal: a failed sweep must never
    prevent the watcher and workers from starting — a half-repaired app
    that indexes beats a fully-diagnosed one that doesn't.
    """
    from .services import folder_active, job_queue
    from .services.indexing import reconcile_abandoned_extracts
    from .services.watcher import from_settings_for_all_folders, install_default

    set_phase("reconciling jobs")
    try:
        requeued, killed = job_queue.reclaim_abandoned_jobs()
        if requeued or killed:
            logger.warning(
                "abandoned-jobs reconcile: requeued=%d killed=%d", requeued, killed
            )
    except Exception:
        logger.exception("abandoned-jobs reconcile failed at startup")

    # Disk-aware recovery: cross-checks queued jobs and file rows against
    # the filesystem (cancels delete jobs whose target is on disk,
    # resurrects wrongly-deleted rows, finishes interrupted deletes, snaps
    # drifted counters, retries I/O-shaped errors). Must run after
    # reclaim_abandoned_jobs and before folder_active.init_from_db.
    set_phase("recovering state")
    try:
        from .services.startup_recovery import run_startup_recovery

        run_startup_recovery()
    except Exception:
        logger.exception("startup recovery failed")

    # Bootstrap the folder-active tracker *after* the sweeps so the counts
    # reflect the settled queue. Subsequent enqueue/finish hooks maintain
    # it incrementally.
    folder_active.init_from_db()
    try:
        extracts_repaired = reconcile_abandoned_extracts()
        if extracts_repaired:
            logger.warning(
                "reset %d file(s) from extracted/embedding -> pending"
                " (extract job was abandoned)",
                extracts_repaired,
            )
    except Exception:
        logger.exception("abandoned-extracts reconcile failed at startup")

    # Qdrant orphan-point sweep. Cleans points whose payload id no longer
    # matches any SQLite row:
    #   - Images: caused by the pre-fix _commit_indexing path deleting
    #     Image DB rows but not their Qdrant points.
    #   - Chunks: shouldn't accumulate (replace_chunks_for_file is atomic),
    #     but we sweep anyway as defense-in-depth.
    # Idempotent on subsequent runs. A sweep that would delete more than a
    # healthy install can have orphaned refuses and deletes nothing (see
    # vector_store.ORPHAN_SWEEP_MAX_SHARE); each sweep runs on its own so
    # one refusal doesn't skip the others.
    set_phase("sweeping orphan vectors")
    from .db.models import Chunk as _Chunk
    from .db.models import Image as _Image
    from .services.indexing.folder_cards import sweep_orphan_cards
    from .services.vector_store import (
        OrphanSweepRefused,
        delete_orphan_chunk_points,
        delete_orphan_image_points,
    )

    def _sweep(what: str, run) -> None:
        try:
            deleted = run()
        except OrphanSweepRefused as e:
            logger.error("orphan %s sweep refused: %s", what, e)
        except Exception:  # pragma: no cover — never fail boot for this
            logger.exception("orphan %s sweep failed at startup", what)
        else:
            if deleted:
                logger.warning("deleted %d orphan %s point(s) from Qdrant", deleted, what)

    def _live_images() -> dict[int, str]:
        with session_scope() as _s:
            return dict(
                _s.execute(
                    select(_Image.id, _Image.image_cas_id).where(_Image.kind == "figure")
                ).all()
            )

    def _known_chunk_ids() -> set[int]:
        with session_scope() as _s:
            return set(_s.execute(select(_Chunk.id)).scalars())

    _sweep("image", lambda: delete_orphan_image_points(_live_images()))
    _sweep("chunk", lambda: delete_orphan_chunk_points(_known_chunk_ids()))
    # Folder cards have their own sweep (they're exempt from the chunk
    # sweep above — no chunk_id): drop cards whose folder was deleted
    # while the process was down. Cards are rebuilt from SQL on demand, so
    # this one needs no limit.
    _sweep("folder-card", sweep_orphan_cards)

    # Index health: warn if indexed files' chunks or figures are missing
    # their Qdrant points (the store was wiped, moved or partly deleted) —
    # search silently skips them. The user has to Reindex to repopulate; we
    # surface it on startup so they don't discover it via missing search
    # results an hour later.
    set_phase("checking index health")
    try:
        from .services.reconcile import log_startup_warnings

        with session_scope() as _s:
            log_startup_warnings(_s)
    except Exception:  # pragma: no cover — never fail boot for this
        logger.exception("index-health check failed at startup")

    # Live file watching. Non-fatal like every other step: an OS-level
    # failure (e.g. the kernel's inotify instance limit) must not stop the
    # workers/scheduler from starting — but it's the ONE degradation that
    # can't stay quiet, because uploads rely on the watcher to create their
    # File rows. The returned ``None`` flows into /api/health as
    # ``watcher: false`` and the SPA shows a persistent warning.
    set_phase("starting file watcher")
    watcher = None
    try:
        watcher = from_settings_for_all_folders()
        watcher.start()
        install_default(watcher)
    except Exception:
        logger.exception(
            "file watcher failed to start — continuing WITHOUT live file "
            "watching (uploads and on-disk changes index on next restart)"
        )
        if watcher is not None:
            # Safe after a failed start() — stop() is unconditional.
            with contextlib.suppress(Exception):
                watcher.stop()
        watcher = None

    # Scan AFTER the watcher is live so a file landing mid-scan is caught
    # by the watcher instead of falling into the old walked-past-already
    # gap (invisible until next restart). Duplicate enqueues from
    # watcher+scan coalesce via dedup_key. Also after the job sweeps
    # above, so the scan's enqueues don't dedup against a killed process's
    # zombie jobs.
    set_phase("scanning folders")
    try:
        _startup_scan()
    except Exception:
        logger.exception("startup folder scan failed")

    # Folder-card reconciliation: one deduped rebuild job per folder. The
    # handler diffs against Qdrant and no-ops when nothing changed, so
    # this is cheap on a quiet boot but heals cards after offline tree
    # changes, first deploys of the feature, or a wiped vector store.
    try:
        from .services.indexing.folder_cards import enqueue_rebuild_all

        n = enqueue_rebuild_all()
        logger.info("folder-cards: enqueued rebuild for %d folder(s)", n)
    except Exception:  # pragma: no cover — never fail boot for this
        logger.exception("folder-card reconciliation failed at startup")

    return watcher


async def _warmup_embedders(settings: object) -> None:
    """Force every real embedder model to load before any worker runs.

    Skips when running with fake embedders (tests). Each load happens
    under gpu_lock (see embedding/{text,image}.py); calling them in
    sequence here means the lock is taken three times in series, no
    contention with anything else (workers haven't started yet).
    """
    if getattr(settings, "use_fake_embedders", False):
        return
    from .services.embedding import (
        get_image_embedder,
        get_sparse_embedder,
        get_text_embedder,
    )

    def _warm() -> None:
        # Reading .dim triggers _ensure_loaded under gpu_lock for each.
        try:
            _ = get_text_embedder().dim
        except Exception:
            logger.exception("warmup: text embedder failed")
        try:
            _ = get_image_embedder().dim
        except Exception:
            logger.exception("warmup: image embedder failed")
        try:
            get_sparse_embedder()  # bm25 has no .dim; load via factory
        except Exception:
            logger.exception("warmup: sparse embedder failed")

    await asyncio.to_thread(_warm)
    logger.info("warmup: embedders loaded")


def _seed_users() -> None:
    settings = get_settings()
    if settings.single_user:
        return
    from .services.acl import seed_users_from_file

    with session_scope() as s:
        added = seed_users_from_file(s, settings.users_file)
    if added:
        logger.info("seeded %d user(s) from %s", added, settings.users_file)


def _seed_auth_providers() -> None:
    """Upsert auth-provider rows for any credentials living in .env.

    Only Google is .env-bound today (``VOITTA_GOOGLE_AUTH_CLIENT_ID/_SECRET``).
    Re-runs on every restart so a row deleted via the admin UI reappears
    while the env vars remain set — that's the documented behaviour for
    "what is in .env should always be in the list".
    """
    settings = get_settings()
    from .services.auth_providers import upsert_env_provider

    with session_scope() as s:
        upsert_env_provider(
            s,
            provider="google",
            client_id=settings.google_auth_client_id,
            client_secret=settings.google_auth_client_secret,
        )


def _install_openapi_security(app: FastAPI) -> None:
    """Declare the API-key auth contract in the OpenAPI schema.

    Replaces ``app.openapi`` with a wrapper that injects the two security
    schemes (bearer key + the cvk_ companion email header) and marks every
    operation as bearer-securable. Keeps FastAPI's memoization: the schema
    is built once and cached on ``app.openapi_schema``.
    """
    base_openapi = app.openapi

    def openapi_with_security() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        schema = base_openapi()
        components = schema.setdefault("components", {})
        components.setdefault("securitySchemes", {}).update(
            {
                "ApiKeyBearer": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": (
                        "Personal (`vk_…`) or company (`cvk_…`) API key. "
                        "Company keys must be paired with a user email — "
                        "send the `X-Voitta-User-Email` header or append "
                        "it to the token as `cvk_…:user@example.com`. "
                        "`/api/admin/*` and `/api/auth/*` (except "
                        "`GET /api/auth/me`) are session-cookie only."
                    ),
                },
                "UserEmailHeader": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-Voitta-User-Email",
                    "description": (
                        "The acting user's email — required with company "
                        "(`cvk_…`) keys unless embedded in the token."
                    ),
                },
            }
        )
        schema["security"] = [{"ApiKeyBearer": []}]
        app.openapi_schema = schema
        return schema

    app.openapi = openapi_with_security  # type: ignore[method-assign]


def create_app() -> FastAPI:
    """Build the unified web + MCP app.

    The MCP server is mounted at ``/mcp`` so a single uvicorn process serves
    everything (web UI, REST, WebSocket, MCP). FastMCP exposes its own
    lifespan; we compose it with our own.
    """
    from .mcp_server import build_app as build_mcp_app

    # Side-effect import: registers the ``cad_projection`` handler with
    # ``asset_handlers``. The MCP ``request_asset`` tool and the
    # ``/api/assets/{token}`` route resolve handlers by asset_type at
    # call time, so this import has to land before the app starts
    # serving. Adding a new on-demand handler (audio waveform, xlsx
    # chart, …) is one more import line here.
    # Side-effect import: registers ``asset_type="original"``, which
    # exposes the file's source bytes (PDF/DOCX/XLSX/STEP/…) via a
    # signed URL. Available on every indexed file regardless of
    # parser; ``list_assets`` synthesises the menu entry. Bookmarklet-
    # style clients use this to ingest raw bytes into a downstream
    # Python pipeline instead of consuming the markdown extract.
    # Side-effect import: registers ``asset_type="cad_mesh"``, which
    # exports a binary glTF (.glb) of a CAD file for three.js / web
    # viewers. Available on STEP / IGES / FCStd files. ``list_assets``
    # surfaces it conditionally on extension.
    # Side-effect import: registers ``asset_type="md"``, which serves
    # the parser's normalised text.md extract via a signed URL.
    # Available whenever indexing produced a markdown blob — PDF /
    # DOCX / XLSX / PPTX / ipynb / plain text / Google Workspace
    # files synced into the index. Lets the LLM pipe the extract
    # into ``fetch_to_python_storage`` → ``run_compute`` without
    # consuming tool-result context the way ``get_file`` would.
    from .services import (
        cad_mesh,  # noqa: F401
        cad_render,  # noqa: F401
        markdown_extract,  # noqa: F401
        original_file,  # noqa: F401
    )

    # Bind the MCP route at /mcp internally; below we splice its routes into
    # the parent FastAPI app rather than mounting, so the URL is exactly /mcp
    # with no 307 redirect to /mcp/.
    mcp_app = build_mcp_app(path="/mcp")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings = get_settings()
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        setup_logging(settings.data_dir / "logs")
        logger.info("Voitta RAG Enterprise starting (data_dir=%s)", settings.data_dir)
        app.state.startup_status = {"phase": "init", "ready": False}
        init_db()
        # Managed Qdrant: spawn the native binary subprocess up front, in the
        # synchronous part of boot (outside the background task's try/except),
        # so a missing/unhealthy binary aborts startup hard — no fallback to a
        # different backend. Embedded / standalone modes spawn nothing here.
        if settings.qdrant_mode == "managed":
            from .services.qdrant_process import start_managed_qdrant

            start_managed_qdrant()
        # Resolve the embedding profile before anything can index or search,
        # and record it on first start (services/embedding/profiles.py). A
        # profile that does not match the recorded one or the collections'
        # builders raises ProfileMismatchError and aborts startup, rather
        # than writing one model's vectors into another model's space.
        from .services.embedding import profiles as embedding_profiles

        embedding_profiles.commit()
        events.install_loop(asyncio.get_running_loop())
        _seed_users()
        _seed_auth_providers()
        if settings.disable_background:
            # Background startup is disabled (tests / tooling): scan inline
            # so folder rows still reconcile with disk. In normal runs the
            # scan happens inside _finish_startup — after the job-queue
            # recovery sweeps (so its enqueues don't dedup against zombie
            # jobs from a killed process) and after the watcher starts (so
            # files landing mid-scan aren't invisible until next restart).
            _startup_scan()

        app.state.startup_status = {"phase": "starting", "ready": False}

        def _set_phase(phase: str) -> None:
            app.state.startup_status = {"phase": phase, "ready": False}

        async def _finish_startup() -> None:
            # The heavy tail (recovery + Qdrant sweeps, model warmup, worker
            # + scheduler start) runs AFTER the server starts serving, so the
            # UI is reachable immediately and can show "starting up" instead
            # of a dead page for minutes. The whole synchronous recovery
            # chain runs through ONE asyncio.to_thread call — it is blocking
            # DB/HTTP work, and executing it inline here would starve the
            # event loop (on a ~2M-point corpus that meant minutes of the
            # server not even accepting connections). The warmup->worker
            # order is preserved (two CUDA contexts at once corrupts the
            # heap).
            try:
                from .services.indexing import (
                    HANDLERS as INDEXING_HANDLERS,
                )
                from .services.worker import DEFAULT_HANDLERS, WorkerPool

                watcher = await asyncio.to_thread(_recovery_sync, _set_phase)

                handlers = {**DEFAULT_HANDLERS, **INDEXING_HANDLERS}
                # Pre-warm the embedders before any worker can claim a job.
                # Lazy-loading them on first use means the load (CUDA weight
                # transfer) can run on a request thread while the worker is
                # mid-MinerU on another thread — two CUDA contexts in flight,
                # glibc detects heap corruption ("malloc_consolidate: unaligned
                # fastbin chunk"). Pre-warming under gpu_lock at startup means
                # all later calls take the fast path.
                _set_phase("loading models")
                await _warmup_embedders(settings)

                n_workers = settings.resolved_workers()
                logger.info(
                    "starting indexer pool with %d worker%s "
                    "(serial extract is the design — set VOITTA_WORKERS to override)",
                    n_workers,
                    "" if n_workers == 1 else "s",
                )
                workers = WorkerPool(size=n_workers, handlers=handlers)
                await workers.start()
                app.state.watcher = watcher
                app.state.workers = workers

                # Auto-sync scheduler: ticks once a minute, enqueues a sync
                # job for any folder_sync_sources row whose auto_sync_hours
                # interval has lapsed since last_synced_at. Same dedup key as
                # the manual /sync/trigger endpoint, so a still-running sync
                # is coalesced.
                from .services import scheduler as auto_sync_scheduler

                app.state.scheduler_task = asyncio.create_task(
                    auto_sync_scheduler.run_forever()
                )

                # CAS garbage collection: frees the text/image blobs that
                # deleted and reindexed files leave at refcount zero.
                if settings.cas_gc_enabled:
                    from .services import cas_gc

                    app.state.cas_gc_task = asyncio.create_task(cas_gc.run_forever())

                # Debounced folder-stats flusher: coalesces the per-file
                # stats recompute during bulk indexing into one publish per
                # folder per tick (see services/folder_stats.py). Only runs in
                # full (non-disable_background) mode; otherwise mark-dirty
                # publishes synchronously.
                from .services.folder_stats import run_stats_flusher

                app.state.stats_flusher_task = asyncio.create_task(
                    run_stats_flusher()
                )
                # ``watcher: false`` = degraded mode: serving + indexing
                # work, but on-disk changes (incl. uploads) won't be seen
                # until the next restart's scan. The SPA surfaces this.
                app.state.startup_status = {
                    "phase": "ready",
                    "ready": True,
                    "watcher": watcher is not None,
                }
                logger.info("background startup complete — indexer ready")
            except Exception:
                logger.exception("background startup failed")
                app.state.startup_status = {"phase": "error", "ready": False}

        if settings.disable_background:
            # Tests / tooling: no watcher runs in this mode by design.
            app.state.startup_status = {
                "phase": "ready", "ready": True, "watcher": False
            }
        else:
            app.state.bg_startup_task = asyncio.create_task(_finish_startup())

        # Run the mounted MCP app's lifespan as well.
        async with mcp_app.router.lifespan_context(mcp_app):
            try:
                yield
            finally:
                import contextlib

                # Stop in-flight assistant turns first: each owns an LLM stream
                # or a Claude Code subprocess that must not outlive the app.
                from .services.assistant.turns import shutdown_turn_runner

                await shutdown_turn_runner()
                # Background startup may still be warming up — stop it first so
                # it doesn't start workers/watcher mid-teardown.
                if getattr(app.state, "bg_startup_task", None) is not None:
                    app.state.bg_startup_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await app.state.bg_startup_task
                if hasattr(app.state, "scheduler_task"):
                    app.state.scheduler_task.cancel()
                    # Awaiting the cancelled task lets it run its own
                    # CancelledError handler; we swallow whatever bubbles
                    # out (CancelledError on success, anything else means
                    # the loop body raised right before cancel).
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await app.state.scheduler_task
                if hasattr(app.state, "cas_gc_task"):
                    app.state.cas_gc_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await app.state.cas_gc_task
                if hasattr(app.state, "stats_flusher_task"):
                    app.state.stats_flusher_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await app.state.stats_flusher_task
                if hasattr(app.state, "workers"):
                    await app.state.workers.stop()
                # The MinerU daemon lives in its own process group; stop it
                # explicitly so an in-flight parse can't outlive the app.
                from .services.parsers.pdf_parser import stop_mineru_daemon

                stop_mineru_daemon()
                # ``watcher`` may be None when it failed to start (degraded
                # mode) — uninstall the default either way.
                if getattr(app.state, "watcher", None) is not None:
                    app.state.watcher.stop()
                if hasattr(app.state, "watcher"):
                    from .services.watcher import uninstall_default

                    uninstall_default()
                # Tear down the managed Qdrant sidecar as part of the normal
                # shutdown path — atexit stays only as a backstop for exits
                # that skip the lifespan. Idempotent no-op for other modes.
                from .services.qdrant_process import stop_managed_qdrant

                stop_managed_qdrant()
                events.uninstall_loop()
                logger.info("Voitta RAG Enterprise stopped")

    # Root /docs, /redoc, /openapi.json are disabled — they'd expose the full
    # API schema unauthenticated. The authed equivalents live at /api/docs
    # and /api/openapi.json (api/routes/docs.py, session or API key).
    app = FastAPI(
        title="Voitta RAG Enterprise",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    _install_openapi_security(app)

    # Signed session cookie — used by the Google login flow to persist the
    # authenticated email across requests. Kept to ``/`` so both REST routes
    # and the SPA itself see it; ``same_site=lax`` lets the OAuth callback
    # redirect carry it on the way back from Google.
    from starlette.middleware.sessions import SessionMiddleware

    settings = get_settings()
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.resolved_session_secret(),
        session_cookie="voitta_session",
        max_age=settings.session_max_age_seconds,
        same_site="lax",        # keep lax — Strict breaks the OAuth callback redirect
        https_only=settings.cookie_secure,  # adds Secure attr; disable only for http://localhost dev
    )

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/health", tags=["health"])
    async def api_health() -> dict:
        """Startup readiness for the SPA. ``ready`` flips true once background
        startup (model warmup + workers) finishes; ``phase`` is a human label
        of the current step while starting. The SPA shows a 'starting up'
        banner until ready."""
        status = getattr(app.state, "startup_status", None) or {
            "phase": "ready", "ready": True, "watcher": True
        }
        return status

    app.include_router(api_router, prefix="/api")
    app.include_router(ws_router)
    app.include_router(assistant_ws_router)

    # MCP under /mcp on the same port. We splice the routes (rather than
    # ``app.mount``) so the canonical URL is /mcp with no trailing-slash
    # redirect. Middleware on the inner app does not run for spliced routes,
    # so we re-apply the bearer-auth bridge at the FastAPI level — but only
    # for ``/mcp`` paths, since the SPA's API uses session cookies.
    from starlette.middleware.base import BaseHTTPMiddleware

    from .mcp_server import BearerAuthMiddleware

    class _McpAuthBridge(BaseHTTPMiddleware):
        """Run BearerAuthMiddleware only for /mcp paths.

        We can't simply ``add_middleware(BearerAuthMiddleware)`` because that
        would also intercept the SPA / REST routes which authenticate via a
        session cookie, not a bearer.
        """

        def __init__(self, app):
            super().__init__(app)
            self._bearer = BearerAuthMiddleware(app)

        async def dispatch(self, request, call_next):
            if not request.url.path.startswith("/mcp"):
                return await call_next(request)
            return await self._bearer.dispatch(request, call_next)

    for route in mcp_app.router.routes:
        app.router.routes.append(route)
    app.add_middleware(_McpAuthBridge)

    if STATIC_DIR.exists():
        # Force the browser to REVALIDATE the SPA on every load instead of
        # serving a stale cached copy. StaticFiles emits etag/last-modified but
        # no Cache-Control, so browsers fall back to heuristic freshness and
        # skip revalidation — which is why a plain reload kept showing old JS
        # and a manual "empty cache" was needed. ``no-cache`` means "you may
        # cache, but always revalidate via the etag first" → a cheap 304 when
        # unchanged, fresh bytes the moment we redeploy. No version-stamping
        # needed, and the desktop app ships new JS on every build.
        class _NoCacheStatic(StaticFiles):
            async def get_response(self, path, scope):
                resp = await super().get_response(path, scope)
                resp.headers["Cache-Control"] = "no-cache"
                return resp

        app.mount("/static", _NoCacheStatic(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        async def root() -> object:
            from fastapi.responses import FileResponse

            return FileResponse(
                STATIC_DIR / "index.html",
                headers={"Cache-Control": "no-cache"},
            )

        @app.get("/favicon.ico", include_in_schema=False)
        async def favicon() -> object:
            # Browsers request /favicon.ico unconditionally even when
            # the page declares a <link rel="icon"> — serve the SVG
            # so the request resolves instead of 404'ing in the
            # console.
            from fastapi.responses import FileResponse

            return FileResponse(
                STATIC_DIR / "favicon.svg", media_type="image/svg+xml"
            )

    return app


app = create_app()
