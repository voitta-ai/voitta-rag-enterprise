"""Application settings loaded from the environment.

All env vars carry the ``VOITTA_`` prefix; see ``.env.example`` for the
full list.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_data_dir() -> Path:
    return Path(os.path.expanduser("~/.voitta-rag-enterprise"))


class Settings(BaseSettings):
    """Environment-driven settings."""

    model_config = SettingsConfigDict(
        env_prefix="VOITTA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Storage
    data_dir: Path = _default_data_dir()
    db_path: Path | None = None
    cas_dir: Path | None = None
    # Three deployment shapes:
    #   * "embedded"   — in-process QdrantClient(path=…). Pure-Python local
    #                    backend: no Docker, no subprocess, but stripped down
    #                    (slower, single-process, no server-side Query API /
    #                    quantization / snapshots).
    #   * "standalone" — connect to an externally-run Qdrant server over
    #                    VOITTA_QDRANT_URL (the Docker / k8s deployment).
    #   * "managed"    — the app spawns the native Qdrant *binary* as a
    #                    localhost subprocess and connects to it over HTTP.
    #                    Full-engine feature parity, no Docker. Hard-fail: if
    #                    the binary is missing or won't become healthy, boot
    #                    crashes — there is NO fallback to embedded.
    qdrant_mode: Literal["embedded", "standalone", "managed"] = "embedded"
    qdrant_url: str | None = None
    qdrant_path: Path | None = None
    # Per-request timeout (seconds) for the HTTP Qdrant client. The client's
    # own default is 5s, which is too aggressive for our ``wait=True`` upsert
    # barrier: under sustained bulk embedding, a single batch's synchronous
    # apply+index ack can briefly exceed 5s and raise httpcore.ReadTimeout,
    # failing an otherwise-fine file (observed on a 395-chunk .md while its
    # siblings with more chunks succeeded). 60s absorbs those load spikes
    # without masking a genuinely wedged Qdrant. Applies to standalone/managed
    # (HTTP) modes; the embedded backend is in-process and ignores it.
    qdrant_timeout_s: float = 60.0
    # managed-mode knobs (ignored unless qdrant_mode="managed").
    # ``qdrant_binary`` is a path or a name resolved on PATH (default
    # "qdrant"). The subprocess binds localhost only; storage defaults to
    # ``data_dir/qdrant_managed`` (kept separate from the embedded backend's
    # ``data_dir/qdrant`` — the on-disk formats are NOT compatible).
    # Ports default to 0 = pick a free ephemeral port at spawn time, which
    # makes adopting a foreign/stale Qdrant on a well-known port impossible.
    # Set explicit ports only when ops need a pinned port; a busy pinned port
    # is then a hard boot error, never silently reused.
    qdrant_binary: str | None = None
    qdrant_managed_host: str = "127.0.0.1"
    qdrant_managed_http_port: int = 0
    qdrant_managed_grpc_port: int = 0
    qdrant_managed_startup_timeout_s: float = 30.0

    # Cloud-local sources (Google Drive mount indexed in place): when False
    # (default), the extract worker refuses to read "dataless" placeholder
    # files — a read would make the provider download the full content
    # synchronously with no timeout, which can freeze the (single-worker)
    # indexing queue on a slow link. Such files are parked as unsupported
    # with a clear reason. True restores download-on-read for deployments
    # that want the whole mount materialized and indexed.
    cloud_materialize_on_index: bool = False

    # Required parent for all user-registered folders. Every folder is created
    # under this path; arbitrary host paths cannot be registered.
    root_path: Path | None = None

    # Network
    port: int = 8000
    mcp_port: int = 8001
    # Public base URL the API is reachable at (e.g. https://enterprise.voitta.ai).
    # Signed asset URLs returned to MCP clients are prefixed with this so the
    # client can fetch them directly; leave unset for local dev (relative
    # ``/api/assets/<token>`` paths). No trailing slash — joined as
    # ``<base>/api/assets/<token>``.
    public_base_url: str | None = None

    # Workers. Hard default = 1.
    #
    # Indexing is fundamentally serial: extract holds _EXTRACT_LOCK for the
    # whole pipeline (PyMuPDF / cairo are not thread-safe at the C level)
    # and gpu_lock serializes every GPU touch. With multiple workers, N-1
    # of them spin idle on claim_one() most of the time; the only effect
    # of a higher count is more memory pressure and the occasional
    # interleaved sync/delete job. The queue + worker structure is kept
    # so jobs survive a uvicorn restart and the UI sees progress events;
    # parallelism in the worker pool itself buys nothing.
    #
    # The UI is unaffected: REST/WS run on the asyncio loop, the worker
    # runs sync code via asyncio.to_thread, and gpu_lock keeps query
    # embeds from competing with extract.
    workers: int | None = None

    # Embedding profile (services/embedding/profiles.py): "gemma2" embeds
    # text and images with EmbeddingGemma-2; "e5-siglip" uses e5-base-v2 +
    # SigLIP-2. Unset = the profile a completed migration recorded, else
    # ``default_embedding_profile`` (the desktop launcher sets e5-siglip).
    # Setting it explicitly against collections built by the other profile
    # makes the app refuse to start instead of mixing vector spaces.
    embedding_profile: Literal["gemma2", "e5-siglip"] | None = None
    default_embedding_profile: Literal["gemma2", "e5-siglip"] = "gemma2"
    # Optional overrides of the active profile's models / version stamps
    # (None = the profile's own). Under gemma2 one model serves both.
    dense_model: str | None = None
    image_model: str | None = None
    dense_version: str | None = None
    image_version: str | None = None
    sparse_model: str = "Qdrant/bm25"
    sparse_version: str = "bm25@1"

    # Largest directory (sum of file sizes, bytes) the zip download will
    # stream; bigger ones answer 413. 0 disables the cap.
    archive_max_bytes: int = 2 * 1024 * 1024 * 1024
    # Largest file the MCP upload_file tool accepts (the bytes travel inside
    # the MCP message, base64 for binaries). Bigger files: REST upload.
    # 0 disables the cap.
    mcp_upload_max_bytes: int = 10 * 1024 * 1024

    # Indexing
    nearby_radius: int = 2
    max_file_bytes: int = 1024 * 1024 * 1024
    # Glob-style patterns matched against any path component. Anything
    # matching is skipped by the watcher, scanner, and the Google Drive
    # connector's enumeration step. Three rough buckets of defaults:
    #
    # 1. Repo / VCS clutter (.git, node_modules, .venv, …) — never
    #    interesting on its own; .git-repo is our internal mirror dir.
    # 2. Voitta sidecars + tempfiles.
    # 3. Media + archive + binary blobs — large, unparseable. Indexing
    #    them costs disk + Qdrant points without yielding RAG content
    #    (audio/video transcripts and PDFs go through their own parsers,
    #    not via passthrough text). On the GD path, skipping at enumerate
    #    time also saves the egress for big mp4s.
    ignore_patterns: str = (
        ".git,node_modules,.DS_Store,__pycache__,.venv,*.tmp,*.part-*,"
        ".git-repo,"
        # Voitta sidecars written by sync connectors. ``_sources.json``
        # carries per-file remote metadata (Drive deep-link tab URL, tab
        # title); ``_timestamps.json`` is the per-file mtime cache the
        # GD connector uses for change detection; ``_sync.lock`` guards
        # concurrent syncs of the same folder. None of these belong in
        # the index — they're internal bookkeeping that mutates on
        # every sync and would otherwise show up in the file tree.
        ".voitta_sources.json,.voitta_timestamps.json,.voitta_sync.lock,"
        ".voitta_nfs_sources.json,.voitta_jira_revisions.json,"
        ".voitta_confluence_revisions.json,"
        # Per-file metadata sidecars — never indexed directly.
        "*.voitta.meta,"
        # Sidecar dir for full Google Sheets workbooks (.xlsx) downloaded
        # alongside the per-sheet markdown summaries. Indexer must NOT
        # see these — the markdown is the searchable representation; the
        # xlsx is retrieved on demand via the voitta_rag_get_workbook
        # MCP tool. Same .voitta_* convention as the other sidecars.
        ".voitta_workbooks,"
        # audio
        "*.mp3,*.m4a,*.wav,*.flac,*.ogg,*.aac,*.opus,*.wma,"
        # video
        "*.mp4,*.mov,*.avi,*.mkv,*.webm,*.wmv,*.flv,*.m4v,*.mpeg,*.mpg,"
        # archives / compressed blobs
        "*.zip,*.tar,*.tar.gz,*.tgz,*.tar.bz2,*.tbz2,*.tar.xz,*.txz,"
        "*.gz,*.bz2,*.xz,*.7z,*.rar,*.lz4,*.zst,"
        # disk images / installers
        "*.iso,*.dmg,*.img,*.pkg,*.deb,*.rpm,*.exe,*.msi,*.apk,*.ipa,"
        # binaries / shared libraries (executable formats vary by platform;
        # globs catch the common build artefacts)
        "*.dll,*.so,*.dylib,*.a,*.o,*.obj,*.class,*.pyc,*.pyo,*.wasm,"
        # heavy ML weights / datasets — useless to chunk as text
        "*.bin,*.safetensors,*.ckpt,*.pth,*.pt,*.onnx,*.h5,*.parquet,"
        "*.arrow,*.feather"
    )

    # PDF parsing (MinerU)
    pdf_pages_per_bucket: int = 20
    # MinerU parse_mode: auto (text layer where usable, OCR elsewhere) |
    # txt (text layer only) | ocr (OCR every page).
    pdf_parse_method: Literal["auto", "txt", "ocr"] = "auto"
    # MinerU tier. ``basic``: layout/OCR/formula/table models, no VLM (~0.9 GB
    # of weights, CUDA/MPS/CPU). ``flash``: the PDF's own text layer only, no
    # models — fast, but scans come out empty. The VLM tiers (standard,
    # advanced) need a VLM endpoint we do not configure, so they are not
    # offered. OCR language is chosen by MinerU (multilingual model); there
    # is no language setting.
    pdf_parse_tier: Literal["flash", "basic"] = "basic"
    # Per-bucket wall-clock budget. MinerU has been observed to wedge in
    # native code on certain PDFs (no GPU activity, no progress logs) — the
    # parent has no way to interrupt that since CPython can't deliver
    # signals into a blocked C thread. We isolate every parse in a long-
    # lived subprocess and kill -9 it when this timeout fires; the offending
    # file is parked as ``state='error'`` and the queue keeps moving.
    # 600s = 10 minutes is generous for a 20-page bucket on a single GPU.
    pdf_parse_timeout_s: int = 600
    # Per-page WebP renders captured for layout context. The LLM already
    # has the per-figure crops + the full markdown; these renders are only
    # for "show me what this page looks like". Long-edge 1024 ≈ ~50 KB/page
    # at quality 75 — good enough for layout reasoning, cheap to store.
    pdf_render_pages: bool = True
    pdf_page_render_long_edge_px: int = 1024
    pdf_page_render_webp_quality: int = 75
    # CAS garbage collection (services/cas_gc.py). Deleting or reindexing a
    # file only decrefs its blobs; this periodic sweep frees the disk once a
    # blob has sat unreferenced for the quiet period. The quiet period is
    # generous because a delete or reindex often brings the same bytes back.
    cas_gc_enabled: bool = True
    cas_gc_interval_s: int = 3600
    cas_gc_quiet_period_s: int = 3600
    # GPU memory (GB) MinerU should assume it has. MinerU sizes its inference
    # batches from the card's TOTAL memory (24 GB -> batch ratio 8), which
    # OOMs when the GPU is shared with other services. A positive value is
    # passed to the MinerU subprocess as MINERU_VIRTUAL_VRAM_SIZE (e.g. 6 ->
    # batch ratio 2: slower, but fits beside other GPU tenants). 0 = let
    # MinerU auto-detect (right for a dedicated GPU).
    mineru_vram_gb: int = 0
    # The MinerU daemon's footprint grows with every page and is never fully
    # returned; left alone the OS kills it mid-parse (rc=-9). Retire it
    # between requests after this many pages, or once it has grown this many
    # GB past its post-warm-up footprint. 0 disables either check.
    mineru_recycle_pages: int = 2000
    mineru_recycle_growth_gb: float = 8.0
    # Test override: when true, the PDF parser returns a deterministic stub
    # without invoking MinerU. Used by the test suite to keep runs fast.
    use_fake_pdf_parser: bool = False

    # Auth
    single_user: bool = False
    dev_user: str | None = None
    users_file: Path = Path("users.txt")

    # Legacy: pre-admin-UI allowlist. No longer consulted by the sign-in
    # gate — admins manage the allowlist via the UI (stored on the data
    # PD, see services/admin_store.py). Kept as a field so existing
    # ``VOITTA_ALLOWED_DOMAINS`` env vars don't blow up Settings init;
    # ignore otherwise.
    allowed_domains: str = ""

    # Comma-separated bootstrap admin emails. Every address listed here
    # is *unconditionally* admitted at sign-in (block-list aside) and
    # gets ``is_admin=True`` stamped on the User row on every login. The
    # purpose is to keep at least one admin able to sign in even when
    # the data-PD allowlists are empty (fresh deploy, lockout recovery).
    # In production this is set per-deploy via Terraform.
    super_admins: str = ""

    # "Sign in with Google" — when both ``google_auth_client_id`` and
    # ``google_auth_client_secret`` are set the API exposes
    # ``/api/auth/login/google`` and the UI renders a sign-in button. The
    # signed session cookie carries the email; ``current_user`` reads it.
    # ``session_secret`` is used to sign the cookie. If unset, a stable random
    # secret is generated and persisted under ``data_dir`` so existing logins
    # survive restarts.
    google_auth_client_id: str | None = None
    google_auth_client_secret: str | None = None
    # Built-in Google Drive OAuth client (NOT the sign-in pair above) —
    # a Desktop-type GCP client shipped with the desktop app so users can
    # connect Drive sync without creating their own GCP project. Baked
    # into the build by desktop/build_app.sh; only honoured in
    # single-user (desktop) mode, where the consent redirect can reach
    # this server on 127.0.0.1. Never sent to the SPA.
    gd_builtin_client_id: str = ""
    gd_builtin_client_secret: str = ""
    # Clerk (clerk.com) Backend API — server-side directory reads (users,
    # organizations, memberships) against https://api.clerk.com/v1. The
    # secret key comes from Clerk Dashboard → Configure → API Keys
    # (``sk_test_…`` for the Development instance, ``sk_live_…`` for
    # Production; each instance has its own users/orgs). Accepted under
    # either the repo-conventional ``VOITTA_CLERK_SECRET_KEY`` or Clerk's
    # own conventional name ``CLERK_SECRET_KEY``. Backend-only secret —
    # never expose it to the SPA.
    clerk_secret_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "VOITTA_CLERK_SECRET_KEY", "CLERK_SECRET_KEY"
        ),
    )
    clerk_api_base: str = "https://api.clerk.com/v1"
    session_secret: str | None = None
    # Fernet key (urlsafe base64, 32 bytes) encrypting secrets stored in the
    # database — today the assistant's LLM credentials. Deliberately NOT
    # derived from ``session_secret``: rotating the cookie secret must not
    # destroy stored credentials. Unset = generated once and persisted at
    # ``data_dir/.secret_key``. See services/secret_box.py.
    secret_key: str | None = None
    # Cookie lifetime for the signed session. 30 days is the same default the
    # voitta-rag app uses; tune via env when stricter rotation is needed.
    session_max_age_seconds: int = 60 * 60 * 24 * 30
    # Adds the Secure attribute to the session cookie. Must be True in any
    # deployment served over HTTPS. Set False only for local dev over plain
    # http://localhost.
    cookie_secure: bool = True
    # Extra origins (comma-separated, e.g. ``https://ui.example.com``)
    # allowed to open the cookie-authenticated WebSockets besides the
    # server's own origin and ``public_base_url``. Needed only when the SPA
    # is served from a different host than the API, or a proxy rewrites
    # the Host header. See api/origin.py.
    ws_allowed_origins: str = ""

    # SQLAlchemy connection pool sizing. Defaults (5 / 10) are SQLAlchemy's
    # baked-in QueuePool defaults — too small for our profile, which races
    # the watcher (1–2 sessions per disk event), the worker pool, REST
    # handlers, and WS-driven refreshes against the same pool. A fresh sync
    # that lands ~800 files exhausted 15 connections in production.
    # 30/60 = up to 90 concurrent connections; SQLite + WAL handles that
    # many readers cheaply (file-descriptor cost only — writes still
    # serialize through busy_timeout). Tune via VOITTA_DB_POOL_* env.
    db_pool_size: int = 30
    db_pool_max_overflow: int = 60
    # Recycle idle pool connections so a long-lived read transaction isn't
    # left pinning the WAL from a checkpoint indefinitely. 30 min is short
    # enough that a stuck reader can't keep the WAL ballooning, long
    # enough that connection turnover stays cheap.
    db_pool_recycle_seconds: int = 1800
    # Pre-ping silently replaces a connection that's been killed
    # underneath us (rare on SQLite, but free insurance).
    db_pool_pre_ping: bool = True

    # In-app assistant — operational limits (deployment policy such as the
    # on/off switch and default model is admin-managed, see
    # services/assistant/policy.py). Concurrent turns across the whole
    # process; tool-call rounds per turn before the turn is stopped; and a
    # wall-clock bound on one turn.
    # Deployment Anthropic API key supplied by the environment (e.g. a
    # Terraform-managed secret). Shown read-only in the UI and used when no
    # deployment key is stored in the DB. Never passed to the Claude
    # subscription engine.
    assistant_api_key: str | None = None
    assistant_max_concurrent_turns: int = 4
    assistant_max_tool_rounds: int = 24
    assistant_turn_timeout_s: float = 900.0

    # Test/dev override: when true, the lifespan does not start the watcher
    # or the worker pool. Production leaves this false.
    disable_background: bool = False

    # When true, the embedding factories return deterministic ``Fake*Embedder``
    # implementations that don't load any models. Used in tests; can also be
    # set in dev to avoid the model-download cost.
    use_fake_embedders: bool = False

    @field_validator("data_dir", "db_path", "cas_dir", "qdrant_path", "root_path", mode="before")
    @classmethod
    def _expand_user(cls, v: Any) -> Any:
        if isinstance(v, str) and v:
            return Path(os.path.expanduser(v))
        return v

    @model_validator(mode="after")
    def _warn_removed_settings(self) -> "Settings":
        if os.environ.get("VOITTA_PDF_LANG"):
            logging.getLogger(__name__).warning(
                "VOITTA_PDF_LANG is no longer used: MinerU 4 picks the OCR "
                "language itself. Remove it from the environment."
            )
        return self

    @model_validator(mode="after")
    def _check_standalone_url(self) -> "Settings":
        if self.qdrant_mode == "standalone" and not self.qdrant_url:
            raise ValueError(
                "VOITTA_QDRANT_URL is required when VOITTA_QDRANT_MODE=standalone"
            )
        return self

    def resolved_db_path(self) -> Path:
        return self.db_path or (self.data_dir / "voitta.db")

    def resolved_cas_dir(self) -> Path:
        return self.cas_dir or (self.data_dir / "cas")

    def resolved_qdrant_path(self) -> Path:
        return self.qdrant_path or (self.data_dir / "qdrant")

    def resolved_qdrant_managed_dir(self) -> Path:
        """Storage dir for the managed Qdrant subprocess.

        Honors the ``qdrant_path`` override when set; otherwise a dedicated
        dir distinct from the embedded backend's (incompatible on-disk format).
        """
        return self.qdrant_path or (self.data_dir / "qdrant_managed")

    def asset_url(self, token: str) -> str:
        """Build the public URL for a signed asset token.

        With ``VOITTA_PUBLIC_BASE_URL`` set, returns an absolute URL
        the MCP client can fetch directly. Without it, returns the
        path only — fine for local dev where the MCP proxy adds the
        host, but breaks remote clients that don't know our hostname.
        """
        path = f"/api/assets/{token}"
        if not self.public_base_url:
            return path
        return self.public_base_url.rstrip("/") + path

    def resolved_workers(self) -> int:
        # Default to a single worker so indexing is strictly serial; opt
        # into more by setting VOITTA_WORKERS explicitly.
        if self.workers and self.workers > 0:
            return self.workers
        return 1

    def ignore_globs(self) -> list[str]:
        return [g.strip() for g in self.ignore_patterns.split(",") if g.strip()]

    def allowed_domain_list(self) -> list[str]:
        """Legacy. Returns the parsed VOITTA_ALLOWED_DOMAINS env var. Not
        consulted by the sign-in gate — kept for back-compat with any code
        still reading it. New callers should use
        ``services.admin_store.list_allowed_domains()`` instead.
        """
        out: list[str] = []
        for raw in self.allowed_domains.split(","):
            d = raw.strip().lower().lstrip("@")
            if d:
                out.append(d)
        return out

    def ws_allowed_origin_list(self) -> list[str]:
        """Normalised (lowercase, no trailing slash) extra WS origins."""
        return [
            o.strip().rstrip("/").lower()
            for o in self.ws_allowed_origins.split(",")
            if o.strip()
        ]

    def super_admin_list(self) -> list[str]:
        """Lowercased emails from VOITTA_SUPER_ADMINS."""
        out: list[str] = []
        for raw in self.super_admins.split(","):
            v = raw.strip().lower()
            if v and "@" in v:
                out.append(v)
        return out

    @property
    def google_auth_enabled(self) -> bool:
        return bool(self.google_auth_client_id and self.google_auth_client_secret)

    @property
    def clerk_enabled(self) -> bool:
        return bool(self.clerk_secret_key)

    def resolved_session_secret(self) -> str:
        """Return the cookie-signing secret, generating + persisting one on
        first use so existing logins survive a restart.

        Generated once per install under ``data_dir/.session_secret``. Treat
        the file like an env-var secret — anyone who can read it can mint
        login cookies.
        """
        if self.session_secret:
            return self.session_secret
        path = self.data_dir / ".session_secret"
        import contextlib
        import secrets

        if path.exists():
            with contextlib.suppress(OSError):
                return path.read_text().strip()
        path.parent.mkdir(parents=True, exist_ok=True)
        secret = secrets.token_urlsafe(64)
        path.write_text(secret)
        with contextlib.suppress(OSError):
            path.chmod(0o600)
        return secret

    def resolved_secret_key(self) -> str:
        """Return the at-rest encryption key, generating + persisting one on
        first use (``data_dir/.secret_key``, 0600).

        Losing this file makes every stored credential undecryptable (they
        must then be re-entered); back it up with the database.
        """
        if self.secret_key:
            return self.secret_key
        import os as _os

        from cryptography.fernet import Fernet

        path = self.data_dir / ".secret_key"
        if path.exists():
            return path.read_text().strip()
        path.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key().decode("ascii")
        # O_EXCL: two processes racing the first boot must not each write a
        # different key — the loser re-reads the winner's.
        try:
            fd = _os.open(path, _os.O_WRONLY | _os.O_CREAT | _os.O_EXCL, 0o600)
        except FileExistsError:
            return path.read_text().strip()
        with _os.fdopen(fd, "w") as f:
            f.write(key)
        return key


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """Clear the cached Settings instance — used by tests."""
    get_settings.cache_clear()
