"""Database engine, session factory, and one-shot init."""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from ..config import get_settings

logger = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    """Lazy-init the engine. Sets WAL + foreign-key pragmas on every connection."""
    global _engine, _SessionLocal
    if _engine is None:
        settings = get_settings()
        db_path = settings.resolved_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(
            f"sqlite:///{db_path}",
            # ``timeout`` is the SQLite busy-timeout (seconds): when a
            # writer finds the DB locked, it waits up to this long for the
            # holder to commit instead of erroring instantly. The Python
            # sqlite3 default of 5s is not enough for our worker —
            # ``_commit_indexing`` writes hundreds of rows in one
            # transaction (chunks + figures + page renders for a long
            # PDF), and the watcher thread that races a fresh-file INSERT
            # into the same window otherwise hits "database is locked".
            connect_args={"check_same_thread": False, "timeout": 30},
            # Pool sizing — see Settings.db_pool_* for the rationale.
            # Default SQLAlchemy QueuePool is 5+10 which is too small for
            # our watcher/worker/REST/WS concurrency under any real load.
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_pool_max_overflow,
            pool_recycle=settings.db_pool_recycle_seconds,
            pool_pre_ping=settings.db_pool_pre_ping,
            future=True,
        )
        _register_pragmas(_engine)
        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    if _SessionLocal is None:
        get_engine()
    assert _SessionLocal is not None
    return _SessionLocal


@contextmanager
def session_scope() -> Iterator[Session]:
    """Auto-commit on success, rollback on exception."""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def init_db() -> None:
    """Apply ``schema.sql`` and run any forward-only migrations.

    The migration block only handles columns we add to existing tables.
    SQLite's ``ADD COLUMN`` is idempotent here because we check
    ``PRAGMA table_info`` first, so running this on a fresh DB or an
    already-migrated DB is a no-op.
    """
    engine = get_engine()
    sql = SCHEMA_PATH.read_text()
    raw_conn: sqlite3.Connection = engine.raw_connection()
    try:
        raw_conn.executescript(sql)
        _ensure_column(raw_conn, "users", "is_admin", "INTEGER NOT NULL DEFAULT 0")
        # MCP file-management switch per API key; 0 = off (tools hidden).
        _ensure_column(
            raw_conn, "api_keys", "mcp_file_access", "INTEGER NOT NULL DEFAULT 0"
        )
        # Multi-account users: rebuild the table when the legacy email-UNIQUE
        # constraint is still present (fresh DBs are born with the new shape
        # via schema.sql). Must run before anything inserts a second account
        # for an email.
        _migrate_users_accounts(raw_conn)
        # 'figure' default keeps every legacy row classified as a cropped
        # extract; 'page_render' is reserved for the per-page WebP rasters
        # the PDF parser now emits.
        _ensure_column(raw_conn, "images", "kind", "TEXT NOT NULL DEFAULT 'figure'")
        raw_conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_images_kind ON images(file_id, kind, page)"
        )
        # NFS connector: per-folder subpath under the admin-set root.
        # Default NULL is safe — existing rows are github/google_drive
        # and never read this column.
        _ensure_column(raw_conn, "folder_sync_sources", "nfs_subpath", "TEXT")
        # Google Drive OAuth loopback flag. When set, the redirect URI
        # is built as http://localhost:53682/... so admins can register
        # a localhost-loopback URL in GCP (and run a small local nginx
        # that proxies the callback back here). Default 0 = use the
        # original behaviour (redirect to the server's own host).
        _ensure_column(
            raw_conn,
            "folder_sync_sources",
            "gd_use_loopback",
            "INTEGER NOT NULL DEFAULT 0",
        )
        # Built-in Drive OAuth client (desktop): creds come from
        # VOITTA_GD_BUILTIN_CLIENT_ID/SECRET instead of the row. Default
        # 0 = row-supplied credentials, the original behaviour.
        _ensure_column(
            raw_conn,
            "folder_sync_sources",
            "gd_use_builtin",
            "INTEGER NOT NULL DEFAULT 0",
        )
        # Ingest files shared *directly* with the credential in addition to
        # walking the configured roots. A folder walk can only ever see
        # children of a readable parent, so a file someone shares one-by-one
        # is unreachable no matter that the credential can read it. Default
        # 0 because "Shared with me" also collects unrelated documents —
        # this has to be a deliberate per-source choice, not a surprise.
        _ensure_column(
            raw_conn,
            "folder_sync_sources",
            "gd_shared_with_me",
            "INTEGER NOT NULL DEFAULT 0",
        )
        # Files-only Drive sync: skip native Docs/Sheets/Slides/Forms so a
        # project that hasn't enabled those APIs can still sync binary
        # files. Default 0 = export native files too. NULL-safe for
        # existing github/nfs/sharepoint rows that never read it.
        _ensure_column(
            raw_conn,
            "folder_sync_sources",
            "gd_files_only",
            "INTEGER NOT NULL DEFAULT 0",
        )
        # Microsoft (SharePoint + Teams) — shared auth columns plus the
        # per-connector specifics. Defaults are NULL/0 so existing
        # github/google_drive/nfs rows stay untouched.
        for col, decl in (
            ("ms_tenant_id", "TEXT"),
            ("ms_client_id", "TEXT"),
            ("ms_client_secret", "TEXT"),
            ("ms_cert_pem", "TEXT"),
            ("ms_auth_method", "TEXT"),
            ("ms_refresh_token", "TEXT"),
            ("ms_use_loopback", "INTEGER NOT NULL DEFAULT 0"),
            ("sp_selected_sites", "TEXT"),
            ("sp_all_sites", "INTEGER NOT NULL DEFAULT 0"),
            ("tm_user_mode", "TEXT"),
            ("tm_user_id", "TEXT"),
            ("tm_include_attended", "INTEGER NOT NULL DEFAULT 1"),
        ):
            _ensure_column(raw_conn, "folder_sync_sources", col, decl)
        # Microsoft auth providers need a tenant_id alongside the
        # (client_id, client_secret) pair. NULL-safe default keeps existing
        # Google/GitHub rows untouched.
        _ensure_column(
            raw_conn, "auth_providers", "tenant_id", "TEXT NOT NULL DEFAULT ''"
        )
        # NFS multi-subpath. JSON array of POSIX paths. Default NULL is
        # safe — code reads nfs_subpath as a fallback when this is empty.
        _ensure_column(raw_conn, "folder_sync_sources", "nfs_subpaths", "TEXT")
        # Job result summary (JSON) surfaced in the Jobs panel's expandable
        # detail; NULL for jobs that report nothing / predate this column.
        _ensure_column(raw_conn, "jobs", "result", "TEXT")
        # Source-object provenance (JSON) captured at sync time → meta_* Qdrant
        # payload. NULL for non-synced files / rows predating this column.
        _ensure_column(raw_conn, "files", "source_meta", "TEXT")
        # Google Drive local-sync (desktop, no-credentials): the signed-in
        # account email and the chosen subtree path under
        # ~/Library/CloudStorage. NULL-safe for all existing rows.
        _ensure_column(raw_conn, "folder_sync_sources", "gdl_account", "TEXT")
        _ensure_column(raw_conn, "folder_sync_sources", "gdl_path", "TEXT")
        # JSON array of selected subtree paths (multi-select). NULL-safe; code
        # falls back to the single gdl_path when this is empty.
        _ensure_column(raw_conn, "folder_sync_sources", "gdl_paths", "TEXT")
        # Linked folder (indexed in place): the linked directory (mirrors
        # folder.path) and a JSON array of extra ignore patterns. NULL-safe;
        # no existing row is local_link.
        _ensure_column(raw_conn, "folder_sync_sources", "ll_path", "TEXT")
        _ensure_column(raw_conn, "folder_sync_sources", "ll_ignore", "TEXT")
        # Jira sync. base_url + auth_method ("cloud"|"server") + email/token,
        # plus the per-folder project selection (JSON array of {key,name}) and
        # an "all projects" flag. Optional jira_jql is a power-user filter
        # override. NULL/0 defaults keep every existing row untouched.
        for col, decl in (
            ("jira_base_url", "TEXT"),
            ("jira_auth_method", "TEXT"),
            ("jira_email", "TEXT"),
            ("jira_token", "TEXT"),
            ("jira_selected_projects", "TEXT"),
            ("jira_all_projects", "INTEGER NOT NULL DEFAULT 0"),
            ("jira_jql", "TEXT"),
            ("jira_updated_since", "TEXT"),
        ):
            _ensure_column(raw_conn, "folder_sync_sources", col, decl)
        # Shared company sync credential reference. Plain INTEGER here (no FK
        # clause — SQLite ADD COLUMN can't enforce it retroactively and the
        # delete route refuses to remove referenced credentials anyway);
        # fresh DBs get the REFERENCES from schema.sql. NULL = inline auth,
        # the original behaviour.
        _ensure_column(raw_conn, "folder_sync_sources", "gd_credential_id", "INTEGER")
        # Confluence — same Cloud/Server auth split as Jira, plus the per-folder
        # space selection (JSON array of {key,name}), an "all spaces" flag, and
        # an optional CQL filter. NULL/0 defaults keep existing rows untouched.
        for col, decl in (
            ("cf_base_url", "TEXT"),
            ("cf_auth_method", "TEXT"),
            ("cf_email", "TEXT"),
            ("cf_token", "TEXT"),
            ("cf_selected_spaces", "TEXT"),
            ("cf_all_spaces", "INTEGER NOT NULL DEFAULT 0"),
            ("cf_cql", "TEXT"),
            ("cf_updated_since", "TEXT"),
        ):
            _ensure_column(raw_conn, "folder_sync_sources", col, decl)
        raw_conn.commit()
    finally:
        raw_conn.close()


def _migrate_users_accounts(conn: sqlite3.Connection) -> None:
    """Rebuild ``users`` into the multi-account shape (one row per
    (email, company_id) pair, no bare-email UNIQUE).

    Trigger is the presence of the legacy column-level UNIQUE on email —
    detected via the auto-index SQLite creates for it — NOT a missing
    company column: ADD COLUMN alone would leave the old constraint in
    place and the first second-account insert would blow up. Idempotent:
    fresh DBs (born from the new schema.sql) and already-migrated DBs
    have a multi-column unique index instead and are skipped.

    SQLite can't drop a constraint, so this is the standard rebuild dance.
    A timestamped backup copy of the DB file is written next to it first;
    existing rows become the users' Personal accounts (company_id='').
    """
    def _is_legacy_email_unique(row: tuple) -> bool:
        # (seq, name, unique, origin, partial): origin 'u' = UNIQUE clause.
        # Legacy = a SINGLE-column unique on email. The new shape's
        # UNIQUE(email, company_id) also starts with email — requiring
        # exactly one column keeps this from re-triggering every boot.
        if row[3] != "u":
            return False
        cols = conn.execute(f"PRAGMA index_info({row[1]!r})").fetchall()
        return len(cols) == 1 and cols[0][2] == "email"

    legacy_unique = any(
        _is_legacy_email_unique(row)
        for row in conn.execute("PRAGMA index_list(users)").fetchall()
    )
    if not legacy_unique:
        return

    # Best-effort file backup before the rebuild (skips :memory: engines).
    import shutil
    import time as _time

    db_file = conn.execute("PRAGMA database_list").fetchall()[0][2]
    if db_file:
        backup = f"{db_file}.bak-accounts-{int(_time.time())}"
        with contextlib.suppress(OSError):
            shutil.copy2(db_file, backup)
            logger.info("users migration: backed up DB to %s", backup)

    logger.info("users migration: rebuilding users table for multi-account")
    _ensure_column(conn, "users", "company_id", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "users", "company_name", "TEXT NOT NULL DEFAULT ''")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN")
        conn.execute(
            """
            CREATE TABLE users_new (
                id           INTEGER PRIMARY KEY,
                email        TEXT NOT NULL,
                company_id   TEXT NOT NULL DEFAULT '',
                company_name TEXT NOT NULL DEFAULT '',
                display_name TEXT,
                is_admin     INTEGER NOT NULL DEFAULT 0,
                created_at   INTEGER NOT NULL,
                UNIQUE (email, company_id)
            )
            """
        )
        conn.execute(
            "INSERT INTO users_new (id, email, company_id, company_name,"
            " display_name, is_admin, created_at)"
            " SELECT id, email, company_id, company_name, display_name,"
            " is_admin, created_at FROM users"
        )
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_new RENAME TO users")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """Add ``column`` to ``table`` if it isn't already there.

    SQLite supports ALTER TABLE ADD COLUMN with a default value; that's
    enough for the columns we add. Anything more complex (drop, rename,
    type change) would need the table-rebuild dance and we'd graduate to
    Alembic before reaching for that.
    """
    cur = conn.execute(f"PRAGMA table_info({table})")
    have = {row[1] for row in cur.fetchall()}
    if column in have:
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def reset_engine_cache() -> None:
    """Test helper: dispose the engine, force re-init on next call."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None


def _register_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn: Any, _record: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        # Belt-and-suspenders for the connect_args timeout above: if a
        # connection is opened through a path that doesn't honour the
        # SQLAlchemy connect_args (raw_connection() outside this engine,
        # for instance), this PRAGMA still wires the same wait.
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()
