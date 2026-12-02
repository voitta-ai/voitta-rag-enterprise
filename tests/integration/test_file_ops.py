"""File management API: move, copy, bulk delete, lookup, listing, archive, upload.

Files are indexed through the real extract pipeline (fake embedders), so
move tests can check what matters: same file ids and chunks afterwards, no
re-extract, Qdrant payloads relocated, and search answering with the new path.
"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from voitta_rag_enterprise.db.database import session_scope
from voitta_rag_enterprise.db.models import Chunk, File, FolderDirMeta, Job

# --------------------------------------------------------------------------
# Fixtures + helpers
# --------------------------------------------------------------------------


@pytest.fixture
def root_env(env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from voitta_rag_enterprise.config import reset_settings_cache
    from voitta_rag_enterprise.services.file_ops import expected

    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("VOITTA_ROOT_PATH", str(root))
    monkeypatch.setenv("VOITTA_DEV_USER", "alice@example.com")
    reset_settings_cache()
    expected.clear()
    return root


@pytest.fixture
def client(root_env: Path):
    from voitta_rag_enterprise.main import create_app

    with TestClient(create_app()) as c:
        yield c


def _folder(c: TestClient, name: str) -> int:
    r = c.post("/api/folders", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _upload(c: TestClient, fid: int, rel: str, data: bytes, **params) -> dict:
    parent, _, name = rel.rpartition("/")
    q = {"rel_dir": parent} if parent else {}
    q.update(params)
    r = c.post(
        f"/api/folders/{fid}/upload",
        params=q,
        files={"file": (name, data, "application/octet-stream")},
    )
    assert r.status_code == 201, r.text
    return r.json()["files"][0]


def _run_queue() -> list[str]:
    """Drain the job queue inline (no workers run under the TestClient).

    Returns the kinds it ran, in order.
    """
    from voitta_rag_enterprise.services import job_queue
    from voitta_rag_enterprise.services.indexing import HANDLERS
    from voitta_rag_enterprise.services.worker import DEFAULT_HANDLERS

    handlers = {**DEFAULT_HANDLERS, **HANDLERS}
    ran: list[str] = []
    for _ in range(500):
        job = job_queue.claim_one()
        if job is None:
            return ran
        ran.append(job.kind)
        try:
            result = asyncio.run(handlers[job.kind](job.payload))
            job_queue.mark_done(job.id, result if isinstance(result, dict) else None)
        except Exception as e:  # pragma: no cover — surfaced by assertions
            job_queue.mark_error(job.id, repr(e))
            raise
    raise AssertionError("job queue did not drain")


def _indexed(c: TestClient, fid: int, files: dict[str, bytes]) -> dict[str, int]:
    """Upload ``files`` and index them. Returns rel_path -> file_id."""
    ids = {rel: _upload(c, fid, rel, data)["file_id"] for rel, data in files.items()}
    _run_queue()
    with session_scope() as s:
        for rel, file_id in ids.items():
            row = s.get(File, file_id)
            assert row.state == "indexed", (rel, row.state, row.error)
    return ids


def _row(file_id: int) -> File:
    with session_scope() as s:
        return s.get(File, file_id)


def _chunk_ids(file_id: int) -> list[int]:
    with session_scope() as s:
        return list(s.execute(select(Chunk.id).where(Chunk.file_id == file_id)).scalars())


def _points(file_id: int) -> list[dict]:
    from qdrant_client.http import models as qm

    from voitta_rag_enterprise.services import vector_store

    def _do():
        res, _ = vector_store.get_client().scroll(
            vector_store.chunks_collection(),
            scroll_filter=qm.Filter(
                must=[qm.FieldCondition(key="file_id", match=qm.MatchValue(value=file_id))]
            ),
            limit=1000,
            with_payload=True,
        )
        return [dict(p.payload) for p in res]

    return vector_store.run_on_qdrant(_do)


def _queued_kinds() -> list[str]:
    with session_scope() as s:
        return list(s.execute(select(Job.kind).where(Job.state == "queued")).scalars())


DOC = b"# Quarterly report\n\nRevenue grew in the northern region by twelve percent.\n"
NOTES = b"Meeting notes about the zebra migration project.\n"


# --------------------------------------------------------------------------
# Move / rename
# --------------------------------------------------------------------------


def test_rename_file_keeps_index_and_relocates_vectors(client: TestClient, root_env: Path) -> None:
    fid = _folder(client, "proj")
    ids = _indexed(client, fid, {"report.md": DOC})
    file_id = ids["report.md"]
    chunks_before = _chunk_ids(file_id)
    assert chunks_before

    r = client.post(
        f"/api/folders/{fid}/move",
        json={"sources": ["report.md"], "dest_dir": "", "new_name": "q3-report.md"},
    )
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert item["status"] == "moved"
    assert item["path"] == "q3-report.md"
    assert item["file_ids"] == [file_id]
    assert item["reindexed"] == []

    # Disk + row moved; same id, same chunks, no extract queued.
    assert not (root_env / "proj" / "report.md").exists()
    assert (root_env / "proj" / "q3-report.md").read_bytes() == DOC
    row = _row(file_id)
    assert row.rel_path == "q3-report.md"
    assert row.state == "indexed"
    assert _chunk_ids(file_id) == chunks_before
    assert "extract" not in _queued_kinds()
    assert "relocate_vectors" in _queued_kinds()

    ran = _run_queue()
    assert "extract" not in ran
    payloads = _points(file_id)
    assert payloads and all(p["file_path"] == "q3-report.md" for p in payloads)
    assert _row(file_id).state == "indexed"


def test_search_uses_sql_path_before_relocate_runs(client: TestClient) -> None:
    fid = _folder(client, "proj")
    file_id = _indexed(client, fid, {"report.md": DOC})["report.md"]
    client.post(
        f"/api/folders/{fid}/move",
        json={"sources": ["report.md"], "new_name": "renamed.md"},
    ).raise_for_status()
    # relocate_vectors has NOT run: Qdrant still says report.md.
    assert all(p["file_path"] == "report.md" for p in _points(file_id))

    r = client.post("/api/search", json={"query": "quarterly revenue", "modes": ["chunks"]})
    assert r.status_code == 200, r.text
    hits = [h for h in r.json()["chunks"] if h["payload"].get("file_id") == file_id]
    assert hits and all(h["payload"]["file_path"] == "renamed.md" for h in hits)


def test_move_directory_rewrites_all_rows_and_rekeys_descriptions(
    client: TestClient, root_env: Path
) -> None:
    fid = _folder(client, "proj")
    ids = _indexed(client, fid, {"a/x.md": DOC, "a/sub/y.md": NOTES, "other.md": NOTES})
    with session_scope() as s:
        s.add(FolderDirMeta(folder_id=fid, subpath="a/sub", description="zebra notes"))
    client.post(f"/api/folders/{fid}/mkdir", json={"path": "archive"}).raise_for_status()

    r = client.post(
        f"/api/folders/{fid}/move", json={"sources": ["a"], "dest_dir": "archive"}
    )
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert item["is_dir"] and item["path"] == "archive/a"
    assert sorted(item["file_ids"]) == sorted([ids["a/x.md"], ids["a/sub/y.md"]])

    assert _row(ids["a/x.md"]).rel_path == "archive/a/x.md"
    assert _row(ids["a/sub/y.md"]).rel_path == "archive/a/sub/y.md"
    assert _row(ids["other.md"]).rel_path == "other.md"
    assert (root_env / "proj" / "archive" / "a" / "sub" / "y.md").exists()
    with session_scope() as s:
        metas = {m.subpath: m.description for m in s.execute(select(FolderDirMeta)).scalars()}
    assert metas == {"archive/a/sub": "zebra notes"}

    _run_queue()
    assert {p["file_path"] for p in _points(ids["a/sub/y.md"])} == {"archive/a/sub/y.md"}


def test_move_across_folders(client: TestClient, root_env: Path) -> None:
    src = _folder(client, "src")
    dst = _folder(client, "dst")
    file_id = _indexed(client, src, {"doc.md": DOC})["doc.md"]
    r = client.post(
        f"/api/folders/{src}/move",
        json={"sources": ["doc.md"], "dest_folder_id": dst, "dest_dir": "in"},
    )
    assert r.status_code == 200, r.text
    row = _row(file_id)
    assert (row.folder_id, row.rel_path) == (dst, "in/doc.md")
    assert (root_env / "dst" / "in" / "doc.md").exists()
    _run_queue()
    assert {(p["folder_id"], p["file_path"]) for p in _points(file_id)} == {(dst, "in/doc.md")}

    # Folder-scoped search finds it in the destination only.
    def hits(folder_id: int) -> list[int]:
        r = client.post(
            "/api/search",
            json={"query": "quarterly revenue", "modes": ["chunks"], "folder_ids": [folder_id]},
        )
        return [h["payload"].get("file_id") for h in r.json()["chunks"]]

    assert file_id in hits(dst)
    assert file_id not in hits(src)


def test_extension_change_reindexes(client: TestClient) -> None:
    fid = _folder(client, "proj")
    file_id = _indexed(client, fid, {"notes.txt": NOTES})["notes.txt"]
    r = client.post(
        f"/api/folders/{fid}/move", json={"sources": ["notes.txt"], "new_name": "notes.md"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["items"][0]["reindexed"] == [file_id]
    assert "reindex_folder" in _run_queue()
    row = _row(file_id)
    assert (row.rel_path, row.state) == ("notes.md", "indexed")


def test_case_only_rename(client: TestClient, root_env: Path) -> None:
    fid = _folder(client, "proj")
    file_id = _indexed(client, fid, {"readme.md": DOC})["readme.md"]
    r = client.post(
        f"/api/folders/{fid}/move", json={"sources": ["readme.md"], "new_name": "README.md"}
    )
    assert r.status_code == 200, r.text
    assert _row(file_id).rel_path == "README.md"
    assert "README.md" in [p.name for p in (root_env / "proj").iterdir()]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"sources": ["missing.md"]}, 404),
        ({"sources": ["../escape.md"]}, 400),
        ({"sources": ["a.md"], "new_name": "../b.md"}, 400),
        ({"sources": ["a.md"], "new_name": ".hidden.md"}, 400),
        ({"sources": ["a.md"], "new_name": "a.zip"}, 400),  # ignored extension
        ({"sources": ["a.md"], "new_name": "b.md"}, 409),  # exists, on_conflict=fail
        ({"sources": ["d"], "dest_dir": "d/inner"}, 400),  # into itself
        ({"sources": ["a.md", "a.md"]}, 400),
        ({"sources": ["d", "d/c.md"], "dest_dir": "e"}, 400),  # nested sources
        ({"sources": ["a.md"], "dest_dir": "b.md"}, 409),  # destination is a file
    ],
)
def test_move_rejections(client: TestClient, body: dict, status: int) -> None:
    fid = _folder(client, "proj")
    for rel in ("a.md", "b.md", "d/c.md", "d/inner/k.md", "e/z.md"):
        _upload(client, fid, rel, b"x")
    r = client.post(f"/api/folders/{fid}/move", json={"dest_dir": "", **body})
    assert r.status_code == status, r.text


def test_move_conflict_skip_and_rename(client: TestClient, root_env: Path) -> None:
    fid = _folder(client, "proj")
    a = _upload(client, fid, "a.md", b"one")["file_id"]
    _upload(client, fid, "d/a.md", b"two")
    r = client.post(
        f"/api/folders/{fid}/move",
        json={"sources": ["a.md"], "dest_dir": "d", "on_conflict": "skip"},
    )
    assert r.json()["items"][0]["status"] == "skipped"
    assert _row(a).rel_path == "a.md"

    r = client.post(
        f"/api/folders/{fid}/move",
        json={"sources": ["a.md"], "dest_dir": "d", "on_conflict": "rename"},
    )
    item = r.json()["items"][0]
    assert (item["status"], item["path"]) == ("moved", "d/a (2).md")
    assert (root_env / "proj" / "d" / "a (2).md").read_bytes() == b"one"
    assert (root_env / "proj" / "d" / "a.md").read_bytes() == b"two"


def test_move_refused_while_file_is_being_indexed(client: TestClient) -> None:
    fid = _folder(client, "proj")
    file_id = _upload(client, fid, "a.md", b"x")["file_id"]
    with session_scope() as s:
        s.execute(
            text("UPDATE jobs SET state='running' WHERE kind='extract' AND payload=:p"),
            {"p": json.dumps({"file_id": file_id})},
        )
    r = client.post(f"/api/folders/{fid}/move", json={"sources": ["a.md"], "new_name": "b.md"})
    assert r.status_code == 409, r.text
    assert _row(file_id).rel_path == "a.md"


def test_move_with_queued_extract_indexes_at_new_path(client: TestClient) -> None:
    """A queued (not running) extract resolves the path when it runs."""
    fid = _folder(client, "proj")
    file_id = _upload(client, fid, "a.md", DOC)["file_id"]
    assert "extract" in _queued_kinds()
    client.post(
        f"/api/folders/{fid}/move", json={"sources": ["a.md"], "new_name": "b.md"}
    ).raise_for_status()
    _run_queue()
    row = _row(file_id)
    assert (row.rel_path, row.state) == ("b.md", "indexed")
    assert {p["file_path"] for p in _points(file_id)} == {"b.md"}


def test_stale_old_path_delete_does_not_hit_moved_file(client: TestClient) -> None:
    """The watcher's delete for the OLD path (after the move committed) is a no-op."""
    from voitta_rag_enterprise.services.file_ops.registry import mark_deleted_if_at

    fid = _folder(client, "proj")
    file_id = _indexed(client, fid, {"a.md": DOC})["a.md"]
    client.post(
        f"/api/folders/{fid}/move", json={"sources": ["a.md"], "new_name": "b.md"}
    ).raise_for_status()
    with session_scope() as s:
        assert mark_deleted_if_at(s, folder_id=fid, rel="a.md") is None
    assert _row(file_id).state == "indexed"


def test_extract_retries_at_new_path_when_moved_after_resolution(client: TestClient) -> None:
    """Extract resolved the old path, then the move committed: it must not
    mark the file deleted, but retry at the row's new path."""
    from voitta_rag_enterprise.services.indexing import extract as extract_mod

    fid = _folder(client, "proj")
    file_id = _upload(client, fid, "a.md", DOC)["file_id"]
    real = extract_mod._resolve_path_and_rel
    calls = {"n": 0}

    def racing(fid_: int):
        calls["n"] += 1
        resolved = real(fid_)
        if calls["n"] == 1:
            # The move lands between resolution and the existence check.
            client.post(
                f"/api/folders/{fid}/move", json={"sources": ["a.md"], "new_name": "b.md"}
            ).raise_for_status()
        return resolved

    extract_mod._resolve_path_and_rel = racing
    try:
        extract_mod._run_extract_sync(file_id)
    finally:
        extract_mod._resolve_path_and_rel = real
    row = _row(file_id)
    assert row.state != "deleted"
    assert row.rel_path == "b.md"
    assert calls["n"] == 2


def test_watcher_skips_echo_of_our_move(client: TestClient, root_env: Path) -> None:
    from voitta_rag_enterprise.services.file_ops import expected

    fid = _folder(client, "proj")
    _indexed(client, fid, {"a.md": DOC})
    client.post(
        f"/api/folders/{fid}/move", json={"sources": ["a.md"], "new_name": "b.md"}
    ).raise_for_status()
    st = (root_env / "proj" / "b.md").stat()
    assert expected.is_expected(fid, "b.md", st)
    # A real edit afterwards is not skipped.
    (root_env / "proj" / "b.md").write_bytes(DOC + b"more\n")
    assert not expected.is_expected(fid, "b.md", (root_env / "proj" / "b.md").stat())


def test_write_routes_refuse_synced_folder(client: TestClient) -> None:
    from voitta_rag_enterprise.db.models import FolderSyncSource

    fid = _folder(client, "synced")
    _upload(client, fid, "a.md", b"x")
    with session_scope() as s:
        s.add(FolderSyncSource(folder_id=fid, source_type="github"))
    for path, body in [
        ("move", {"sources": ["a.md"], "new_name": "b.md"}),
        ("delete", {"paths": ["a.md"]}),
    ]:
        r = client.post(f"/api/folders/{fid}/{path}", json=body)
        assert r.status_code == 409, (path, r.text)
    # Copy FROM a synced folder into a regular one is allowed.
    dst = _folder(client, "mine")
    r = client.post(
        f"/api/folders/{fid}/copy", json={"sources": ["a.md"], "dest_folder_id": dst}
    )
    assert r.status_code == 200, r.text


# --------------------------------------------------------------------------
# Access control
# --------------------------------------------------------------------------


def test_other_users_folder_is_404_and_read_only_is_403(
    root_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voitta_rag_enterprise.config import reset_settings_cache
    from voitta_rag_enterprise.main import create_app

    with TestClient(create_app()) as c:
        private = _folder(c, "alice-private")
        shared = _folder(c, "alice-shared")
        _upload(c, private, "a.md", b"x")
        _upload(c, shared, "a.md", b"x")
        c.post(
            f"/api/folders/{shared}/sharing/email", json={"email": "bob@example.com"}
        ).raise_for_status()

    monkeypatch.setenv("VOITTA_DEV_USER", "bob@example.com")
    reset_settings_cache()
    with TestClient(create_app()) as c:
        r = c.post(f"/api/folders/{private}/move", json={"sources": ["a.md"], "new_name": "b.md"})
        assert r.status_code == 404
        assert c.get(f"/api/folders/{private}/files/lookup", params={"path": "a.md"}).status_code == 404
        assert c.get(f"/api/folders/{private}/archive").status_code == 404
        # Visible but not writable.
        r = c.post(f"/api/folders/{shared}/move", json={"sources": ["a.md"], "new_name": "b.md"})
        assert r.status_code == 403
        r = c.post(f"/api/folders/{shared}/delete", json={"paths": ["a.md"]})
        assert r.status_code == 403
        assert c.get(f"/api/folders/{shared}/files/lookup", params={"path": "a.md"}).status_code == 200
        # Bob may copy out of a folder he can see into his own.
        mine = _folder(c, "bob")
        r = c.post(f"/api/folders/{shared}/copy", json={"sources": ["a.md"], "dest_folder_id": mine})
        assert r.status_code == 200, r.text
        # …but not into Alice's.
        r = c.post(f"/api/folders/{mine}/copy", json={"sources": ["a.md"], "dest_folder_id": private})
        assert r.status_code == 404


def test_cross_folder_delete_event_hidden_from_viewers_of_destination() -> None:
    from voitta_rag_enterprise.services.events import moved_delete_visible

    ev = {"type": "file.deleted", "file_id": 1, "folder_id": 10, "moved_to_folder_id": 20}
    assert moved_delete_visible(ev, {10}) is True  # sees only the source
    assert moved_delete_visible(ev, {10, 20}) is False  # sees both: keep the file
    assert moved_delete_visible(ev, None) is False  # admin / single-user
    assert moved_delete_visible({"type": "file.deleted", "folder_id": 10}, {10, 20}) is True


# --------------------------------------------------------------------------
# Copy
# --------------------------------------------------------------------------


def test_copy_file_and_directory(client: TestClient, root_env: Path) -> None:
    fid = _folder(client, "proj")
    ids = _indexed(client, fid, {"a.md": DOC, "d/x.md": NOTES, "d/y/z.md": NOTES})

    r = client.post(f"/api/folders/{fid}/copy", json={"sources": ["a.md"], "dest_dir": ""})
    item = r.json()["items"][0]
    assert (item["status"], item["path"]) == ("copied", "a (2).md")
    assert item["file_ids"] and item["file_ids"][0] != ids["a.md"]
    assert (root_env / "proj" / "a (2).md").read_bytes() == DOC

    r = client.post(
        f"/api/folders/{fid}/copy", json={"sources": ["d"], "dest_dir": "", "new_name": "d-copy"}
    )
    item = r.json()["items"][0]
    assert item["is_dir"] and item["path"] == "d-copy" and len(item["file_ids"]) == 2
    _run_queue()
    for new_id in item["file_ids"]:
        assert _row(new_id).state == "indexed"
    # Originals untouched.
    assert _row(ids["d/x.md"]).rel_path == "d/x.md"


def test_copy_conflict_fail(client: TestClient) -> None:
    fid = _folder(client, "proj")
    _upload(client, fid, "a.md", b"x")
    r = client.post(
        f"/api/folders/{fid}/copy",
        json={"sources": ["a.md"], "dest_dir": "", "on_conflict": "fail"},
    )
    assert r.status_code == 409


# --------------------------------------------------------------------------
# Bulk delete
# --------------------------------------------------------------------------


def test_bulk_delete_files_and_dirs(client: TestClient, root_env: Path) -> None:
    fid = _folder(client, "proj")
    ids = _indexed(client, fid, {"a.md": DOC, "d/x.md": NOTES, "keep.md": NOTES})
    r = client.post(f"/api/folders/{fid}/delete", json={"paths": ["a.md", "d", "nope.md"]})
    assert r.status_code == 200, r.text
    by_path = {i["path"]: i for i in r.json()["items"]}
    assert by_path["a.md"]["status"] == "deleted"
    assert by_path["d"]["file_ids"] == [ids["d/x.md"]]
    assert by_path["nope.md"]["status"] == "not_found"
    assert not (root_env / "proj" / "a.md").exists()
    assert not (root_env / "proj" / "d").exists()
    _run_queue()
    assert _row(ids["a.md"]) is None
    assert _row(ids["keep.md"]).state == "indexed"
    assert _points(ids["a.md"]) == []


def test_subdir_delete_escapes_like_wildcards(client: TestClient, root_env: Path) -> None:
    """Regression: deleting ``a_b`` used to also wipe the index of ``aXb/…``."""
    fid = _folder(client, "proj")
    ids = _indexed(client, fid, {"a_b/one.md": DOC, "aXb/two.md": NOTES})
    r = client.delete(f"/api/folders/{fid}/dirs", params={"rel": "a_b"})
    assert r.status_code == 204, r.text
    _run_queue()
    assert _row(ids["a_b/one.md"]) is None
    assert _row(ids["aXb/two.md"]).state == "indexed"
    assert (root_env / "proj" / "aXb" / "two.md").exists()


# --------------------------------------------------------------------------
# Lookup + listing
# --------------------------------------------------------------------------


def test_lookup_by_path_including_nfd(client: TestClient) -> None:
    import unicodedata

    fid = _folder(client, "proj")
    nfd = unicodedata.normalize("NFD", "café.md")
    file_id = _upload(client, fid, nfd, b"x")["file_id"]
    for spelling in ("café.md", nfd, "/café.md"):
        r = client.get(f"/api/folders/{fid}/files/lookup", params={"path": spelling})
        assert r.status_code == 200, (spelling, r.text)
        assert r.json()["id"] == file_id
    assert client.get(f"/api/folders/{fid}/files/lookup", params={"path": "no.md"}).status_code == 404


def test_listing_filters_and_pagination(client: TestClient) -> None:
    fid = _folder(client, "proj")
    for rel in ("a.md", "d/b.md", "d/c.md", "d/e/f.md", "z.md"):
        _upload(client, fid, rel, b"x")

    r = client.get(f"/api/folders/{fid}/files")
    assert [f["rel_path"] for f in r.json()] == ["a.md", "d/b.md", "d/c.md", "d/e/f.md", "z.md"]
    assert r.headers["X-Total-Count"] == "5"

    r = client.get(f"/api/folders/{fid}/files", params={"dir": "d"})
    assert [f["rel_path"] for f in r.json()] == ["d/b.md", "d/c.md", "d/e/f.md"]
    r = client.get(f"/api/folders/{fid}/files", params={"dir": "d", "recursive": "false"})
    assert [f["rel_path"] for f in r.json()] == ["d/b.md", "d/c.md"]
    r = client.get(f"/api/folders/{fid}/files", params={"dir": "", "recursive": "false"})
    assert [f["rel_path"] for f in r.json()] == ["a.md", "z.md"]

    r = client.get(f"/api/folders/{fid}/files", params={"limit": 2})
    page1 = [f["rel_path"] for f in r.json()]
    assert page1 == ["a.md", "d/b.md"] and r.headers["X-Total-Count"] == "5"
    r = client.get(f"/api/folders/{fid}/files", params={"limit": 2, "after": page1[-1]})
    assert [f["rel_path"] for f in r.json()] == ["d/c.md", "d/e/f.md"]

    r = client.get(f"/api/folders/{fid}/files", params={"state": "indexed"})
    assert r.json() == [] and r.headers["X-Total-Count"] == "0"
    assert client.get(f"/api/folders/{fid}/files", params={"state": "bogus"}).status_code == 400
    assert client.get(f"/api/folders/{fid}/files", params={"limit": 0}).status_code == 400


# --------------------------------------------------------------------------
# Archive
# --------------------------------------------------------------------------


def test_archive_streams_directory(client: TestClient) -> None:
    fid = _folder(client, "proj")
    for rel, data in {"a.md": b"A", "d/b.md": b"B", "d/e/c.md": b"C"}.items():
        _upload(client, fid, rel, data)
    r = client.get(f"/api/folders/{fid}/archive", params={"dir": "d"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    assert "d.zip" in r.headers["content-disposition"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(zf.namelist()) == ["d/b.md", "d/e/c.md"]
    assert zf.read("d/e/c.md") == b"C"

    r = client.get(f"/api/folders/{fid}/archive")
    assert sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == [
        "proj/a.md", "proj/d/b.md", "proj/d/e/c.md",
    ]
    assert client.get(f"/api/folders/{fid}/archive", params={"dir": "nope"}).status_code == 404


def test_archive_size_cap(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from voitta_rag_enterprise.config import get_settings

    fid = _folder(client, "proj")
    _upload(client, fid, "big.md", b"x" * 100)
    monkeypatch.setattr(get_settings(), "archive_max_bytes", 50)
    assert client.get(f"/api/folders/{fid}/archive").status_code == 413


# --------------------------------------------------------------------------
# Upload
# --------------------------------------------------------------------------


def test_upload_returns_ids_and_honours_conflict_policy(client: TestClient, root_env: Path) -> None:
    fid = _folder(client, "proj")
    first = _upload(client, fid, "a.md", b"one")
    assert first["outcome"] == "created" and first["file_id"] and first["state"] == "pending"

    assert _upload(client, fid, "a.md", b"two")["outcome"] == "replaced"
    assert (root_env / "proj" / "a.md").read_bytes() == b"two"

    skipped = _upload(client, fid, "a.md", b"three", on_conflict="skip")
    assert skipped["outcome"] == "skipped" and skipped["file_id"] is None
    assert (root_env / "proj" / "a.md").read_bytes() == b"two"

    renamed = _upload(client, fid, "a.md", b"four", on_conflict="rename")
    assert (renamed["outcome"], renamed["rel_path"]) == ("renamed", "a (2).md")
    assert (root_env / "proj" / "a (2).md").read_bytes() == b"four"

    r = client.post(
        f"/api/folders/{fid}/upload",
        params={"on_conflict": "fail"},
        files={"file": ("a.md", b"five", "text/plain")},
    )
    assert r.status_code == 409
    assert (root_env / "proj" / "a.md").read_bytes() == b"two"
    # No temp files left behind.
    assert not [p for p in (root_env / "proj").iterdir() if p.name.startswith(".")]
    assert client.post(
        f"/api/folders/{fid}/upload",
        params={"on_conflict": "bogus"},
        files={"file": ("x.md", b"x", "text/plain")},
    ).status_code == 400


# --------------------------------------------------------------------------
# Events, cross-filesystem fallback, locks
# --------------------------------------------------------------------------


def _capture_events(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    from voitta_rag_enterprise.services import events

    seen: list[dict] = []
    real = events.publish

    def spy(topic, event):
        seen.append(event)
        return real(topic, event)

    monkeypatch.setattr(events, "publish", spy)
    return seen


def test_directory_move_emits_one_files_moved_event(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fid = _folder(client, "proj")
    ids = {_upload(client, fid, f"d/f{i}.md", b"x")["file_id"] for i in range(5)}
    seen = _capture_events(monkeypatch)
    client.post(
        f"/api/folders/{fid}/move", json={"sources": ["d"], "new_name": "e"}
    ).raise_for_status()
    moved = [e for e in seen if e.get("type") == "files.moved"]
    assert len(moved) == 1 and moved[0]["folder_id"] == fid
    assert {m["file_id"] for m in moved[0]["moves"]} == ids
    assert all(m["rel_path"].startswith("e/") for m in moved[0]["moves"])
    # No per-file upserts for a same-folder move.
    assert not [e for e in seen if e.get("type") == "file.upserted"]


def test_cross_folder_move_emits_upsert_and_tagged_delete(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = _folder(client, "src"), _folder(client, "dst")
    file_id = _upload(client, src, "a.md", b"x")["file_id"]
    seen = _capture_events(monkeypatch)
    client.post(
        f"/api/folders/{src}/move", json={"sources": ["a.md"], "dest_folder_id": dst}
    ).raise_for_status()
    ups = [e for e in seen if e.get("type") == "file.upserted"]
    dels = [e for e in seen if e.get("type") == "file.deleted"]
    assert ups[-1]["file"]["id"] == file_id and ups[-1]["file"]["folder_id"] == dst
    assert dels == [
        {"type": "file.deleted", "file_id": file_id, "folder_id": src, "moved_to_folder_id": dst}
    ]


def test_cross_filesystem_move_falls_back_to_copy(
    client: TestClient, root_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from voitta_rag_enterprise.services.file_ops import move as move_mod

    src, dst = _folder(client, "src"), _folder(client, "dst")
    old = _indexed(client, src, {"d/a.md": DOC, "d/b.md": NOTES})

    def exdev(_item):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(move_mod, "_rename", exdev)
    r = client.post(
        f"/api/folders/{src}/move",
        json={"sources": ["d"], "dest_folder_id": dst, "dest_dir": ""},
    )
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert item["via_copy"] is True and item["status"] == "moved"
    assert len(item["file_ids"]) == 2 and not set(item["file_ids"]) & set(old.values())
    assert sorted(item["reindexed"]) == sorted(item["file_ids"])
    assert (root_env / "dst" / "d" / "a.md").read_bytes() == DOC
    assert not (root_env / "src" / "d").exists()
    _run_queue()
    for fid_ in item["file_ids"]:
        assert _row(fid_).state == "indexed"
    for fid_ in old.values():
        assert _row(fid_) is None  # originals deleted and wiped


def test_folder_rename_waits_for_running_file_operation(client: TestClient) -> None:
    from voitta_rag_enterprise.services.file_ops import locks

    fid = _folder(client, "proj")
    with locks.folder_locks(fid):
        orig = locks.WAIT_S
        locks.WAIT_S = 0.05
        try:
            for method, url, body in [
                ("patch", f"/api/folders/{fid}/rename", {"name": "other"}),
                ("post", f"/api/folders/{fid}/reindex", {}),
                ("post", f"/api/folders/{fid}/move", {"sources": ["x"], "new_name": "y"}),
            ]:
                r = getattr(client, method)(url, json=body)
                assert r.status_code == 409, (url, r.status_code, r.text)
        finally:
            locks.WAIT_S = orig
