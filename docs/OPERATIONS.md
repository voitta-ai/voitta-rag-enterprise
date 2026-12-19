# Voitta RAG Enterprise — Operations & Data Flow

> A detailed, diagram-first walkthrough of how the system actually works at
> runtime: file ingestion, the job queue, the websocket event stream, search,
> the data model, the locking model, in depth how **admin settings
> propagate** and how **admin-defined OAuth / sync providers surface to users**,
> and the in-app **assistant**.
>
> Diagrams are [Mermaid](https://mermaid.js.org/). GitHub, VS Code (with the
> Mermaid extension), and most markdown viewers render them inline.

## Contents

1. [System overview](#1-system-overview)
2. [File ingestion pipeline](#2-file-ingestion-pipeline)
3. [Job queue mechanics](#3-job-queue-mechanics)
4. [File & job state machines](#4-file--job-state-machines)
5. [Event system & websocket propagation](#5-event-system--websocket-propagation)
6. [Search query path](#6-search-query-path)
7. [Identity & accounts: sign-in gate, Clerk directory, switching](#7-identity--accounts-sign-in-gate-clerk-directory-switching)
8. [Admin settings: storage & propagation](#8-admin-settings-storage--propagation)
9. [OAuth providers: admin defines → user consumes](#9-oauth-providers-admin-defines--user-consumes)
10. [Sync OAuth runtime flows](#10-sync-oauth-runtime-flows)
11. [Data model](#11-data-model)
12. [Locking model](#12-locking-model)
13. [Logging & observability](#13-logging--observability)
14. [In-app assistant](#14-in-app-assistant)

---

## 1. System overview

The system is a single FastAPI process (`main.py`) with a background worker
pool. Inputs (filesystem watcher, startup scanner, sync connectors) enqueue
jobs; a worker drains them through the extract → chunk → embed pipeline;
results land in three stores (CAS blobs on disk, SQLite metadata, Qdrant
vectors). A websocket pushes live state to the vanilla-ESM SPA. An MCP server
exposes the same data to LLM agents.

```mermaid
flowchart TB
    subgraph clients["Clients"]
        SPA["Browser SPA<br/>(static/js, vanilla ESM)"]
        MCP_C["LLM agents"]
    end

    subgraph app["FastAPI process (main.py lifespan)"]
        direction TB
        ROUTES["api/routes/*<br/>folders · sync · files · jobs<br/>admin · auth · search"]
        WS["api/ws.py<br/>websocket pump"]
        MCPSRV["mcp_server.py"]
        EVENTS["services/events.py<br/>topic pub/sub + coalescing"]

        subgraph pipeline["Ingestion pipeline"]
            WATCH["watcher.py<br/>(watchdog, debounced)"]
            SCAN["scanner.py<br/>(startup reconcile)"]
            JQ["job_queue.py<br/>SQLite queue + dedup"]
            WORK["worker.py<br/>async pool (size=1)"]
            IDX["services/indexing/<br/>extract→chunk→embed"]
        end

        subgraph svc["Services"]
            PARSE["parsers/registry"]
            CHUNK["chunking/registry"]
            EMB["embedding/factory<br/>text · image · sparse"]
            SYNC["sync/*<br/>gdrive · sharepoint · teams<br/>github · nfs"]
        end
    end

    subgraph stores["Stores"]
        CAS[("CAS on disk<br/>cas/files · cas/images")]
        DB[("SQLite<br/>metadata only")]
        QD[("Qdrant<br/>chunks + images")]
    end

    SPA -->|HTTP| ROUTES
    SPA <-->|WebSocket| WS
    MCP_C --> MCPSRV

    WATCH --> JQ
    SCAN --> JQ
    SYNC -->|pull files to disk| WATCH
    ROUTES -->|enqueue sync / reindex| JQ
    JQ --> WORK --> IDX
    IDX --> PARSE --> CHUNK --> EMB
    IDX --> CAS
    IDX --> DB
    EMB --> QD

    WORK -->|publish job.*| EVENTS
    IDX -->|publish file.* / folder.*| EVENTS
    EVENTS --> WS
    ROUTES --> DB
    MCPSRV --> QD
    MCPSRV --> DB
```

**Key invariants** (from the code's own module docstrings):

- Re-indexing is **whole-file** — any change resets `state='pending'` and
  re-runs the full extract → chunk → embed pipeline against the new bytes.
- **SQLite stores metadata only.** Extracted text and image bytes live in
  content-addressed `cas/` blobs, refcounted. Deleting or reindexing a file
  only decrefs its blobs; `services/cas_gc.py` sweeps the ones that stay at
  refcount 0 for `VOITTA_CAS_GC_QUIET_PERIOD_S` (default 1 h), every
  `VOITTA_CAS_GC_INTERVAL_S` (default 1 h, first run 5 min after boot;
  `VOITTA_CAS_GC_ENABLED=false` turns it off). It never deletes a blob a
  `files`/`images` row still names, and re-checks each candidate under the
  extract lock, so a blob re-used mid-sweep survives.
- **Two Qdrant collections per embedding profile**: chunks (dense + sparse
  BM25, RRF-fused) and images (searchable by text *or* image). The default
  `gemma2` profile embeds both with EmbeddingGemma-2 into `chunks__gemma2` /
  `images__gemma2`; `e5-siglip` (e5-base-v2 + SigLIP-2) uses the historical
  `chunks` / `images`. See "Embedding profiles" below. Each point carries an
  `allowed_users` payload for the ACL filter.

### Embedding profiles

`services/embedding/profiles.py` defines two profiles; the active one decides
the models, the version stamps written into payloads, and the collection names.

| Profile | Text | Images | Collections |
|---|---|---|---|
| `gemma2` | EmbeddingGemma-2 (`title: {rel_path} \| text: …`, 512 tokens) | EmbeddingGemma-2, 560 vision tokens, same model instance | `chunks__gemma2`, `images__gemma2` |
| `e5-siglip` | e5-base-v2 (`passage: …`) | SigLIP-2 base (queries padded to 64 tokens) | `chunks`, `images` |

**The profile is decided once and recorded** in SQLite `app_settings`
(`embedding_profile`). On an install's first start the app takes
`VOITTA_EMBEDDING_PROFILE` if set; else `e5-siglip` if SQL already holds
indexed content (every install from before profiles is e5 + SigLIP, even one
whose Qdrant data was lost); else `VOITTA_DEFAULT_EMBEDDING_PROFILE`
(`gemma2`; the desktop launcher sets `e5-siglip`). After that only
`migrate_embedding_profile.py --finish` changes it. The startup log line and
the settings overview (`embedding` block) show the profile and why.

**Safety checks — startup aborts with `ProfileMismatchError` when:**

- `VOITTA_EMBEDDING_PROFILE` disagrees with the recorded profile (switching
  needs the data migrated first; the message says how);
- the profile's collections were built by another profile, another model or
  another vector size — SQLite `collection_meta` records all three per
  collection (pre-profile `chunks` / `images` are backfilled as `e5-siglip`).
  All the models emit 768-d vectors, so Qdrant itself would never object;
- the profile is marked as still being migrated to.

Startup also fails if Qdrant cannot be read: an unreachable store is an error,
never "no collections", so it can neither change the profile nor make search
silently empty.

`VOITTA_DENSE_MODEL`, `VOITTA_IMAGE_MODEL`, `VOITTA_DENSE_VERSION` and
`VOITTA_IMAGE_VERSION` configure `e5-siglip` only; `gemma2` ignores them and
logs a warning. Orphan sweeps, `reembed_stale.py` and `rebuild_index.py` act on
the active profile's collections only.

### Index safety

Every start sweeps Qdrant for *orphans*: points whose chunk or figure row is
gone from SQLite. Run against an empty or wrong database, that sweep would
delete the whole index, so it refuses — deleting nothing and logging
`orphan … sweep refused` at ERROR — when SQLite has no rows for a populated
collection, or when more than 1% of a collection (and more than 100 points)
would go. A healthy install never has that many orphans, and leftover ones
are harmless (search drops hits whose row is gone). If you see the refusal,
first check that `VOITTA_DATA_DIR` points at this install's database.

The opposite drift — points missing for files SQLite calls indexed — makes
search silently skip those files. Startup logs it per folder
(`index health: folder …: N of M chunk(s) … have no point in Qdrant`), the
folder panel shows "⚠ Reindex needed", and `scripts/doctor.py` fails on it,
for text chunks per folder and for figures install-wide. Reindex the folder
to repopulate.

### Switching embedding profile

`scripts/migrate_embedding_profile.py` re-embeds from what is already stored —
chunk text in SQL, figure blobs in the CAS — so nothing is re-parsed.

```bash
python scripts/migrate_embedding_profile.py --to gemma2 --dry-run   # counts + time estimate
python scripts/migrate_embedding_profile.py --to gemma2             # bulk; the app keeps serving
# stop the app
python scripts/migrate_embedding_profile.py --to gemma2 --finish    # last pass + switch
# start the app: it serves gemma2
python scripts/migrate_embedding_profile.py --to gemma2 --drop-old  # later: delete chunks / images
```

- **Bulk phase** (no flag) runs beside the live app with standalone Qdrant
  (`VOITTA_QDRANT_URL`, the server / Docker setup). With embedded or managed
  Qdrant (the desktop default) the store belongs to one process: stop the app
  for every phase. It writes only the target's collections — which the app
  never touches while it serves the other profile — and marks the migration
  in progress in `app_settings`.
- **`--finish`** needs the app stopped. It repeats passes until one finds
  nothing to do, then records the new profile and clears the mark in one
  transaction. Items that could not be embedded (undecodable image, missing
  CAS blob) are listed and block the switch unless `--accept-failures`.
- **Resumable**: each pass diffs SQL against the target (chunk ids and
  content hashes per file, figure CAS ids per file, version stamps) and
  embeds only the difference; folder cards are rebuilt and target-side
  orphans swept. Page renders are never embedded.
- **Rollback**: before `--finish`, stop and do nothing — the old profile kept
  serving. After it, migrate back the same way (`--to e5-siglip`, bulk then
  `--finish`): the old collections were kept, so only what changed since is
  re-embedded. Do not flip `VOITTA_EMBEDDING_PROFILE` instead; the app
  refuses, because the old collections stopped receiving updates at the
  switch.
- **GPU**: the script is a separate process, so the app's `gpu_lock` does
  not cover it. On a shared card the target model (EmbeddingGemma-2, ~2.2 GB
  peak) comes on top of the app's embedders and the MinerU daemon; run the
  bulk phase when indexing is quiet or check `nvidia-smi` first.
- Throughput on an RTX 5070: 128 chunks/s and 8 images/s for `gemma2`,
  about 2 h per million chunks plus 3.5 h per 100k figures.
- Docker images bake in only `PREWARM_PROFILES` (default `gemma2`); build
  with `--build-arg PREWARM_PROFILES=gemma2,e5-siglip` for an install that
  serves `e5-siglip` until it migrates.

### Qdrant runtime modes

`VOITTA_QDRANT_MODE` selects the vector-store backend
([config.py](../src/voitta_rag_enterprise/config.py)):

| Mode | What runs | Use |
|------|-----------|-----|
| `embedded` (default) | in-process `QdrantClient(path=…)` — pure Python, stripped-down engine | dev / small installs |
| `standalone` | external Qdrant server at `VOITTA_QDRANT_URL` | Docker / k8s |
| `managed` | the app spawns the **native Qdrant binary** as a localhost child process | desktop app, single-host server |

**Managed mode is hard-fail by design** — if the binary is missing, won't
launch, or doesn't become healthy, boot crashes; there is no fallback to
embedded. The lifecycle
([services/qdrant_process.py](../src/voitta_rag_enterprise/services/qdrant_process.py))
guarantees cradle-to-grave ownership of the sidecar:

```mermaid
flowchart TB
    BOOT["start_managed_qdrant()"] --> SWEEP["orphan sweep:<br/>qdrant.pid from a dirty death?<br/>verify pid runs OUR binary → kill"]
    SWEEP --> PORT["ports: 0 (default) = pick free ephemeral;<br/>pinned port busy ⇒ HARD ERROR<br/>(never adopt a foreign Qdrant)"]
    PORT --> SPAWN["spawn binary<br/>cwd=storage dir · per-boot API key<br/>stdout/stderr → qdrant.log (truncated)"]
    SPAWN --> READY{"ready = child alive<br/>AND /readyz 200 with OUR key"}
    READY -->|child died| FAIL["raise with qdrant.log tail"]
    READY -->|ok| WATCH["watchdog thread: proc.wait()"]
    WATCH -->|unexpected exit| DIE["CRITICAL log + SIGTERM self<br/>(hard-fail, no respawn)"]
    WATCH -->|stop requested| QUIET["quiet — lifespan finally /<br/>atexit ran stop_managed_qdrant()"]
```

- **Storage** `data_dir/qdrant_managed/` (also holds `qdrant.pid`,
  `qdrant.log`, and `snapshots/` — snapshots path is pinned via env and the
  child's CWD is the storage dir, because Qdrant resolves `./snapshots/tmp`
  relative to CWD and a `.app` bundle's inherited CWD is read-only).
- **Identity, not just a port:** a per-boot random API key is passed to the
  child and required on every readiness probe and client call
  (`vector_store.get_client()` connects with it), so even a port race can't
  attach the app to a Qdrant it doesn't own.
- **Shutdown:** the lifespan `finally` calls `stop_managed_qdrant()`
  (atexit is only a backstop); the pidfile sweep at next boot covers
  SIGKILL/crash deaths.

---

## 2. File ingestion pipeline

The full lifecycle from a filesystem change to a searchable file. The watcher
debounces, enqueues an `extract` job, the worker claims it, and the
`services/indexing/` package (`extract.py` + `embed.py` + `accounting.py`)
runs every stage under `_EXTRACT_LOCK`. Text and image embeds run **inline**
within the same extract job (not as separate queued jobs).

```mermaid
sequenceDiagram
    autonumber
    participant FS as Filesystem
    participant W as watcher.py
    participant Q as job_queue (SQLite)
    participant WK as worker.py
    participant IX as indexing.run_extract
    participant P as parser
    participant C as chunking
    participant CAS as CAS (disk)
    participant E as embedders (GPU)
    participant QD as Qdrant
    participant EV as events → SPA

    FS->>W: file created / modified
    W->>W: _Debouncer coalesce 0.5s<br/>key = folder_id:rel_path
    W->>Q: upsert File (state=pending)
    W->>Q: enqueue("extract", {file_id}, dedup_key="extract:id")
    W->>EV: publish file.upserted (shows pending file)

    WK->>Q: claim_one() → state queued→running, attempts++
    WK->>EV: publish job.started
    WK->>IX: run_extract({file_id})

    Note over IX: acquire _EXTRACT_LOCK (process-wide)
    IX->>IX: resolve path · stat (size cap) · read bytes · sha256
    alt sha matches previous extract
        IX->>IX: short-circuit (no-op + state heal)
    else changed
        IX->>P: parse → markdown + images + page renders + layout
        IX->>CAS: write text.md, image blobs, page renders, layout JSON
        IX->>C: chunk(markdown) → ChunkInfo[]
        IX->>IX: commit_indexing (txn):<br/>replace chunks/images, CAS refcounts,<br/>ChunkImageLink within nearby radius
        Note over IX: File → extracted · pending_embeds = (1 if chunks) + n_images
        IX->>E: embed text (dense + sparse BM25) [gpu_lock]
        IX->>QD: replace_chunks_for_file (batches of 256)
        IX->>E: embed each image [gpu_lock]
        IX->>QD: upsert image points (CAS-dedup via file_ids[])
        IX->>IX: decrement pending_embeds → 0 ⇒ File = indexed
    end
    Note over IX: release _EXTRACT_LOCK

    WK->>Q: mark_done()
    WK->>EV: publish job.finished + folder.stats_changed
```

### Pipeline stages inside `services/indexing/`

Most stages are wrapped in a `_stage()` context manager for timing/logging
(the unchanged-short-circuit check is an early return, not a wrapped stage):

| # | Stage | `_stage()`? | What it does |
|---|-------|:---:|--------------|
| 0 | `check_row_state` | ✓ | Dead row ⇒ dead job: abort if the File row is gone or already `deleted` (a scan can mark a file deleted while its extract is still queued; running it would re-read — for cloud stubs re-*download* — content the app considers gone) |
| 1 | `resolve_path` | ✓ | File + Folder rows → absolute path |
| — | native Google doc export | — | `.gdoc/.gsheet/.gslides` carry no local bytes: try the **anonymous** export endpoint (works for link-shared docs → parse the rendered PDF/XLSX); else park as `unsupported` "indexed as link" (its `source_url` stays searchable) |
| 2 | `stat` | ✓ | Existence + size `< max_file_bytes` (indexing cap); oversized data files (json/csv/…) park as `unsupported` |
| — | cloud-stub guard | — | A **dataless File Provider placeholder** under `~/Library/CloudStorage` (size > 0, zero blocks) is parked as `unsupported` "cloud-only" instead of read — reading would force a synchronous, untimed full download. `VOITTA_CLOUD_MATERIALIZE_ON_INDEX=true` restores download-on-read |
| 3 | `read_bytes` | ✓ | Read full file into memory |
| 4 | `sha256` | ✓ | Hash → `file_cas_id` |
| — | short-circuit unchanged | — | Early return (no-op) if sha matches prior extract, after healing orphaned states |
| 5 | `find_parser` | ✓ | Registry lookup by extension; else → `unsupported` |
| 6 | `parse` | ✓ | `ParseResult`: markdown, figures, page renders, layout, `char_to_page` |
| 7 | `cas_write_*` | ✓ | Several stages: `cas_write_text`, `cas_write_images`, `cas_write_page_images`, `cas_write_page_layout`, `cas_write_char_to_page`, `cas_write_manifest`, … → `cas/files/<sha>/...` and `cas/images/<sha>.bin` |
| 8 | `chunk` | ✓ | Chunking registry → `ChunkInfo[]` |
| 9 | `commit_indexing` | ✓ | Txn: replace chunks/images, refcounts, `ChunkImageLink` |
| 10 | `embed_text_inline` | ✓ | Dense + sparse vectors → `chunks` collection (if any chunks) |
| 11 | `embed_image_inline` | ✓ | image vectors → the profile's image collection, per-image (failures non-fatal) |

### PDF parsing: the MinerU daemon

PDFs parse in a **long-lived MinerU 4 subprocess** (`_MineruDaemon` in
[parsers/pdf_parser.py](../src/voitta_rag_enterprise/services/parsers/pdf_parser.py),
worker in `_mineru_subprocess.py`): the first parse pays the import + model
load (a few seconds), later parses reuse the warm process, and a watchdog
hard-kills it after `pdf_parse_timeout_s` (default 600 s; the file parks as
`error`, the queue moves on, and the next file gets a fresh daemon). PDFs over
~24 pages are parsed in **buckets of `pdf_pages_per_bucket`** (default 20) —
one daemon request per page range on the original file — under `gpu_lock`,
then merged. On a subprocess failure the file's stored `error` names MinerU's
error code where it has one (`MinerU error [file_corrupted]: …`) and includes
the **subprocess traceback tail**; the full traceback lands in
`logs/indexing.log`. A password-protected PDF parks as `unsupported`, not
`error`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `VOITTA_PDF_PARSE_TIER` | `basic` | MinerU tier. `basic`: layout, OCR, formula and table models, no VLM (~0.9 GB of weights; CUDA, Apple MPS or CPU). `flash`: the PDF's own text layer only, no models — fast, but scanned pages come out empty. |
| `VOITTA_PDF_PARSE_METHOD` | `auto` | MinerU `parse_mode`: `auto` (text layer where usable, OCR elsewhere), `txt`, `ocr`. |
| `VOITTA_PDF_PAGES_PER_BUCKET` / `VOITTA_PDF_PARSE_TIMEOUT_S` | 20 / 600 | Bucket size and per-bucket watchdog (also admin-tunable). |
| `VOITTA_MINERU_VRAM_GB` | 0 | Shared-GPU cap, see below. |

There is no OCR-language setting: MinerU 4 uses its multilingual model.
`VOITTA_PDF_LANG` is ignored (a warning is logged if it is still set).

**Models and config.** MinerU keeps its weights under `$MINERU_HOME/models`
(default `~/.mineru/models`; the Docker image sets `MINERU_HOME=/opt/mineru`)
and its optional config in `$MINERU_HOME/config.yaml` — not `~/mineru.json`,
which MinerU 4 does not read. Weights download on first use; to fetch them
ahead of time (or check them):

```bash
python -m mineru.kit.main models download --tier basic --source huggingface
python -m mineru.kit.main models verify --tier basic
```

MinerU picks its small-model backend itself: Torch when it sees a GPU, ONNX on
CPU (`MINERU_MODEL_SMALL_BACKEND=torch|onnx` overrides). The Docker image
bakes both.

**Environment the daemon sets** (each with `setdefault`, so an explicit value
in the environment wins): `MINERU_PDF_RENDER_THREADS=1` (page rendering runs
in one spawn-started worker process — a bucket never needs more),
`MINERU_PDF_RENDER_TIMEOUT` (MinerU's 300 s, or 80 % of
`pdf_parse_timeout_s` if that is lower, so a stuck render fails as a MinerU
error before the watchdog fires; changing the parse timeout in the admin UI
restarts the idle daemon so this follows), `MINERU_PROCESSING_WINDOW_SIZE=1`
on macOS (page-at-a-time keeps MPS memory flat), and
`MINERU_VIRTUAL_VRAM_SIZE` from `VOITTA_MINERU_VRAM_GB`.

The daemon runs in **its own process group** with its render workers; the
watchdog, a job cancel and app shutdown kill the whole group, and the daemon
kills itself if the app process disappears. It answers on a private pipe, so
anything a library prints to stdout goes to the log instead of the protocol.

> **Shared GPU → `CUDA out of memory`.** MinerU sizes its inference batches
> from the card's *total* memory, not what is free. When other services hold
> most of the GPU, larger PDFs fail with `torch.OutOfMemoryError` and park as
> `error`. Set `VOITTA_MINERU_VRAM_GB` to the memory MinerU can actually use
> (e.g. `6`; passed to the subprocess as `MINERU_VIRTUAL_VRAM_SIZE`), restart,
> then reindex the folder with *errors only*. Default `0` keeps MinerU's
> auto-detection, which is right for a dedicated GPU.

> **Lazy models.** MinerU downloads each model on first *need*, not all at
> once — a server that has only parsed text PDFs may not have the formula or
> table models yet. Offline that surfaces as a model-not-found error on the
> first PDF that needs one; run the `models download` command above while
> online.

**Layout blocks** (`page_layout.json`, `get_page_layout`) are MinerU's
content list: `bbox` is in **per-mille of the page** (0–1000, top-left
origin), headings are `text` blocks with `text_level`, and the block types
include `chart`, `code` and `list` besides `text`/`image`/`table`/`equation`.
Files indexed before the MinerU 4 upgrade keep PDF-point bboxes and their
old block set until they are re-indexed.

**Comparing parsers.** `scripts/pdf_parse_compare.py` runs the app's own
`PdfParser` from two installs (e.g. before and after a MinerU upgrade) over
the same PDFs and prints text similarity, image counts, timings, memory and
layout-type deltas against the upgrade gate.

**Image ↔ chunk linkage:** every extracted image gets an *anchor chunk* (the
chunk straddling its position in the markdown). Chunks within
`chunk_image_link_radius` get a `nearby_image` link, with chunk-index distance
stored as the score (`chunk_image_links.distance`).

**Image dedup:** image points carry a `file_ids` **array**. If the same
`image_cas_id` was already embedded for another file, the existing point is
reused and the new `file_id` is appended instead of re-embedding.

### Parser output matrix

A `ParseResult` can carry up to four artifact kinds; what each parser emits
differs. This drives both what's searchable and what the file-tree expand view
shows (it offers an *images* row and, for PDFs only, a *layout* row).

```mermaid
flowchart LR
    F["file bytes"] --> P{parser by ext}
    P -->|pdf| PDF["MinerU"]
    P -->|docx| DOCX["python-docx"]
    P -->|xlsx · xlsm| XLSX["openpyxl"]
    P -->|xls| XLS["xlrd"]
    P -->|pptx| PPTX["python-pptx"]
    P -->|epub · azw3| BOOK["stdlib zip + MuPDF"]
    P -->|png·jpg·svg·cad…| OTHER["image / svg / cad / …"]
    PDF --> A1["markdown · figures · page renders · page_layout"]
    DOCX --> A2["markdown · figures (inline + swept)"]
    XLSX --> A3["markdown tables · figures (xl/media)"]
    XLS --> A4["markdown tables only"]
    PPTX --> A5["markdown · figures · page renders"]
    BOOK --> A6["markdown · figures · page renders"]
```

| Format | Text | Embedded images | Page renders | `page_layout.json` |
|--------|:----:|:----:|:----:|:----:|
| PDF | ✓ | ✓ (cropped figures) | ✓ (per-page WebP) | ✓ (**only PDF emits this**) |
| docx | ✓ | ✓ inline **+ swept** (anchored, tables, headers/footers) | — | — |
| xlsx / xlsm | ✓ (tables) | ✓ (harvested from `xl/media/`) | — | — |
| **xls** (legacy BIFF) | ✓ (tables) | ✗ — **text only** (OLE/Escher; not worth the cost — use .xlsx) | — | — |
| pptx | ✓ | ✓ | ✓ (slide renders) | — |
| epub | ✓ | ✓ (anchored at their text offset) | ✓ (MuPDF's layout — not print pagination) | — |
| **azw3** (Kindle KF8) | ✓ | ✓ | ✓ | — |
| image / svg / cad | — | ✓ (the file itself / rasterised / rendered) | — | — |

`azw3` is unpacked to an EPUB by the GPL-3.0-only `mobi` package and then
parsed as one ([parsers/azw3_parser.py](../src/voitta_rag_enterprise/services/parsers/azw3_parser.py)).
That package is the optional `kindle` extra (`pip install '.[kindle]'`), kept
out of core so a commercially licensed build can leave it out; without it — and
for DRM-protected books or the older KF7 `.mobi`/`.azw` — the file is parked as
`unsupported` with the reason. Book page renders share the PDF switch and caps
(`VOITTA_PDF_RENDER_PAGES`, page-render long edge / WebP quality) and stop at
2000 pages per book; a book indexed before page renders existed gets them from a
reindex scoped with `extensions: [".epub"]`.

Embedded-image extraction for OOXML (docx/xlsx/pptx) harvests rasters straight
from the package `*/media/` folder ([parsers/_ooxml.py](../src/voitta_rag_enterprise/services/parsers/_ooxml.py)),
so anchored/table/header pictures aren't missed; vector parts (emf/wmf/svg) and
sub-32px glyphs are skipped. docx additionally keeps a positioned inline walk so
its figures anchor to the right chunk; swept (non-inline) and all xlsx images
land at position 0.

### File-tree expandability

The chevron is gated on *content*, decided up front from the file payload (which
carries `image_count`) — no fetch, so a picture-free office doc shows no chevron
rather than expanding to an empty "No previews". When expanded, the view loads
an *images* row and (PDF only, since `page_layout.json` is PDF-only) a *layout*
row. The fetched artifact lists are cached per file id; the cache is dropped
when a `file.upserted` event arrives with `state == "indexed"` (the file's
images/layout were just re-committed — an expanded row refetches live instead
of showing the pre-index fetch) and on `file.deleted`.

```mermaid
flowchart TB
    F["file row (rel_path, image_count)"] --> E{"ext in expandable set?<br/>pdf·docx·xlsx·pptx·…"}
    E -->|no| NX["no chevron<br/>(xls, txt, …)"]
    E -->|yes| P{"is PDF?"}
    P -->|yes| EXP["expandable → images + layout rows"]
    P -->|no| IC{"image_count &gt; 0?"}
    IC -->|yes| EXI["expandable → images row"]
    IC -->|no| NX2["no chevron"]
    EXP -.rare: both empty.-> NP["'No previews' safety row"]
```

---

## 3. Job queue mechanics

A SQLite-backed queue with per-key in-flight deduplication. No automatic retry
loop — failure is terminal; the operator requeues via a folder reindex.

The worker loop itself is **crash-proof against infrastructure errors**:
each iteration (claim → run → mark) is guarded, so a transient SQLite
"database is locked" during a bulk write burst logs, pauses 2s, and keeps
consuming instead of silently killing the worker task (the historical
failure mode: thousands of rows stuck `queued` with nothing claiming,
until a process restart). A claimed job whose `mark_done`/`mark_error`
itself failed stays `running` and is flipped to `error` by
`reclaim_abandoned_jobs()` on the next startup — the same recovery path
as any mid-job crash.

```mermaid
flowchart LR
    subgraph producers["Producers"]
        Wv["watcher"]
        Sc["scanner"]
        Rx["REST /reindex"]
        Sy["REST /sync"]
        Gc["scheduler"]
    end

    Wv -->|extract / delete_file| ENQ
    Sc -->|extract| ENQ
    Rx -->|reindex_folder| ENQ
    Sy -->|sync| ENQ
    Gc -->|"sync (auto-sync, hourly)"| ENQ

    ENQ{{"enqueue()"}}
    ENQ -->|dedup_key in-flight?| DEDUP{existing<br/>queued/running?}
    DEDUP -->|yes| REUSE["return existing id<br/>(no new row)"]
    DEDUP -->|no| ROW["insert Job<br/>state=queued"]
    ROW --> FA["folder_active.on_enqueued<br/>→ folder.active_changed"]

    ROW --> CLAIM["claim_one()<br/>queued→running, attempts++"]
    CLAIM --> RUN["handler runs"]
    RUN -->|ok| DONE["mark_done → done"]
    RUN -->|raise| ERR["mark_error → error"]
    DONE --> FAF["folder_active.on_finished"]
    ERR --> FAF
```

### Job kinds

| Kind | Payload | Producer | Handler |
|------|---------|----------|---------|
| `extract` | `{file_id}` | watcher, scanner, reconcile | `run_extract` |
| `embed_text` | `{file_id, round}` | inline (within extract) | `run_embed_text` |
| `embed_image` | `{image_id, round}` | inline (within extract) | `run_embed_image` |
| `delete_file` | `{file_id}` | watcher (on delete), scanner (vanished rows) | `run_delete_file` |
| `sync` | `{folder_id}` | REST `/folders/{id}/sync`, auto-sync scheduler | `run_sync` |
| `reindex_folder` | `{folder_id, file_ids}` | REST `/folders/{id}/reindex` (optional `rel_dir` subtree scope + `states` filter — e.g. `["error","unsupported"]` retries only failed/skipped files without re-parsing the healthy corpus; the SPA's Reindex dialog defaults to that scope — + `extensions` filter, e.g. `[".epub"]`, to re-parse one format after its parser gains a capability) | `run_reindex_folder` |

> **`gc_cas` is reserved, not wired.** The worker registers a `gc_cas` kind but
> it's a **no-op** and nothing enqueues it. CAS blobs *are* refcounted
> (`cas_refs`; decref stamps `last_decref_at`), and `cas/gc.py:sweep()` exists
> to reclaim long-zero blobs — but it has no callers and no scheduled job,
> so CAS is not garbage-collected at runtime.

- **Dedup key** (e.g. `extract:42`) guarantees at most one in-flight job per
  resource. A duplicate enqueue returns the existing id and does **not** bump
  the folder-active counter.
- **Attempts** increments on each `claim_one`. On process restart, any rows
  left `running` are swept to `error` ("abandoned").
- **Google Drive `sync` quota behavior:** per-tab Google Sheets reads are
  paced **process-wide** (default 50/min, `VOITTA_SHEETS_READS_PER_MIN`;
  `<=0` disables) because the 60-reads/min/user Sheets quota is shared
  across all export/download threads — uncoordinated per-request backoff
  alone collectively exceeded it until files exhausted retries and landed
  in `stats.errors`. Retried attempts consume a paced slot like first
  attempts. A 403 `exportSizeLimitExceeded` on a native export (e.g. the
  full-workbook `.xlsx` sidecar of an oversized Sheet) is a **skip, not an
  error**: counted in `stats.files_too_large` (mirroring `files_404`),
  info-logged, re-checked cheaply each sync — the per-tab markdown already
  carries the content.

---

## 4. File & job state machines

```mermaid
stateDiagram-v2
    direction LR
    [*] --> pending: watcher/scanner sees file
    pending --> extracted: commit_indexing (has chunks/images)
    pending --> indexed: commit_indexing (nothing to embed)
    pending --> unsupported: no parser / size cap
    extracted --> embedding: embed stage starts
    embedding --> indexed: pending_embeds → 0
    pending --> error: any stage raises
    extracted --> error
    embedding --> error
    indexed --> pending: file changed (whole-file reindex)
    error --> pending: reindex
    pending --> deleted: file vanished
    indexed --> deleted
    deleted --> [*]
```

```mermaid
stateDiagram-v2
    direction LR
    [*] --> queued: enqueue()
    queued --> running: claim_one()
    running --> done: mark_done()
    running --> error: mark_error()
    running --> error: process restart (abandoned)
    done --> [*]
    error --> [*]
```

---

## 5. Event system & websocket propagation

The WebSocket is the **single source of truth** for client state. Every
server→client state update — live data *and* every modal's state — flows
through one channel: an authenticated handshake, a full **snapshot** on
connect, then coalesced **deltas**. Mutations are still HTTP `POST`/`PATCH`
(the command path); the UI never refetches — it waits for the WS echo. This is
what makes reconnect bulletproof: a dropped socket re-snapshots on reconnect,
so a client that missed events converges back to server truth with **no page
reload** and no HTTP fallback.

`services/events.py` is an in-process topic broker. Publishers (any thread)
call `events.publish(topic, event)`; per-connection `Subscription` inboxes
buffer and **coalesce** by `(type, id)` so the client sees only the latest
state per resource. `api/ws.py` authenticates, sends the snapshot, then drains
the buffer in batches — filtering every batch per-connection by ACL.

Before any of that, a handshake whose `Origin` is not this server's own (or
`VOITTA_PUBLIC_BASE_URL` / `VOITTA_WS_ALLOWED_ORIGINS`) is refused with
close code 4403 (`api/origin.py`): the socket authenticates by cookie, and a
page on a sibling subdomain would otherwise be able to open it as the
signed-in user. The assistant's `/ws/assistant` uses the same guard (§14).
The `jobs` snapshot and `GET /api/jobs/recent` share one ACL-scoped query
(`services/job_listing.py`).

### Connection lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant C as Browser (ws.js)
    participant W as api/ws.py
    participant A as deps.resolve_ws_user
    participant SB as api/snapshot.py
    participant EV as events.Subscription

    C->>W: WS connect (session cookie)
    W->>A: resolve_ws_user(ws.session)
    alt not signed in (multi-user)
        A-->>W: None
        W-->>C: close 4401 → ws.js reloads to sign-in
    else authenticated
        A-->>W: (user, is_admin)
        C->>W: {type:subscribe, topics}
        W-->>C: {type:subscribed}
        W->>EV: attach Subscription(user_id, is_admin, visible)
        W->>SB: build_snapshot (ACL-scoped, off-thread)
        SB-->>C: snapshot frames (admin/keys first if subscribed, then folders/active/files/jobs)
        W-->>C: {type:synced}  → pill goes green
        loop until disconnect
            W->>EV: refresh visible set if acl_version moved
            EV-->>W: drain(512), filter by ACL + topic plane
            W-->>C: single event or {type:batch, events:[…]}
        end
    end
```

### Per-connection delivery filter (`ws.py:_deliverable`)

Three scoping planes, applied to every drained batch:

```mermaid
flowchart TB
    E["event"] --> T{"type prefix?"}
    T -->|admin.*| AD{"sub.is_admin?"}
    AD -->|yes| OK["deliver"]
    AD -->|no| DROP["drop"]
    T -->|keys.*| KE{"event.user_id == sub.user_id?"}
    KE -->|yes| OK
    KE -->|no| DROP
    T -->|folder-scoped| FL{"folder_id in visible<br/>(union pre-refresh set)?"}
    FL -->|"yes / no folder"| OK
    FL -->|no| DROP
```

- **Folder ACL:** `_event_folder_id(event)` ∈ the connection's cached
  `visible` set (owned + granted + email/group-shared + community-shared —
  see §7 *Sharing*). **Admins get a real `visible` set
  just like everyone else** — `is_admin` never widens folder/file/job
  visibility, only the `admin` topic (an empty folder one user creates is
  invisible to every other user, admin or not). `visible = None` (no folder
  filter) is reserved for **single-user mode**, where the lone identity owns
  everything — there the SPA also hides the per-folder **share pill**
  (keyed on `single_user` from `GET /api/auth/me`): with no second user
  sharing is a no-op, so the control isn't rendered at all. This mirrors
  `routes/folders.list_folders` exactly. Removals
  filter against the **union** of the pre- and post-refresh visible sets so
  `folder.removed` / `file.deleted` for a folder you *could* see still arrive
  (a folder you never could see stays filtered — no leak).
- **ACL freshness:** folder add/remove/share/grant/revoke bump a global
  `acl_version`; the pump recomputes `visible` off-thread on the next tick.
- **admin plane:** `admin.*` delivered only to admin connections.
- **keys plane:** `keys.*` delivered only to the owning user (even for admins —
  keys are personal).

### Topics & events

| Topic | Events | Scope · coalesced by |
|-------|--------|--------------|
| `files` | `file.upserted` (carries `folder_id`) | folder · `file.id` |
| `files` | `file.deleted` (enriched with `folder_id`) | folder · discrete |
| `jobs` | `job.started`, `job.finished` (enriched with `folder_id`) | folder · `job_id` |
| `jobs` | `job.progress` (transient sub-progress: `phase` + optional `done`/`total`) | folder · `job_id` |
| `folders` | `folder.upserted`, `folder.stats_changed` (compute debounced ≤1/tick per folder; carries no `index_health`), `folder.sync_source_changed`, `folder.active_changed` | folder · `folder_id` |
| `folders` | `folder.added`, `folder.removed`, `folder.sync_progress`, `folder.reindex_progress`, `folder.sync_config_changed`, `folder.gd_connected`, `folder.ms_connected` | folder · discrete |
| `admin` | `admin.snapshot` (full admin-console state: allowlist, users+groups, auth-providers, caps, settings) | admin-only · discrete |
| `keys` | `keys.snapshot` (a user's **personal** API keys — company keys are HTTP-fetched on modal open, not WS-pushed) | per-user · discrete |
| `stats` | (reserved) | — |

Snapshot frames sent on connect: `{type:"snapshot", topic, items}` for
folders/active/files/jobs, plus `admin.snapshot` (admins) and `keys.snapshot`,
terminated by `{type:"synced"}`. The same `admin.snapshot` / `keys.snapshot` /
`folder.sync_config_changed` frames are re-published on the matching mutation,
so the client applies one shape whether it's the baseline or a delta.

**Backpressure:** when the buffer exceeds capacity (16384), the oldest
*coalesced* entry is evicted (the newest snapshot is always preserved). Under
heavy indexing, tens of thousands of `file.upserted` events collapse to one
final state per file id, and the pump emits one `send_text` per scheduling
tick. (`folder.stats_changed` is throttled a step earlier still — its
*computation* is debounced to ≤1/tick per folder before it's ever published;
see §Folder stats.)

> **Sync config contract:** the heavy, secret-masked per-folder connector
> config is *not* in the global snapshot. The sync modal caches it per folder
> and trusts that cache on open; `folder.sync_config_changed` (full config
> payload, `config: null` = deleted) is the **only** thing that keeps the
> cache fresh. Therefore **every route that creates or mutates a
> `folder_sync_sources` row must publish it** via
> `publish_sync_config_changed` in
> [routes/sync/base.py](../src/voitta_rag_enterprise/api/routes/sync/base.py) —
> the PUT upsert / delete / clear-error routes (`sync/core.py`) and the
> Drive-local connect (`sync/google_local.py`) all do. A route that skips the
> publish leaves the dialog rendering a stale (possibly empty) config until a
> full page reload.

### Folder stats — one snapshot, optionally subtree-scoped

`compute_folder_stats` ([services/folder_stats.py](../src/voitta_rag_enterprise/services/folder_stats.py))
is the single source for **every** number on the Details panel: file counts by
state (including `files_cloud_only` — parked cloud placeholders, a subset of
unsupported), chunks, images, bytes, and the by-extension table. One snapshot,
so the panel can never contradict itself.

- The WS push (`folder.stats_changed`) is always **folder-level**.
- `GET /api/folders/{id}/stats?dir=<rel>` returns the same shape **scoped to a
  subdirectory** (traversal-sanitized; `dir` is echoed in the payload;
  `index_health` stays folder-level — Qdrant points are tracked per folder).
- The SPA renders the panel from one cached snapshot per scope (key
  `folderId` or `"folderId:relDir"`). A stats push stores the folder-level
  payload and drops that folder's scoped keys; if a subtree is selected the
  panel refetches the scoped snapshot, throttled to ~1 per 750 ms per key.

**Compute is debounced OFF the per-file hot path.** Recomputing whole-folder
stats once per indexed file is O(N²) per folder — heavy enough (at 12k+ files)
to saturate the GIL and starve the single indexer worker while the GPU sat at
0%. Two mechanisms keep it cheap:

- **Debounce.** The indexer hot path (`publish_file_upserted`) calls
  `mark_folder_stats_dirty(folder_id)` — a thread-safe set-add, no compute.
  A background `run_stats_flusher` (started in the lifespan next to the
  auto-sync scheduler) drains the dirty set every ~1.5 s and publishes **at
  most one** compute per folder per tick, trailing-edge so the final
  post-burst state always lands. When no flusher runs (tests,
  `VOITTA_DISABLE_BACKGROUND`), `mark_folder_stats_dirty` falls back to a
  synchronous publish, so behaviour there is unchanged. This is a stronger
  guarantee than the events layer's *delivery* coalescing (§Topics): the
  expensive *computation* now runs ≤ once per tick, not once per file.
- **Cheap compute.** `compute_folder_stats` reads lightweight column tuples
  (no ORM hydration of every row) and aggregates chunks/images via **JOINs**
  on `File` — not a giant `IN (all file ids)` list. The `folder_id` / `file_id`
  filters ride the `UNIQUE(folder_id, rel_path)` / `UNIQUE(file_id, chunk_index)`
  autoindexes (verified via `EXPLAIN QUERY PLAN`; the chunks JOIN is covering),
  so no extra index is needed.
- **`index_health` is on-demand only.** The live push omits it
  (`include_health=False`) — it needs a Qdrant point count, and firing that per
  publish is what made the count ~⅓ of all Qdrant traffic and contends with the
  indexer's own upserts on the single Qdrant worker. The REST endpoint computes
  it (`include_health=True`) so the "⚠ Reindex needed" badge is accurate on
  folder-select; the frontend guards its absence. `out_of_sync` means fewer
  chunk points than the folder's indexed files have chunks (see "Index
  safety"); a file only becomes `indexed` once its points are written, so
  indexing in progress never trips it.

`publish_folder_stats(session, folder_id)` (used directly by the single-file
`delete` and the once-per-folder `reindex` paths, which aren't the O(N²) hot
path) is the immediate, synchronous version; it too defaults
`include_health=False`.

### Tree pill: syncing → indexing → indexed

The folder tree's status pill composes two server signals
([flows/tree-model.js](../static/js/flows/tree-model.js)):

- **`indexing`** — the folder has queued/running jobs (`folder.active_changed`
  set) AND non-terminal files in the subtree.
- **`syncing`** (root rows only, overrides everything except `error`) — the
  folder's sync source has `sync_status == "syncing"`. A sync can run with
  ZERO queued jobs (e.g. Google Drive materializing its tree), which is
  exactly when "indexed" would lie. Boot truth ships as `sync_status` on
  every folder row (REST + WS snapshot); live transitions arrive as
  `folder.sync_source_changed`; the snapshot resets the overlay on reconnect.

The separate **share pill** on owned root rows (gray `Private` / green
audience / blue targeted counts) renders from `shared` +
`share_groups`/`share_people` on the folder row and opens the share modal
— see §7 *Sharing*.

### Client-side burst absorption

Server-side coalescing caps what goes over the wire, but a bulk file
arrival (git clone landing ~150k files, a large Drive sync) still emits
one `file.upserted` per distinct file. The SPA absorbs the burst in two
stages ([ws.js](../static/js/ws.js),
[render/render-loop.js](../static/js/render/render-loop.js)):

- **Store writes are coalesced per microtask tick** — `file.upserted` /
  `file.deleted` accumulate in a Map and flush as ONE O(n) rebuild of the
  files store per tick, instead of a findIndex + full array copy per event
  (O(n²) across a burst — the historical "frozen tree for minutes during a
  clone" failure mode). Snapshots discard queued deltas (server truth
  replaces them).
- **Full tree renders are trailing-throttled to one per 200 ms** during
  sustained bursts; the first render after idle still fires on the next
  animation frame, so interactive updates stay snappy.

---

## 6. Search query path

`POST /api/search` embeds the query (dense + sparse, plus the image-side
vector under `e5-siglip`; under `gemma2` the dense query vector IS the
image query, embedded once), resolves the visible-folder ACL filter, then
queries both of the profile's Qdrant collections and RRF-fuses the chunk
results. A collection that does not exist yet (nothing indexed) yields no
hits rather than an error.

```mermaid
sequenceDiagram
    autonumber
    participant U as Client
    participant S as routes/search.py
    participant ACL as ACL (visible_folder_ids)
    participant E as embedders
    participant QD as vector_store → Qdrant

    U->>S: POST /api/search {query, modes, folder_ids, limit}
    S->>ACL: _resolve_folder_ids(user, requested)
    Note over ACL: multi-user: intersect requested ∩ visible<br/>empty ⇒ [-1] (Qdrant short-circuit)
    S->>E: embed_query → dense + sparse (BM25)
    S->>E: embed_text → image vector (e5-siglip only; gemma2 reuses dense)
    par chunks
        S->>QD: search_chunks(dense, sparse, folder_ids)
        QD->>QD: dense query + sparse query
        QD->>QD: RRF fuse (k=60)
    and images
        S->>QD: search_images(vector, folder_ids)
    end
    QD-->>S: hits (payload incl. folder_id, allowed_users, page, layout)
    S-->>U: SearchOut {chunks:[Hit], images:[Hit]}
```

**ACL model:** access control is enforced **at the folder level, in Python**,
before the Qdrant call. The caller's identity is their **active account**
(`users.id`, see §7) — for MCP, the account the API key was minted under.
`_resolve_folder_ids` intersects the caller's requested
`folder_ids` with their *visible* set (`visible_folder_ids` — owned +
ACL-granted + email/group-shared + community-shared, see §7 *Sharing*), so a
request can't reach into another user's folder; an empty
intersection becomes `[-1]` (an impossible id) to give Qdrant a cheap no-match
path. The resulting list is passed to Qdrant as the `folder_ids` filter. In
single-user mode the filter is skipped entirely (`None`).

> Note: point payloads do carry an `allowed_users` array, but the `/api/search`
> endpoint does **not** apply a per-user `MatchValue` filter inside Qdrant — ACL
> rests on the folder-id intersection above. (`search_chunks` / `search_images`
> accept an optional `allowed_user_id`, but the REST endpoint doesn't pass it.)

**Same gate on content-by-id routes.** Search scopes by folder set; the
file- and image-content routes scope by the *individual* row's folder.
Every `/api/files/{id}` handler (metadata, `/text`, `/raw`, `/images`,
`/page-images`, `/layout`, `/email`, `/stl`) runs through
`files._require_visible_file`, and `/api/images/{id}` resolves the image's
owning file — both call `user_can_see_folder(db, folder_id, user.id)` and
return **404** (never 403, so foreign ids aren't probeable) when the
folder isn't visible. This is what stops id-enumeration from reading
another account's content, and it applies identically to session-cookie
and API-key callers (the `deps` seam hands both the same account identity).
The check is folder-level, mirroring search — a file is reachable exactly
when its folder is (owned, ACL-granted, email-shared, group-shared,
community-shared, or single-user).

**The MCP tools carry the identical gate.** The MCP surface shares the
bearer identity (`_current_user` ContextVar → account id) but has its own
tool handlers, so it enforces the same rule independently:
`mcp_server._require_visible_file(s, file_id, user_id)` fronts every
id-taking tool — `get_file`, `get_chunk_range`, `get_chunk_images`,
`get_image`, `list_page_images`, `get_page_image`, `get_page_layout`,
`get_workbook`, `list_assets`, and `request_asset` — while `resolve_url`
folder-filters its result list. `request_asset` is gated **before** it
mints the signed `/api/assets/…` URL, because that URL is itself the
capability (the assets route carries no identity auth — see §11). `user_id`
is `None` in single-user mode, making the gate a no-op there, exactly like
the search filter. Net: `search` and every content/asset fetch — REST or
MCP — resolve content only within the caller's visible folders.

### Source provenance (owner / dates) — `meta_*`

Synced objects carry provenance the local file doesn't: who owns/created it,
who last edited it, who shared the synced root, and the source created/modified
timestamps. It's captured at sync time, stored on `File.source_meta` (JSON),
and surfaced in three places: the file-preview panel, the folder Details
rollup, and as **indexed, prefilterable** `meta_*` Qdrant payload fields on
**both** collections.

**Capture (per connector, normalized by `services/source_meta.build`):**

| | Google Drive | SharePoint / OneNote |
|---|---|---|
| owner | `owners[0]` (true owner) | `createdBy.user` (creator) |
| editor | `lastModifyingUser` | `lastModifiedBy.user` |
| shared_by | root's `sharingUser` (else owner if not owned-by-me) | library `drive.owner` (**user or group**) |
| created / modified | `createdTime` / `modifiedTime` | `createdDateTime` / `lastModifiedDateTime` |

`shared_by` is **downfilled** to every descendant of the synced root (it's a
property of the root, not the item). All synced file types are covered — Drive
binaries **and** native exports (Docs/Sheets/Slides/Forms), SharePoint drive
items, Pages, and OneNote (OneNote: dates only, no clean per-page author). The
connector stamps each file's normalized meta into `.voitta_sources.json`;
`scanner.scan_folder` loads it onto `File.source_meta` (and `run_sync` triggers
that rescan so it lands without waiting for a restart).

**Flat payload fields** (`indexing/embed.py:_build_meta_payload` →
`source_meta.payload_fields`), all optional — **absent values are omitted, not
null**:

| Field | Type · index | Meaning |
|-------|------|--------|
| `meta_owner_name` / `meta_owner_email` | keyword | responsible principal |
| `meta_editor_name` / `meta_editor_email` | keyword | last modifier |
| `meta_shared_by_name` / `meta_shared_by_email` | keyword | sharer of the synced root (downfilled; may be a group) |
| `meta_created_ts` · `meta_modified_ts` · `meta_uploaded_ts` | integer (epoch s) | source created / modified / our ingest time (`File.added_at`) |

Dates are epoch **seconds** so Qdrant `Range(gte=…/lte=…)` filters work; people
fields are `keyword` for exact match. Indexes are declared in
`vector_store._META_PAYLOAD_INDEXES` (derived from the `source_meta` field
tuples) and created on collection init. `meta_modified_ts` falls back to
filesystem mtime **only for non-synced files** (`source_url is None` — local
uploads / NFS / GitHub), where it's the real modified time; synced files always
use the source date (never the download time). The `meta_*` payload is
populated at **index time**, so existing folders need a **reindex** to backfill
the Qdrant fields.

**Where it shows in the UI** — the sidebar's **Meta** tab (one of Details /
Meta / Jobs) is the single home for all "who/when", rendered selection-aware by
`sidebar.renderMeta` from the per-file `provenance` on the `files` store (so it
populates after a sync — no reindex needed):
- **file selected** → that file's Owner · Modified by (only when ≠ owner) ·
  Shared by · Created · Modified · Indexed.
- **folder/subtree selected** → a rollup of the **selected subtree's** files
  (client-side, scoped like the Details count cards): shared-by, distinct
  owners with file counts, and the created/modified range.

(The Details tab is purely counts/stats; the file preview is purely
name + download + body. Provenance lives only on the Meta tab.)

---

### When search misses content: check and repair the index

SQL holds every chunk's text and every figure's blob; Qdrant holds the
vectors built from them. If vectors go missing (a lost or swept
collection), files still show `indexed` while search silently skips
them. `scripts/repair_index.py` compares the two id by id:

```bash
python -m scripts.repair_index                       # check, read-only
python -m scripts.repair_index --folder "McKinsey Quarterly" -v
python -m scripts.repair_index --repair --wait       # fix, wait, re-check
```

Run it with the app's own settings (same `.env`, same
`VOITTA_QDRANT_MODE` / `VOITTA_QDRANT_URL`). It reports per folder:

| Column | Meaning | `--repair` does |
|---|---|---|
| missing | chunk of an indexed file without a vector | `embed_text` for the file |
| stale | vector from another model version (or other text) | `embed_text` for the file |
| img miss | no vector carries a figure's blob | `embed_image` for one row per blob |
| unattach | the blob's vector does not list this file | `embed_image` for the row (attach only) |
| img stale | blob vector from another model version | delete it, `embed_image` again |
| empty | indexed file with no chunks and no figures | nothing: Reindex it if unexpected |

and, for a whole-index run, *defunct* points whose row is gone from SQL
(`--repair` deletes them).

How the repair behaves:

* **Nothing is parsed again.** It queues the app's own embed jobs, so the
  app must be running; they re-embed from SQL text and CAS blobs, below
  normal priority, carrying the file's current `embed_round` (a re-index
  that starts meanwhile wins and the repair job aborts).
* **A blob shared by several files takes two passes** (embed once, then
  attach the others). `--wait` waits for the jobs and repeats, up to
  `--passes` (default 3).
* **Deleting is bounded.** It refuses when SQL holds no chunks at all, and
  when more than 1 % of a collection (at least 100 points) looks defunct,
  unless `--allow-large-delete`.
* **A missing collection fails the check** instead of reading as empty:
  with the wrong `VOITTA_QDRANT_MODE` the script would otherwise read a
  fresh, empty store and report every chunk missing. If the collection
  really was lost, restart the app (it recreates the collection) and pass
  `--assume-empty`.

Exit codes: 0 consistent, 1 drift remains, 2 refused. Scanning saturn
(2.3 M chunks, 1.26 M points) takes about 100 s and 1.7 GB of RAM.

## 7. Identity & accounts: sign-in gate, Clerk directory, switching

### Named Clerk instances

Every Clerk credential is a **named instance** — "Development",
"Production", … (a Clerk *application* ships one Development and one
Production instance; each has its own users, orgs, and `sk_test_`/`sk_live_`
keypair — they share nothing at runtime). Voitta stores them as
`clerk_instances: [{name, secret_key, enabled}]` in
`<data_dir>/admin/settings.json` (`services/admin_store.py`):

- **Names are required and unique** (≤24 chars); org labels everywhere in
  the app render as **`Instance / Organization`** ("Production / Acme").
  `company_name` is display-only and restamped at every login, so renaming
  an instance self-heals without touching accounts.
- **Migration** is read-side: a legacy single `clerk_secret_key` (or the
  `CLERK_SECRET_KEY` env var) is synthesized as an instance named
  **Development**. On the first instance-list save the legacy fields are
  **mirrored back** from the Development card (rollback to a pre-instances
  build keeps Clerk working) and a `settings.json.bak-clerk-<ts>` backup
  is written once.
- **Env seeding**: `CLERK_SECRET_KEY` backs the Development card's key when
  no key is stored for it; env-sourced keys are badged *(from .env)*, are
  read-only in the UI, and are never persisted (env rotations can't be
  shadowed by a stale copy).
- **Org → instance resolution**: auth paths hold only an org id, so the
  serving instance is found by *trial* — ask each enabled instance (a
  foreign org 404s), cache the winner in-process
  (`services/clerk.py:fetch_org_members_multi`). An org whose instance was
  disabled behaves exactly like "Clerk unreachable": existing accounts
  keep working through the fail-open path; role checks fail closed.

### The account model

A `users` row is an **account**, not a person: the unique key is
`(email, company_id)`. `company_id = ''` is the reserved **Personal** account;
a real company account's id is the **Clerk organization id** (`org_…`), with
`company_name` as a display-only label (`"{Instance} / {Org}"`) refreshed at
every login (an org rename in Clerk can't fork accounts — identity is the
id, and org ids are unique across instances). Everything downstream —
`folders.owner_id`, `folder_acl`, `folder_user_settings`, `api_keys`,
`user_groups` — hangs off `users.id`, so **all of it is account-scoped for
free**: Ivan-as-Agnitio and Ivan-as-Demo are strangers unless a folder is
explicitly granted or community-shared. (Company `cvk_` API keys are the one
deliberate exception: they hang off a company scope, not an account — see
*API keys* below.)

**Sharing is a union of independent layers** — folder visibility
(`services/acl/folder_acl.py:visible_folder_ids`) is

```
visible = owned
        ∪ user grants   (folder_acl — per-account; fanned out to all
                         accounts of the grantee's email at grant time;
                         NOT community-scoped)
        ∪ email shares  (folder_email_acl — lowercased email, matched
                         against the viewer's email at query time; works
                         for addresses that haven't signed up yet
                         ("pending" — access materialises on first
                         sign-in) and is deliberately NOT restricted to
                         the owner's org)
        ∪ group shares  (folder_group_acl ⋈ user_groups — voitta-native
                         groups; membership changes apply live, no
                         re-granting)
        ∪ community     (folders.shared = 1 — the one audience-wide layer)
```

Layers never mask each other: sharing with three people, then the whole
org, then un-sharing the org leaves the three personal shares fully
intact — no state ever transfers between layers.

**The community layer is community-scoped, never global**: a company
account shares into its Clerk company; a natively-allowed Personal account
shares into the `"native"` community (allowlist users/domains +
super-admins); accounts with no community can't audience-share and see no
community shares (`services/acl/community.py:account_community`). An
unowned shared folder (owner deleted) falls back to native visibility.

The SPA surface is the per-folder **share pill** (gray `Private` / green
audience / blue targeted counts) opening the share modal
([modals/share.js](../static/js/modals/share.js)); its
`share_groups`/`share_people` counts ride on every folder row (REST +
WS), bulk-counted so snapshots stay N+1-free. The modal's *People* list
merges email shares with legacy `folder_acl` grants collapsed by email
(the owner's registration-time self-grant excluded); removing an email
wipes **both** stores so no zombie access survives. Every share mutation
bumps `acl_version` (live WS visibility recompute) and republishes the
folder row so pills update everywhere.

Two person-level exceptions, both keyed by email across all account rows:

- **Admin** (`is_admin`) — checked with "any row of this email has the flag"
  and stamped onto every row on change
  (`services/acl/accounts.py:person_is_admin` / `stamp_person_admin`). A
  per-account admin flag would be confusing and provide no real isolation.
- **Sharing** — `POST /folders/{id}/grant` (and revoke) expands the target
  account id to **all accounts of that email** (snapshot semantics: accounts
  created by later logins don't inherit past grants).

### Sign-in gate (Google OAuth callback)

```mermaid
flowchart TB
    CB["/api/auth/google/callback<br/>(verified Google email)"] --> BL{"blocked_users.txt?"}
    BL -->|listed| DENY["403 — trumps everything"]
    BL --> SA{"VOITTA_SUPER_ADMINS?"}
    SA -->|yes| ADMIT
    SA --> NAT{"allowed_users.txt /<br/>allowed_domains.txt?"}
    NAT -->|match| ADMIT
    NAT --> CK{"any Clerk instance enabled?"}
    CK -->|none| DENY2["403"]
    CK -->|yes| FETCH["fetch EACH enabled instance's<br/>directory FRESH, concurrently<br/>(fail closed per instance)"]
    FETCH --> M{"email in any instance's users<br/>AND member of ≥1 org?"}
    M -->|yes| ADMIT["provision accounts:<br/>Personal anchor + one per org across instances,<br/>company_name = 'Instance / Org'<br/>set session cookie"]
    M -->|no| DENY2
```

**Org membership is the Clerk credential**: a Clerk user who belongs to no
organization is not admitted via the Clerk path (they may still pass the
native rules). Every account-holder gets a Personal row as a stable anchor,
but it is **offered** (dropdown, account switch, default landing) only to
natively-allowed emails — Clerk-only users operate exclusively in their
company accounts, and their Personal anchor is unreachable even by direct
API call (`services/acl/accounts.py:offered_accounts_for_email`).

Admission via Clerk pulls each enabled instance's directory **live during
the callback** — never from a cache. Fail closed **per instance**: an
unreachable instance contributes nothing that login (its users are denied
unless another instance or the native rules admit them; other instances are
unaffected). **No Clerk data is persisted beyond the identity columns**
(`company_id`, `company_name`, display name) — there is no directory cache on
disk; the admin UI's Clerk tabs are a live proxy too.

Super-admins get `is_admin` re-stamped (person-level) on every sign-in, so
the env var stays the recoverable source of truth.

**One provisioning path, three callers.** The multi-instance directory sweep
and account creation live in `services/acl/clerk_provision.py`
(`resolve_clerk_admission` → prefixed `{id, "Instance / Org"}` orgs;
`provision_accounts` → the `users` rows). The sign-in callback, Clerk
impersonation (Admin → "View as", `POST /admin/clerk/impersonate`), **and
`GET /api/auth/me`** all call it, so every one produces the identical set of
org accounts and identical `"Instance / Org"` labels. (Impersonation used to
diverge: a single-key, bare-name path, so a Production-only org was
unreachable and two same-named orgs across instances — a Development "Agnitio"
and a Production "Agnitio" — both showed as bare "Agnitio". The shared helper
closes that drift; `company_name` is display-only and restamped on every
call, so stale bare labels self-heal.)

To fix already-provisioned accounts in bulk (users who haven't hit any of
those paths since a change), run the idempotent reconciler once:
`python scripts/backfill_clerk_company_names.py` (dry run) / `--apply`. It
sweeps every enabled instance and restamps `company_name` to `"Instance /
Org"`; rows whose org is in no enabled instance are left untouched.

#### Live vs cached Clerk reads

Clerk **membership and role changes surface on the next screen open — no
server restart, and (for account membership) no re-login.** The rule: every
*screen-render / user-action* path reads Clerk **live**; the single
high-frequency *auth hot path* keeps a short TTL cache so we don't hit Clerk
on every request.

| Surface | Path | Freshness |
|---|---|---|
| Account dropdown + badges | `GET /auth/me` → `resolve_clerk_admission` + `provision_accounts` | **live** every call (page load, dropdown-open, Settings-open) — a newly-added org appears as a new account, fail-soft if Clerk is down (existing accounts kept, never a 500, never removed) |
| Company-key (`cvk_`) management gate | `_require_scope_admin` → `fetch_org_members_multi(force_refresh=True)` | **live** — a fresh org-admin promotion shows the cvk option on the next Settings open |
| Admin console scope (Users list, mutations) | `resolve_admin_scope(force_refresh=True)` via the `admin_scope` dep + WS admin snapshot | **live** every admin request / snapshot build |
| Admin → Clerk Users / Companies tabs | `GET /admin/clerk/directory` | **live** (uncached by design) |
| **Company-key AUTH** (every `cvk_` request) | `_email_in_scope` → `fetch_org_members_multi` (default cached) | **cached**, `ORG_MEMBERS_TTL_S` (300 s) — the one hot path; a role/membership change here takes effect within the TTL |

The SPA refetches `/me` on account-dropdown-open and Settings-open (not just
at page load), so these live reads reach the UI in-session. The Clerk
*instance config* itself (`settings.json`) is always read fresh — adding or
editing an instance needs **no restart**.

### Session & per-request resolution

The session is a signed cookie (Starlette `SessionMiddleware`) holding
`user_email`, `active_account_id`, and (for admins) `acting_as_user_id` —
ids only, nothing Clerk-derived. On every request/WS connect,
`api/deps.py:_resolve_account` maps the email + `active_account_id` to the
active `users` row, **validating the row belongs to that email** (a stale or
forged id falls back to Personal rather than crossing identities).
`VOITTA_SINGLE_USER` / `VOITTA_DEV_USER` resolve to the Personal account.

- `GET /api/auth/me` → active account (`company_id`/`company_name`) + the
  full `accounts` list + provenance flags (`is_super_admin`,
  `native_allowed`).
- `POST /api/auth/account/{id}` → switch the active account (own accounts
  only; 404 otherwise). The SPA's company dropdown (next to the user pill,
  hidden for single-account users) calls this and hard-reloads so every
  store re-keys.
- **MCP**: `BearerAuthMiddleware` resolves the bearer token to
  `(email, account_id)`, dispatching on the token prefix — personal `vk_`
  keys via `identity_for_token`, company `cvk_` keys via
  `resolve_company_identity` (see below).

### API keys: personal (`vk_`) and company (`cvk_`)

Two key kinds share the hashing scheme (SHA-256 at rest, plaintext shown
once at creation, short prefix for display) but differ in what a token
means ([routes/api_keys.py](../src/voitta_rag_enterprise/api/routes/api_keys.py) /
[routes/company_keys.py](../src/voitta_rag_enterprise/api/routes/company_keys.py)):

| | Personal `vk_…` | Company `cvk_…` |
|---|---|---|
| Identity | the key **is** the identity — one key per account, minted while that account was active | key + **user email** pair; the key selects the company scope, the email selects the person |
| Who mints | any user (Settings modal) | admins only, always for the **active account's scope**: native admins / super-admins for whichever of their accounts is active; Clerk **org admins** for their own org |
| Scope | the account the key was minted under | one company: a Clerk org (`org_…`) or the native space (`company_id=''`) |
| Email check | none at request time | **every request**: native space → sign-in allowlist rules; Clerk org → live membership (5-min TTL cache); block-list always trumps |
| Provisioning | account must exist | (email, company) account row is **JIT-provisioned** — members never have to sign in first |
| Revocation | cuts off one client | cuts off **every** client in the company using that token |

Company-key wire contract (either form; the header wins when both present):

```
Authorization: Bearer cvk_…
X-Voitta-User-Email: alice@example.com
        — or —
Authorization: Bearer cvk_…:alice@example.com
```

Clerk fail-safe semantics: if Clerk is unreachable (or the toggle is off),
an org-scoped key keeps working for emails that already have an
(email, org) account row — a past login or a past successful membership
check — and rejects unknown emails. The org-admin **management** gate is
stricter: it fails **closed** (403) when Clerk can't answer, since minting
is rarer and higher-stakes than reading. Membership lookups go through
`services/clerk.py:fetch_org_members` — a per-org `{email: role}` map
cached for 5 minutes, keyed by (secret-key hash, org id) so key rotation
can't serve stale members.

Either way the resolved identity is the same `(email, account_id)` tuple,
so folder ACLs, search scoping, and MCP tools downstream are key-kind
agnostic.

**REST access.** The same keys authenticate the REST surface — every
`/api/*` route the SPA uses (folders, upload, files, sync config/triggers,
search, jobs, users, images) accepts `Authorization: Bearer vk_…/cvk_…`
with identical semantics to MCP (`api/deps.py:_bearer_user`, branched at
the top of `real_user` so the UI and API can never diverge). Exclusions:
identity-requiring routes under `/api/admin/*` and `/api/auth/*` are
session-cookie only (403 with a valid key) — except `GET /api/auth/me`,
which works as a bearer "whoami". The dep-less auth routes (config,
login/callback, logout) never consult keys: the guard lives inside the
bearer branch, so it only fires where an identity is resolved.
Precedence rules: a `vk_`/`cvk_` bearer wins over the dev/single-user env
shortcuts (explicit credential beats env fallback — deliberately unlike
MCP's middleware, which bypasses bearer in those modes); a non-Voitta
`Authorization` header (e.g. proxy-injected) falls through to the cookie
chain; bearer identity is never remapped by a cookie session's lingering
impersonation or account-switch state. Interactive docs: `/api/docs`
(Swagger UI) + `/api/openapi.json`, gated by the same auth — the root
FastAPI `/docs`, `/redoc`, `/openapi.json` are disabled because they'd
serve the schema unauthenticated. Quickstart with curl examples:
[API.md](API.md).

### Provenance badges

Rendered from `/me` (top bar) and per row in Admin → Users
(`static/js/components/badges.js`):

| Badge | Meaning |
|-------|---------|
| `SUPERADMIN` | email in `VOITTA_SUPER_ADMINS` (always shown) |
| `VOITTA NATIVE` | active account is Personal and the email passes the native allowlist |
| *Instance / Org* (purple) | active account is a company account (from Clerk; prefixed with the instance name, e.g. "Production / Acme") |
| `CLERK` | Personal account of a Clerk-directory user with no native allowlist entry |

### Directory tabs (admin modal)

The Sign-in gate tab hosts the **Native directory** toggle (shows/hides the
editable Users + Groups tabs) and the **named Clerk instance cards** — one
card per instance with its name, masked key, a live/test dot (`sk_live_` =
filled, `sk_test_` = hollow), an enable toggle, and inline **Test** (runs a
directory fetch, shows `✓ N orgs · M users` or the exact Clerk error) /
Edit / Remove. The Development card is read-only when its key comes from
`.env` (badged *from .env*). Any enabled instance shows the read-only
**Clerk users** / **Clerk companies** tabs, which render from
`GET /api/admin/clerk/directory` — a live, uncached proxy returning
`{instances: [{name, live, ok, error, users, organizations}]}`, one entry
per enabled instance, fetched concurrently. Per-instance fail-soft: an
unreachable instance shows a warning strip ("Production unreachable —
showing Development only") while the others render
([services/clerk.py](../src/voitta_rag_enterprise/services/clerk.py);
note: Clerk sits behind Cloudflare, which 403s generic user-agents — the
client sends an explicit UA). Having ≥1 enabled instance is also what arms
the Clerk admission path in the sign-in gate above.

Admin → Users groups the per-account rows by email — one line per person,
one company chip per account; delete removes all of the person's accounts.

---

## 8. Admin settings: storage & propagation

Two things to keep separate here:

- **Backend storage & read path** — file/DB, lazy, no cache. The consumers
  (`is_email_allowed`, `get_caps`, `get_nfs_root`, the `admin_user` dep) re-read
  their backing store on each use.
- **Client propagation** — **WS-pushed**, not pull-based. After a mutation,
  the `api/routes/admin/` package calls `publish_admin_state()`
  (`admin/base.py`), which signals every admin connection to rebuild its own
  **scoped** `admin.snapshot` on the **admin-only** `admin` topic.
  The admin modal renders from the `adminState` store — no GET on open, no
  refetch after mutation — so a change in one admin's tab shows up live in
  another's.

### Administrative domain (who an admin can see)

Admin power is **scoped**, not all-or-nothing
([services/admin_scope.py](../src/voitta_rag_enterprise/services/admin_scope.py)):

- **Superadmin** (`VOITTA_SUPER_ADMINS`): the deployment operator — full
  read + write over every user and every global setting.
- **Regular admin** (`User.is_admin`, not super): their *administrative
  domain* is the Clerk orgs where they hold role `admin` (same org-role
  signal company keys use) **plus** the native community if they're
  native-allowed. `resolve_admin_scope(db, email)` resolves this into an
  `AdminScope`, deriving org-admin membership from a directory sweep of
  **every enabled Clerk instance**, unioned (cached ~45 s per key; fails
  **closed** per instance — an unreachable instance contributes no orgs and
  flags `clerk_degraded` so the UI can explain the gap as an outage).

That scope drives two things:

1. **Users list** — `build_admin_state` and `GET /api/admin/users` filter to
   `filter_users_for_scope`: a regular admin sees only members of their orgs
   (by `User.company_id`) and native users (if a native admin), never other
   orgs' or unrelated native users. `PATCH`/`DELETE /users/{id}` and
   `POST /impersonate/{id}` enforce `user_in_scope` and return **404** for an
   out-of-domain id (existence-hiding, like the file/folder ACL in §6). The
   Clerk-directory view (`GET /admin/clerk/directory`) is filtered the same way.
2. **Global-settings mutations are superadmin-only.** Allowlist, super-admin
   list, OAuth/auth-providers, indexing caps, NFS root, Clerk instances, directory
   toggles, groups, and user pre-creation all swap the `admin_user` gate for
   `super_admin_user` (403 for a regular admin); the matching GETs stay
   `admin_user`, so a regular admin **views** these read-only. The scoped
   `admin.snapshot` carries `read_only` + a `permissions` block; the admin
   modal ([modals/admin.js](../static/js/modals/admin.js)) disables the
   global-settings tabs and hides the create-user button accordingly (UX only
   — the routes enforce it server-side).

Because the snapshot is now per-viewer, the on-mutation push is a
payload-less `admin.invalidated` signal: the WS pump
([api/ws.py](../src/voitta_rag_enterprise/api/ws.py)) rebuilds each admin
connection's own scoped snapshot rather than broadcasting one shared payload
(which would leak every org to every admin).

```mermaid
flowchart TB
    subgraph ui["Admin UI (modals/admin.js)"]
        SUB["renders from adminState store<br/>(WS admin.snapshot) — no HTTP on open"]
    end

    subgraph routes["api/routes/admin/* — mutations gated by admin_user (403 else)"]
        R1["allowlist.py: domains/users/blocklist"]
        R2["users.py: create · PATCH (admin/name/groups) · DELETE<br/>(admin flag is person-level: all account rows of the email)"]
        R3["auth_providers.py: CRUD + /check"]
        R4["caps.py: indexing-caps GET/PATCH"]
        R5["settings.py: GET/PATCH<br/>(nfs_root · native/Clerk directory toggles · clerk key)"]
        R6["groups.py: CRUD + members<br/>(services/groups.py)"]
        R7["settings.py: clerk/directory GET<br/>(live proxy, uncached)"]
        PUB["base.py: publish_admin_state()<br/>→ admin.snapshot (admin topic)"]
    end

    subgraph store["Persistence (services/admin_store.py + others)"]
        F1["allowed_domains.txt<br/>allowed_users.txt<br/>blocked_users.txt"]
        F2["settings.json<br/>(nfs_root · native_directory_enabled ·<br/>clerk_instances — named, legacy pair mirrored)"]
        F3["indexing_caps.json"]
        F4[("SQLite: users.is_admin · display_name")]
        F5[("SQLite: auth_providers")]
        F6[("SQLite: groups · user_groups")]
    end

    subgraph read["Backend read path (lazy, NO cache)"]
        C1["is_email_allowed() — at sign-in"]
        C2["get_nfs_root() — re-probed every browse/sync"]
        C3["get_caps() — re-reads disk every call"]
        C4["admin_user dep — DB read per request"]
        C5["auth-provider rows — read at login / sync config"]
    end

    R1 --> F1 --> C1
    R5 --> F2 --> C2
    R4 --> F3 --> C3
    R2 --> F4 --> C4
    R3 --> F5 --> C5
    R6 --> F6
    R1 & R2 & R3 & R4 & R5 & R6 --> PUB
    PUB -->|WS, admins only| SUB
```

### What lives where

| Setting | Persistence | Read path | Invalidation |
|---------|-------------|-----------|--------------|
| Allowed domains / users / blocklist | plain `.txt` files (`<data>/admin/`) | `is_email_allowed()` at sign-in (Clerk path layered on top — see §7) | takes effect at next sign-in |
| `is_admin` flag · `display_name` | SQLite `users` (flag stamped on **all** account rows of the email) | `admin_user` dep (person-level check), per request | next request; super-admins re-stamped each login |
| Directory toggle + named Clerk instances | `settings.json` (`native_directory_enabled`, `clerk_instances: [{name, secret_key, enabled}]`; legacy `clerk_enabled`/`clerk_secret_key` mirrored from the "Development" card for rollback; Development's empty key falls back to `.env`) | sign-in gate (Clerk admission across enabled instances) + admin UI tab visibility | next sign-in / next `admin.snapshot` |
| User groups (organizational only) | SQLite `groups` + `user_groups` | `services/groups.py`; in `admin.snapshot` | live WS push on every group/membership change |
| Auth providers (OAuth catalog) | SQLite `auth_providers` | read at login / sync-config time | next login or restart (env rows re-seed) |
| NFS root | `settings.json` | `get_nfs_root()` | re-probed on every browse/sync call |
| Indexing caps | `indexing_caps.json` | `get_caps()` — **always re-reads disk** | every call (no cache) |
| API keys (per-user, *not* admin) | SQLite `api_keys` | per-user, on demand | re-fetched on demand |
| Company API keys (admin-minted, company-scoped) | SQLite `company_api_keys` | verified on **every** MCP request: token hash + user-email scope check (Clerk membership TTL-cached 5 min) | key delete is immediate; Clerk membership changes within the cache TTL |

### Propagation properties

- **Backend reads: no caching.** Every read hits the file/DB fresh. A comment
  in `indexing_caps.py` notes that *cross-process* invalidation would require a
  pubsub channel — fine for the single-process default deployment.
- **Client: WS-pushed.** The admin modal renders from the `adminState` store,
  fed by `admin.snapshot` (on connect to admins, and re-pushed after every
  mutation). No pull-on-open, no post-mutation refetch. A focus-guard skips the
  re-render while the admin is editing an input so a concurrent push can't
  clobber in-progress typing.
- **API keys, likewise.** `modals/settings.js` renders personal keys from the
  `keysState` store (per-user `keys.snapshot`), pushed after each
  create/delete. The **company-keys** section in the same modal is the one
  exception to "no pull": it HTTP-fetches `GET /auth/company-keys` on open —
  the server's 403 for non-admins is what hides the section, so no role
  logic ships to the client.
- **Atomic writes.** Text/JSON files are written to `.tmp` then `os.replace()`d.
- **Admin vs per-user settings are distinct UIs and WS planes.**
  `modals/admin.js` (admin-only `admin` topic) edits deployment-wide settings;
  `modals/settings.js` (per-user `keys` topic) edits that user's personal API
  keys — plus, for scope admins, the active company's `cvk_` keys (§7).

### Sequence: an admin changes an indexing cap

```mermaid
sequenceDiagram
    autonumber
    participant A as Admin (browser)
    participant API as routes/admin/caps.py
    participant CAPS as indexing_caps.json
    participant WS as other admin tabs
    participant WK as worker (next extract)

    A->>API: PATCH /api/admin/indexing-caps {xlsx_max_rows: 100000}
    Note over API: Depends(admin_user) — 403 if not admin
    API->>CAPS: update(): drop unknown keys, clamp to BOUNDS,<br/>write .tmp → os.replace
    API->>WS: publish_admin_state() → admin.snapshot (admin topic)
    API-->>A: 200 {values, defaults, bounds}
    WS-->>A: admin.snapshot → adminState store re-renders caps tab
    WS-->>WS: every other admin's modal updates live too
    Note over WK: backend read path unchanged — no cache bust.
    WK->>CAPS: get_caps() re-reads disk on the very next extract
```

---

## 9. OAuth providers: admin defines → user consumes

There are **two separate provider mechanisms** — don't conflate them:

| | **Login auth providers** | **Sync connectors** |
|---|---|---|
| Table | `auth_providers` (global catalog) | `folder_sync_sources` (per-folder) |
| Managed by | admin, via Admin → OAuth tab | folder owner, via Sync modal |
| Purpose | sign-in identity (currently Google) | pulling content from Drive/SP/Teams/GitHub/NFS |
| Scopes | `openid email profile` | per-connector (e.g. `drive.readonly …`) |
| Tokens | session cookie | per-folder refresh token |

The design: the admin defines an OAuth app **once** in the `auth_providers`
catalog, and **every user** picks it as a shortcut in the per-folder sync modal
— the picker pre-fills `client_id` / `client_secret` so the user doesn't have to
register their own Google/Azure app.

> **Gate.** `GET /api/admin/auth-providers` is gated by `current_user` — the
> list is readable by any authenticated user, so the shared-shortcut picker
> works for non-admins. Only the mutating routes (POST/PATCH/DELETE/check) are
> `admin_user`-gated. The response includes `client_secret` by design — it's the
> shared app credential users are meant to use, and it lands in their folder's
> sync row regardless.

```mermaid
flowchart TB
    subgraph admin["Admin"]
        ADM["Admin → OAuth tab (modals/admin.js)"]
        ADM -->|POST/PATCH /api/admin/auth-providers| AP[("auth_providers<br/>provider · client_id<br/>client_secret · tenant_id<br/>enabled · source: env or user")]
        ENV[".env VOITTA_GOOGLE_AUTH_*"] -->|upsert_env_provider on startup<br/>source='env'| AP
        ADM -->|POST .../check| PROBE["probe token endpoint<br/>invalid_client vs invalid_grant"]
    end

    subgraph login["Login (separate path)"]
        LG["login.js: GET /api/auth/config<br/>{google_enabled}"]
        LG -->|if enabled show button| BTN["Sign in with Google"]
        BTN -->|GET /api/auth/login/google| OAUTH["Google consent<br/>scopes: openid email profile"]
        OAUTH -->|/api/auth/google/callback| GATE["sign-in gate (§7):<br/>blocked → super → native → Clerk<br/>→ provision accounts, set session cookie"]
    end

    subgraph syncpicker["Sync modal reuses the catalog (any authenticated user)"]
        SM["modals/sync/google_drive.js:<br/>refreshGdProviderPicker()"]
        SM -->|GET /api/admin/auth-providers<br/>current_user gate, read-only| AP
        SM -->|filter google + enabled| PICK["populate select dropdown<br/>pre-fill client_id/secret"]
        SM2["modals/sync/microsoft.js:<br/>refreshMsProviderPickers()"]
        SM2 -->|filter microsoft + enabled| PICK
    end
```

### How a regular user *discovers* providers

- **Login button:** `login.js` calls `GET /api/auth/config`, which returns
  `{google_enabled}` derived from whether the `.env` Google client id/secret
  are set. (Login currently reads `.env` directly, not the `auth_providers`
  table — only `google_enabled` is exposed, so Microsoft/GitHub rows are
  stored but not wired to login.)
- **Sync picker:** the sync modal (`modals/sync/google_drive.js` /
  `microsoft.js`) calls `GET /api/admin/auth-providers` (readable by
  any signed-in user) and filters for `enabled` rows of the relevant provider.
  The matching rows populate the picker for **every** user; selecting one
  pre-fills the credentials into the per-folder form. Manual entry remains
  available if no catalog provider fits.

### Admin-defined OAuth provider lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant Admin
    participant API as routes/admin/auth_providers.py
    participant DB as auth_providers
    participant Probe as provider token endpoint
    participant User as Folder owner (sync modal)

    Admin->>API: POST /api/admin/auth-providers {provider:google, client_id, client_secret}
    Note over API: admin_user gate (write) · provider ∈ {google, microsoft, github}
    API->>DB: insert row (source='user', enabled=true)
    Admin->>API: POST .../{id}/check
    API->>Probe: exchange bogus code
    Probe-->>API: invalid_grant ⇒ creds OK · invalid_client ⇒ bad creds
    API-->>Admin: status badge

    User->>API: GET /api/admin/auth-providers (from the sync modal)
    Note over API: current_user gate (read-only) — any signed-in user
    API-->>User: [enabled google rows incl. client_secret]
    Note over User: picker pre-fills client_id/secret<br/>into the per-folder sync form
```

---

## 10. Sync OAuth runtime flows

Once a folder's sync source has client credentials (typed or pre-filled from
the catalog), the per-folder OAuth dance runs in a popup. The `folder_id` is
carried through OAuth `state` (base64). On callback the **refresh token is
stored on the folder's sync-source row**, and a websocket event tells the
modal it can close.

```mermaid
sequenceDiagram
    autonumber
    participant U as User (sync modal popup)
    participant API as routes/sync/*
    participant DB as folder_sync_sources
    participant G as Google / Microsoft
    participant EV as events → SPA

    U->>API: POST /folders/{id}/sync/google-drive/auth
    API->>DB: read gd_client_id / gd_client_secret / gd_use_loopback
    API-->>U: {auth_url}  (state = base64(folder_id))
    U->>G: open consent (scopes: drive.readonly, documents.readonly, …)
    G-->>U: redirect to callback w/ code + state
    U->>API: GET /api/sync/oauth/google/callback?code&state
    API->>DB: decode state → folder · read creds
    API->>G: exchange code → tokens
    G-->>API: refresh_token
    API->>DB: store gd_refresh_token
    API->>EV: publish folder.gd_connected
    API-->>U: self-closing HTML
    EV-->>U: modal observes event, closes popup
```

**Redirect URIs** (two modes per provider):

- Standard: `{proto}://{host}/api/sync/oauth/{google|microsoft}/callback`
  (proto/host from `X-Forwarded-*` headers).
- Loopback: fixed `http://localhost:53682/api/sync/oauth/{…}/callback`
  (toggle `*_use_loopback`; the modal shows which URI is active).

**Microsoft specifics:** the same flow targets
`login.microsoftonline.com/{tenant_id}/oauth2/v2.0/{authorize,token}` with
delegated scopes (`offline_access Sites.Read.All Files.Read.All …`) and handles
the admin-consent redirect. Microsoft **rotates** refresh tokens on most
refreshes — connectors persist the new token whenever
`auth.rotated_refresh_token` is set. SharePoint and Teams share the same `ms_*`
credential fields.

### Connector matrix

| Provider | `source_type` | Auth methods | Token storage | `supports_progress` |
|----------|---------------|--------------|---------------|:---:|
| Google Drive (API) | `google_drive` | OAuth · service-account JSON | `gd_refresh_token` (per folder) | ✓ |
| Google Drive (local) | `google_drive_local` | none — rides the installed *Drive for Desktop* app | — | ✓ |
| GitHub | `github` | SSH key · PAT · none | `gh_token` / `gh_pat` (per folder) | ✗ |
| SharePoint | `sharepoint` | OAuth · app-secret · app-cert | `ms_refresh_token` (OAuth) | ✓ |
| Teams | `teams` | OAuth · app-secret · app-cert | `ms_refresh_token` (OAuth) | ✓ |
| Confluence | `confluence` | Cloud (email + API token, Basic) · Server/DC (PAT) | `cf_token` (per folder) | ✓ |
| Jira | `jira` | Cloud (email + API token, Basic) · Server/DC (PAT) | `jira_token` (per folder) | ✓ |
| NFS | `nfs` | none (path under admin `nfs_root`) | — | ✓ |

(That's the full set of **8 source types**; a unit test —
`tests/unit/test_sync_registry.py` — pins the registry to exactly this
list. Confluence/Jira scope by selected spaces/projects or a CQL/JQL query,
with an optional `*_updated_since` incremental cutoff.)

### Google Drive local (`google_drive_local`) — index-in-place, no credentials

macOS desktop only ([services/sync/cloud_local.py](../src/voitta_rag_enterprise/services/sync/cloud_local.py)).
Instead of downloading via the API, the folder's `path` *is* the account mount
under `~/Library/CloudStorage/GoogleDrive-…`, and the user picks subtree(s)
(`gdl_paths`) in the sync modal's "This Mac" tab (tri-state tree; reopening
the dialog pre-checks the saved selection from the config payload's `paths`).

- **Never writes into the Drive.** Sync is a **stat-only walk** of the
  selected subtrees — no reads, no downloads. The provenance sidecar lives
  under `data_dir/cloud_sidecars/<folder_id>.json`, never inside the mount.
- **Outage-safe.** Sync and scan both refuse to run when the Drive app is
  offline or the mount is empty — a transient outage never purges the index.
- **No filesystem watcher** (FSEvents is unreliable on File Provider mounts);
  refresh is driven by manual "Sync now" and the auto-sync scheduler, each
  followed by a rescan.
- **Dataless placeholders** (size > 0, zero local blocks) are parked by the
  extract worker as `unsupported` "cloud-only" — counted as
  `files_cloud_only` in folder stats and shown as a Cloud-only row in the
  Details panel. Making the files "Available offline" in Drive and reindexing
  indexes them; `VOITTA_CLOUD_MATERIALIZE_ON_INDEX=true` opts into
  download-on-read instead.
- **Native Google docs** (`.gdoc/.gsheet/.gslides`) are JSON pointers with no
  local content: the sidecar records their web URL (searchable as links), and
  the extract path tries the anonymous export for link-shared docs (see the
  pipeline-stage table in §2).

### Connector contract & registry

Each connector subclasses `SyncConnector`
([services/sync/base.py](../src/voitta_rag_enterprise/services/sync/base.py)) and
declares its own `source_type` + `supports_progress` as class attributes. They
self-register in
[services/sync/registry.py](../src/voitta_rag_enterprise/services/sync/registry.py)
(same pattern as `parsers/registry`); the core resolves them via
`get_connector(source_type)` — there is **no `source_type` if-else** in the
dispatch path.

```mermaid
flowchart TB
    RS["indexing.run_sync"] -->|"get_connector(type)"| REG["SyncRegistry.get()"]
    REG --> C1["GitHubConnector"] & C2["GoogleDriveConnector"] & C2L["CloudLocalConnector"] & C3["NfsConnector"] & C4["SharePointConnector"] & C5["TeamsConnector"] & C6["ConfluenceConnector"] & C7["JiraConnector"]
    subgraph contract["SyncConnector ABC"]
        M1["source_type · supports_progress"]
        M2["resolve_config(row) → sync kwargs"]
        M3["async sync(folder_root, **cfg) → stats"]
    end
    C1 & C2 & C2L & C3 & C4 & C5 & C6 & C7 -.implement.-> contract
    RS -->|"if supports_progress: cfg['progress_cb']"| PROG["WS folder.sync_progress"]
```

`run_sync` builds the per-connector kwargs by calling `connector.resolve_config(row)`
(each connector reads its own `gh_*`/`gd_*`/`ms_*`/`nfs_*` columns), then adds a
`progress_cb` only when `connector.supports_progress`. Adding a sync backend is a
new connector module + one registry line — no edit to `run_sync`.

---

## 11. Data model

SQLite holds **metadata only**. Content lives in CAS; vectors live in Qdrant.
The assistant's tables (`assistant_conversations`, `assistant_messages`,
`assistant_credentials`) are described in [§14.6](#146-storage).

```mermaid
erDiagram
    users ||--o{ folders : owns
    users ||--o{ api_keys : has
    users ||--o{ user_groups : "member of"
    groups ||--o{ user_groups : has
    folders ||--o{ files : contains
    folders ||--o| folder_sync_sources : "0..1 sync source"
    folders ||--o{ folder_acl : "user grants"
    folders ||--o{ folder_email_acl : "email shares"
    folders ||--o{ folder_group_acl : "group shares"
    groups ||--o{ folder_group_acl : "shared to"
    folders ||--o{ folder_user_settings : "per-user active flag"
    files ||--o{ chunks : has
    files ||--o{ images : has
    files ||--o{ file_acl : grants
    chunks ||--o{ chunk_image_links : near
    images ||--o{ chunk_image_links : near
    images }o--|| chunks : "anchor_chunk"

    users {
        int id PK
        string email "UNIQUE with company_id"
        string company_id "'' = Personal, else Clerk org id"
        string company_name "display-only, refreshed at login"
        string display_name
        bool is_admin "person-level: stamped on all rows of the email"
    }
    groups {
        int id PK
        string name UK
        string description
    }
    user_groups {
        int user_id FK
        int group_id FK
    }
    folders {
        int id PK
        string path
        string display_name
        int owner_id FK
        bool shared
        bool enabled
    }
    files {
        int id PK
        int folder_id FK
        string rel_path
        string file_cas_id
        string state
        int pending_embeds
        int embed_round
        string source_url
        json source_meta
        string error
    }
    chunks {
        int id PK
        int file_id FK
        int chunk_index
        text text
        int char_start
        int char_end
    }
    images {
        int id PK
        int file_id FK
        int image_index
        string image_cas_id
        int anchor_chunk
        int page
        string kind
    }
    chunk_image_links {
        int chunk_id FK
        int image_id FK
        int distance
    }
    cas_refs {
        string cas_id PK
        string kind PK
        int refcount
        float last_decref_at
    }
    jobs {
        int id PK
        string kind
        json payload
        string state
        int attempts
        string dedup_key
        string error
        json result
    }
    company_api_keys {
        int id PK
        string company_id "'' = native space, else Clerk org id"
        string company_name "display-only snapshot"
        string name
        string prefix
        string key_hash UK "sha256 of the cvk_ token"
        string created_by "minting admin's email"
        int last_used_at
    }
    auth_providers {
        int id PK
        string provider
        string client_id
        string client_secret
        string tenant_id
        bool enabled
        string source
    }
    folder_sync_sources {
        int folder_id PK
        string source_type
        string gd_refresh_token
        string ms_refresh_token
        string gh_pat
        string jira_token
        string cf_token
        json gd_folder_id
        string gdl_account
        json gdl_paths
        bool auto_sync_enabled
        int auto_sync_hours
        string sync_status
    }
```

`company_api_keys` deliberately has **no FK to `users`** — a company key
belongs to a *scope* (`company_id`), not an account. The paired user email
is resolved (and its account row JIT-provisioned) at request time, so
deleting or adding members never touches key rows (§7).

### CAS layout on disk

```
cas/
├── files/<file_sha>/
│   ├── text.md                 parsed markdown
│   ├── page_layout.json        per-page block layout (if parser emits)
│   ├── layout_summaries.json   per-page indexed summary scalars
│   ├── char_to_page.json       char offset → page number
│   ├── on_demand_assets.json   LLM-callable asset menu
│   └── manifest.json           parser name, chunk/image counts
└── images/<image_sha>.bin      raw image bytes
```

`cas_refs(cas_id, kind, refcount, last_decref_at)` tracks delete-readiness:
decref stamps `last_decref_at` when refcount hits zero. `cas/gc.py:sweep()`
would reclaim blobs that have been zero for a quiet period — but it's **not
wired to a job or scheduler** (see the `gc_cas` note in §3), so blobs
accumulate rather than being swept at runtime.

---

## 12. Locking model

Three coordination primitives keep the C-level libraries, the GPU, and
QdrantLocal's thread-pinned SQLite connection safe.

```mermaid
flowchart TB
    subgraph extract["_EXTRACT_LOCK (threading.Lock)"]
        direction TB
        EX["run_extract pipeline<br/>(PyMuPDF/cairo/Pillow not thread-safe)"]
        WIPE["wipe_file_data() from /reindex<br/>must not race in-flight extract"]
    end

    subgraph gpu["gpu_lock (threading.Lock)"]
        direction TB
        MIN["MinerU PDF parse"]
        SIG["image embed (Gemma or SigLIP)"]
        E5["text embed (Gemma or e5)"]
        SRCH["search query embed<br/>(serialized vs indexing)"]
    end

    subgraph qd["Qdrant single worker thread"]
        direction TB
        QW["ThreadPoolExecutor(max_workers=1)<br/>run_on_qdrant(fn)<br/>QdrantLocal SQLite is thread-pinned"]
    end

    EX -.serializes vs.-> WIPE
    MIN -.serializes.-> SIG -.serializes.-> E5 -.serializes.-> SRCH
```

| Lock | Protects | Why |
|------|----------|-----|
| `_EXTRACT_LOCK` | the whole extract pipeline + `wipe_file_data` | PyMuPDF/cairo/Pillow C decoders corrupt the heap under parallelism; also prevents a `/reindex` wipe (REST thread) from racing an in-flight extract (worker thread) |
| `gpu_lock` | every model inference (MinerU, the embedding models) | serializes GPU work, including search-query embeds vs. indexing, so they don't collide on the device |
| Qdrant worker thread | all Qdrant I/O | QdrantLocal's SQLite connection is pinned to its creating thread; routing every call through one worker keeps it thread-safe |

The default worker pool size is **1**, so two workers can't collide in the
pipeline even without `_EXTRACT_LOCK` — but the lock remains necessary for the
REST-thread/worker-thread reindex race.

---

## 13. Logging & observability

> **TL;DR — where the logs are:** `<data_dir>/logs/` — server default
> `~/.voitta-rag-enterprise/logs/`, **desktop app**
> `~/Library/Application Support/Voitta RAG/data/logs/`. The per-job detail
> stream is `indexing.log` — extract stages, sync connectors, MinerU
> subprocess tracebacks, all ctx-tagged. Watch live with
> `tail -f "<data_dir>/logs/indexing.log"`.

### Live progress surfaces (so long steps don't look frozen)

- **Startup readiness** — model warmup, Qdrant orphan sweeps, and index-health
  run in a **background task after the server starts serving** (so the UI is
  reachable immediately). `GET /api/health` returns `{phase, ready}`; the SPA
  shows a top "Starting up — <phase>…" banner until `ready`, where phase walks
  `reconciling jobs → sweeping orphan vectors → checking index health →
  loading models → ready`. The warmup→worker-start order is preserved inside
  the task (concurrent CUDA contexts corrupt the heap).
- **Per-job sub-progress** — `_stage()` emits a transient `job.progress`
  (`phase` + optional `done`/`total`) for the job bound on the worker context;
  the embed long-pole ticks per 256-chunk batch. The Jobs panel shows it inline
  ("Extract foo.pdf — embedding text 800/1521"). Ephemeral (not persisted); a
  reconnect shows "running" until the next tick.
- **Not surfaced:** `gc_cas` is unwired (no scheduler enqueues it; the handler
  is a no-op), so there's nothing to show — CAS isn't garbage-collected at
  runtime (see §3).

Application logging is **file-only by design** — `logging_config.setup_logging`
([logging_config.py](../src/voitta_rag_enterprise/logging_config.py)) installs
`RotatingFileHandler`s and then `_strip_console_handlers()` removes every
stdout/stderr handler *except* uvicorn's. So a `screen`/`systemd` console shows
only uvicorn's banner + HTTP access lines — **the absence of app logs on the
console is intentional, not a sign logging is off.** Look in the files.

```mermaid
flowchart TB
    subgraph src["Loggers"]
        APP["voitta_rag_enterprise.*<br/>(worker · indexing · sync · …)"]
        ROOT["root + third-party<br/>(uvicorn.error, qdrant, …)"]
        TP["noisy third-party<br/>mineru · transformers · PIL · urllib3 …"]
        LG["loguru (mineru internals)"]
        UV["uvicorn / uvicorn.access"]
    end

    APP -->|DEBUG| IDX[("logs/indexing.log<br/>per-job DEBUG, ctx-tagged")]
    ROOT -->|INFO| APPLOG[("logs/app.log<br/>INFO catch-all")]
    TP -->|pinned WARNING| APPLOG
    LG -->|WARNING| MIN[("logs/mineru.log")]
    UV -->|kept on console| CON["console / screen session"]

    IDX & APPLOG & MIN -.->|RotatingFileHandler<br/>10 MB × 5 backups| ROT["…log.1 … .log.5"]
```

### Files (under `<data_dir>/logs/`)

`<data_dir>` defaults to `~/.voitta-rag-enterprise` and is overridable with
`VOITTA_DATA_DIR` (`main.py` calls `setup_logging(settings.data_dir / "logs")`).

| File | Level | Contents |
|------|-------|----------|
| `indexing.log` | **DEBUG** | Everything from the `voitta_rag_enterprise` package — worker claim/done, the per-stage extract pipeline, **sync connectors**, embeds, **MinerU subprocess tracebacks**. The first place to look. |
| `app.log` | INFO (`VOITTA_LOG_LEVEL`) | Root catch-all + third-party (uvicorn.error, qdrant_client, …). Noisy libs (mineru, transformers, PIL, urllib3, …) pinned to WARNING. |
| `mineru.log` | WARNING | MinerU/loguru internals (its own sink, redirected off stderr). |

Each rotates at **10 MB**, keeping **5 backups** (`.log.1` … `.log.5`).

### Desktop app log map

The macOS app has **three** log surfaces under
`~/Library/Application Support/Voitta RAG/`:

| File | Written by | Contents |
|------|-----------|----------|
| `voitta-rag.log` | shell (`voitta_rag_desktop`) | menu-bar shell + installer + uvicorn banner/access lines + anything on raw stdout/stderr. Append-mode with per-session `===== … session start =====` banners; rolls to `.log.1` at 5 MB. **App-internal diagnostics are NOT here** — they're in `data/logs/` (below). |
| `data/logs/*.log` | the enterprise app (`setup_logging`) | the standard server log set above — `indexing.log` is where extract/sync/MinerU failures land. |
| `data/qdrant_managed/qdrant.log` | managed Qdrant sidecar | the child's stdout/stderr, truncated each boot; its tail is included in startup-failure errors and the watchdog's CRITICAL line. |

### Per-job context tagging

`bind_context(**fields)` attaches a `ctx` field to every record in scope, so
worker/indexing/sync lines carry `[job_id=… kind=… folder_id=… file_id=…]`.
That makes one resource's full lifecycle a single grep:

```bash
LOGS=~/.voitta-rag-enterprise/logs

# Everything that happened for one job (e.g. a sync):
grep "job_id=20821" "$LOGS"/indexing.log*

# One file's full extract → chunk → embed trace, across worker threads:
grep "file_id=6655" "$LOGS"/indexing.log*

# All sync activity (begin / per-branch / done summary):
grep "services.sync" "$LOGS"/indexing.log*

# Live tail while you trigger a sync/reindex from the UI:
tail -f "$LOGS"/indexing.log
```

A successful GitHub sync, for instance, reads end-to-end as:

```
worker  [job_id=20821 kind=sync] worker-0 claim job
indexing [folder_id=31] sync begin folder=… type=github
sync.github [folder_id=31] git sync: …agnitio-platform-fe.git branches=['rory-roman']
sync.github [folder_id=31] branch synced: rory-roman in 2.2s
indexing [folder_id=31] sync done … {'branches_synced': 1, 'commits_written': 0, 'errors': []}
worker  [job_id=20821 kind=sync] worker-0 job done
```

`commits_written: 0` with no following `extract` jobs = the remote was
unchanged, so nothing was re-indexed (a fast, correct "done" — not a skip).

---

*Generated from a source trace of `src/voitta_rag_enterprise/` and `static/js/`.
Line-level references were accurate at the time of writing; treat file paths as
the durable anchors and re-verify specifics against the code.*

---

## 14. In-app assistant

A chat window in the SPA (💬, bottom right) that answers questions from the
index and explains **sync and indexing state** — the part MCP clients can't
see. It also explains settings — the user's account and keys, folder sharing,
sync credentials and, for admins, the admin console. It is read-only: it
searches, reads and inspects; it never changes files, triggers syncs or
edits settings.

Code: `services/assistant/` (backend, see its package docstring),
`services/retrieval/`, `services/sync_overview.py` and
`services/settings_overview.py` (what the tools call),
`api/routes/assistant.py` (REST), `api/assistant_ws.py` (streaming),
`static/js/assistant/` + `static/js/modals/assistant-settings.js` (UI).

```mermaid
flowchart LR
    subgraph Browser
        W["Chat window<br/>static/js/assistant"]
        S["Settings → Assistant"]
    end
    W -- "ask / watch / stop" --> WS["/ws/assistant<br/>(Origin-guarded, cookie auth)"]
    W -- "conversations" --> R["/api/assistant/*<br/>(cookie-only REST)"]
    S -- "credentials · policy" --> R
    WS --> TR["TurnRunner<br/>(one task per turn)"]
    TR --> EA["Engine A<br/>Anthropic API + own tool loop"]
    TR --> EB["Engine B<br/>Claude Agent SDK (subscription)"]
    EA & EB --> T["Tools (read-only)"]
    T --> RET["services/retrieval<br/>search · read · images"]
    T --> SO["services/sync_overview<br/>sync · jobs · failures"]
    T --> ST["services/settings_overview<br/>account · sharing · admin"]
    TR --> DB[("assistant_conversations<br/>assistant_messages")]
    R --> CR[("assistant_credentials<br/>Fernet-encrypted")]
```

### 14.1 Identity: whose data, who pays

Two identities are kept apart (`services/assistant/identity.py`):

| | real (person typing) | effective (active view) |
|---|---|---|
| Recorded as | `author_user_id` on user messages | `acting_user_id` on every message |
| Tools run with | — | **this account's folder access** |
| Pays for the turn | **their** personal key, else the deployment key | never |
| Claude subscription | only if **they** are a super-admin | — |

- **Impersonation.** An admin "viewing as" someone gets a **Mine / Theirs**
  toggle in the window: *Mine* is the admin's own conversation list,
  *Theirs* the impersonated account's. Either way tools run with the
  impersonated account's access (like every other surface during
  impersonation), and the target's credentials are never used.
- **Folder scope.** Tools search every folder the account can *see*
  (`Viewer(scope="visible")`). The per-folder "active in MCP" toggle only
  limits external MCP clients (`scope="mcp_active"`).
- **Owner-only details.** Sync configuration, raw sync errors and sync-run
  history are shown for folders the account owns; for folders shared with
  it, only status and counts.
- **Single-user (desktop).** The one local user counts as super-admin.

### 14.2 Credentials

| Credential | Scope | Who manages | Used by |
|---|---|---|---|
| Anthropic API key | person (keyed by email) | that person | their own turns |
| Anthropic API key | deployment | super-admins | everyone without a personal key |
| `VOITTA_ASSISTANT_API_KEY` | deployment (env, read-only) | operator | fallback when no deployment key is stored |
| Claude subscription token | deployment only | super-admins | super-admins' turns on the subscription engine |

- Stored in `assistant_credentials`, encrypted with Fernet under
  `data_dir/.secret_key` (or `VOITTA_SECRET_KEY`), **independent of the
  session secret**. Back the key file up with the DB. If it is lost or
  replaced, stored credentials read as "not configured" (logged as a
  warning) and must be re-entered — nothing crashes.
- Secrets are write-only over the API: responses carry a masked `hint`
  (`…abcd`) and verification state, never the value.
- **Subscription setup:** on any machine with Claude Code, run
  `claude setup-token`, sign in with the subscription account, and paste
  the printed `sk-ant-oat…` token into Settings → Assistant. All
  super-admins share it.
- **Test** probes the provider (API key: list one model; token: a one-shot
  tool-less CLI turn). `inconclusive` (network, timeout, CLI missing)
  leaves the stored state alone. Real turns also stamp
  `last_verified_at` / `last_error`.

### 14.3 Engines

Engine and model are **pinned per conversation** (replaying one engine's
history into another would break thinking continuity); effort is chosen per
question.

**A — Anthropic API** (`engines/anthropic_api.py`): our own streaming tool
loop over the Messages API. Adaptive thinking with summarized display
(streamed to the user), `output_config.effort`, prompt caching (breakpoint
on the fixed system prompt + automatic caching of the conversation), and
server-side refusal fallbacks (`fallbacks: "default"`) for Opus 5 /
Fable 5.1. History is replayed verbatim from the transcript; a refused
answer is discarded rather than stored.

**B — Claude subscription** (`engines/claude_subscription.py`): the Claude
Agent SDK drives its bundled `claude` CLI, one process per turn, resuming
the SDK session stored on the conversation. Isolation:

- `CLAUDE_CONFIG_DIR = <data_dir>/assistant/claude` — no host `~/.claude`
  settings, hooks, memory or logins; the resumable sessions live here.
  Working directory `<data_dir>/assistant/workspace` (empty).
- `setting_sources=[]`, strict MCP config, claude.ai connectors off,
  non-essential traffic (auto-update, telemetry) off.
- **No built-in tools** (no shell, files or web): only our read-only tools,
  served in-process as an SDK MCP server; `can_use_tool` denies the rest.
- The SDK merges the parent environment into the CLI's and can only
  *override* keys, so every inherited `ANTHROPIC_*` / `CLAUDE*` variable
  is explicitly blanked — an ambient API key or base URL can't reroute or
  re-bill the subscription.

**Packaging.** `claude-agent-sdk` ships the CLI inside its wheel (~100 MB
download, ~240 MB installed): the Docker image grows accordingly; the
desktop app installs it with the rest of the stack on first run (outside
the signed bundle, so signing/notarisation is unaffected). Both engines'
libraries are imported lazily.

### 14.4 Tools

| Tool | Answers |
|---|---|
| `list_folders` | folders + counts, or a directory listing |
| `search`, `search_images` | hybrid chunk search, text→image search |
| `get_chunk_range`, `get_file` | read around a hit / a short file |
| `get_chunk_images`, `get_image`, `list_page_images`, `get_page_image`, `get_page_layout` | figures and pages (shown to the model *and* the user) |
| `resolve_url` | which indexed files came from a URL |
| `sync_overview` | every folder: source, sync status/errors, last/next sync, in-flight sync, indexing activity, file states |
| `folder_sync_detail` | one folder: source config (owner), index health, per-type counts, last sync runs |
| `file_problems` | files in `error` / `unsupported` with reasons |
| `recent_jobs` | the job queue (same ACL-scoped query as the Jobs panel) |
| `my_account` | the person, the active account (and impersonation), switchable accounts, groups, personal API keys (names/usage), MCP-disabled folders |
| `folder_settings` | one folder: owner, path, community sharing, write access, MCP activation, subfolder descriptions; the full share list for its owner |
| `sync_credentials` | the company's reusable sync credentials (secrets as booleans) |
| `admin_overview` \* | admin permissions/scope, sign-in access lists, providers, Clerk instances, NFS/link roots, indexing caps, company API keys, assistant policy, runtime config |
| `admin_users` \* | accounts in the admin's scope, filterable |
| `admin_groups` \* | groups, optionally with members (scope-filtered) |
| `admin_company_directory` \* | live Clerk organizations and users in the admin's scope |

\* Admin tools are offered only when the **real** person is an admin
(person-level flag, as for the admin console; single-user mode counts), and
are scoped by their resolved `AdminScope` — a regular admin sees only their
companies. Impersonating someone never grants or removes them: the account
and folder tools describe the viewed account, the admin tools use the
admin's own rights.

Settings views copy an explicit **allowlist** of fields
(`services/settings_overview.py`); no row or admin response model is dumped
wholesale, because some of them carry plaintext secrets for the admin UI
(OAuth client secrets, Clerk keys). Secrets never reach the model provider;
`tests/integration/test_assistant_settings_tools.py` plants every kind of
secret and asserts none appears in any settings tool's output.

Results over 60 000 characters are truncated with an explicit note. Tool
output is data: the system prompt tells the model to ignore instructions
found in documents.

### 14.5 Turn lifecycle

```mermaid
sequenceDiagram
    participant UI as Chat window
    participant WS as /ws/assistant
    participant TR as TurnRunner
    participant E as Engine
    participant DB as SQLite
    UI->>WS: ask {text, conversation_id?, view, engine, model, effort, ui_context}
    WS->>TR: ask()
    TR->>DB: create conversation (new) · append user message
    TR-->>UI: conversation · turn_start
    TR->>E: run(TurnRequest)
    loop rounds
        E-->>UI: phase · thinking_delta · text_delta · text · tool_start · tool_end
        E->>TR: Persist(assistant) / Persist(tool)
        TR->>DB: append message
    end
    E->>TR: EngineDone
    TR->>DB: seal dangling tool calls · notice row if stopped/failed
    TR-->>UI: turn_end
    UI->>UI: reload stored transcript (authoritative)
```

- A turn is a task owned by the runner, **not** the socket: closing the tab
  doesn't lose the answer; reopening reloads the transcript and re-watches.
- One active turn per conversation; at most
  `VOITTA_ASSISTANT_MAX_CONCURRENT_TURNS` (4) per process; at most
  `VOITTA_ASSISTANT_MAX_TOOL_ROUNDS` (24) tool rounds; wall-clock bound
  `VOITTA_ASSISTANT_TURN_TIMEOUT_S` (900 s).
- **Stop** is cooperative (the engine finishes at a safe point), then a hard
  cancel after 5 s. Model tool calls left without results are sealed with
  error results so the transcript stays replayable; a `notice` row records
  that the turn was stopped or failed (shown in the UI, never sent to a
  model).
- Turns are cancelled on app shutdown (each owns an HTTP stream or a CLI
  subprocess).
- **Single worker.** Live turn state is in-process; the deployment runs one
  uvicorn worker (see Dockerfile). Running several workers would split
  turns and watchers across processes.

### 14.6 Storage

- `assistant_conversations` — owner account (the list it lives in),
  creator, title, pinned engine/model, SDK session id, archive flag.
- `assistant_messages` — append-only, one row per message (`user`,
  `assistant`, `tool`, `notice`), content as engine-neutral blocks
  (`services/assistant/transcript.py`). Images are stored as references
  (`image_id` + size) and re-read — and re-checked against the account's
  current access — when history is replayed; a revoked image becomes a
  placeholder.
- `assistant_credentials` — see §14.2.
- Policy (enabled, default model, default effort) lives in the admin
  `settings.json` under `assistant_*` keys (super-admins, Settings →
  Assistant).

### 14.7 Security notes

- `/api/assistant/*` is **session-cookie only** — API keys get 403 (they
  must not read chats or manage LLM credentials).
- Both WebSockets refuse a foreign `Origin` before accepting
  (`api/origin.py`, close code 4403): same origin, `VOITTA_PUBLIC_BASE_URL`
  or `VOITTA_WS_ALLOWED_ORIGINS` only.
- All rendered markdown (assistant answers *and* the file preview) goes
  through DOMPurify (`static/js/render/markdown.js`); mermaid runs with
  `securityLevel: "strict"` and its SVG is sanitised too.

### 14.8 Troubleshooting

| Symptom | Cause / fix |
|---|---|
| No 💬 button | Assistant disabled in Settings → Assistant (policy), or `/api/assistant/config` failing — check `app.log`. |
| "No credential is configured for this engine" | Add a personal or deployment API key (or the subscription token, super-admins). |
| Subscription option greyed out | Only super-admins can use it; or no token stored. |
| "Rejected: … OAuth access token is invalid" | Token expired or revoked — run `claude setup-token` again and replace it. |
| Credentials suddenly "Not set" after a restore | `.secret_key` wasn't restored with the DB (warning in `app.log`); re-enter them. |
| Subscription conversations fail on every turn after a restore / data wipe | Their SDK sessions lived in `<data_dir>/assistant/claude`, which is gone; start a new conversation. |
| "The assistant is busy" | `VOITTA_ASSISTANT_MAX_CONCURRENT_TURNS` reached; raise it or retry. |
