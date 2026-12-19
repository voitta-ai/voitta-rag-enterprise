"""Tests for the CAS GC sweeper."""

from __future__ import annotations

import time

from voitta_rag_enterprise.cas import gc, store
from voitta_rag_enterprise.db.database import init_db, session_scope
from voitta_rag_enterprise.db.models import CasRef


def test_sweep_skips_nonzero_refcount(env: None) -> None:
    init_db()
    sha = store.write_image_blob(b"x" * 10)
    with session_scope() as s:
        store.incref(s, store.KIND_IMAGE, sha)
    with session_scope() as s:
        result = gc.sweep(s, quiet_period_s=0)
    assert result.swept == 0
    assert store.image_path(sha).exists()


def test_sweep_skips_within_quiet_period(env: None) -> None:
    init_db()
    sha = store.write_image_blob(b"y" * 10)
    with session_scope() as s:
        store.incref(s, store.KIND_IMAGE, sha)
        store.decref(s, store.KIND_IMAGE, sha)
    with session_scope() as s:
        result = gc.sweep(s, quiet_period_s=60)
    assert result.swept == 0
    assert store.image_path(sha).exists()
    with session_scope() as s:
        assert s.query(CasRef).count() == 1


def test_sweep_removes_expired_image(env: None) -> None:
    init_db()
    sha = store.write_image_blob(b"z" * 10)
    with session_scope() as s:
        store.incref(s, store.KIND_IMAGE, sha)
        store.decref(s, store.KIND_IMAGE, sha)
    # Backdate last_decref_at past the quiet window.
    with session_scope() as s:
        ref = s.query(CasRef).one()
        ref.last_decref_at = int(time.time()) - 120

    with session_scope() as s:
        result = gc.sweep(s, quiet_period_s=60)
    assert result.swept == 1
    assert not store.image_path(sha).exists()
    with session_scope() as s:
        assert s.query(CasRef).count() == 0


def test_sweep_removes_expired_file_dir(env: None) -> None:
    init_db()
    sha = "f" * 64
    store.write_file_blob(sha, "text.md", "content")
    with session_scope() as s:
        store.incref(s, store.KIND_FILE, sha)
        store.decref(s, store.KIND_FILE, sha)
    with session_scope() as s:
        s.query(CasRef).one().last_decref_at = int(time.time()) - 120
    with session_scope() as s:
        result = gc.sweep(s, quiet_period_s=60)
    assert result.swept == 1
    assert not store.file_dir(sha).exists()


def test_sweep_skips_zero_refcount_with_no_timestamp(env: None) -> None:
    """A row at refcount=0 with last_decref_at=NULL is a fresh one — never decref'd."""
    init_db()
    with session_scope() as s:
        s.add(CasRef(cas_id="orphan", kind=store.KIND_IMAGE, refcount=0))
    with session_scope() as s:
        result = gc.sweep(s, quiet_period_s=0)
    assert result.swept == 0


# --- batching, re-use and the referenced-row guard ---------------------------

import threading  # noqa: E402

import pytest  # noqa: E402

from voitta_rag_enterprise.db.models import File, Folder, Image  # noqa: E402


def _expired_image(data: bytes) -> str:
    """Write an image blob and leave it at refcount 0, zeroed two hours ago."""
    sha = store.write_image_blob(data)
    with session_scope() as s:
        store.incref(s, store.KIND_IMAGE, sha)
        store.decref(s, store.KIND_IMAGE, sha)
    with session_scope() as s:
        s.get(CasRef, (sha, store.KIND_IMAGE)).last_decref_at = int(time.time()) - 7200
    return sha


def test_sweep_never_deletes_a_blob_a_live_row_still_names(env: None, tmp_path) -> None:
    """Refcount drift must not destroy live data: an images row still points at it."""
    init_db()
    sha = _expired_image(b"still-used")
    with session_scope() as s:
        folder = Folder(path=str(tmp_path), display_name="f")
        s.add(folder)
        s.flush()
        f = File(folder_id=folder.id, rel_path="a.pdf", state="indexed")
        s.add(f)
        s.flush()
        s.add(Image(file_id=f.id, image_index=0, image_cas_id=sha))
    with session_scope() as s:
        res = gc.sweep(s, quiet_period_s=60)
    assert res.swept == 0
    assert res.skipped_referenced == 1
    assert store.image_path(sha).exists()
    with session_scope() as s:  # left in place, so drift stays visible
        assert s.get(CasRef, (sha, store.KIND_IMAGE)) is not None


def test_sweep_never_deletes_a_file_blob_a_files_row_still_names(env: None, tmp_path) -> None:
    init_db()
    sha = "f" * 64
    store.write_file_blob(sha, "content.md", b"# body")
    with session_scope() as s:
        store.incref(s, store.KIND_FILE, sha)
        store.decref(s, store.KIND_FILE, sha)
        folder = Folder(path=str(tmp_path), display_name="f")
        s.add(folder)
        s.flush()
        s.add(File(folder_id=folder.id, rel_path="a.pdf", file_cas_id=sha, state="indexed"))
    with session_scope() as s:
        s.get(CasRef, (sha, store.KIND_FILE)).last_decref_at = int(time.time()) - 7200
    with session_scope() as s:
        res = gc.sweep(s, quiet_period_s=60)
    assert res.swept == 0 and res.skipped_referenced == 1
    assert store.file_dir(sha).exists()


def test_sweep_deletes_the_ref_row_with_the_blob(env: None) -> None:
    """Swept rows are removed, so the next sweep doesn't revisit them."""
    init_db()
    sha = _expired_image(b"gone")
    with session_scope() as s:
        assert gc.sweep(s, quiet_period_s=60).swept == 1
    with session_scope() as s:
        assert s.get(CasRef, (sha, store.KIND_IMAGE)) is None
        assert gc.sweep(s, quiet_period_s=60).swept == 0


def test_sweep_limit_reports_more(env: None) -> None:
    init_db()
    shas = [_expired_image(f"img-{i}".encode()) for i in range(5)]
    with session_scope() as s:
        res = gc.sweep(s, quiet_period_s=60, limit=3)
    assert res.swept == 3 and res.more
    with session_scope() as s:
        res = gc.sweep(s, quiet_period_s=60, limit=3)
    assert res.swept == 2 and not res.more
    assert not any(store.image_path(x).exists() for x in shas)


def test_sweep_skips_a_blob_reused_after_candidate_selection(env: None) -> None:
    """The extract pipeline increfs under the lock; the sweep re-checks under it."""
    init_db()
    sha = _expired_image(b"reused")
    lock = threading.Lock()

    class _ReuseThenLock:
        """Simulates an extract that re-uses the blob just before the sweep locks."""

        def __enter__(self):
            with session_scope() as s:
                store.incref(s, store.KIND_IMAGE, sha)
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    with session_scope() as s:
        res = gc.sweep(s, quiet_period_s=60, lock=_ReuseThenLock())
    assert res.swept == 0 and res.skipped_reused == 1
    assert store.image_path(sha).exists()


def test_tick_once_drains_the_backlog_in_batches(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from voitta_rag_enterprise.config import reset_settings_cache
    from voitta_rag_enterprise.services import cas_gc

    monkeypatch.setenv("VOITTA_CAS_GC_QUIET_PERIOD_S", "60")
    reset_settings_cache()
    monkeypatch.setattr(cas_gc, "BATCH_SIZE", 2)
    init_db()
    shas = [_expired_image(f"t-{i}".encode()) for i in range(5)]
    assert cas_gc.tick_once() == 5
    assert not any(store.image_path(x).exists() for x in shas)
    assert cas_gc.tick_once() == 0


def test_tick_once_respects_the_quiet_period(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from voitta_rag_enterprise.config import reset_settings_cache
    from voitta_rag_enterprise.services import cas_gc

    monkeypatch.setenv("VOITTA_CAS_GC_QUIET_PERIOD_S", "86400")  # 1 day; blob zeroed 2h ago
    reset_settings_cache()
    init_db()
    sha = _expired_image(b"young")
    assert cas_gc.tick_once() == 0
    assert store.image_path(sha).exists()
