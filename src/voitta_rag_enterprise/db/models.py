"""SQLAlchemy models for the SQLite metadata store.

Schema source of truth is ``schema.sql``. These models cover the tables touched
by Stage 1; later stages add ``Chunk``, ``Image``, ``ChunkImageLink``, ``FileAcl``,
``FolderAcl``, etc. Indexes and unique constraints are declared in SQL only;
SQLAlchemy is used for ORM access, not for DDL generation.

Time conventions:
- ``*_at`` columns are Unix epoch seconds (``int(time.time())``).
- ``mtime_ns`` is nanoseconds (matches ``os.stat().st_mtime_ns``).
"""

from __future__ import annotations

import time

from sqlalchemy import ForeignKey
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _now_s() -> int:
    return int(time.time())


class User(Base):
    """One row per ACCOUNT — (email, company_id) — not per person.

    ``company_id`` is '' for the reserved Personal account or a Clerk org
    id ('org_…') for a company account; ``company_name`` is display-only,
    refreshed from Clerk at login. Admin status is person-level by
    convention: check/stamp every row sharing the email (api/deps.py).
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str]
    company_id: Mapped[str] = mapped_column(default="")
    company_name: Mapped[str] = mapped_column(default="")
    display_name: Mapped[str | None] = mapped_column(default=None)
    is_admin: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[int] = mapped_column(default=_now_s)


class Folder(Base):
    __tablename__ = "folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    path: Mapped[str]
    display_name: Mapped[str]
    source_type: Mapped[str] = mapped_column(default="filesystem")
    source_config: Mapped[str | None] = mapped_column(default=None)
    enabled: Mapped[bool] = mapped_column(default=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    shared: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[int] = mapped_column(default=_now_s)


class File(Base):
    __tablename__ = "files"

    id: Mapped[int] = mapped_column(primary_key=True)
    folder_id: Mapped[int] = mapped_column(ForeignKey("folders.id", ondelete="CASCADE"))
    rel_path: Mapped[str]
    file_cas_id: Mapped[str | None] = mapped_column(default=None)
    size_bytes: Mapped[int | None] = mapped_column(default=None)
    mtime_ns: Mapped[int | None] = mapped_column(default=None)
    added_at: Mapped[int] = mapped_column(default=_now_s)
    last_seen_at: Mapped[int] = mapped_column(default=_now_s)
    last_indexed_at: Mapped[int | None] = mapped_column(default=None)
    state: Mapped[str] = mapped_column(default="pending")
    pending_embeds: Mapped[int] = mapped_column(default=0)
    embed_round: Mapped[int] = mapped_column(default=0)
    source_url: Mapped[str | None] = mapped_column(default=None)
    tab: Mapped[str | None] = mapped_column(default=None)
    # JSON blob of source-object provenance captured at sync time (owner /
    # creator / last editor / who-shared-the-root + created/modified epochs).
    # Spread into the Qdrant payload as flat ``meta_*`` fields at index time.
    # NULL for non-synced files and rows synced before this was added.
    source_meta: Mapped[str | None] = mapped_column(default=None)
    error: Mapped[str | None] = mapped_column(default=None)


class CasRef(Base):
    __tablename__ = "cas_refs"

    cas_id: Mapped[str] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(primary_key=True)  # composite PK with cas_id
    refcount: Mapped[int] = mapped_column(default=0)
    last_decref_at: Mapped[int | None] = mapped_column(default=None)


class Chunk(Base):
    __tablename__ = "chunks"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"))
    chunk_index: Mapped[int]
    chunk_hash: Mapped[str]
    text: Mapped[str]
    char_start: Mapped[int | None] = mapped_column(default=None)
    char_end: Mapped[int | None] = mapped_column(default=None)
    created_at: Mapped[int] = mapped_column(default=_now_s)


class Image(Base):
    __tablename__ = "images"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"))
    image_index: Mapped[int]
    image_cas_id: Mapped[str]
    anchor_chunk: Mapped[int | None] = mapped_column(default=None)
    page: Mapped[int | None] = mapped_column(default=None)
    width: Mapped[int | None] = mapped_column(default=None)
    height: Mapped[int | None] = mapped_column(default=None)
    mime: Mapped[str | None] = mapped_column(default=None)
    # 'figure' (cropped extract, embedded for image search) or
    # 'page_render' (full-page raster, layout context only — no embed).
    kind: Mapped[str] = mapped_column(default="figure")
    created_at: Mapped[int] = mapped_column(default=_now_s)


class ChunkImageLink(Base):
    __tablename__ = "chunk_image_links"

    chunk_id: Mapped[int] = mapped_column(
        ForeignKey("chunks.id", ondelete="CASCADE"), primary_key=True
    )
    image_id: Mapped[int] = mapped_column(
        ForeignKey("images.id", ondelete="CASCADE"), primary_key=True
    )
    distance: Mapped[int]


class FolderAcl(Base):
    __tablename__ = "folder_acl"

    folder_id: Mapped[int] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )


class FolderGroupAcl(Base):
    """Folder shared to a group — every member can view.

    Evaluated at query time via ``user_groups``, so membership changes
    apply immediately. One layer of the visibility UNION (independent of
    ``folders.shared`` and ``folder_acl``).
    """

    __tablename__ = "folder_group_acl"

    folder_id: Mapped[int] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )


class FolderEmailAcl(Base):
    """Folder shared to an EMAIL (lowercase), not an account id.

    Matched against the viewer's email at query time: works for addresses
    that haven't signed up yet (pending — access materialises on first
    sign-in), spans all accounts carrying the email, and is deliberately
    NOT restricted to the owner's org.
    """

    __tablename__ = "folder_email_acl"

    folder_id: Mapped[int] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), primary_key=True
    )
    email: Mapped[str] = mapped_column(primary_key=True)


class FolderDirMeta(Base):
    """Optional description for a folder (``subpath=''``) or a subfolder.

    Embedded into a synthetic ``folder_card`` point in the Qdrant chunks
    collection so folder names + descriptions participate in hybrid search.
    """

    __tablename__ = "folder_dir_meta"

    folder_id: Mapped[int] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), primary_key=True
    )
    subpath: Mapped[str] = mapped_column(primary_key=True, default="")
    description: Mapped[str] = mapped_column(default="")
    updated_at: Mapped[int] = mapped_column(default=_now_s, onupdate=_now_s)


class FolderUserSettings(Base):
    """Per-user, per-folder MCP-search opt-out. ``active=False`` excludes
    this folder from the user's MCP search queries. Missing row = active.
    """

    __tablename__ = "folder_user_settings"

    folder_id: Mapped[int] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    active: Mapped[bool] = mapped_column(default=True)


class FileAcl(Base):
    __tablename__ = "file_acl"

    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )


class FolderSyncSource(Base):
    __tablename__ = "folder_sync_sources"

    folder_id: Mapped[int] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), primary_key=True
    )
    source_type: Mapped[str]
    # GitHub
    gh_repo: Mapped[str | None] = mapped_column(default=None)
    gh_path: Mapped[str | None] = mapped_column(default=None)
    gh_branches: Mapped[str | None] = mapped_column(default=None)  # JSON array
    gh_all_branches: Mapped[bool] = mapped_column(default=False)
    gh_extended: Mapped[bool] = mapped_column(default=False)
    gh_auth_method: Mapped[str | None] = mapped_column(default=None)
    gh_username: Mapped[str | None] = mapped_column(default=None)
    gh_pat: Mapped[str | None] = mapped_column(default=None)
    gh_token: Mapped[str | None] = mapped_column(default=None)
    # Google Drive
    gd_client_id: Mapped[str | None] = mapped_column(default=None)
    gd_client_secret: Mapped[str | None] = mapped_column(default=None)
    gd_refresh_token: Mapped[str | None] = mapped_column(default=None)
    gd_service_account_json: Mapped[str | None] = mapped_column(default=None)
    gd_folder_id: Mapped[str | None] = mapped_column(default=None)
    # When True the OAuth redirect URI is built as
    # http://localhost:53682/api/sync/oauth/google/callback — admins can
    # then register only a localhost URL in GCP without exposing the
    # Voitta hostname. A small nginx bridge running on the admin's box
    # proxies the callback back to this server.
    gd_use_loopback: Mapped[bool] = mapped_column(default=False)
    # When True the OAuth client_id/secret come from the deploy's built-in
    # Desktop-app client (VOITTA_GD_BUILTIN_CLIENT_ID/SECRET — baked into
    # the desktop build) instead of this row. Desktop/single-user only:
    # the consent redirect targets 127.0.0.1, which only works when the
    # browser and server share a machine.
    gd_use_builtin: Mapped[bool] = mapped_column(default=False)
    # When True, sync downloads only ordinary binary files (PDF, DOCX,
    # images, …) and skips Google-native Docs/Sheets/Slides/Forms. Lets
    # sync run when the project hasn't enabled the Docs/Sheets/Slides/Forms
    # APIs (only the Drive API is then required). Default 0 = export
    # native files too (the all-or-nothing preflight applies).
    gd_files_only: Mapped[bool] = mapped_column(default=False)
    gd_shared_with_me: Mapped[bool] = mapped_column(default=False)
    # Shared company credential (sync_credentials.id). When set, the inline
    # gd_client_id/secret/refresh_token/service_account_json above are
    # ignored — auth resolves from the credential, including the refresh
    # token, so one consent serves every folder referencing it.
    gd_credential_id: Mapped[int | None] = mapped_column(default=None)
    # Microsoft (shared by ``sharepoint`` and ``teams`` source types).
    # ``ms_auth_method`` is one of: "oauth" (delegated, refresh-token),
    # "app_secret" (client-credentials with a client_secret), "app_cert"
    # (client-credentials with a PEM private key). For oauth we also
    # store ms_refresh_token; for app_* the tenant-wide app credentials
    # are enough to mint tokens on demand.
    ms_tenant_id: Mapped[str | None] = mapped_column(default=None)
    ms_client_id: Mapped[str | None] = mapped_column(default=None)
    ms_client_secret: Mapped[str | None] = mapped_column(default=None)
    ms_cert_pem: Mapped[str | None] = mapped_column(default=None)
    ms_auth_method: Mapped[str | None] = mapped_column(default=None)
    ms_refresh_token: Mapped[str | None] = mapped_column(default=None)
    # Same loopback story as gdrive: when True the OAuth redirect is
    # http://localhost:53682/api/sync/oauth/microsoft/callback so admins
    # only register a localhost URL in Azure AD.
    ms_use_loopback: Mapped[bool] = mapped_column(default=False)
    # SharePoint-specific. ``sp_selected_sites`` is a JSON array of
    # ``{"id": str, "displayName": str, "webUrl": str}``; ignored when
    # ``sp_all_sites`` is True (then every accessible site is synced).
    sp_selected_sites: Mapped[str | None] = mapped_column(default=None)
    sp_all_sites: Mapped[bool] = mapped_column(default=False)
    # Teams-specific. ``tm_user_mode`` is "me" (delegated only) or
    # "specific" (one mailbox) or "all_users" (every user in tenant —
    # app-only). ``tm_user_id`` is required for "specific".
    # ``tm_include_attended`` adds /communications/callRecords lookup
    # so meetings the user only attended (not organized) are captured.
    tm_user_mode: Mapped[str | None] = mapped_column(default=None)
    tm_user_id: Mapped[str | None] = mapped_column(default=None)
    tm_include_attended: Mapped[bool] = mapped_column(default=True)
    # NFS — admin sets the root via settings, user picks one or more
    # subpaths under it via the sync UI's tree picker.
    # ``nfs_subpaths`` is a JSON array of POSIX paths *relative* to the
    # root (never absolute, never with ``..``). The legacy
    # ``nfs_subpath`` column held a single value; it's auto-migrated
    # into a one-element array on first read and kept as a fallback
    # source-of-truth for one release before removal.
    nfs_subpath: Mapped[str | None] = mapped_column(default=None)
    nfs_subpaths: Mapped[str | None] = mapped_column(default=None)
    # Google Drive local-sync (desktop, no-credentials). The folder's ``path``
    # is the account MOUNT root (~/Library/CloudStorage/GoogleDrive-<email>);
    # ``gdl_paths`` is a JSON array of the selected subtree absolute paths under
    # it. The scanner enumerates only those subtrees but numbers each file's
    # rel_path relative to the mount, so the Drive's folder structure is mirrored
    # under this folder (buildTree synthesises the parent dirs). Read-only: we
    # never download or write into the Drive. ``gdl_path`` is the legacy
    # single-folder column, still read as a fallback.
    gdl_account: Mapped[str | None] = mapped_column(default=None)
    gdl_path: Mapped[str | None] = mapped_column(default=None)
    gdl_paths: Mapped[str | None] = mapped_column(default=None)  # JSON list
    # Linked folder (index in place, nothing copied). ``ll_path`` mirrors
    # ``folder.path`` — the linked directory — so the row is self-describing
    # for ``build_out`` / ``resolve_config`` (which by contract read only the
    # row), the same arrangement as ``gdl_path`` for the Drive mount.
    # ``ll_ignore`` is a JSON array of extra ignore patterns (path-segment
    # names / globs) applied on top of the global list for this folder only.
    ll_path: Mapped[str | None] = mapped_column(default=None)
    ll_ignore: Mapped[str | None] = mapped_column(default=None)  # JSON list
    # Jira. ``jira_auth_method`` is "cloud" (HTTP Basic with email:api_token,
    # ``*.atlassian.net`` / REST v3) or "server" (Bearer PAT, Server/Data
    # Center / REST v2) — set explicitly so on-prem instances on custom
    # domains work without URL guessing. ``jira_selected_projects`` is a JSON
    # array of ``{"key": str, "name": str}``; ignored when ``jira_all_projects``
    # is True (then every accessible project is synced). ``jira_jql`` is an
    # optional power-user filter ANDed onto the project selection.
    jira_base_url: Mapped[str | None] = mapped_column(default=None)
    jira_auth_method: Mapped[str | None] = mapped_column(default=None)
    jira_email: Mapped[str | None] = mapped_column(default=None)
    jira_token: Mapped[str | None] = mapped_column(default=None)
    jira_selected_projects: Mapped[str | None] = mapped_column(default=None)
    jira_all_projects: Mapped[bool] = mapped_column(default=False)
    jira_jql: Mapped[str | None] = mapped_column(default=None)
    # Recency floor (YYYY-MM-DD): only issues updated on/after this date are
    # synced. NULL ⇒ the connector's built-in default (ISSUES_UPDATED_SINCE).
    jira_updated_since: Mapped[str | None] = mapped_column(default=None)
    # Confluence. Same Cloud/Server auth split as Jira (``cf_auth_method`` is
    # "cloud" — Basic email:api_token, ``/wiki/rest/api`` — or "server" — Bearer
    # PAT, ``/rest/api``). ``cf_selected_spaces`` is a JSON array of
    # ``{"key": str, "name": str}``; ignored when ``cf_all_spaces`` is True (then
    # every accessible global space is synced). ``cf_cql`` is an optional
    # power-user filter ANDed onto the space + recency clauses.
    cf_base_url: Mapped[str | None] = mapped_column(default=None)
    cf_auth_method: Mapped[str | None] = mapped_column(default=None)
    cf_email: Mapped[str | None] = mapped_column(default=None)
    cf_token: Mapped[str | None] = mapped_column(default=None)
    cf_selected_spaces: Mapped[str | None] = mapped_column(default=None)
    cf_all_spaces: Mapped[bool] = mapped_column(default=False)
    cf_cql: Mapped[str | None] = mapped_column(default=None)
    # Recency floor (YYYY-MM-DD): only pages modified on/after this date are
    # synced. NULL ⇒ the connector's built-in default (PAGES_UPDATED_SINCE).
    cf_updated_since: Mapped[str | None] = mapped_column(default=None)
    # Status
    sync_status: Mapped[str] = mapped_column(default="idle")
    sync_error: Mapped[str | None] = mapped_column(default=None)
    last_synced_at: Mapped[int | None] = mapped_column(default=None)
    # Periodic auto-sync (driven by services.scheduler).
    auto_sync_enabled: Mapped[bool] = mapped_column(default=False)
    auto_sync_hours: Mapped[int] = mapped_column(default=6)
    created_at: Mapped[int] = mapped_column(default=_now_s)
    updated_at: Mapped[int] = mapped_column(default=_now_s, onupdate=_now_s)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE")
    )
    name: Mapped[str]
    prefix: Mapped[str]
    key_hash: Mapped[str]
    created_at: Mapped[int] = mapped_column(default=_now_s)
    last_used_at: Mapped[int | None] = mapped_column(default=None)
    # MCP file tools for this key; off = the tools aren't even listed.
    mcp_file_access: Mapped[bool] = mapped_column(default=False)


class ApiKeyFolder(Base):
    """A folder an API key may modify through the MCP file tools."""

    __tablename__ = "api_key_folders"

    key_id: Mapped[int] = mapped_column(
        ForeignKey("api_keys.id", ondelete="CASCADE"), primary_key=True
    )
    folder_id: Mapped[int] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), primary_key=True
    )


class SyncCredential(Base):
    """Company-scoped reusable sync credential.

    ``kind`` decides which fields matter: ``google_oauth_client`` uses
    ``client_id``/``client_secret`` (+ ``refresh_token`` once consent has
    been granted — stored HERE so one consent serves every folder that
    references the credential); ``google_service_account`` uses
    ``service_account_json``. Deliberately no per-credential ACL: every
    member of ``company_id`` can list and use it (mirrors company_api_keys;
    external gateways like Agnitio gate management on their side).
    """

    __tablename__ = "sync_credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[str] = mapped_column(default="")
    kind: Mapped[str]
    label: Mapped[str] = mapped_column(default="")
    client_id: Mapped[str] = mapped_column(default="")
    client_secret: Mapped[str] = mapped_column(default="")
    service_account_json: Mapped[str] = mapped_column(default="")
    refresh_token: Mapped[str] = mapped_column(default="")
    connected_email: Mapped[str] = mapped_column(default="")
    created_by: Mapped[str] = mapped_column(default="")
    created_at: Mapped[int] = mapped_column(default=_now_s)
    updated_at: Mapped[int] = mapped_column(default=_now_s)


class CompanyApiKey(Base):
    """Company-scoped API key (``cvk_…``).

    ``company_id`` is a Clerk org id ('org_…') or '' for the native
    deployment space. Unlike personal keys, the key alone is not an
    identity — requests must pair it with a user email, verified against
    the scope at request time (see api/routes/company_keys.py).
    """

    __tablename__ = "company_api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[str] = mapped_column(default="")
    company_name: Mapped[str] = mapped_column(default="")
    name: Mapped[str]
    prefix: Mapped[str]
    key_hash: Mapped[str]
    created_by: Mapped[str] = mapped_column(default="")
    created_at: Mapped[int] = mapped_column(default=_now_s)
    last_used_at: Mapped[int | None] = mapped_column(default=None)


class AuthProvider(Base):
    """Admin-managed list of OAuth provider credentials.

    Each row is one ``(provider, client_id, client_secret)`` triple plus
    a label and an enabled flag. Two rows for the same provider are
    intentionally allowed (e.g. two Google clients) — the only uniqueness
    is the primary key. Login flow currently consumes only Google rows
    where ``enabled=True``; Microsoft / GitHub are accepted as values but
    not yet wired anywhere.

    Bootstrap: on every startup the lifespan upserts a row for the
    ``VOITTA_GOOGLE_AUTH_CLIENT_ID``/``_SECRET`` pair so an .env-managed
    deployment always has at least one entry. Deleting that row in the
    UI only sticks until the next restart, by design — to truly remove
    it, drop the env vars too.
    """

    __tablename__ = "auth_providers"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str]  # "google" | "microsoft" | "github" | …
    label: Mapped[str] = mapped_column(default="")
    client_id: Mapped[str]
    client_secret: Mapped[str] = mapped_column(default="")
    # Required for Microsoft (Azure AD tenant id or `*.onmicrosoft.com`
    # domain); ignored for Google/GitHub. Stored on the same row so the
    # sync UI's provider picker can prefill all three fields in one click.
    tenant_id: Mapped[str] = mapped_column(default="")
    enabled: Mapped[bool] = mapped_column(default=True)
    # Marker for rows seeded by the .env bootstrap. Used only to log when a
    # missing seed-row gets re-created on the next restart; not exposed
    # to the API today.
    source: Mapped[str] = mapped_column(default="user")  # "user" | "env"
    created_at: Mapped[int] = mapped_column(default=_now_s)
    updated_at: Mapped[int] = mapped_column(default=_now_s)


class CollectionMeta(Base):
    """Which embedding profile built a Qdrant collection (see schema.sql)."""

    __tablename__ = "collection_meta"

    collection_name: Mapped[str] = mapped_column(primary_key=True)
    profile: Mapped[str]
    dense_model: Mapped[str | None] = mapped_column(default=None)
    image_model: Mapped[str | None] = mapped_column(default=None)
    dim: Mapped[int]
    created_at: Mapped[int] = mapped_column(default=_now_s)


class AppSetting(Base):
    """Deployment-wide persisted setting (see schema.sql)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]
    updated_at: Mapped[int] = mapped_column(default=_now_s)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
    payload: Mapped[str]
    state: Mapped[str] = mapped_column(default="queued")
    priority: Mapped[int] = mapped_column(default=0)
    attempts: Mapped[int] = mapped_column(default=0)
    dedup_key: Mapped[str | None] = mapped_column(default=None)
    error: Mapped[str | None] = mapped_column(default=None)
    enqueued_at: Mapped[int] = mapped_column(default=_now_s)
    started_at: Mapped[int | None] = mapped_column(default=None)
    finished_at: Mapped[int | None] = mapped_column(default=None)
    # JSON summary returned by the handler on success (sync stats, etc.);
    # NULL for handlers that report nothing. Shown in the Jobs panel detail.
    result: Mapped[str | None] = mapped_column(default=None)


class Group(Base):
    """Organizational user group. Folders shared to a group via
    ``FolderGroupAcl`` are visible to every member (evaluated live)."""

    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    description: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[int] = mapped_column(default=_now_s)


class UserGroup(Base):
    """user ↔ group membership (composite PK, cascade-delete both ways)."""

    __tablename__ = "user_groups"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )


class AssistantConversation(Base):
    """One assistant chat. See schema.sql for the owner / creator split."""

    __tablename__ = "assistant_conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE")
    )
    created_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    title: Mapped[str] = mapped_column(default="")
    engine: Mapped[str]
    model: Mapped[str]
    sdk_session_id: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[int] = mapped_column(default=_now_s)
    updated_at: Mapped[int] = mapped_column(default=_now_s)
    archived_at: Mapped[int | None] = mapped_column(default=None)


class AssistantMessage(Base):
    """One model-facing transcript message (append-only)."""

    __tablename__ = "assistant_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("assistant_conversations.id", ondelete="CASCADE")
    )
    seq: Mapped[int]
    role: Mapped[str]
    content_json: Mapped[str]
    author_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    acting_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    usage_json: Mapped[str | None] = mapped_column(default=None)
    stop_reason: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[int] = mapped_column(default=_now_s)


class AssistantCredential(Base):
    """An encrypted LLM credential (services/assistant/credentials.py)."""

    __tablename__ = "assistant_credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    scope: Mapped[str]
    scope_key: Mapped[str] = mapped_column(default="")
    kind: Mapped[str]
    secret_enc: Mapped[str]
    hint: Mapped[str] = mapped_column(default="")
    created_by: Mapped[str] = mapped_column(default="")
    created_at: Mapped[int] = mapped_column(default=_now_s)
    updated_at: Mapped[int] = mapped_column(default=_now_s)
    last_verified_at: Mapped[int | None] = mapped_column(default=None)
    last_error: Mapped[str | None] = mapped_column(default=None)
