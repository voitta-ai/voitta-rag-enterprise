"""AZW3 parser: container checks, DRM, the optional unpacker, and delegation
to the EPUB parser. The unpacker itself (``mobi``) is faked — these tests
cover our wrapper, not KindleUnpack."""

from __future__ import annotations

import shutil
import struct
import sys
import tempfile
import types
from pathlib import Path

import pytest

from voitta_rag_enterprise.services.parsers.azw3_parser import Azw3Parser
from voitta_rag_enterprise.services.parsers.base import UnsupportedDocumentError
from voitta_rag_enterprise.services.parsers.registry import build_default_registry

from .test_epub_parser import build, xhtml


def azw3(tmp_path: Path, *, encryption: int = 0, magic: bytes = b"BOOKMOBI") -> Path:
    """Smallest file our container check accepts: a PalmDB header whose
    record 0 carries a PalmDOC header with the given encryption type."""
    record0 = 78 + 8 + 2
    header = bytearray(78)
    header[60:68] = magic
    header[76:78] = struct.pack(">H", 1)
    record_info = struct.pack(">II", record0, 0) + b"\x00\x00"
    palmdoc = struct.pack(">HHIHHH", 2, 0, 0, 1, 4096, encryption)
    p = tmp_path / "book.azw3"
    p.write_bytes(bytes(header) + record_info + palmdoc + b"\x00" * 64)
    return p


@pytest.fixture
def fake_mobi(monkeypatch, tmp_path):
    """Install a stand-in ``mobi`` whose ``extract`` yields ``state['payload']``
    (a file to hand back) from a fresh temp dir, like the real one."""
    state: dict = {"payload": None, "dirs": [], "error": None}

    def extract(infile):
        if state["error"]:
            raise state["error"]
        d = tempfile.mkdtemp(prefix="mobiex")
        state["dirs"].append(d)
        src = Path(state["payload"])
        out = Path(d) / ("mobi8" if src.suffix == ".epub" else "mobi7")
        out.mkdir()
        dst = out / f"book{src.suffix}"
        shutil.copy(src, dst)
        return d, str(dst)

    monkeypatch.setitem(sys.modules, "mobi", types.SimpleNamespace(extract=extract))
    return state


def test_unpacks_and_delegates_to_epub_parser(tmp_path, fake_mobi):
    epub_dir = tmp_path / "e"
    epub_dir.mkdir()
    fake_mobi["payload"] = build(
        epub_dir, {"c1.xhtml": xhtml("<h1>One</h1><p>Kindle text.</p>")}, title="K Book"
    )
    r = Azw3Parser().parse(azw3(tmp_path))
    assert r.success
    assert "# K Book" in r.content and "Kindle text." in r.content
    assert r.metadata["source_format"] == "azw3"
    assert r.metadata["title"] == "K Book"
    assert len(r.page_images) >= 1
    # The unpacker's temp dir is gone.
    assert fake_mobi["dirs"] and not any(Path(d).exists() for d in fake_mobi["dirs"])


def test_drm_rejected_before_unpacking(tmp_path, fake_mobi):
    with pytest.raises(UnsupportedDocumentError, match="DRM"):
        Azw3Parser().parse(azw3(tmp_path, encryption=2))
    assert fake_mobi["dirs"] == []


def test_kf7_output_is_unsupported_and_cleaned_up(tmp_path, fake_mobi):
    html = tmp_path / "old.html"
    html.write_text("<html><body><p>old format</p></body></html>")
    fake_mobi["payload"] = html
    with pytest.raises(UnsupportedDocumentError, match="KF7"):
        Azw3Parser().parse(azw3(tmp_path))
    assert not any(Path(d).exists() for d in fake_mobi["dirs"])


def test_missing_unpacker_is_unsupported(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "mobi", None)  # makes ``import mobi`` fail
    with pytest.raises(UnsupportedDocumentError, match="kindle"):
        Azw3Parser().parse(azw3(tmp_path))


def test_failure_modes(tmp_path, fake_mobi):
    r = Azw3Parser().parse(azw3(tmp_path, magic=b"NOTABOOK"))
    assert not r.success and "not a Kindle" in r.error

    short = tmp_path / "short.azw3"
    short.write_bytes(b"\x00" * 10)
    r = Azw3Parser().parse(short)
    assert not r.success

    fake_mobi["error"] = ValueError("bad section table")
    r = Azw3Parser().parse(azw3(tmp_path))
    assert not r.success and "unpack failed" in r.error


def test_registry_routes_azw3():
    assert isinstance(build_default_registry().find(Path("Book.AZW3")), Azw3Parser)
