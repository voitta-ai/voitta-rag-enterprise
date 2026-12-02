"""MCP index-status tools and per-key file tools, through the real /mcp route.

Requests go over HTTP to the unified app with real bearer keys, so the
whole path is exercised: BearerAuthMiddleware → key id → FastMCP's per-tool
auth check → tool → services. The JSON-RPC is spoken directly (stateless
streamable HTTP needs no initialize handshake).
"""

from __future__ import annotations

import base64
import itertools
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ..conftest import auth_as
from .test_file_ops import _run_queue

FILE_TOOLS = {
    "list_writable_folders", "upload_file", "create_directory",
    "move_items", "copy_items", "delete_items",
}
STATUS_TOOLS = {
    "get_index_status", "get_file_status", "list_index_problems",
    "list_recent_jobs", "wait_for_indexing",
}
_ids = itertools.count(1)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


class Mcp:
    """Minimal MCP JSON-RPC client over the TestClient."""

    def __init__(self, client: TestClient, bearer: str, extra: dict | None = None) -> None:
        self.c = client
        self.headers = {
            "Authorization": f"Bearer {bearer}",
            "Accept": "application/json, text/event-stream",
            **(extra or {}),
        }

    def rpc(self, method: str, params: dict | None = None) -> dict:
        r = self.c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": next(_ids), "method": method, "params": params or {}},
            headers=self.headers,
        )
        assert r.status_code == 200, r.text
        body = r.text
        if "text/event-stream" in r.headers.get("content-type", ""):
            data = [ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")]
            body = data[-1]
        return json.loads(body)

    def tools(self) -> set[str]:
        return {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}

    def call_raw(self, name: str, args: dict | None = None) -> dict:
        return self.rpc("tools/call", {"name": name, "arguments": args or {}})

    def call(self, name: str, args: dict | None = None):
        """Call a tool; return its structured result, or raise with the error text."""
        msg = self.call_raw(name, args)
        if "error" in msg:
            raise ToolErr(msg["error"].get("message", str(msg["error"])))
        res = msg["result"]
        if res.get("isError"):
            raise ToolErr(" ".join(c.get("text", "") for c in res.get("content", [])))
        sc = res.get("structuredContent")
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        if sc is not None:
            return sc
        return json.loads(res["content"][0]["text"])


class ToolErr(Exception):
    pass


@pytest.fixture
def app(env: None):
    from voitta_rag_enterprise.main import create_app

    return create_app()


def _key(app, client: TestClient, email: str = "alice@x", name: str = "k") -> tuple[str, int]:
    auth_as(app, email)
    r = client.post("/api/auth/keys", json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["id"]


def _folder(client: TestClient, name: str) -> int:
    r = client.post("/api/folders", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _upload(client: TestClient, fid: int, rel: str, data: bytes) -> int:
    parent, _, name = rel.rpartition("/")
    r = client.post(
        f"/api/folders/{fid}/upload",
        params={"rel_dir": parent} if parent else {},
        files={"file": (name, data, "text/plain")},
    )
    assert r.status_code == 201, r.text
    return r.json()["files"][0]["file_id"]


def _enable(client: TestClient, key_id: int, folder_ids: list[int], enabled: bool = True):
    r = client.patch(
        f"/api/auth/keys/{key_id}/file-access",
        json={"enabled": enabled, "folder_ids": folder_ids},
    )
    assert r.status_code == 200, r.text
    return r.json()


DOC = b"# Turbines\n\nWind turbine maintenance schedule for the northern site.\n"


# --------------------------------------------------------------------------
# Status tools — every key
# --------------------------------------------------------------------------


def test_status_tools_listed_for_every_key(app) -> None:
    with TestClient(app) as c:
        token, _ = _key(app, c)
        assert Mcp(c, token).tools() >= STATUS_TOOLS


def test_index_status_counts_and_file_status(app) -> None:
    with TestClient(app) as c:
        token, _ = _key(app, c)
        fid = _folder(c, "proj")
        a = _upload(c, fid, "a.md", DOC)
        b = _upload(c, fid, "d/b.md", DOC)
        m = Mcp(c, token)

        # Queued: both pending, with a queue position.
        rows = m.call("get_file_status", {"file_ids": [a, b]})
        assert [r["state"] for r in rows] == ["pending", "pending"]
        assert rows[0]["job"]["state"] == "queued"
        # Counts every queued job that runs first (the upload's card
        # rebuild included), so: b is exactly one further back than…
        # at least a, and both numbers are real positions.
        assert rows[0]["job"]["queued_ahead"] >= 0
        assert rows[1]["job"]["queued_ahead"] > rows[0]["job"]["queued_ahead"]
        from voitta_rag_enterprise.db.database import session_scope
        from voitta_rag_enterprise.db.models import Job

        with session_scope() as s:
            queued = s.query(Job).filter(Job.state == "queued").count()
        assert rows[1]["job"]["queued_ahead"] < queued
        assert not rows[0]["done"]
        overview = m.call("get_index_status")
        row = next(f for f in overview["folders"] if f["folder_id"] == fid)
        assert row["files"]["total"] == 2 and row["files"]["pending"] == 2

        _run_queue()
        rows = m.call("get_file_status", {"folder_id": fid, "paths": ["a.md", "d/b.md", "nope.md"]})
        assert [r["state"] for r in rows[:2]] == ["indexed", "indexed"]
        assert rows[0]["done"] and rows[0]["job"] is None
        assert rows[2]["status"] == "not_found"
        detail = m.call("get_index_status", {"folder_id": fid})
        assert detail["summary"]["files"]["indexed"] == 2
        assert detail["chunks_total"] >= 2


def test_wait_for_indexing_returns_done_and_times_out(app) -> None:
    with TestClient(app) as c:
        token, _ = _key(app, c)
        fid = _folder(c, "proj")
        a = _upload(c, fid, "a.md", DOC)
        m = Mcp(c, token)
        # Nothing runs the queue: times out promptly with done=false.
        res = m.call("wait_for_indexing", {"file_ids": [a], "timeout_s": 1})
        assert res["done"] is False and res["files"][0]["state"] == "pending"
        _run_queue()
        res = m.call("wait_for_indexing", {"file_ids": [a], "timeout_s": 5})
        assert res["done"] is True and res["files"][0]["state"] == "indexed"


def test_problems_and_jobs(app) -> None:
    from voitta_rag_enterprise.db.database import session_scope
    from voitta_rag_enterprise.db.models import File

    with TestClient(app) as c:
        token, _ = _key(app, c)
        fid = _folder(c, "proj")
        bad = _upload(c, fid, "sub/bad.md", DOC)
        _upload(c, fid, "ok.md", DOC)
        _run_queue()
        with session_scope() as s:
            f = s.get(File, bad)
            f.state, f.error = "error", "parser crashed"
        m = Mcp(c, token)
        probs = m.call("list_index_problems", {"folder_id": fid})
        assert [(p["rel_path"], p["error"]) for p in probs] == [("sub/bad.md", "parser crashed")]
        assert m.call("list_index_problems", {"folder_id": fid, "dir": "other"}) == []
        jobs = m.call("list_recent_jobs", {"folder_id": fid})
        assert {j["kind"] for j in jobs} >= {"extract"}
        assert all(j["folder_id"] == fid for j in jobs)


def test_status_never_shows_other_users_folders(app) -> None:
    with TestClient(app) as c:
        auth_as(app, "bob@x")
        bob_folder = _folder(c, "bob-private")
        bob_file = _upload(c, bob_folder, "secret.md", DOC)
        token, _ = _key(app, c, "alice@x")
        m = Mcp(c, token)
        ids = [f["folder_id"] for f in m.call("get_index_status")["folders"]]
        assert bob_folder not in ids
        assert m.call("get_file_status", {"file_ids": [bob_file]})[0]["status"] == "not_found"
        with pytest.raises(ToolErr, match="not found"):
            m.call("get_index_status", {"folder_id": bob_folder})
        with pytest.raises(ToolErr, match="not found"):
            m.call("list_index_problems", {"folder_id": bob_folder})
        with pytest.raises(ToolErr, match="not found"):
            m.call("list_recent_jobs", {"folder_id": bob_folder})


# --------------------------------------------------------------------------
# File tools — hidden unless switched on for the key
# --------------------------------------------------------------------------


def test_file_tools_hidden_until_enabled_and_hidden_again(app) -> None:
    with TestClient(app) as c:
        token, key_id = _key(app, c)
        fid = _folder(c, "proj")
        m = Mcp(c, token)
        assert not (FILE_TOOLS & m.tools())

        _enable(c, key_id, [fid])
        assert m.tools() >= FILE_TOOLS

        _enable(c, key_id, [fid], enabled=False)  # takes effect immediately
        assert not (FILE_TOOLS & m.tools())


def test_hidden_tool_error_is_identical_to_nonexistent_tool(app) -> None:
    with TestClient(app) as c:
        token, _ = _key(app, c)
        m = Mcp(c, token)
        hidden = m.call_raw("move_items", {"folder_id": 1, "sources": ["x"]})
        missing = m.call_raw("no_such_tool", {"folder_id": 1, "sources": ["x"]})

        def shape(msg: dict) -> str:
            return json.dumps(msg, sort_keys=True).replace("move_items", "X").replace("no_such_tool", "X")

        hidden.pop("id", None)
        missing.pop("id", None)
        assert shape(hidden) == shape(missing)
        assert "Unknown tool" in json.dumps(hidden)


def test_company_keys_never_see_file_tools(app) -> None:
    from voitta_rag_enterprise.services import admin_store

    from .test_mcp_auth import _mint_company_key_row

    with TestClient(app) as c:
        admin_store.add_allowed_user("alice@x")
        token = _mint_company_key_row()
        m = Mcp(c, token, {"X-Voitta-User-Email": "alice@x"})
        names = m.tools()
        assert names >= STATUS_TOOLS
        assert not (FILE_TOOLS & names)


def test_a_key_only_unlocks_itself(app) -> None:
    with TestClient(app) as c:
        on, on_id = _key(app, c, name="on")
        off, _ = _key(app, c, name="off")
        fid = _folder(c, "proj")
        _enable(c, on_id, [fid])
        assert Mcp(c, on).tools() >= FILE_TOOLS
        assert not (FILE_TOOLS & Mcp(c, off).tools())


# --------------------------------------------------------------------------
# Folder rules
# --------------------------------------------------------------------------


def test_folder_rules_all_answer_unknown_folder(app) -> None:
    from voitta_rag_enterprise.db.database import session_scope
    from voitta_rag_enterprise.db.models import FolderSyncSource

    with TestClient(app) as c:
        token, key_id = _key(app, c)
        enabled = _folder(c, "enabled")
        not_enabled = _folder(c, "not-enabled")
        becomes_synced = _folder(c, "becomes-synced")
        auth_as(app, "bob@x")
        bobs = _folder(c, "bobs")
        auth_as(app, "alice@x")
        _enable(c, key_id, [enabled, becomes_synced])
        with session_scope() as s:
            s.add(FolderSyncSource(folder_id=becomes_synced, source_type="github"))

        m = Mcp(c, token)
        args = {"path": "x.md", "content": "hello"}
        errors = {}
        for label, fid in [
            ("not_enabled", not_enabled), ("synced", becomes_synced),
            ("other_user", bobs), ("made_up", 999_999),
        ]:
            with pytest.raises(ToolErr) as e:
                m.call("upload_file", {"folder_id": fid, **args})
            errors[label] = str(e.value).replace(str(fid), "<id>")
        assert len(set(errors.values())) == 1, errors
        assert "Unknown folder" in errors["made_up"]
        # The enabled one works, and list_writable_folders shows only it.
        m.call("upload_file", {"folder_id": enabled, **args})
        assert [f["folder_id"] for f in m.call("list_writable_folders")] == [enabled]


def test_move_destination_must_be_enabled(app) -> None:
    with TestClient(app) as c:
        token, key_id = _key(app, c)
        src = _folder(c, "src")
        other = _folder(c, "other")
        _upload(c, src, "a.md", DOC)
        _enable(c, key_id, [src])
        m = Mcp(c, token)
        with pytest.raises(ToolErr, match="Unknown folder"):
            m.call("move_items", {"folder_id": src, "sources": ["a.md"], "dest_folder_id": other})


# --------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------


def test_upload_text_and_base64_with_conflicts(app, tmp_path: Path) -> None:
    with TestClient(app) as c:
        token, key_id = _key(app, c)
        fid = _folder(c, "proj")
        _enable(c, key_id, [fid])
        m = Mcp(c, token)
        r = m.call("upload_file", {"folder_id": fid, "path": "notes/a.md", "content": "# A\n"})
        assert r["outcome"] == "created" and r["file_id"] and r["state"] == "pending"
        root = tmp_path / "proj"
        assert (root / "notes" / "a.md").read_text() == "# A\n"

        with pytest.raises(ToolErr, match="exists"):
            m.call("upload_file", {"folder_id": fid, "path": "notes/a.md", "content": "x"})
        r = m.call("upload_file", {"folder_id": fid, "path": "notes/a.md", "content": "B", "on_conflict": "rename"})
        assert r["path"] == "notes/a (2).md"
        r = m.call("upload_file", {"folder_id": fid, "path": "notes/a.md", "content": "C", "on_conflict": "replace"})
        assert r["outcome"] == "replaced" and (root / "notes" / "a.md").read_text() == "C"

        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()
        r = m.call("upload_file", {"folder_id": fid, "path": "img.png", "content": png, "encoding": "base64"})
        assert (root / "img.png").read_bytes().startswith(b"\x89PNG")

        for bad in ("../escape.md", ".hidden.md", "archive.zip"):
            with pytest.raises(ToolErr):
                m.call("upload_file", {"folder_id": fid, "path": bad, "content": "x"})
        with pytest.raises(ToolErr, match="base64"):
            m.call("upload_file", {"folder_id": fid, "path": "y.bin.md", "content": "@@@", "encoding": "base64"})


def test_upload_size_cap(app, monkeypatch: pytest.MonkeyPatch) -> None:
    from voitta_rag_enterprise.config import get_settings

    with TestClient(app) as c:
        token, key_id = _key(app, c)
        fid = _folder(c, "proj")
        _enable(c, key_id, [fid])
        monkeypatch.setattr(get_settings(), "mcp_upload_max_bytes", 10)
        with pytest.raises(ToolErr, match="upload limit"):
            Mcp(c, token).call("upload_file", {"folder_id": fid, "path": "a.md", "content": "x" * 11})


def test_mkdir_move_copy_delete(app, tmp_path: Path) -> None:
    from voitta_rag_enterprise.db.database import session_scope
    from voitta_rag_enterprise.db.models import File

    with TestClient(app) as c:
        token, key_id = _key(app, c)
        fid = _folder(c, "proj")
        a = _upload(c, fid, "a.md", DOC)
        _run_queue()
        _enable(c, key_id, [fid])
        m = Mcp(c, token)
        root = tmp_path / "proj"

        assert m.call("create_directory", {"folder_id": fid, "path": "archive/2026"})["path"] == "archive/2026"
        assert (root / "archive" / "2026").is_dir()

        r = m.call("move_items", {"folder_id": fid, "sources": ["a.md"], "dest_dir": "archive/2026"})
        assert r["items"][0]["status"] == "moved" and r["items"][0]["file_ids"] == [a]
        with session_scope() as s:
            assert s.get(File, a).rel_path == "archive/2026/a.md"

        r = m.call("copy_items", {"folder_id": fid, "sources": ["archive"], "new_name": "backup"})
        assert r["items"][0]["path"] == "backup" and len(r["items"][0]["file_ids"]) == 1

        r = m.call("delete_items", {"folder_id": fid, "paths": ["backup", "nope.md"]})
        assert [i["status"] for i in r["items"]] == ["deleted", "not_found"]
        assert not (root / "backup").exists()


def test_upload_wait_search_end_to_end(app) -> None:
    with TestClient(app) as c:
        token, key_id = _key(app, c)
        fid = _folder(c, "proj")
        _enable(c, key_id, [fid])
        m = Mcp(c, token)
        up = m.call("upload_file", {
            "folder_id": fid, "path": "field/report.md",
            "content": "# Hydrology\n\nGroundwater levels near the quarry rose sharply.\n",
        })
        _run_queue()  # the worker, in production
        res = m.call("wait_for_indexing", {"file_ids": [up["file_id"]], "timeout_s": 5})
        assert res["done"] and res["files"][0]["state"] == "indexed"
        hits = m.call("search", {"query": "groundwater quarry", "folder_ids": [fid]})
        assert any(h.get("file_id") == up["file_id"] for h in hits)


# --------------------------------------------------------------------------
# Key settings API
# --------------------------------------------------------------------------


def test_settings_api_rules(app) -> None:
    from voitta_rag_enterprise.db.database import session_scope
    from voitta_rag_enterprise.db.models import ApiKeyFolder, FolderSyncSource

    with TestClient(app) as c:
        token, key_id = _key(app, c)
        fid = _folder(c, "proj")
        synced = _folder(c, "synced")
        with session_scope() as s:
            s.add(FolderSyncSource(folder_id=synced, source_type="github"))

        keys = c.get("/api/auth/keys").json()
        assert keys[0]["mcp_file_access"] is False and keys[0]["mcp_folders"] == []

        out = _enable(c, key_id, [fid])
        assert out["mcp_file_access"] is True
        assert out["mcp_folders"] == [{"id": fid, "display_name": "proj", "eligible": True}]

        # Not writable+regular → 400.
        r = c.patch(f"/api/auth/keys/{key_id}/file-access", json={"enabled": True, "folder_ids": [synced]})
        assert r.status_code == 400

        # A key can't change its own settings (/api/auth/* refuses bearers).
        c.app.dependency_overrides.clear()
        r = c.patch(
            f"/api/auth/keys/{key_id}/file-access",
            json={"enabled": True, "folder_ids": [fid]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code in (401, 403), r.text

        # Someone else's key → 404.
        auth_as(app, "bob@x")
        r = c.patch(f"/api/auth/keys/{key_id}/file-access", json={"enabled": True, "folder_ids": []})
        assert r.status_code == 404

        # Deleting the folder removes its rows.
        auth_as(app, "alice@x")
        assert c.delete(f"/api/folders/{fid}").status_code == 204
        with session_scope() as s:
            assert s.query(ApiKeyFolder).count() == 0


def test_settings_refused_while_impersonating(app) -> None:
    from voitta_rag_enterprise.api.deps import current_user, real_user
    from voitta_rag_enterprise.db.database import session_scope
    from voitta_rag_enterprise.services.acl import CurrentUser, get_or_create_user

    with TestClient(app) as c:
        _, key_id = _key(app, c, "alice@x")
        with session_scope() as s:
            admin = get_or_create_user(s, "admin@x")
            alice = get_or_create_user(s, "alice@x")
            s.commit()
            admin_id, alice_id = admin.id, alice.id
        # Admin "viewing as" alice: effective = alice, real = admin.
        app.dependency_overrides[current_user] = lambda: CurrentUser(id=alice_id, email="alice@x")
        app.dependency_overrides[real_user] = lambda: CurrentUser(id=admin_id, email="admin@x")
        r = c.patch(f"/api/auth/keys/{key_id}/file-access", json={"enabled": True, "folder_ids": []})
        assert r.status_code == 403
