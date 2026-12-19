# Voitta RAG Enterprise

Filesystem-driven RAG with first-class image support, content-addressable extraction, real-time websocket UI, and a pluggable sync layer.

## TL;DR

- Register a folder. The watcher picks up changes; a job queue extracts text + images into a content-addressable store on disk; embeddings land in Qdrant.
- **Two Qdrant collections:** chunks (dense + Qdrant BM25 sparse, RRF-fused) and images (searchable by text *or* image). By default one model, EmbeddingGemma-2, embeds text and images into one space; the `e5-siglip` profile (e5-base-v2 + SigLIP-2) remains available — see [Embedding profiles](#embedding-profiles).
- **Image ↔ chunk linkage:** every image carries an anchor chunk; chunks within radius `N` get a `nearby_image` link with chunk-index distance.
- **No manual sync/embed buttons.** Re-indexing is whole-file on any change.
- **SQLite stores metadata only.** Extracted text and images live in `cas/<sha>/...`.
- **Multi-user with layered sharing.** Folder visibility is a union of
  independent layers: owner + audience share (Clerk org / all-native) +
  voitta-native groups + per-email shares (external addresses and
  not-yet-registered "pending" emails included). `VOITTA_SINGLE_USER=true`
  collapses to a `root` user.
- **Frontend** is a vanilla ES-modules SPA over a WebSocket event stream.
- **MCP server** exposes the same data to LLM agents.

## Quickstart

> **System dependencies (native / non-Docker installs).** `pip install -e .`
> pulls the Python wheels, but several of them `dlopen` native libraries at
> runtime that pip can't ship. On Debian/Ubuntu install them once *before*
> `make install`:
>
> ```bash
> sudo apt-get update && sudo apt-get install -y \
>     libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 \
>     libcairo2 libpango-1.0-0 libpangocairo-1.0-0 libgdk-pixbuf-2.0-0 \
>     poppler-utils fonts-liberation \
>     libegl1 libgl1-mesa-dri libosmesa6
> # libjpeg is pulled in transitively by the libs above; if you want it
> # explicit it's `libjpeg62-turbo` on Debian, `libjpeg-turbo8` on Ubuntu.
> ```
>
> Without these, **PDF ingestion fails**: MinerU/OpenCV need `libGL.so.1` (from
> `libgl1`) plus `libglib2.0-0`, and every PDF otherwise errors with
> `ImportError: libGL.so.1: cannot open shared object file` — the file lands in
> `state=error` while non-PDF files index fine. The CAD render path needs the
> EGL/Mesa trio (`libegl1`, `libgl1-mesa-dri`, `libosmesa6`); `poppler-utils`,
> `libcairo2`/pango and `fonts-liberation` cover PDF rasterisation and glyphs.
> **Docker users can skip this** — the [Dockerfile](./Dockerfile) already
> installs all of them.
>
> Fixing this *after* ingesting? Reinstalling the libs is not enough on a
> running server — MinerU runs as a long-lived daemon subprocess, so **restart
> the app** to pick up the new libraries, then **Reindex** the affected folder.
> A plain sync will *not* repair them: sync only fetches new/changed files, it
> never re-extracts files already on disk.

```bash
# 1. Install (defaults to fake embedders — no model downloads required)
make install

# 2. Sanity-check the environment
VOITTA_USE_FAKE_EMBEDDERS=true VOITTA_DEV_USER=you@localhost make doctor

# 3. Run the web app + workers
VOITTA_USE_FAKE_EMBEDDERS=true VOITTA_DEV_USER=you@localhost make dev
```

Then in another terminal:

```bash
# Register a folder (created under $VOITTA_ROOT_PATH/<name>)
curl -X POST http://localhost:8000/api/folders \
  -H 'Content-Type: application/json' \
  -H 'X-Forwarded-Email: you@localhost' \
  -d '{"name": "project-x"}'

# Drop a file into that folder — the watcher picks it up automatically.
# Within seconds /api/files/<id> reports state=indexed.

# Search
curl -X POST http://localhost:8000/api/search \
  -H 'Content-Type: application/json' \
  -H 'X-Forwarded-Email: you@localhost' \
  -d '{"query": "hello world", "modes": ["chunks", "images"]}'
```

Open `http://localhost:8000/` for the SPA (folder list + live job feed + search).

### Single-user mode (no auth, single-box deploy)

Skip Make and run uvicorn directly. Works on any host as long as `VOITTA_ROOT_PATH` exists and is writable:

```bash
python -m venv .venv && .venv/bin/pip install -e .
VOITTA_SINGLE_USER=true \
VOITTA_ROOT_PATH=/mnt/ssddata/data/voitta-rag-enterprise \
.venv/bin/uvicorn voitta_rag_enterprise.main:app --host 0.0.0.0 --port 10000
```

Everything (managed folders, ACL checks) collapses onto a built-in `root` user — no Google OAuth, no headers needed. Open `http://<host>:10000/`.

## Real models

Fake embedders are deterministic (hash-based) and good for development. For real RAG quality just unset the toggle — `pip install -e .` already pulls in everything the embedders need:

```bash
unset VOITTA_USE_FAKE_EMBEDDERS
make dev
```

The models download lazily on first use: `google/embeddinggemma-2` (text and images, 1.5 GB) under the default `gemma2` profile, or `intfloat/e5-base-v2` + `google/siglip2-base-patch16-224` under `e5-siglip`; plus `Qdrant/bm25` for keyword search either way.

### Embedding profiles

| Profile | Text | Images | Collections | Default for |
|---|---|---|---|---|
| `gemma2` | EmbeddingGemma-2 | EmbeddingGemma-2 (same model, one vector space) | `chunks__gemma2`, `images__gemma2` | server and Docker installs |
| `e5-siglip` | e5-base-v2 | SigLIP-2 | `chunks`, `images` | the desktop app; installs indexed before profiles existed |

Measured on our own folders: text MRR@10 +6.4 over e5 at the deployed fusion (+12.1 after a blinded audit of missing relevance labels); image search 82.3 vs 48.3 MRR@10 for SigLIP-2. The price is indexing speed on an RTX 5070: 128 vs 466 chunks/s for text, 8 vs 222 images/s. Measurements and method: [docs/plans/gemma-migration.md](docs/plans/gemma-migration.md).

An install picks its profile on first start and records it: `VOITTA_EMBEDDING_PROFILE` if set, else `e5-siglip` if it already holds content indexed before profiles existed, else the install default (`VOITTA_DEFAULT_EMBEDDING_PROFILE`). After that only the migration command changes it, and the app refuses to start if the environment, the recorded profile and the collections disagree — so one model's vectors never land in another model's collection. To move an install, see "Switching embedding profile" in [docs/OPERATIONS.md](docs/OPERATIONS.md).

## MCP server

Served at `/mcp` on the main port (streamable HTTP; `make mcp` runs it
standalone on `$VOITTA_MCP_PORT`). Clients authenticate with an API key from
Settings → API keys: `Authorization: Bearer vk_…` (personal), or a company
key `cvk_…` plus the user's email.

Tools for every key:

- **Search & retrieval** — `search`, `search_images`, `get_file`, `get_chunk_range`, `get_chunk_images`, `get_image`, `list_indexed_folders`, `resolve_url`, `get_workbook`.
- **Page-level views** — `list_page_images`, `get_page_image`, `get_page_layout` (per-page WebP renders for PDFs and e-books, layout blocks for PDFs + cross-file Workspace slide thumbnails).
- **On-demand assets** — `list_assets`, `request_asset` (mint signed URLs for CAD projections, CAD 3D meshes (`asset_type="cad_mesh"` → `urls["mesh"]` → fetch GLB bytes for three.js / `GLTFLoader`), and other parser-declared derived views; URLs are absolute when `VOITTA_PUBLIC_BASE_URL` is set, otherwise relative paths).
- **Index status** — `get_index_status`, `get_file_status`, `list_index_problems`, `list_recent_jobs`, `wait_for_indexing`: is a folder still indexing, did a file fail and why, where is it in the queue.

**File management — opt-in per key.** `list_writable_folders`, `upload_file`,
`create_directory`, `move_items`, `copy_items`, `delete_items`. Off by
default: a key without it doesn't even see these tools (a call answers
"Unknown tool", like a tool that doesn't exist). Turn it on per personal key
in Settings → API keys → *File access (MCP)* and pick the folders it may
modify; only regular folders you can write qualify (not synced or linked
ones). No top-level folder management over MCP. Details:
[docs/API.md — MCP](docs/API.md#mcp).

Everything is limited to the folders the key's account can see.

## In-app assistant

A chat window in the web UI (💬, bottom right) that answers questions from
your documents — with citations that open the file — and explains **sync and
indexing state**: which folders failed to sync and why, which files didn't
index, what the job queue is doing. Markdown, tables, code, mermaid diagrams,
tool calls and images render inline; the window is movable, resizable and
remembers its place.

- **Engines:** an Anthropic API key (deployment-wide, or personal per user),
  or a shared **Claude subscription** usable by super-admins
  (`claude setup-token`, paste in Settings → Assistant).
- **Access:** it reads exactly what you can see, and nothing more; it's
  read-only. While an admin impersonates someone, a Mine / Theirs toggle
  switches between conversation lists; tools use the impersonated
  account's access, and the admin's own key pays.
- **Setup:** Settings → Assistant (credentials encrypted at rest), or set
  `VOITTA_ASSISTANT_API_KEY`.

Details, security model and troubleshooting:
[docs/OPERATIONS.md §14](docs/OPERATIONS.md#14-in-app-assistant).

## CAD support

STEP (`.step` / `.stp`) and FreeCAD native (`.FCStd`) files are indexed into a component tree and rendered on demand:

- **Parsing.** `cadquery-ocp` (PyPI wheel — ~500 MB, bundles OpenCASCADE 7.x) reads both formats via `STEPCAFControl_Reader` and `BRepTools.Read_s`. No FreeCAD install required; `.FCStd` is opened directly as a zip, `Document.xml` for the App::Part tree and per-feature `<name>.Shape.brp` blobs for geometry.
- **Tessellation.** `BRepMesh_IncrementalMesh` with linear 0.5 mm / angular 0.5 rad tolerances — same defaults as Creality Print, loose enough for big assemblies to finish quickly, tight enough that 320 px previews stay sharp.
- **Rendering.** Headless VTK (the PyPI wheel) writes PNGs through `vtkRenderWindow` with `SetOffScreenRendering(1)`. The wheel dlopens the host's OpenGL: EGL + Mesa Gallium llvmpipe in production, OSMesa fallback otherwise. With a GPU available (e.g. `g2-standard-8`) VTK picks the hardware path automatically.
- **Slugs.** Each App::Part becomes a renderable component; a synthetic `whole-assembly` slug rolls up everything when there's no single-root container.
- **Camera framing.** Robust 5–95 percentile bbox + view-aligned u/v extent projection so iso/front/top/side all fill the frame consistently. Outlier feature placements (broken FreeCAD Mirror history, "deleted by moving 150 m away") are dropped via a 1.5×IQR fence on translation magnitude before framing.
- **On-demand contract.** Render is never done at index time — `request_asset(file_id=N, asset_type="cad_projection", slug=...)` mints four signed URLs (front, top, side, iso) good for ~7 days. Per-render cost is dominated by tessellation + VTK; a 670-part assembly renders in ~1.5 s on CPU.
- **3D mesh export (`cad_mesh`).** For interactive viewing rather than static images, `request_asset(file_id=N, asset_type="cad_mesh")` returns a single signed URL under `urls["mesh"]` pointing at a binary glTF (`.glb`, mime `model/gltf-binary`). Fetch the URL to get the bytes — consumable by three.js `GLTFLoader` and every other glTF-aware viewer. Without `slug` the whole assembly is exported; with a `slug` (same vocabulary as `cad_projection` — discover via `list_assets`) only that component. The GLB scene contains **one named node per component**, so the client can list / hide / colour parts by `node.name`. Optional `params={"linear_deflection": <mm>}` controls tessellation tolerance (range 0.001–5.0 mm, default 0.5 — smaller = more triangles, larger file). Supported on `.step` / `.stp` / `.iges` / `.igs` / `.FCStd`.

Code: [`services/parsers/cad_step_parser.py`](./src/voitta_rag_enterprise/services/parsers/cad_step_parser.py), [`services/parsers/cad_fcstd_parser.py`](./src/voitta_rag_enterprise/services/parsers/cad_fcstd_parser.py), [`services/cad_render.py`](./src/voitta_rag_enterprise/services/cad_render.py). Outside of `cadquery-ocp` and `vtk` (both in core deps), the CAD path needs no extra apt packages beyond the EGL/Mesa stack already in the Dockerfile.

## Common ops

```bash
make doctor                 # config + health probe
make seed-users             # import users.txt
make rebuild-index          # nuke CAS+Qdrant, re-extract every file
make reembed                # after a model upgrade: re-enqueue stale embed jobs
make test
make lint
```

## Logs

Application logging is **file-only by design** — the console (your `screen` /
`systemd` session) shows only uvicorn's banner and HTTP access lines. App logs
live under **`$VOITTA_DATA_DIR/logs/`** (default `~/.voitta-rag-enterprise/logs/`):

| File | Level | Contents |
|------|-------|----------|
| `indexing.log` | DEBUG | The whole `voitta_rag_enterprise` package — worker, extract pipeline, **sync connectors**, embeds. Start here. |
| `app.log` | INFO | Root catch-all + third-party (uvicorn.error, qdrant_client, …). |
| `mineru.log` | WARNING | MinerU/loguru internals. |

Each rotates at 10 MB × 5 backups. Records are tagged with per-job context
(`[job_id=… kind=… folder_id=… file_id=…]`), so one grep follows a whole
lifecycle:

```bash
LOGS=~/.voitta-rag-enterprise/logs            # or $VOITTA_DATA_DIR/logs
tail -f "$LOGS"/indexing.log                  # watch live while you trigger work
grep "job_id=20821" "$LOGS"/indexing.log*     # one job (e.g. a sync) end-to-end
grep "file_id=6655" "$LOGS"/indexing.log*     # one file's extract → embed trace
grep "services.sync" "$LOGS"/indexing.log*    # all sync activity
```

> Seeing no app output on the console is **expected**, not a sign logging is
> off — see [docs/OPERATIONS.md §12](./docs/OPERATIONS.md#12-logging--observability)
> for the full routing, context-tagging, and a worked sync trace.

## Configuration

All settings carry the `VOITTA_` env-var prefix. See [.env.example](./.env.example) for the full list. The most useful for local dev:

| Var                          | Purpose                                                       |
|------------------------------|---------------------------------------------------------------|
| `VOITTA_DATA_DIR`            | Where SQLite + CAS + Qdrant live (default `~/.voitta-rag-enterprise`) |
| `VOITTA_USE_FAKE_EMBEDDERS`  | Skip real model loads — recommended for dev                   |
| `VOITTA_SINGLE_USER`         | Collapse to a `root` user (no ACL filtering)                  |
| `VOITTA_DEV_USER`            | Authenticate every request as this email (no proxy needed)    |
| `VOITTA_DISABLE_BACKGROUND`  | Skip watcher + workers (useful for tests)                     |
| `VOITTA_PUBLIC_BASE_URL`     | Public origin for signed asset URLs (e.g. `https://rag.customer.com`). Set in prod so MCP clients receive absolute URLs; leave empty in local dev. |
| `VOITTA_ASSISTANT_API_KEY`   | Optional deployment Anthropic API key for the in-app assistant (otherwise set in Settings → Assistant) |
| `VOITTA_SECRET_KEY`          | At-rest encryption key for stored credentials; auto-generated at `data_dir/.secret_key` — back it up with the DB |

## Qdrant in Docker (standalone mode)

For collections larger than ~20 k points, run Qdrant as a standalone Docker container instead of the embedded SQLite backend. The enterprise app switches backends via two env vars.

### Start the container

```bash
# On the host that will serve Qdrant (e.g. 192.168.88.212)
mkdir -p /mnt/ssddata/data/qdrant-enterprise

docker run -d \
  --name qdrant-enterprise \
  --restart unless-stopped \
  -p 6335:6333 \
  -p 6336:6334 \
  -v /mnt/ssddata/data/qdrant-enterprise:/qdrant/storage \
  qdrant/qdrant
```

Verify it's up:

```bash
curl http://192.168.88.212:6335/collections
```

### Point the app at it

In your `.env`:

```
VOITTA_QDRANT_MODE=standalone
VOITTA_QDRANT_URL=http://192.168.88.212:6335
```

`VOITTA_QDRANT_URL` is required when mode is `standalone` — the app will refuse to start without it.

### Migrate existing embedded data

If you have an existing embedded Qdrant store, run the migration script **before** switching the env vars:

```bash
python -m scripts.migrate_qdrant \
  --target-url http://192.168.88.212:6335
```

The script scrolls all points from the local SQLite store and uploads them to the Docker instance in batches. The embedded store is left untouched. Once you've verified the point counts match, flip `VOITTA_QDRANT_MODE=standalone` and restart.

## Deploy with Docker Compose

For a single box — a VM, a NUC, an on-prem server — [`docker-compose.yml`](./docker-compose.yml) brings the whole app up in one command. One container serves the UI, REST, WebSocket and MCP; Qdrant runs **embedded in-process** (the default backend), so no second container is needed for a normal deployment. (This complements the GCP/Terraform path in [`terraform/`](./terraform/) for cloud deploys.)

### Quickstart

```bash
cp .env.example .env
# Edit .env — at minimum set the three vars in "Minimum config" below.
docker compose up -d            # builds the image on first run
curl http://localhost:8000/healthz      # → {"ok": true}
# Open the UI:
open http://localhost:8000
```

### Minimum config

The app starts with stricter defaults than a single-box test wants. Set these three in `.env` or you'll hit a login wall and a **dimmed "New folder" button**:

```bash
# 1. Auth — pick ONE. Without it the app refuses anonymous access.
VOITTA_SINGLE_USER=true                  # no login (private box); OR:
# VOITTA_DEV_USER=you@example.com        # single named user, no login

# 2. Managed-folder root — REQUIRED, or "New folder" stays disabled.
#    Put it under /data so it persists in the mounted volume.
VOITTA_ROOT_PATH=/data/folders

# 3. Embeddings — leave UNSET for real semantic search (default). Set true
#    only for a fast no-models smoke test (placeholder vectors, no relevance).
# VOITTA_USE_FAKE_EMBEDDERS=true
```

For **public exposure** instead of `SINGLE_USER`: configure Google login (`VOITTA_GOOGLE_AUTH_CLIENT_ID` / `_SECRET`) + an email allowlist (see `.env.example`), and put a TLS-terminating reverse proxy in front.

### Build vs. prebuilt image

By default compose **builds the image locally** from the [`Dockerfile`](./Dockerfile). The first build runs the model-warm stage — it downloads ~5–7 GB of embedder + MinerU weights and **bakes them into the image**, so it needs **~35 GB of free disk** and takes 15–30 min. Subsequent boots are instant and do no network downloads.

To **skip the build and pull the published image** instead, set `VOITTA_IMAGE` in `.env`:

```bash
echo 'VOITTA_IMAGE=ghcr.io/voitta-ai/voitta-rag-enterprise:latest' >> .env
docker compose pull && docker compose up -d
```

### Deploy-only compose vars

Beyond the `VOITTA_*` app settings, `docker-compose.yml` reads a few vars from the same `.env`:

| Var | Purpose | Default |
|---|---|---|
| `VOITTA_IMAGE` | Pull this image instead of building | _(build locally)_ |
| `VOITTA_HOST_PORT` | Host port mapped to the container's 8000 | `8000` |
| `VOITTA_DATA_PATH` | Host path backing `/data` — SQLite DB, CAS blobs, embedded Qdrant, session secret all persist here | `./voitta-data` |
| `VOITTA_QDRANT_PATH` | Host path for standalone Qdrant storage (only with the optional `qdrant` service) | `./qdrant-data` |

### Operating it

```bash
docker compose logs -f           # follow logs
docker compose ps                # status + health
docker compose down              # stop (data persists in the volume)
docker compose up -d --build     # rebuild + recreate after a code/dep change
```

> **`compose build` does not restart the running container.** After a rebuild, run `docker compose up -d` to swap the new image in — otherwise you're still testing the old one.

### First-run indexing notes

- **PDFs/images** use MinerU. If you built the full image the models are baked in; otherwise they download (~0.9 GB, into `~/.mineru/models`) on the **first** PDF that needs each one, so the first few are slow. To fetch them up front: `python -m mineru.kit.main models download --tier basic --source huggingface`. **Text/Markdown/Office** files need no models and index immediately.
- **No GPU?** On Docker Desktop (incl. macOS) there's no GPU passthrough, so MinerU runs **CPU-only** — layout/OCR on large PDFs is minutes-per-document, not seconds. This is environmental, not a fault. A GPU host (or the GCP deploy) is far faster.

### Scaling Qdrant

Embedded Qdrant is fine up to ~20k points. Beyond that, uncomment the `qdrant` service in `docker-compose.yml`, add `depends_on: [qdrant]` to the `voitta` service, and set `VOITTA_QDRANT_MODE=standalone` + `VOITTA_QDRANT_URL=http://qdrant:6333` (see also [Qdrant in Docker](#qdrant-in-docker-standalone-mode)).

## Deploying on GCP

The supported production target is a single-instance, per-customer deployment in the customer's own GCP project. Everything is co-located: app, worker, embedded Qdrant, SQLite, and CAS share one persistent disk; uploads and Google Drive sync land in the same volume. There is no horizontal scaling — indexing is deliberately serial (see [config.py](./src/voitta_rag_enterprise/config.py)).

The runtime shape is described below; the Terraform module that provisions it is under [`terraform/`](./terraform/) — see [terraform/README.md](./terraform/README.md) for the per-customer setup steps. The container image is built by [`.github/workflows/image.yml`](./.github/workflows/image.yml) from [`Dockerfile`](./Dockerfile) and published to `ghcr.io/<owner>/voitta-rag-enterprise:<tag>`.

### Compute: pick the right CPU family

Embedding (EmbeddingGemma-2, or e5-base + SigLIP-2; fastembed BM25) and PDF parsing (MinerU layout/OCR) are matmul-heavy. CPU choice changes throughput by 2–4× even before considering GPUs.

| Family    | Silicon                | AVX-512 | AMX¹ | Notes                                  |
|-----------|------------------------|:-------:|:----:|----------------------------------------|
| E2 / N1   | mixed / Skylake        | ⚠       | ✗    | Avoid — variable, no AMX               |
| N2        | Cascade / Ice Lake     | ✓       | ✗    | OK fallback                            |
| N2D / T2D | AMD Milan              | ✗       | ✗    | Avoid for ML inference                 |
| C2        | Cascade Lake           | ✓       | ✗    | OK                                     |
| **C3**    | **Sapphire Rapids**    | ✓       | **✓**| Recommended                            |
| **C4**    | **Emerald Rapids**     | ✓       | **✓**| Recommended (newer than C3)            |
| C3D       | AMD Genoa (Zen 4)      | ✓       | ✗    | Decent but no AMX                      |
| G2        | + NVIDIA L4 GPU        | —       | —    | Use when GPU acceleration is wanted    |

¹ AMX (Advanced Matrix Extensions) is the on-CPU tile matmul unit on Sapphire/Emerald Rapids. ONNX Runtime (fastembed) and PyTorch via oneDNN emit AMX automatically for INT8 / BF16 — this is what closes most of the gap to entry-level GPUs for embedding workloads.

**Default**: `c4-standard-8` (8 vCPU / 32 GB), or `c3-standard-8` if C4 isn't available in the region. Falls back to `n2-standard-8` cleanly if neither is offered.

**Optional GPU**: `g2-standard-8` (1× L4) lights up MinerU and the embedders for noticeably better ingest throughput. The app picks GPU automatically when CUDA is available; no config change required.

### Runtime shape: one Compute Engine VM

A single VM running [Container-Optimized OS](https://cloud.google.com/container-optimized-os) with two Docker containers managed as systemd units:

- **`voitta`** — the app, listening on `127.0.0.1:8000`.
- **`caddy`** — reverse proxy + automatic Let's Encrypt TLS on `:443`, with `:80` serving only the ACME challenge and a 308 redirect to HTTPS.

Storage:

- A 200 GB `hyperdisk-balanced` PD attached at `/mnt/disks/voitta`, mounted persistently across VM lifetimes. Holds `VOITTA_DATA_DIR` (SQLite + CAS + embedded Qdrant) and `VOITTA_ROOT_PATH` (uploads + Drive mirror).
- The boot disk is ephemeral. VM replacement (e.g. on image upgrade) preserves the data PD; only the docker image cache is lost.

Why not GKE: it was the original target, but for a single-replica stateful workload the k8s control-plane fee, PVC abstraction, and Service+Ingress LB layer added cost and complexity for zero benefit. The GCE VM path is ~250 lines of HCL vs. ~600 for the GKE equivalent.

### TLS

Caddy fetches a Let's Encrypt cert via HTTP-01 on first request and renews automatically. Set `var.domain` to the FQDN; leave it empty during bring-up and Caddy serves plain HTTP on `:80` until DNS is wired. Switching from HTTP to HTTPS requires recreating the VM (cloud-init only runs on first boot) — `terraform apply -replace=...google_compute_instance.this` does this; the data PD persists.

### Authentication

**Users sign in with Google.** The app never stores or sees a password — it relies on Google's OAuth 2.0 flow, reads the verified email from Google's response, and decides admit-or-deny against a runtime allowlist managed by admins inside the app.

```
[user's browser]  ──▶  [Google consent screen]  ──▶  [/api/auth/google/callback]
                                                              │
                                                              ▼
                                          ┌──────────────────────────────┐
                                          │ verified email checked vs:   │
                                          │   • super_admins (env var)   │
                                          │   • allowed_domains.txt      │
                                          │   • allowed_users.txt        │
                                          │   • blocked_users.txt (deny) │
                                          └──────────────────────────────┘
```

**Two modes** — toggled by whether `VOITTA_GOOGLE_AUTH_CLIENT_ID/SECRET` are set:

| Mode | When to use | Sign-in screen |
|---|---|---|
| **OAuth on** (production) | Customer-facing deploys | "Sign in with Google" button |
| **OAuth off** (dev) | Local `make dev`, smoke tests | None — auto-signed-in as `VOITTA_DEV_USER` |

**The allowlist is in-app, not in env vars.** Admins manage three lists from the **🔒 Admin** panel:

- **Allowed domains** — anyone with a verified Google account in one of these domains can sign in.
- **Users** — individual addresses, with optional admin grant in the same step. Use this to admit / promote one person whose domain isn't on the list.
- **Blocked** — trumps everything (including super-admins). Use to revoke compromised accounts.

The three lists are persisted as plain text files on the data PD (`<data_dir>/admin/{allowed_domains,allowed_users,blocked_users}.txt`). Also human-editable via SSH for emergency lockout recovery.

**Bootstrap admin via Terraform**: `super_admins` (env: `VOITTA_SUPER_ADMINS`) is a list of email addresses that are *always* admitted at sign-in (block-list aside) and re-stamped `is_admin=True` on every login. This is how a fresh deploy gets its first admin, and the recovery path if every admin gets demoted in the DB. With this env var empty AND the in-app allowlist empty, every sign-in is denied — a deliberate fail-loud default.

**Impersonation**: admins can "View as" any user from the panel — useful for debugging "what does X see in their folder list?" Admin status is real-identity, never inherited via impersonation.

For per-customer deployment instructions including the manual GCP-console OAuth setup, see [terraform/README.md](./terraform/README.md).

### Container image

Built by GitHub Actions on tag and published to GHCR. Customers consume it by tag — they do not build anything.

- Base: `python:3.12-slim` + apt deps for MinerU/OpenCV (`libgl1`, `libglib2.0-0`, cairo, poppler, fonts — `libgl1` provides the `libGL.so.1` OpenCV `dlopen`s; missing it makes every PDF fail to extract) and headless CAD rendering (`libegl1`, `libgl1-mesa-dri`, `libosmesa6` — the EGL + Mesa Gallium llvmpipe path VTK uses when no GPU is attached). The full list lives in the [Dockerfile](./Dockerfile); native installs must install the same packages (see the Quickstart system-dependencies note).
- Python deps: `cadquery-ocp` for OpenCASCADE 7.x bindings (~500 MB wheel) and `vtk` for the offscreen renderer (~80 MB wheel) ship in core — no extras flag.
- Models baked into the image at build time: the embedding profiles in the `PREWARM_PROFILES` build arg (default `gemma2`; add `e5-siglip` for an install that will migrate from it), fastembed BM25, and MinerU's `basic`-tier weights (Torch and ONNX backends, under `/opt/mineru`). This makes the image ~6–8 GB but gives instant cold-start and works in egress-restricted environments.
- Pinned by version tag (`v0.x.y`); the customer's tfvars references a specific tag.

The local terminal flow (`make dev`) is unaffected by any of this — it doesn't use Docker, doesn't pull weights, and doesn't go through Google OAuth (it uses `VOITTA_DEV_USER`).

### Updating a deployment

Bump `image_uri` in the customer's tfvars and `terraform apply -replace=module.voitta_rag.google_compute_instance.this`. The VM is recreated and re-pulls the image; the data PD is a separate resource so app state survives. Downtime ≈ image-pull time on the new VM (a few minutes for the ~14 GB cold pull). There is no blue/green path because the embedded Qdrant + SQLite cannot be safely run from two VMs at once.

## Best practices

Good RAG quality lives mostly in how content is organised — the pipeline's search quality scales with how well the folder structure and file names reflect meaning.

### Folder naming

The `display_name` you give a folder is the primary handle the LLM uses to navigate the index. It appears in every `list_indexed_folders` result and, when searching, guides the model toward the right scope.

- **Be descriptive and specific.** "Stella Google Drive" is better than "GDrive"; "McKinsey Quarterly Reports" is better than "McKinsey". The LLM does substring matching against display names when deciding which folders to search.
- **Mirror the source.** For synced sources (Google Drive, GitHub), name the folder after the source and its owner: "Acme Corp — Shared Drive" or "Voitta RAG Enterprise Source Git".
- **Avoid abbreviations** unless they are unambiguous to the intended users.

### File and directory organisation

- **Keep related content together.** The hybrid search (dense + BM25 sparse) ranks chunks against each other across the whole corpus — files that share a folder compete less with unrelated content from other teams.
- **Use meaningful subdirectory paths.** The `rel_path` field is stored on every indexed chunk and surfaced to the LLM via `file_path`. A file at `reports/2025/Q1-revenue.pdf` gives an LLM more context than `report1.pdf`.
- **Avoid deep nesting for small collections.** Directories deeper than 3–4 levels rarely add signal and make `list_indexed_folders` directory listings harder to navigate.
- **Name files after their content.** The filename is part of the chunk payload. "2025 Annual Report — Financials.pdf" is meaningfully different from "document.pdf" when a chunk from it surfaces in search results.

### Sync hygiene

- **Exclude generated / build artefacts** via the ignore pattern (`VOITTA_IGNORE_PATTERNS`). Binary lock files, compiled outputs, and auto-generated directories inflate the index with unjoinable chunks.
- **For Git repos**, add `node_modules/`, `.venv/`, `dist/`, `build/` to the ignore list before the first sync — re-indexing after the fact works but wastes time.
- **For Google Drive syncs**, organise the Drive folder before connecting it. Renaming files or moving them inside the Drive after indexing triggers a full re-extract for every changed file.

### Search quality

The index uses two search collections:

| Collection | Model | What it's good at |
|---|---|---|
| chunks | EmbeddingGemma-2 (dense; e5-base-v2 under `e5-siglip`) + BM25 (sparse), RRF-fused | Semantic similarity + exact keyword matching |
| images | EmbeddingGemma-2 (SigLIP-2 under `e5-siglip`) | Visual search — find charts, diagrams, photos |

Practical implications:

- Queries work best when they use language close to what appears in the documents. BM25 rewards exact token matches; the dense model handles paraphrase.
- Short, concrete queries ("Q4 revenue EMEA 2024") outperform long sentences for chunk retrieval.
- For image search, describe what you expect to *see* in the image ("bar chart showing growth by region") rather than what you know the document *says about* it.
- Use `folder_ids` to scope search when you already know which folder is relevant — it cuts noise and speeds up ranking.

### MCP agent workflow

The recommended pattern for an LLM agent using the MCP tools:

1. **Orient** — call `list_indexed_folders()` (no prefix) to see what's available and which folders are active in the caller's rotation.
2. **Search broadly** — call `search(query, limit=20)` with the full query. Let RRF-fused ranking surface the best chunks across all active folders.
3. **Narrow** — re-run with `folder_ids=[...]` once you know which folder is relevant.
4. **Expand context** — use `get_chunk_range(file_id, start, end)` to pull neighbouring chunks around a search hit; avoid `get_file` unless the document is short (< ~20 chunks).
5. **For images** — use `search_images` for visual queries, then `get_image(image_id)` to fetch bytes. Use `list_page_images` / `get_page_image` when you need the full-page render for layout context.
6. **For binary files** — use `request_asset(file_id, "original")` → `fetch_to_python_storage` → `run_compute` rather than inlining content into context.

Always call `list_indexed_folders` before any search in a new session — folder names give grounding that makes query formulation significantly more effective.

## Status

All eight implementation stages are complete. 200+ tests; CI runs lint + tests on every PR.

## License

`Voitta RAG Enterprise` is dual-licensed:

- **[AGPL-3.0-or-later](./LICENSE)** for open-source use, self-hosting, and contributions.
- **Commercial license** for embedding in proprietary products or running modified hosted versions without AGPL §13 obligations — contact **support@voitta.ai**.

See [LICENSING.md](./LICENSING.md) for details. Contributors must sign the [CLA](./CONTRIBUTING.md#contributor-license-agreement).
