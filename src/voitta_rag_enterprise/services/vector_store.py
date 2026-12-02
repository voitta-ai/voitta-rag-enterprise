"""Qdrant adapter — collection bootstrap, upserts, search.

Two collections per embedding profile (names from
``services/embedding/profiles.py``: ``chunks__gemma2`` / ``images__gemma2``,
or the historical ``chunks`` / ``images`` for e5-siglip):

- chunks — named vectors ``dense`` (the profile's text model) and ``sparse``
  (BM25), RRF-fused at query time.
- images — a single ``image`` vector, searchable by text or image.

Payload carries ``file_id`` / ``folder_id`` / ``chunk_index``
(or ``image_index``) plus ``allowed_users`` for the search-time ACL filter.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, TypeVar

from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from ..config import get_settings
from .embedding import SparseVector
from .source_meta import (
    ATTR_PAYLOAD_FIELDS,
    DATE_PAYLOAD_FIELDS,
    PEOPLE_PAYLOAD_FIELDS,
)

# Source-provenance payload indexes shared by both collections: people fields
# are keyword (exact match), date fields are integer (range filters). Derived
# from source_meta so the index list can't drift from the producer.
_META_PAYLOAD_INDEXES: tuple[tuple[str, str], ...] = tuple(
    [(f, "keyword") for f in PEOPLE_PAYLOAD_FIELDS]
    + [(f, "integer") for f in DATE_PAYLOAD_FIELDS]
    # Curated connector attributes (Jira/Confluence): status, assignee, labels,
    # … Each carries its own Qdrant type from source_meta.ATTR_PAYLOAD_FIELDS.
    + list(ATTR_PAYLOAD_FIELDS)
)

logger = logging.getLogger(__name__)

_QDRANT_THREAD_PREFIX = "qdrant-worker"


def chunks_collection() -> str:
    """The active embedding profile's chunk collection."""
    from .embedding.profiles import active

    return active().chunks_collection


def images_collection() -> str:
    """The active embedding profile's image collection."""
    from .embedding.profiles import active

    return active().images_collection

_client: QdrantClient | None = None
_lock = threading.Lock()
# QdrantLocal's underlying SQLite connection is pinned to the thread that
# created it. To stay thread-safe we route every Qdrant call through a single
# dedicated worker thread. ``run_on_qdrant`` submits a callable and blocks for
# its result.
_executor: ThreadPoolExecutor | None = None
_T = TypeVar("_T")


def _ensure_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=_QDRANT_THREAD_PREFIX
        )
    return _executor


def on_qdrant_thread() -> bool:
    """True on the dedicated Qdrant worker thread."""
    return threading.current_thread().name.startswith(_QDRANT_THREAD_PREFIX)


def run_on_qdrant(fn) -> Any:
    """Run ``fn()`` on the dedicated Qdrant thread; return its result.

    Reraises any exception from ``fn`` in the calling thread. Re-entrant:
    called from the Qdrant thread itself it runs ``fn`` inline — submitting
    would queue behind the caller on the one-worker pool and deadlock.
    """
    if on_qdrant_thread():
        return fn()
    return _ensure_executor().submit(fn).result()


def get_client() -> QdrantClient:
    """Return the shared QdrantClient. Must be called from the qdrant worker thread.

    The local backend creates a SQLite connection bound to whichever thread first
    instantiates it, which is why every Qdrant call goes through ``run_on_qdrant``.
    """
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                settings = get_settings()
                if settings.qdrant_mode == "standalone":
                    _client = QdrantClient(
                        url=settings.qdrant_url, timeout=settings.qdrant_timeout_s
                    )
                elif settings.qdrant_mode == "managed":
                    # Spawn (or reuse) the native Qdrant subprocess and connect
                    # over HTTP. start_managed_qdrant() raises on any failure —
                    # no fallback to embedded. The per-boot API key is identity
                    # (we only ever talk to the child we spawned), not transport
                    # security — it's a localhost sidecar, so silence the
                    # client's key-over-http warning.
                    from .qdrant_process import (
                        managed_qdrant_api_key,
                        start_managed_qdrant,
                    )

                    url = start_managed_qdrant()
                    with warnings.catch_warnings():
                        warnings.filterwarnings(
                            "ignore", message=".*[Aa]pi key.*insecure.*"
                        )
                        _client = QdrantClient(
                            url=url,
                            api_key=managed_qdrant_api_key(),
                            timeout=settings.qdrant_timeout_s,
                        )
                else:
                    path = settings.resolved_qdrant_path()
                    path.mkdir(parents=True, exist_ok=True)
                    _client = QdrantClient(path=str(path))
    return _client


def reset_client_cache() -> None:
    global _client, _executor
    # New client may point at a different backend (tests recycle engines and
    # drop collections) — force ensure_* to re-verify on next use.
    _ensured_collections.clear()
    if _executor is not None:
        # Close the client on its own thread, then tear down the executor.
        if _client is not None:
            client = _client

            def _close() -> None:
                with contextlib.suppress(Exception):
                    client.close()

            with contextlib.suppress(Exception):
                _executor.submit(_close).result(timeout=5)
        _executor.shutdown(wait=True)
        _executor = None
    elif _client is not None:
        with contextlib.suppress(Exception):
            _client.close()
    _client = None
    # Tear down the managed subprocess too, if one was started. No-op for the
    # embedded / standalone backends (nothing was spawned).
    from .qdrant_process import stop_managed_qdrant

    stop_managed_qdrant()


# Collections verified by THIS process. ensure_* used to re-issue the whole
# existence check + ~16 create_payload_index round-trips on every embedded
# file (~0.5s/file against a standalone Qdrant) for a state that can't
# change underneath us: nothing in the app deletes collections at runtime,
# and a managed-Qdrant death hard-fails the process. Checked once per
# process per collection; reset_client_cache() clears it (tests recycle the
# engine and may drop collections between cases).
_ensured_collections: set[str] = set()


def ensure_chunks_collection(text_dim: int) -> None:
    """Idempotent — only the active profile's chunks (text) collection."""
    from .embedding.profiles import active, record_collection

    prof = active()
    name = prof.chunks_collection
    if name in _ensured_collections:
        return

    def _do() -> bool:
        client = get_client()
        created = False
        if not _collection_exists(client, name):
            client.create_collection(
                name,
                vectors_config={
                    "dense": qm.VectorParams(size=text_dim, distance=qm.Distance.COSINE),
                },
                sparse_vectors_config={
                    "sparse": qm.SparseVectorParams(),
                },
            )
            created = True
            logger.info("created qdrant collection: %s (dense dim=%d)", name, text_dim)
        _ensure_payload_indexes(client, name, _CHUNK_PAYLOAD_INDEXES)
        return created

    if run_on_qdrant(_do):
        record_collection(name, prof, dim=text_dim, kind="chunks")
    _ensured_collections.add(name)


def ensure_images_collection(image_dim: int) -> None:
    """Idempotent — only the active profile's images collection."""
    from .embedding.profiles import active, record_collection

    prof = active()
    name = prof.images_collection
    if name in _ensured_collections:
        return

    def _do() -> bool:
        client = get_client()
        created = False
        if not _collection_exists(client, name):
            client.create_collection(
                name,
                vectors_config={
                    "image": qm.VectorParams(size=image_dim, distance=qm.Distance.COSINE),
                },
            )
            created = True
            logger.info("created qdrant collection: %s (dim=%d)", name, image_dim)
        _ensure_payload_indexes(client, name, _IMAGE_PAYLOAD_INDEXES)
        return created

    if run_on_qdrant(_do):
        record_collection(name, prof, dim=image_dim, kind="images")
    _ensured_collections.add(name)


def collection_dims(names: list[str]) -> dict[str, int]:
    """Vector size of each existing collection in ``names`` (absent ones omitted)."""

    def _do() -> dict[str, int]:
        client = get_client()
        out: dict[str, int] = {}
        for name in names:
            if not _collection_exists(client, name):
                continue
            vectors = client.get_collection(name).config.params.vectors
            params = next(iter(vectors.values())) if isinstance(vectors, dict) else vectors
            out[name] = int(params.size)
        return out

    return run_on_qdrant(_do)


def scan_payload_fields(collection: str, fields: list[str]) -> list[dict[str, Any]]:
    """Every point's ``fields`` (payload subset, no vectors); ``[]`` if the
    collection is absent. Used by maintenance passes that diff Qdrant
    against SQL; fetching only the needed keys keeps a 2M-point scan cheap
    (see ``_delete_orphans_for_collection``)."""

    def _do() -> list[dict[str, Any]]:
        client = get_client()
        if not _collection_exists(client, collection):
            return []
        out: list[dict[str, Any]] = []
        offset = None
        while True:
            points, offset = client.scroll(
                collection,
                limit=1024,
                offset=offset,
                with_payload=qm.PayloadSelectorInclude(include=fields),
                with_vectors=False,
            )
            out.extend(dict(p.payload or {}) for p in points)
            if offset is None:
                return out

    return run_on_qdrant(_do)


def collection_point_counts(names: list[str]) -> dict[str, int]:
    """Exact point count of each collection in ``names`` (0 when absent)."""

    def _do() -> dict[str, int]:
        client = get_client()
        return {
            name: client.count(name, exact=True).count if _collection_exists(client, name) else 0
            for name in names
        }

    return run_on_qdrant(_do)


# Payload indexes wanted on each collection. ``page`` + the ``layout_*``
# fields show up in nearly every filter query the LLM might want to issue
# ("only chunks from page 12-14", "only exhibit pages", "only pages with
# tables"), and Qdrant scans the whole collection without an index.
# These calls are idempotent — Qdrant returns 200 if the index already
# exists at the same type, so we re-issue them on every startup.
_CHUNK_PAYLOAD_INDEXES: tuple[tuple[str, str], ...] = (
    # file_id: replace_chunks_for_file deletes by this filter on EVERY
    # embed — unindexed, that's a full-collection scan per file, and it
    # gets slower as the index grows (measured 1.1s/file at ~100k points).
    # folder_id: every search request filters on the caller's visible
    # folder set (ACL). Both are hot paths, not nice-to-haves.
    ("file_id", "integer"),
    ("folder_id", "integer"),
    # Discriminator for synthetic folder-card points (see FOLDER_CARD_KIND);
    # used by the card replace/sweep filters and available to searchers.
    ("kind", "keyword"),
    ("page", "integer"),
    ("layout_kind", "keyword"),
    ("layout_has_image", "bool"),
    ("layout_has_table", "bool"),
    ("layout_has_equation", "bool"),
    ("layout_column_count", "integer"),
    ("layout_max_text_level", "integer"),
    *_META_PAYLOAD_INDEXES,
)
_IMAGE_PAYLOAD_INDEXES: tuple[tuple[str, str], ...] = (
    # Same rationale as chunks. Image points carry ``file_ids`` (an ARRAY —
    # CAS-dedup means one point can belong to several files); Qdrant's
    # integer index covers array elements, so MatchValue/MatchAny filters
    # on it are accelerated. Search ACL filters on folder_id.
    ("file_ids", "integer"),
    ("folder_id", "integer"),
    ("page", "integer"),
    ("layout_kind", "keyword"),
    ("layout_has_image", "bool"),
    ("layout_has_table", "bool"),
    *_META_PAYLOAD_INDEXES,
)


def _ensure_payload_indexes(
    client: QdrantClient,
    collection: str,
    indexes: tuple[tuple[str, str], ...],
) -> None:
    """Create payload indexes if missing. Best-effort: failures log + continue.

    Failure modes Qdrant can throw here include "index already exists at
    a different type" (we never change types so won't hit that),
    transient timeouts, or the local backend not yet supporting a given
    schema type. None of these should block the collection from working
    — filters still execute, just without index acceleration.

    The local QdrantClient warns "Payload indexes have no effect in the
    local Qdrant" via UserWarning; we suppress that here since it's
    informational and would otherwise spam every test run.
    """
    import warnings

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore", message="Payload indexes have no effect", category=UserWarning
        )
        for field_name, schema in indexes:
            try:
                client.create_payload_index(
                    collection_name=collection,
                    field_name=field_name,
                    field_schema=schema,
                )
            except Exception as e:
                # Qdrant emits a 4xx with "already exists" when re-creating
                # the same index — we want that to be silent.
                msg = str(e).lower()
                if "already exists" in msg or "already present" in msg:
                    continue
                logger.warning(
                    "could not create payload index %s.%s (%s): %s",
                    collection,
                    field_name,
                    schema,
                    e,
                )


def ensure_collections(text_dim: int, image_dim: int) -> None:
    """Convenience wrapper — bootstrap both collections in one call."""
    ensure_chunks_collection(text_dim)
    ensure_images_collection(image_dim)


def _collection_exists(client: QdrantClient, name: str) -> bool:
    """Whether ``name`` exists. Connection and server errors RAISE.

    Treating "Qdrant unreachable" as "collection absent" made search
    silently return nothing and let profile resolution decide on an empty
    view of the store.
    """
    return client.collection_exists(name)


def count_points_for_folder(collection: str, folder_id: int) -> int:
    """Return the number of points in ``collection`` whose payload's
    ``folder_id`` matches, folder cards excluded. Used by the reconcile
    health check, which compares it with the folder's SQL chunk count —
    so it is exact (a filtered count on the indexed ``folder_id`` is cheap).

    Returns 0 when the collection doesn't exist (fresh deployment, never
    embedded).
    """

    def _do() -> int:
        client = get_client()
        if not _collection_exists(client, collection):
            return 0
        result = client.count(
            collection,
            count_filter=qm.Filter(
                must=[
                    qm.FieldCondition(
                        key="folder_id", match=qm.MatchValue(value=folder_id)
                    )
                ],
                must_not=[
                    qm.FieldCondition(
                        key="kind", match=qm.MatchValue(value=FOLDER_CARD_KIND)
                    )
                ],
            ),
            exact=True,
        )
        return int(result.count)

    return run_on_qdrant(_do)


@dataclass
class ChunkPoint:
    chunk_id: int
    file_id: int
    folder_id: int
    file_path: str
    chunk_index: int
    text: str
    dense: list[float]
    sparse: SparseVector
    nearby_image_ids: list[int]
    source_url: str | None
    tab: str | None
    dense_model_version: str
    sparse_model_version: str
    allowed_users: list[int]
    # Char range in the file's merged markdown — gives downstream code
    # a way to slice the original markdown back out without re-reading
    # the chunk row from SQLite.
    char_start: int | None = None
    char_end: int | None = None
    # Page anchoring. ``page`` is the chunk's primary (start-anchored)
    # page; ``pages`` is every page the chunk touches. Both are
    # ``None`` / empty for parsers that don't emit char_to_page.
    page: int | None = None
    pages: list[int] = field(default_factory=list)
    # Flat layout-summary scalars to attach to the payload (every key
    # starts with ``layout_``). None when no layout was captured for
    # the primary page.
    layout_summary: dict | None = None
    # Optional ``meta_*``-prefixed fields from a ``.voitta.meta`` sidecar.
    # Merged flat into the payload so each field is independently filterable.
    meta_payload: dict | None = None
    # sha256 of the chunk text. Lets the profile migration see that a
    # file's content changed even when SQLite reused its chunk ids.
    chunk_hash: str | None = None


# Payload discriminator for synthetic folder-card points living in the
# ``chunks`` collection. Cards make folder / subfolder names + optional
# descriptions searchable through the same hybrid (dense+sparse) path as
# document chunks. They carry NO chunk_id / file_id — every consumer that
# resolves hits back to files must branch on this kind first, and the
# chunk orphan sweep must skip them (they have their own folder-scoped
# sweep, ``sweep_orphan_folder_cards``).
FOLDER_CARD_KIND = "folder_card"


@dataclass
class FolderCardPoint:
    point_id: str  # deterministic UUID5 of (folder_id, subpath)
    folder_id: int
    subpath: str  # '' = the folder root
    display_name: str
    text: str
    dense: list[float]
    sparse: SparseVector
    dense_model_version: str
    sparse_model_version: str
    allowed_users: list[int]


@dataclass
class ImagePoint:
    point_id: int
    image_cas_id: str
    file_id: int
    folder_id: int
    file_path: str
    anchor_chunk: int | None
    page: int | None
    image: list[float]
    image_model_version: str
    allowed_users: list[int]
    # See ChunkPoint.layout_summary — same shape, looked up by image.page.
    layout_summary: dict | None = None
    # Same ``meta_*`` source-provenance fields as ChunkPoint, so image search
    # can prefilter by owner/date identically to chunk search.
    meta_payload: dict | None = None
    # The Image row search hands to ``get_image``. Defaults to ``point_id``;
    # differs when an existing point (keyed by an earlier row) is re-embedded.
    image_id: int | None = None


# Max points per Qdrant upsert request. Qdrant rejects request bodies over
# its ``service.max_request_size_mb`` (32 MB by default) with a 400. A big
# spreadsheet can produce thousands of chunks — one per row — whose combined
# JSON payload (768-d dense vector + sparse + row text, ~20 KB/point) blows
# past that in a single upsert. Batching keeps each request well under the
# cap: 256 points * ~20 KB ≈ 5 MB. Lower it if rows can be very large.
_UPSERT_BATCH_POINTS = 256


def replace_chunks_for_file(file_id: int, points: list[ChunkPoint]) -> None:
    """Atomic-ish: drop every point owned by ``file_id``, then upsert ``points``.

    The upsert is batched so files that produce thousands of chunks (large
    spreadsheets) don't exceed Qdrant's per-request size limit.
    """

    collection_name = chunks_collection()  # resolved on the caller's thread

    def _do() -> None:
        client = get_client()
        client.delete(
            collection_name,
            points_selector=qm.FilterSelector(
                filter=qm.Filter(
                    must=[
                        qm.FieldCondition(
                            key="file_id", match=qm.MatchValue(value=file_id)
                        )
                    ]
                )
            ),
        )
        if not points:
            return
        structs = [
            qm.PointStruct(
                id=p.chunk_id,
                vector={
                    "dense": p.dense,
                    "sparse": qm.SparseVector(
                        indices=p.sparse.indices, values=p.sparse.values
                    ),
                },
                payload=_chunk_payload(p),
            )
            for p in points
        ]
        # Interior batches don't wait for application — Qdrant applies
        # updates to a collection in submission order, and all our calls
        # flow through the single qdrant worker thread, so the FINAL
        # batch's wait=True acts as the durability barrier for the whole
        # file. Only the last batch's ack gates the caller's state flip,
        # preserving the "indexed ⇒ vectors durably applied" invariant.
        # (Single-batch files — the common case — are unaffected.)
        last_start = ((len(structs) - 1) // _UPSERT_BATCH_POINTS) * _UPSERT_BATCH_POINTS
        for start in range(0, len(structs), _UPSERT_BATCH_POINTS):
            client.upsert(
                collection_name,
                points=structs[start : start + _UPSERT_BATCH_POINTS],
                wait=(start == last_start),
            )

    run_on_qdrant(_do)


def find_image_point_by_cas(image_cas_id: str) -> dict[str, Any] | None:
    """Return the existing image point payload, or ``None`` if not indexed yet."""

    collection_name = images_collection()  # resolved on the caller's thread

    def _do() -> dict[str, Any] | None:
        client = get_client()
        res, _ = client.scroll(
            collection_name,
            scroll_filter=qm.Filter(
                must=[
                    qm.FieldCondition(
                        key="image_cas_id", match=qm.MatchValue(value=image_cas_id)
                    )
                ]
            ),
            limit=1,
            with_payload=True,
        )
        if not res:
            return None
        p = res[0]
        return {"id": p.id, "payload": dict(p.payload or {})}

    return run_on_qdrant(_do)


def find_image_points_by_cas(image_cas_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Batch form of :func:`find_image_point_by_cas`: ``{cas_id: {id, payload}}``
    for those already indexed (one request instead of one per image)."""
    wanted = list(dict.fromkeys(image_cas_ids))
    if not wanted:
        return {}
    collection = images_collection()

    def _do() -> dict[str, dict[str, Any]]:
        client = get_client()
        if not _collection_exists(client, collection):
            return {}
        found: dict[str, dict[str, Any]] = {}
        offset = None
        while True:
            res, offset = client.scroll(
                collection,
                scroll_filter=qm.Filter(
                    must=[qm.FieldCondition(key="image_cas_id", match=qm.MatchAny(any=wanted))]
                ),
                limit=len(wanted) + 16,
                with_payload=True,
                offset=offset,
            )
            for p in res:
                payload = dict(p.payload or {})
                found.setdefault(payload.get("image_cas_id"), {"id": p.id, "payload": payload})
            if offset is None:
                return found

    return run_on_qdrant(_do)


def upsert_image_points(points: list[tuple[ImagePoint, list[int]]]) -> None:
    """Batch form of :func:`upsert_image_point` (``[(point, file_ids)]``)."""
    collection = images_collection()

    def _do() -> None:
        client = get_client()
        for start in range(0, len(points), _UPSERT_BATCH_POINTS):
            client.upsert(
                collection,
                points=[
                    qm.PointStruct(id=pt.point_id, vector={"image": pt.image}, payload=_image_payload(pt, ids))
                    for pt, ids in points[start : start + _UPSERT_BATCH_POINTS]
                ],
            )

    run_on_qdrant(_do)


def add_file_to_image_point(point_id: int, file_id: int) -> None:
    """Append ``file_id`` to an existing image point's ``file_ids`` list."""

    collection_name = images_collection()  # resolved on the caller's thread

    def _do() -> None:
        client = get_client()
        existing = client.retrieve(collection_name, ids=[point_id], with_payload=True)
        if not existing:
            return
        payload = dict(existing[0].payload or {})
        file_ids = list(payload.get("file_ids") or [])
        if file_id not in file_ids:
            file_ids.append(file_id)
            client.set_payload(
                collection_name, payload={"file_ids": file_ids}, points=[point_id]
            )

    run_on_qdrant(_do)


def upsert_image_point(point: ImagePoint, file_ids: list[int]) -> None:
    collection_name = images_collection()  # resolved on the caller's thread

    def _do() -> None:
        client = get_client()
        client.upsert(
            collection_name,
            points=[
                qm.PointStruct(
                    id=point.point_id,
                    vector={"image": point.image},
                    payload=_image_payload(point, file_ids),
                )
            ],
        )

    run_on_qdrant(_do)


def _chunk_payload(p: ChunkPoint) -> dict:
    """Build a flat Qdrant payload from a ``ChunkPoint``.

    Layout-summary scalars are flattened into the top level (every key
    starts with ``layout_``) so each one is independently filterable
    via a payload index — nesting would force payload-path queries
    that Qdrant doesn't index. Missing summary → no layout_* fields,
    not nulls, so the payload stays compact and filters that ask for a
    specific layout_kind don't accidentally match unrelated rows.
    """
    payload: dict = {
        "chunk_id": p.chunk_id,
        "chunk_hash": p.chunk_hash,
        "file_id": p.file_id,
        "folder_id": p.folder_id,
        "file_path": p.file_path,
        "chunk_index": p.chunk_index,
        "text": p.text,
        "char_start": p.char_start,
        "char_end": p.char_end,
        "page": p.page,
        "pages": p.pages,
        "nearby_image_ids": p.nearby_image_ids,
        "source_url": p.source_url,
        "tab": p.tab,
        "dense_model_version": p.dense_model_version,
        "sparse_model_version": p.sparse_model_version,
        "allowed_users": p.allowed_users,
    }
    if p.layout_summary:
        payload.update(p.layout_summary)
    if p.meta_payload:
        payload.update(p.meta_payload)
    return payload


def _image_payload(p: ImagePoint, file_ids: list[int]) -> dict:
    payload: dict = {
        "image_id": p.image_id if p.image_id is not None else p.point_id,
        "image_cas_id": p.image_cas_id,
        "file_ids": file_ids,
        "folder_id": p.folder_id,
        "file_path": p.file_path,
        "anchor_chunk": p.anchor_chunk,
        "page": p.page,
        "image_model_version": p.image_model_version,
        "allowed_users": p.allowed_users,
    }
    if p.layout_summary:
        payload.update(p.layout_summary)
    if p.meta_payload:
        payload.update(p.meta_payload)
    return payload


def relocate_file_points(
    file_id: int, *, folder_id: int, file_path: str, allowed_users: list[int]
) -> None:
    """Rewrite the location fields of a moved file's points.

    Chunk points: every point with this ``file_id`` (one filtered
    ``set_payload``). Image points: only those this file owns alone — a
    point shared with other files (identical image bytes) keeps the first
    owner's location, as it would after a fresh index; search reads the
    real location from SQL either way.
    """
    payload = {"folder_id": folder_id, "file_path": file_path, "allowed_users": allowed_users}
    chunks_name = chunks_collection()
    images_name = images_collection()

    def _do() -> None:
        client = get_client()
        if client.collection_exists(chunks_name):
            client.set_payload(
                chunks_name,
                payload=payload,
                points=qm.FilterSelector(
                    filter=qm.Filter(
                        must=[qm.FieldCondition(key="file_id", match=qm.MatchValue(value=file_id))]
                    )
                ),
            )
        if not client.collection_exists(images_name):
            return
        offset = None
        while True:
            res, offset = client.scroll(
                images_name,
                scroll_filter=qm.Filter(
                    must=[qm.FieldCondition(key="file_ids", match=qm.MatchValue(value=file_id))]
                ),
                limit=1000,
                offset=offset,
                with_payload=["file_ids"],
            )
            sole = [p.id for p in res if list((p.payload or {}).get("file_ids") or []) == [file_id]]
            if sole:
                client.set_payload(images_name, payload=payload, points=sole)
            if offset is None:
                return

    run_on_qdrant(_do)


def remove_file_from_image_points(file_id: int) -> list[int]:
    """Drop ``file_id`` from every image point's ``file_ids``; delete points that empty.

    Returns the list of point ids that were deleted. No-op (returns []) if
    the ``images`` collection has not been created yet — that just means we
    have nothing to clean up.
    """

    collection_name = images_collection()  # resolved on the caller's thread

    def _do() -> list[int]:
        client = get_client()
        if not client.collection_exists(collection_name):
            return []
        res, _ = client.scroll(
            collection_name,
            scroll_filter=qm.Filter(
                must=[
                    qm.FieldCondition(key="file_ids", match=qm.MatchValue(value=file_id))
                ]
            ),
            limit=10_000,
            with_payload=True,
        )
        deleted: list[int] = []
        for p in res:
            payload = dict(p.payload or {})
            file_ids = [fid for fid in (payload.get("file_ids") or []) if fid != file_id]
            if file_ids:
                client.set_payload(collection_name, payload={"file_ids": file_ids}, points=[p.id])
            else:
                client.delete(collection_name, points_selector=qm.PointIdsList(points=[p.id]))
                deleted.append(p.id)
        return deleted

    return run_on_qdrant(_do)


# Orphan sweeps delete the points no SQL row claims. Run against an empty
# or wrong database (a mis-set VOITTA_DATA_DIR, a fresh SQLite next to a
# populated Qdrant) they would delete the whole index, and nothing could
# rebuild it short of a full re-index — a production install lost a
# million chunk vectors that way in Oct 2026. A healthy install only
# gathers a few orphans (a delete that failed while Qdrant was down), and
# orphans are harmless clutter: search drops hits whose row is gone. So a
# sweep that would remove more than this share of a collection deletes
# nothing and raises instead.
ORPHAN_SWEEP_MAX_SHARE = 0.01
# Below this many orphans a sweep always proceeds, so a small index can
# still be cleaned when one file's worth of points is stale.
ORPHAN_SWEEP_MIN_LIMIT = 100


class OrphanSweepRefused(RuntimeError):
    """A sweep would delete too much to be trusted; it deleted nothing."""


def _orphan_limit(client: QdrantClient, collection: str, sql_rows: int) -> int:
    """How many orphans a sweep of ``collection`` may delete.

    Raises :class:`OrphanSweepRefused` when SQL has no rows at all while the
    collection has points: that is a wrong or empty database, never a
    state where every point is stale.
    """
    total = client.count(
        collection,
        count_filter=qm.Filter(
            must_not=[qm.FieldCondition(key="kind", match=qm.MatchValue(value=FOLDER_CARD_KIND))]
        ),
        exact=True,
    ).count
    if total and not sql_rows:
        raise OrphanSweepRefused(
            f"{collection}: the database has no rows for its {total} point(s); "
            f"refusing to delete them all (is this the right database?)"
        )
    return max(ORPHAN_SWEEP_MIN_LIMIT, int(total * ORPHAN_SWEEP_MAX_SHARE))


def _refuse_large_sweep(collection: str, found: int, limit: int) -> OrphanSweepRefused:
    return OrphanSweepRefused(
        f"{collection}: more than {limit} point(s) have no database row "
        f"({found} found before stopping); deleted nothing. A healthy install "
        f"never has this many — check that the app uses the right database"
    )


def _delete_orphans_for_collection(
    collection: str,
    id_key: str,
    known_ids: set[int],
) -> int:
    """Scroll ``collection`` in batches; delete points whose ``payload[id_key]``
    is missing from ``known_ids``.

    Shared body for the chunk / image orphan sweeps. Same algorithm
    either way:

    1. Scroll the collection, collecting the ids of points whose
       ``payload[id_key]`` is not in ``known_ids``.
    2. Stop and raise :class:`OrphanSweepRefused`, deleting nothing, once
       more than the limit (see ``ORPHAN_SWEEP_MAX_SHARE``) are found.
    3. Otherwise delete the orphans in one bulk call.

    Caller is expected to supply ``known_ids`` from a fresh SQL query
    (``SELECT id FROM chunks`` / ``SELECT id FROM images``) and to
    decide whether they tolerate the (vanishingly small) race where a
    just-inserted row's id isn't yet in the set. We use this at
    startup where there's no in-flight writer, so the race is moot.

    Folder-card points live in the chunks collection but have no
    ``chunk_id`` — without the kind guard this sweep would delete every
    card on each boot. Their lifecycle is handled by
    ``sweep_orphan_folder_cards`` instead.

    Cost note: the scroll fetches ONLY the ``id_key`` and ``kind`` payload
    fields. Full payloads (chunk text, layout, meta) made this sweep the
    dominant startup cost on big corpora — ~2 GB of JSON decoded to read
    one integer per point on a 1.9M-point collection. The include-list
    plus a big batch size keeps the whole sweep in the seconds range.
    """

    def _do() -> int:
        client = get_client()
        if not _collection_exists(client, collection):
            return 0
        limit = _orphan_limit(client, collection, len(known_ids))
        stale_ids: list = []
        offset = None
        while True:
            res, offset = client.scroll(
                collection,
                limit=8192,
                with_payload=[id_key, "kind"],
                offset=offset,
            )
            stale_ids.extend(
                p.id for p in res
                if (p.payload or {}).get("kind") != FOLDER_CARD_KIND
                and (p.payload or {}).get(id_key) not in known_ids
            )
            if len(stale_ids) > limit:
                raise _refuse_large_sweep(collection, len(stale_ids), limit)
            if offset is None:
                break
        if stale_ids:
            client.delete(collection, points_selector=qm.PointIdsList(points=stale_ids))
        return len(stale_ids)

    return run_on_qdrant(_do)


def delete_orphan_image_points(live_images: dict[int, str]) -> int:
    """Reconcile image points with the live figure rows (``image_id → image_cas_id``).

    Image points are deduplicated by content: one point per CAS id, keyed by
    the first Image row that brought it, with every file using it in
    ``file_ids``. So a point whose ``image_id`` row is gone is NOT an orphan
    while another row still uses the same image — it is re-keyed to that
    row: same vector and payload under the live row's id (search hands
    ``image_id`` to ``get_image``, and a point id must never be a dead row
    id that SQLite may hand out again for a different image). Only points
    whose content no live row uses are deleted.

    Also the backfill for the pre-fix re-extract leak where
    ``_commit_indexing`` deleted Image rows without touching Qdrant.
    Returns the count of deleted points. Idempotent. Raises
    :class:`OrphanSweepRefused`, changing nothing, when it would touch more
    points than a healthy install can have orphaned.
    """
    by_cas: dict[str, int] = {}
    for iid, cas in live_images.items():
        if cas not in by_cas or iid < by_cas[cas]:
            by_cas[cas] = iid
    collection = images_collection()

    def _do() -> int:
        client = get_client()
        if not _collection_exists(client, collection):
            return 0
        limit = _orphan_limit(client, collection, len(live_images))
        stale: list = []
        rekey: list[tuple] = []
        offset = None
        while True:
            res, offset = client.scroll(
                collection, limit=8192, with_payload=["image_id", "image_cas_id"], offset=offset
            )
            for p in res:
                pl = p.payload or {}
                iid, cas = pl.get("image_id"), pl.get("image_cas_id")
                if iid in live_images and live_images[iid] == cas:
                    continue
                if cas in by_cas:
                    rekey.append((p.id, by_cas[cas]))
                else:
                    stale.append(p.id)
            # Re-keys count too: against a wrong database they would point
            # live vectors at unrelated rows.
            if len(stale) + len(rekey) > limit:
                raise _refuse_large_sweep(collection, len(stale) + len(rekey), limit)
            if offset is None:
                break
        for old_id, new_id in rekey:
            _rekey_image_point(client, collection, old_id, new_id)
        if stale:
            client.delete(collection, points_selector=qm.PointIdsList(points=stale))
        return len(stale)

    return run_on_qdrant(_do)


def _rekey_image_point(client: QdrantClient, collection: str, old_id: int, new_id: int) -> None:
    """Move an image point to ``new_id`` (vector and payload kept)."""
    (pt,) = client.retrieve(collection, ids=[old_id], with_payload=True, with_vectors=True)
    if not client.retrieve(collection, ids=[new_id]):
        payload = {**(pt.payload or {}), "image_id": new_id}
        client.upsert(collection, points=[qm.PointStruct(id=new_id, vector=pt.vector, payload=payload)])
    client.delete(collection, points_selector=qm.PointIdsList(points=[old_id]))
    logger.info("image point %s re-keyed to live image %d", old_id, new_id)


def delete_orphan_chunk_points(known_chunk_ids: set[int]) -> int:
    """Remove chunk points whose ``chunk_id`` payload is not in ``known_chunk_ids``.

    Symmetric to :func:`delete_orphan_image_points`. Chunks already
    flow through ``replace_chunks_for_file`` (atomic delete-by-file_id
    + upsert), so in normal operation no chunk orphans accumulate. We
    sweep them on startup anyway as defense in depth — anything that
    bypasses ``replace_chunks_for_file`` (a Qdrant delete that failed
    mid-flight, a manual sqlite edit, a wipe-file path that didn't
    propagate to Qdrant) gets cleaned up here.

    Returns the count of deleted points. Idempotent on subsequent runs.
    Raises :class:`OrphanSweepRefused`, deleting nothing, when it would
    delete more than a healthy install can have orphaned.
    """
    return _delete_orphans_for_collection(chunks_collection(), "chunk_id", known_chunk_ids)


def delete_chunks_for_file(file_id: int) -> None:
    collection_name = chunks_collection()  # resolved on the caller's thread

    def _do() -> None:
        client = get_client()
        if not client.collection_exists(collection_name):
            return
        client.delete(
            collection_name,
            points_selector=qm.FilterSelector(
                filter=qm.Filter(
                    must=[
                        qm.FieldCondition(
                            key="file_id", match=qm.MatchValue(value=file_id)
                        )
                    ]
                )
            ),
        )

    run_on_qdrant(_do)


# Max file_ids per delete filter. Keeps the ``MatchAny`` request small even
# when a whole folder is reindexed (thousands of files); Qdrant deletes by
# filter in one pass per call.
_DELETE_FILTER_BATCH = 500


def delete_chunks_for_files(file_ids: list[int]) -> None:
    """Drop every chunk point belonging to any of ``file_ids`` in O(1) calls.

    Scoped to exactly the given files — used by ``reindex_folder`` so a
    *partial* reindex (a subset of a folder's files) wipes only those files'
    points, not the whole folder. Batches the ``MatchAny`` filter so a
    full-folder reindex (every file_id) still issues a handful of deletes
    rather than thousands.
    """
    if not file_ids:
        return

    collection_name = chunks_collection()  # resolved on the caller's thread

    def _do() -> None:
        client = get_client()
        if not client.collection_exists(collection_name):
            return
        for start in range(0, len(file_ids), _DELETE_FILTER_BATCH):
            batch = file_ids[start : start + _DELETE_FILTER_BATCH]
            client.delete(
                collection_name,
                points_selector=qm.FilterSelector(
                    filter=qm.Filter(
                        must=[
                            qm.FieldCondition(
                                key="file_id", match=qm.MatchAny(any=list(batch))
                            )
                        ]
                    )
                ),
            )

    run_on_qdrant(_do)


def delete_chunks_for_folder(folder_id: int) -> None:
    """Drop every chunk point that belongs to ``folder_id``.

    Used by ``reindex_folder`` to wipe an entire folder's chunk index in a
    single Qdrant round-trip instead of N (one per file). Folder-scope
    reindex was the slow path that motivated this — N=2000 individual
    filter-deletes took 6 minutes vs ~50 ms here.

    Folder-card points share the collection and the ``folder_id`` payload but
    are NOT file content — a reindex must leave them alone (nothing on the
    re-extract path would recreate them), hence the ``must_not`` guard.
    """

    collection_name = chunks_collection()  # resolved on the caller's thread

    def _do() -> None:
        client = get_client()
        if not client.collection_exists(collection_name):
            return
        client.delete(
            collection_name,
            points_selector=qm.FilterSelector(
                filter=qm.Filter(
                    must=[
                        qm.FieldCondition(
                            key="folder_id", match=qm.MatchValue(value=folder_id)
                        )
                    ],
                    must_not=[
                        qm.FieldCondition(
                            key="kind", match=qm.MatchValue(value=FOLDER_CARD_KIND)
                        )
                    ],
                )
            ),
        )

    run_on_qdrant(_do)


def _folder_cards_filter(folder_id: int) -> qm.Filter:
    return qm.Filter(
        must=[
            qm.FieldCondition(key="folder_id", match=qm.MatchValue(value=folder_id)),
            qm.FieldCondition(key="kind", match=qm.MatchValue(value=FOLDER_CARD_KIND)),
        ]
    )


def list_folder_cards(folder_id: int) -> list[dict[str, Any]]:
    """Return the payloads of every folder-card point for ``folder_id``.

    Used by the card rebuilder's change detection: compare desired
    (subpath → text/model-version) against what's stored and skip the
    embed + upsert when nothing changed. No vectors are fetched — a
    folder has at most a few hundred cards, so this is one cheap scroll.
    """

    collection_name = chunks_collection()  # resolved on the caller's thread

    def _do() -> list[dict[str, Any]]:
        client = get_client()
        if not client.collection_exists(collection_name):
            return []
        res, _ = client.scroll(
            collection_name,
            scroll_filter=_folder_cards_filter(folder_id),
            limit=10_000,
            with_payload=True,
        )
        return [dict(p.payload or {}) for p in res]

    return run_on_qdrant(_do)


def replace_cards_for_folder(folder_id: int, points: list[FolderCardPoint]) -> None:
    """Atomic-ish: drop every folder-card point of ``folder_id``, upsert ``points``.

    Mirrors ``replace_chunks_for_file`` — delete-by-filter then batched
    upsert with the final batch's ``wait=True`` as the durability barrier.
    """

    collection_name = chunks_collection()  # resolved on the caller's thread

    def _do() -> None:
        client = get_client()
        client.delete(
            collection_name,
            points_selector=qm.FilterSelector(filter=_folder_cards_filter(folder_id)),
        )
        if not points:
            return
        structs = [
            qm.PointStruct(
                id=p.point_id,
                vector={
                    "dense": p.dense,
                    "sparse": qm.SparseVector(
                        indices=p.sparse.indices, values=p.sparse.values
                    ),
                },
                payload={
                    "kind": FOLDER_CARD_KIND,
                    "folder_id": p.folder_id,
                    "subpath": p.subpath,
                    "display_name": p.display_name,
                    "text": p.text,
                    "dense_model_version": p.dense_model_version,
                    "sparse_model_version": p.sparse_model_version,
                    "allowed_users": p.allowed_users,
                },
            )
            for p in points
        ]
        last_start = ((len(structs) - 1) // _UPSERT_BATCH_POINTS) * _UPSERT_BATCH_POINTS
        for start in range(0, len(structs), _UPSERT_BATCH_POINTS):
            client.upsert(
                collection_name,
                points=structs[start : start + _UPSERT_BATCH_POINTS],
                wait=(start == last_start),
            )

    run_on_qdrant(_do)


def delete_cards_for_folder(folder_id: int) -> None:
    """Drop every folder-card point of ``folder_id`` (folder deletion)."""

    collection_name = chunks_collection()  # resolved on the caller's thread

    def _do() -> None:
        client = get_client()
        if not client.collection_exists(collection_name):
            return
        client.delete(
            collection_name,
            points_selector=qm.FilterSelector(filter=_folder_cards_filter(folder_id)),
        )

    run_on_qdrant(_do)


def sweep_orphan_folder_cards(live_folder_ids: set[int]) -> int:
    """Delete folder-card points whose ``folder_id`` no longer exists.

    Covers folders deleted while the process was down (the live delete
    path calls ``delete_cards_for_folder`` directly). Counterpart of the
    chunk/image orphan sweeps, which deliberately skip card points.
    Returns the number of deleted points; idempotent.
    """

    collection_name = chunks_collection()  # resolved on the caller's thread

    def _do() -> int:
        client = get_client()
        if not client.collection_exists(collection_name):
            return 0
        deleted = 0
        offset = None
        while True:
            res, offset = client.scroll(
                collection_name,
                scroll_filter=qm.Filter(
                    must=[
                        qm.FieldCondition(
                            key="kind", match=qm.MatchValue(value=FOLDER_CARD_KIND)
                        )
                    ]
                ),
                limit=8192,
                # Only the field the liveness check reads — same cost
                # rationale as _delete_orphans_for_collection.
                with_payload=["folder_id"],
                offset=offset,
            )
            stale_ids = [
                p.id
                for p in res
                if (p.payload or {}).get("folder_id") not in live_folder_ids
            ]
            if stale_ids:
                client.delete(
                    collection_name, points_selector=qm.PointIdsList(points=stale_ids)
                )
                deleted += len(stale_ids)
            if offset is None:
                break
        return deleted

    return run_on_qdrant(_do)


def remove_files_from_image_points(file_ids: list[int]) -> int:
    """Bulk version of ``remove_file_from_image_points``.

    Image points are CAS-deduped and shared across files (their ``file_ids``
    payload is a list), so we can't just filter-delete by folder_id like
    chunks. Instead we scroll points whose ``file_ids`` intersects the
    target set, edit each payload in memory, and either re-upsert the
    trimmed ``file_ids`` or delete the point if no references remain.

    Returns the number of points that ended up fully deleted (for stats).
    Does ONE scroll over the matching subset and one Qdrant call per
    affected point, vs the old code's per-file scroll+update loop.
    """
    if not file_ids:
        return 0
    target = set(file_ids)

    collection_name = images_collection()  # resolved on the caller's thread

    def _do() -> int:
        client = get_client()
        if not client.collection_exists(collection_name):
            return 0
        # ``MatchAny`` on an array field matches points whose array contains
        # at least one of the listed values — exactly what we want.
        res, _ = client.scroll(
            collection_name,
            scroll_filter=qm.Filter(
                must=[qm.FieldCondition(key="file_ids", match=qm.MatchAny(any=list(target)))]
            ),
            limit=100_000,
            with_payload=True,
        )
        deleted = 0
        to_delete: list[int] = []
        for p in res:
            payload = dict(p.payload or {})
            remaining = [fid for fid in (payload.get("file_ids") or []) if fid not in target]
            if remaining:
                client.set_payload(collection_name, payload={"file_ids": remaining}, points=[p.id])
            else:
                to_delete.append(p.id)
        if to_delete:
            client.delete(collection_name, points_selector=qm.PointIdsList(points=to_delete))
            deleted = len(to_delete)
        return deleted

    return run_on_qdrant(_do)


@dataclass
class SearchHit:
    # int for chunk/image points; str (UUID) for folder-card points.
    id: int | str
    score: float
    payload: dict[str, Any]


def search_chunks(
    dense: list[float],
    sparse: SparseVector,
    *,
    limit: int = 20,
    folder_ids: list[int] | None = None,
    allowed_user_id: int | None = None,
) -> list[SearchHit]:
    """Hybrid dense + sparse search over the ``chunks`` collection (RRF-fused)."""
    flt = _build_filter(folder_ids=folder_ids, allowed_user_id=allowed_user_id)

    name = chunks_collection()

    def _do() -> tuple[list[Any], list[Any]]:
        client = get_client()
        if not _collection_exists(client, name):
            return [], []  # nothing indexed yet: no hits, not an error
        dense_resp = client.query_points(
            name,
            query=dense,
            using="dense",
            limit=limit,
            query_filter=flt,
            with_payload=True,
        )
        sparse_points: list[Any] = []
        if sparse.indices:
            sparse_resp = client.query_points(
                name,
                query=qm.SparseVector(indices=sparse.indices, values=sparse.values),
                using="sparse",
                limit=limit,
                query_filter=flt,
                with_payload=True,
            )
            sparse_points = list(sparse_resp.points)
        return list(dense_resp.points), sparse_points

    dense_points, sparse_points = run_on_qdrant(_do)
    fused = _rrf([dense_points, sparse_points], k=60, limit=limit)
    return [SearchHit(id=p.id, score=p.score, payload=dict(p.payload or {})) for p in fused]


def search_images(
    vector: list[float],
    *,
    limit: int = 20,
    folder_ids: list[int] | None = None,
    allowed_user_id: int | None = None,
) -> list[SearchHit]:
    flt = _build_filter(folder_ids=folder_ids, allowed_user_id=allowed_user_id)

    name = images_collection()

    def _do() -> list[Any]:
        client = get_client()
        if not _collection_exists(client, name):
            return []  # no image indexed yet: no hits, not an error
        resp = client.query_points(
            name,
            query=vector,
            using="image",
            limit=limit,
            query_filter=flt,
            with_payload=True,
        )
        return list(resp.points)

    points = run_on_qdrant(_do)
    return [SearchHit(id=p.id, score=p.score, payload=dict(p.payload or {})) for p in points]


def _build_filter(
    *,
    folder_ids: list[int] | None = None,
    allowed_user_id: int | None = None,
) -> qm.Filter | None:
    must: list[qm.FieldCondition] = []
    if folder_ids:
        must.append(
            qm.FieldCondition(key="folder_id", match=qm.MatchAny(any=list(folder_ids)))
        )
    if allowed_user_id is not None:
        must.append(
            qm.FieldCondition(
                key="allowed_users", match=qm.MatchValue(value=allowed_user_id)
            )
        )
    return qm.Filter(must=must) if must else None


def _rrf(rank_lists: list[list[Any]], *, k: int = 60, limit: int = 20) -> list[Any]:
    """Reciprocal Rank Fusion. Returns merged points sorted by fused score."""
    scores: dict[int, float] = {}
    objs: dict[int, Any] = {}
    for lst in rank_lists:
        for rank, p in enumerate(lst):
            scores[p.id] = scores.get(p.id, 0.0) + 1.0 / (k + rank + 1)
            objs[p.id] = p
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    out = []
    for pid, s in ranked:
        p = objs[pid]
        # Replace the original score with the fused score for downstream display.
        p.score = s
        out.append(p)
    return out
