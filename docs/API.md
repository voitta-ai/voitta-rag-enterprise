# Voitta RAG Enterprise — REST API quickstart

The REST API is the same surface the web UI uses — every data route the
SPA calls (folders, files, upload, sync, search, jobs, users, images)
accepts API-key auth. Interactive reference: **`/api/docs`** (Swagger UI,
sign-in or API key required); machine-readable schema:
**`/api/openapi.json`**.

## Authentication

Two key kinds, both minted in the UI (Settings → API keys):

```bash
# Personal key (vk_…) — the key IS the identity (the account it was minted under)
curl -H "Authorization: Bearer vk_XXXX" https://voitta.example.com/api/auth/me

# Company key (cvk_…) — pair it with the acting user's email…
curl -H "Authorization: Bearer cvk_XXXX" \
     -H "X-Voitta-User-Email: alice@example.com" \
     https://voitta.example.com/api/auth/me

# …or embed the email in the token
curl -H "Authorization: Bearer cvk_XXXX:alice@example.com" \
     https://voitta.example.com/api/auth/me
```

`GET /api/auth/me` is the "whoami": use it to verify a key and see which
account (email + company scope) it resolves to.

**Cookie-only surface:** every identity-requiring route under
`/api/admin/*`, `/api/auth/*` and `/api/assistant/*` — account switching,
key management, the whole admin console, assistant chats and LLM
credentials — rejects API keys with 403 (even an admin's key);
manage keys and admin settings in the browser. The public auth endpoints
(`/api/auth/config`, the Google login/callback pair, `logout`) don't
consult keys at all. Everything else is fair game.

## Folders

```bash
BASE=https://voitta.example.com/api
AUTH='Authorization: Bearer vk_XXXX'

# List my folders
curl -H "$AUTH" $BASE/folders

# Create a managed folder (single path segment under the server's VOITTA_ROOT_PATH)
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"name": "reports", "display_name": "Quarterly reports"}' \
     $BASE/folders                          # → 201 {id, path, …}

# Folder stats / file listing / delete
curl -H "$AUTH" $BASE/folders/42/stats
curl -H "$AUTH" $BASE/folders/42/files
curl -X DELETE -H "$AUTH" $BASE/folders/42
```

## Upload

Multipart; multiple files per request are fine. Each file is registered
and queued for indexing as it lands, so the response carries its id.

```bash
curl -X POST -H "$AUTH" \
     -F 'file=@q3-summary.pdf' -F 'file=@q3-data.xlsx' \
     "$BASE/folders/42/upload"
# → 201 {files: [{rel_path, size_bytes, outcome, file_id, state}], count, size_bytes}

# Into a subdirectory:
curl -X POST -H "$AUTH" -F 'file=@notes.md' \
     "$BASE/folders/42/upload?rel_dir=meetings/2026"

# When the name already exists (default: replace):
curl -X POST -H "$AUTH" -F 'file=@notes.md' \
     "$BASE/folders/42/upload?on_conflict=rename"   # stores "notes (2).md"
```

| `on_conflict` | Existing file | `outcome` |
|---|---|---|
| `replace` (default) | overwritten | `created` / `replaced` |
| `rename` | kept; upload stored as `name (2).ext` | `renamed` |
| `skip` | kept; upload discarded (`file_id: null`) | `skipped` |
| `fail` | kept; 409, `detail.committed` lists files already placed by this request | — |

Poll `GET /files/{file_id}` until `state` is `indexed` (or `error` /
`unsupported`).

## File management

Paths are relative to the folder root and may name files or directories.
Writes need write access (owner, or an admin the folder is shared with) and
a **regular** folder — synced folders (GitHub, Drive, SharePoint, …) and
in-place folders (Drive mount, linked directory) answer 409. A folder you
can't see answers 404.

```bash
# Look a file up by path (→ the same metadata as GET /files/{id})
curl -H "$AUTH" "$BASE/folders/42/files/lookup?path=reports/q3.pdf"

# List with filters; pages are keyset on rel_path, total in X-Total-Count
curl -H "$AUTH" "$BASE/folders/42/files?dir=reports&recursive=false&state=error&limit=100"
curl -H "$AUTH" "$BASE/folders/42/files?limit=100&after=reports/q3.pdf"   # next page

# Rename (a move within the same directory)
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"sources": ["reports/q3.pdf"], "dest_dir": "reports", "new_name": "q3-final.pdf"}' \
     $BASE/folders/42/move

# Move files and directories, also into another folder
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"sources": ["drafts", "notes.md"], "dest_folder_id": 43,
          "dest_dir": "archive/2026", "on_conflict": "rename"}' \
     $BASE/folders/42/move
# → {items: [{source, status, path, is_dir, file_ids, reindexed}]}

# Copy (default on_conflict: rename)
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"sources": ["templates"], "dest_dir": "", "new_name": "templates-2027"}' \
     $BASE/folders/42/copy

# Delete several files and directories (missing paths → "not_found", not an error)
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"paths": ["old.pdf", "scratch"]}' $BASE/folders/42/delete

# Download a directory (or the whole folder: omit dir) as a zip
curl -H "$AUTH" "$BASE/folders/42/archive?dir=reports" -o reports.zip

# Create an empty subdirectory
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"path": "reports/2027"}' $BASE/folders/42/mkdir
```

**Moves keep the index.** File ids, chunks and vectors stay; only the
location changes, and search reports the new path at once. A file whose
extension changes is re-parsed (listed in `reindexed`). A move is refused
with 409 while one of the files is being indexed — retry shortly. A move
between filesystems (possible when folders sit on different mounts) falls
back to copy-then-delete: `via_copy: true`, new file ids, all listed in
`reindexed`; if some files inside a directory could not be copied, the
original is kept and the item reports `status: "copied"`.

**Copies are indexed from scratch**, like an upload of the same bytes.

| Field | Move | Copy |
|---|---|---|
| `sources` | 1–1000 paths in this folder | same; source may be a synced folder |
| `dest_folder_id` | default: this folder | default: this folder |
| `dest_dir` | `""` = folder root; created if missing | same |
| `new_name` | rename the single source | same |
| `on_conflict` | `fail` (default), `skip`, `rename` | `rename` (default), `skip`, `fail` |
| Limit | 10,000 files per request (413) | same |

Hidden names (`.x`) and names matching the ignore patterns (e.g. `*.zip`)
are rejected (400) — they would not be indexed. Zip downloads are capped
by `VOITTA_ARCHIVE_MAX_BYTES` (413) and limited to two at a time (429).

## MCP

The MCP server is at `/mcp` (streamable HTTP) and takes the same keys:
`Authorization: Bearer vk_…`, or `cvk_…` with `X-Voitta-User-Email`.

### Index status (every key)

| Tool | What it answers |
|---|---|
| `get_index_status(folder_id?)` | Per folder: file counts by state, `indexing_active`, sync status. With `folder_id`: also counts by extension, totals, index health, recent sync runs (owner only). |
| `get_file_status(file_ids \| folder_id+paths)` | Per file: `state`, `error`, `done`, and `job: {kind, state, queued_ahead}` while queued or running. ≤200 files. |
| `list_index_problems(folder_id, dir?, include_unsupported, limit)` | Files that didn't index, with the reason. |
| `list_recent_jobs(folder_id?, limit)` | Running and recent jobs. |
| `wait_for_indexing(file_ids, timeout_s=20)` | Returns `{done, files}` once all are final, or at the timeout (max 45 s — call again). |

### File management (opt-in per personal key)

Off by default. While off, the tools below are **not listed** for the key
and a call answers `Unknown tool` — the same as a tool that doesn't exist.
Turn it on in Settings → API keys → *File access (MCP)*, or:

```bash
# Session cookie only — an API key cannot change its own settings.
curl -X PATCH -b cookies.txt -H 'Content-Type: application/json' \
     -d '{"enabled": true, "folder_ids": [42, 43]}' \
     $BASE/auth/keys/7/file-access
# GET /auth/keys shows mcp_file_access and mcp_folders[{id, display_name, eligible}]
```

Only regular folders the key's account can write qualify (owned, or shared
to you as admin; not synced or linked). Every call re-checks that, so
revoked sharing applies at once; any refused folder answers `Unknown
folder`, like a nonexistent id. Company keys never get these tools.
Refused while an admin is viewing as another user (403).

| Tool | Notes |
|---|---|
| `list_writable_folders()` | The folders this key may modify. |
| `upload_file(folder_id, path, content, encoding="text"\|"base64", on_conflict="fail")` | ≤ `VOITTA_MCP_UPLOAD_MAX_BYTES` (10 MB). Returns `file_id` — then `wait_for_indexing`. |
| `create_directory(folder_id, path)` | |
| `move_items(...)` / `copy_items(...)` | Same arguments and results as the REST routes above. Both folders must be enabled (copy: the source may be any readable folder). |
| `delete_items(folder_id, paths)` | Permanent. |

No top-level folder management (create, rename, delete, share) over MCP.
Note: REST already lets any key do file management; this switch controls
what an MCP client sees and can do.

## Search

```bash
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"query": "Q3 EMEA revenue", "folder_ids": [42], "limit": 10}' \
     $BASE/search                           # → {chunks: [...], images: [...]}
```

Results are ACL-scoped to the key's account — same visibility as the UI.

## Sync

```bash
# Read a folder's sync config (secrets masked)
curl -H "$AUTH" $BASE/folders/42/sync

# Attach/update a connector (example: GitHub via PAT). The body is an
# envelope: source_type + a same-named block with that connector's fields.
curl -X PUT -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"source_type": "github",
          "github": {"repo": "https://github.com/org/repo",
                     "branches": ["main"],
                     "auth_method": "token", "pat": "ghp_…"},
          "auto_sync_enabled": true, "auto_sync_hours": 6}' \
     $BASE/folders/42/sync

# Trigger a sync now / check job status
curl -X POST -H "$AUTH" $BASE/folders/42/sync/trigger
curl -H "$AUTH" $BASE/jobs/recent
```

(Connector-specific fields — Google Drive, SharePoint, Teams, Confluence,
Jira, NFS — are all in `/api/docs`; OAuth-based connectors need their
browser consent flow completed once from the UI.)

## Sharing

Folder visibility is the **union of independent layers** that never mask
each other — turning one off leaves the rest intact:

- **audience** — `PATCH /folders/{id}/share {"shared": true}`: the whole
  Clerk org (company owner) or all native users (native owner). Owners with
  no community get a 400.
- **groups** — voitta-native groups (admin-managed membership).
- **people** — plain email addresses, matched at query time: **not**
  restricted to the owner's org, and an address that hasn't signed up yet is
  a live `pending` share that materialises on first sign-in.

```bash
# Full sharing state (owner only): audience variant + groups + people.
# ``people`` merges email shares with legacy per-account grants (collapsed
# by email; the owner's own registration self-grant is excluded).
curl -H "$AUTH" $BASE/folders/42/sharing

# Share to / unshare from a group
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"group_id": 3}' $BASE/folders/42/sharing/group
curl -X DELETE -H "$AUTH" $BASE/folders/42/sharing/group/3

# Share to / unshare from an email (external addresses allowed).
# DELETE removes the email share AND any legacy folder_acl grants for
# accounts carrying that email — removal always fully removes.
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"email": "guest@partner.io"}' $BASE/folders/42/sharing/email
curl -X DELETE -H "$AUTH" "$BASE/folders/42/sharing/email?email=guest@partner.io"

# Group pick-list (any signed-in user; names + member counts only)
curl -H "$AUTH" $BASE/groups
```

Every mutation returns the fresh sharing state. Folder rows
(`GET /folders`, WS snapshots/updates) carry `share_groups` /
`share_people` counts for the tree's share pill. The legacy per-user
`POST /folders/{id}/grant` / `revoke` (by `user_id`) remain supported.

## Files

```bash
curl -H "$AUTH" $BASE/files/1337          # metadata
curl -H "$AUTH" $BASE/files/1337/text     # extracted markdown
curl -H "$AUTH" $BASE/files/1337/raw -o original.pdf
curl -X DELETE -H "$AUTH" $BASE/folders/42/files/1337
```

To work by path instead of id, see [File management](#file-management).

## Jobs

```bash
# Running jobs first, then the most recent — only jobs on folders you can see
curl -H "$AUTH" "$BASE/jobs/recent?limit=50"
```

## Assistant (browser only)

The in-app assistant is session-cookie only — none of this is reachable with
an API key. It is documented here for completeness; operators see
[OPERATIONS.md §14](OPERATIONS.md#14-in-app-assistant).

| Route | Purpose |
|---|---|
| `GET /api/assistant/config` | switch, engines + availability, models, efforts, credential status (masked) |
| `PATCH /api/assistant/policy` | super-admin: `{enabled, default_model, default_effort}` |
| `PUT /api/assistant/credentials/{scope}/{kind}` | store `{secret}`; `scope` = `person` \| `deployment`, `kind` = `anthropic_api_key` \| `claude_oauth_token` |
| `DELETE /api/assistant/credentials/{scope}/{kind}` | remove |
| `POST /api/assistant/credentials/{scope}/{kind}/test` | probe → `{result: ok \| auth_failed \| inconclusive, detail}` |
| `GET /api/assistant/conversations?view=mine\|theirs&archived=false` | list (`theirs` = the impersonated account's list) |
| `GET /api/assistant/conversations/{id}` | conversation + transcript |
| `PATCH /api/assistant/conversations/{id}` | `{title?, archived?}` |
| `DELETE /api/assistant/conversations/{id}` | delete |

Turns stream over **`/ws/assistant`** (same-origin only). Client frames:
`ask {text, conversation_id?, view?, engine?, model?, effort?, ui_context?}`,
`watch {conversation_id}`, `stop {conversation_id}`, `ping`. Server frames
(each with `conversation_id`): `hello`, `conversation`, `turn_start`,
`phase`, `thinking_delta`, `text_delta`, `text`, `tool_start`, `tool_end`,
`turn_end {status, error, error_kind, usage}`, `error {message, kind}`.
Wire format: `services/assistant/protocol.py`.

## Notes

- All errors are JSON `{detail: …}`. 401 = bad/missing credential. 403 =
  authenticated but not allowed (a cookie-only route, or an owner-only
  mutation on a folder you can see but don't own). **404** = the resource
  either doesn't exist *or* isn't visible to you — folders, files, and
  images you have no access to return 404, not 403, so their ids aren't
  probeable. Reading any file/image is gated by its folder's visibility
  (owned, user-granted, email-shared, group-shared, community-shared, or
  single-user — see *Sharing* above).
- A `vk_` key acts as the exact account it was minted under (mint while
  the right company account is active). A `cvk_` key acts as the given
  email **within the key's company scope**; members who never signed in
  are provisioned on first use.
- MCP access (for LLM agents) uses the same keys against `/mcp` — see
  [OPERATIONS.md §7](OPERATIONS.md#7-identity--accounts-sign-in-gate-clerk-directory-switching).
- Company (`cvk_`) keys are scoped to a **Clerk organization**; membership is
  verified live against the org's **named Clerk instance** (resolved
  automatically — see *Named Clerk instances* in OPERATIONS.md §7). Admin
  surface: `GET/PATCH /api/admin/settings` carries
  `clerk_instances: [{name, secret_key, enabled, from_env, live}]` (the
  legacy `clerk_enabled`/`clerk_secret_key` fields remain, deprecated,
  mirroring the "Development" instance);
  `GET /api/admin/clerk/directory` returns
  `{instances: [{name, live, ok, error, users, organizations}]}` — one
  entry per enabled instance.
