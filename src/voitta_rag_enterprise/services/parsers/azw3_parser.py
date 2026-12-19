"""Kindle KF8 parser (``.azw3``) — unpack to EPUB, then reuse the EPUB parser.

An AZW3 file is an EPUB-like book (XHTML chapters, CSS, images) packed into
Amazon's MOBI/PalmDB container. The ``mobi`` package (KindleUnpack) rebuilds
the EPUB; ``EpubParser`` then does the real work, so text, figures and page
previews behave exactly as they do for a native EPUB.

``mobi`` is GPL-3.0-only and therefore an optional extra
(``pip install 'voitta-rag-enterprise[kindle]'``). Without it, and for
DRM-protected books, the file is parked as ``unsupported`` with the reason.

Not handled: the older KF7 format (``.mobi`` / ``.azw``), which unpacks to a
single HTML file rather than an EPUB.
"""

from __future__ import annotations

import contextlib
import io
import logging
import shutil
import struct
from pathlib import Path
from typing import ClassVar

from .base import BaseParser, ParserResult, UnsupportedDocumentError
from .epub_parser import EpubParser

logger = logging.getLogger(__name__)

_PDB_HEADER_LEN = 78
_PDB_TYPE_CREATOR = b"BOOKMOBI"


def _encryption_type(file_path: Path) -> int:
    """PalmDOC ``encryption type`` of the book: 0 none, 1 old Mobipocket, 2 DRM.

    Raises ``ValueError`` when the file is not a MOBI/KF8 container.
    """
    with open(file_path, "rb") as fh:
        head = fh.read(_PDB_HEADER_LEN + 8)
        if len(head) < _PDB_HEADER_LEN + 8 or head[60:68] != _PDB_TYPE_CREATOR:
            raise ValueError("not a Kindle (MOBI/KF8) file")
        (record0,) = struct.unpack(">I", head[78:82])
        fh.seek(record0 + 12)
        raw = fh.read(2)
    if len(raw) < 2:
        raise ValueError("truncated Kindle file")
    return struct.unpack(">H", raw)[0]


class Azw3Parser(BaseParser):
    extensions: ClassVar[list[str]] = [".azw3"]

    def parse(self, file_path: Path) -> ParserResult:
        try:
            encryption = _encryption_type(file_path)
        except (OSError, ValueError, struct.error) as e:
            return ParserResult.failure(f"azw3 unreadable: {e}")
        if encryption != 0:
            raise UnsupportedDocumentError("DRM-protected Kindle book")

        try:
            import mobi
        except ImportError:
            raise UnsupportedDocumentError(
                "Kindle support not installed (optional 'kindle' extra)"
            ) from None

        tmp_dir: str | None = None
        try:
            try:
                # KindleUnpack reports progress on stdout; keep it out of ours.
                with contextlib.redirect_stdout(io.StringIO()):
                    tmp_dir, unpacked = mobi.extract(str(file_path))
            except Exception as e:  # third-party unpacker
                return ParserResult.failure(f"azw3 unpack failed: {e}")
            unpacked_path = Path(unpacked)
            if unpacked_path.suffix.lower() != ".epub":
                raise UnsupportedDocumentError(
                    "older Kindle format (KF7) is not supported"
                )
            result = EpubParser().parse(unpacked_path)
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        if result.success:
            result.metadata["source_format"] = "azw3"
        return result
