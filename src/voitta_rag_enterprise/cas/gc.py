"""Sweep zero-refcount CAS entries after a quiet period.

A CAS blob is shared by content hash: deleting or reindexing a file only
*decrefs* its blobs (``store.decref``), stamping ``last_decref_at`` when the
count hits zero. This module is what actually frees the disk. It is driven
periodically by ``services.cas_gc``.

Safety, in order of the checks below:

* Quiet period: a blob must have sat at refcount 0 for ``quiet_period_s``
  before it is a candidate. Deletes and reindexes often bring the same bytes
  straight back.
* Re-check: the extract pipeline writes blobs and increfs them while holding
  ``_EXTRACT_LOCK``. Callers that run concurrently with indexing pass that
  lock in, and each candidate's ``cas_refs`` row is re-read under it, so a
  blob re-used since the candidate query is skipped.
* Cross-check: a blob still named by any ``files.file_cas_id`` or
  ``images.image_cas_id`` row is never deleted, whatever its refcount says.
  A refcount bug must not be able to destroy live data; such rows are
  logged and left alone.
"""

from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import CasRef, File, Image
from .store import KIND_FILE, KIND_IMAGE, remove_blob

logger = logging.getLogger(__name__)

DEFAULT_QUIET_PERIOD_S = 60


@dataclass
class GcResult:
    swept: int
    # Zero-refcount rows still named by a live files/images row (refcount drift).
    skipped_referenced: int = 0
    # Candidates that were re-used (incref'd) before we got to them.
    skipped_reused: int = 0
    # True when ``limit`` cut the batch short; call again for the rest.
    more: bool = False
    referenced_ids: list[str] = field(default_factory=list)


def _still_referenced(session: Session, kind: str, sha: str) -> bool:
    if kind == KIND_FILE:
        q = select(File.id).where(File.file_cas_id == sha).limit(1)
    elif kind == KIND_IMAGE:
        q = select(Image.id).where(Image.image_cas_id == sha).limit(1)
    else:  # unknown kind: never delete what we can't vouch for
        return True
    return session.execute(q).first() is not None


def sweep(
    session: Session,
    quiet_period_s: int = DEFAULT_QUIET_PERIOD_S,
    *,
    limit: int | None = None,
    lock: contextlib.AbstractContextManager | None = None,
) -> GcResult:
    """Delete blobs whose refcount has been zero for ``quiet_period_s`` or longer.

    ``limit`` caps how many candidates one call handles (``GcResult.more``
    says whether any were left over). ``lock``, when given, is held while
    candidates are re-checked and deleted; pass ``_EXTRACT_LOCK`` when
    indexing may be running.
    """
    cutoff = int(time.time()) - quiet_period_s
    q = (
        select(CasRef.cas_id, CasRef.kind)
        .where(
            CasRef.refcount == 0,
            CasRef.last_decref_at.is_not(None),
            CasRef.last_decref_at <= cutoff,
        )
        .order_by(CasRef.last_decref_at, CasRef.cas_id)
    )
    if limit is not None:
        q = q.limit(limit + 1)
    candidates = session.execute(q).all()
    more = limit is not None and len(candidates) > limit
    if more:
        candidates = candidates[:limit]

    result = GcResult(swept=0, more=more)
    with lock if lock is not None else contextlib.nullcontext():
        for sha, kind in candidates:
            ref = session.get(CasRef, (sha, kind), populate_existing=True)
            if ref is None:
                continue
            if ref.refcount != 0 or ref.last_decref_at is None:
                result.skipped_reused += 1
                continue
            if _still_referenced(session, kind, sha):
                result.skipped_referenced += 1
                result.referenced_ids.append(f"{kind}:{sha}")
                continue
            if remove_blob(kind, sha):
                result.swept += 1
            session.delete(ref)
        session.flush()

    if result.swept:
        logger.info("cas gc swept %d blob(s)", result.swept)
    if result.skipped_referenced:
        logger.warning(
            "cas gc left %d zero-refcount blob(s) alone: still referenced by"
            " files/images rows (refcount drift), e.g. %s",
            result.skipped_referenced,
            ", ".join(result.referenced_ids[:3]),
        )
    return result
