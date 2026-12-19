"""Periodic CAS garbage collection.

Deleting or reindexing a file only decrefs its CAS blobs; ``cas.gc.sweep``
frees the ones that stay at refcount zero. Nothing called it, so every
deleted file's text and page/figure images stayed on disk for good. This
loop runs the sweep on a timer.

It waits ``STARTUP_DELAY_S`` after boot so startup recovery and the first
scan settle, then ticks every ``cas_gc_interval_s``. Each tick works in
batches of ``BATCH_SIZE`` and holds ``_EXTRACT_LOCK`` only per batch, so a
large backlog never stalls indexing for long.
"""

from __future__ import annotations

import asyncio
import logging

from ..cas import gc
from ..config import get_settings
from ..db.database import session_scope

logger = logging.getLogger(__name__)

STARTUP_DELAY_S = 300
BATCH_SIZE = 500
# Upper bound on batches per tick, so a pathological backlog can't turn one
# tick into an hours-long loop; the next tick picks up the rest.
MAX_BATCHES_PER_TICK = 1000


def tick_once() -> int:
    """Sweep every eligible blob, batch by batch. Returns the number removed.

    Pulled out of the loop so tests can drive it directly.
    """
    from .indexing.common import _EXTRACT_LOCK

    quiet = max(0, int(get_settings().cas_gc_quiet_period_s))
    total = 0
    for _ in range(MAX_BATCHES_PER_TICK):
        with session_scope() as s:
            res = gc.sweep(s, quiet_period_s=quiet, limit=BATCH_SIZE, lock=_EXTRACT_LOCK)
        total += res.swept
        if not res.more:
            break
    if total:
        logger.info("cas gc tick removed %d unreferenced blob(s)", total)
    return total


async def run_forever() -> None:
    """Drive the sweep until cancelled (lifespan shutdown)."""
    interval = max(60, int(get_settings().cas_gc_interval_s))
    logger.info(
        "cas gc started (first run in %ds, then every %ds)", STARTUP_DELAY_S, interval
    )
    try:
        await asyncio.sleep(STARTUP_DELAY_S)
        while True:
            try:
                await asyncio.to_thread(tick_once)
            except Exception:
                logger.exception("cas gc tick failed; retrying next interval")
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info("cas gc stopped")
        raise
