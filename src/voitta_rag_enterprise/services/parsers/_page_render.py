"""Full-page rasters ("page renders") shared by the paged-document parsers.

PyMuPDF opens PDFs and reflowable books (EPUB, FB2, MOBI) alike, so one
helper serves every parser that wants the "show me what this page looks
like" preview. For a reflowable book the pages are MuPDF's own layout of the
text, not the print edition's pagination.
"""

from __future__ import annotations

import contextlib
import io
import logging
from collections.abc import Iterator
from pathlib import Path

import fitz  # PyMuPDF

from ...config import get_settings
from ..indexing_caps import get_caps
from .base import RenderedPage

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def _mupdf_quiet(quiet: bool) -> Iterator[None]:
    """Mute MuPDF's own stderr diagnostics, restoring the previous setting."""
    if not quiet:
        yield
        return
    show_errors = fitz.TOOLS.mupdf_display_errors()
    show_warnings = fitz.TOOLS.mupdf_display_warnings()
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)
    try:
        yield
    finally:
        fitz.TOOLS.mupdf_display_errors(show_errors)
        fitz.TOOLS.mupdf_display_warnings(show_warnings)


def render_pages(
    path: Path,
    page_start: int = 1,
    page_end: int | None = None,
    *,
    max_pages: int | None = None,
    quiet: bool = False,
) -> list[RenderedPage]:
    """Rasterise pages ``page_start..page_end`` (1-indexed, inclusive) to WebP.

    ``page_end=None`` means "to the last page"; ``max_pages`` caps how many
    are rendered from ``page_start``. Returns ``[]`` when rendering is
    disabled or PIL/WebP is unavailable.

    ``quiet`` mutes MuPDF's stderr diagnostics for the duration. Books need
    it: MuPDF reports every CSS rule it does not understand, once per layout
    pass — hundreds of lines for an ordinary EPUB.

    The output sits intentionally low-res: the LLM has the per-figure
    crops + the full markdown already; these renders only carry layout
    cues, so quality 75 at ~1024px is plenty.
    """
    if not get_settings().pdf_render_pages:
        return []
    caps = get_caps()
    long_edge = max(64, int(caps.pdf_page_render_long_edge_px))
    quality = max(1, min(100, int(caps.pdf_page_render_webp_quality)))
    try:
        from PIL import Image as PILImage
    except ImportError:
        logger.warning("PIL missing — skipping page renders")
        return []

    pages: list[RenderedPage] = []
    with _mupdf_quiet(quiet), contextlib.closing(fitz.open(path)) as doc:
        last = len(doc) if page_end is None else min(page_end, len(doc))
        if max_pages is not None:
            last = min(last, page_start + max_pages - 1)
        for page_no in range(page_start, last + 1):
            page = doc.load_page(page_no - 1)
            rect = page.rect
            page_long = max(rect.width, rect.height)
            if page_long <= 0:
                continue
            # Pick a render scale that targets ``long_edge`` on the long axis;
            # PyMuPDF measures pages in points (72 dpi), so dpi = 72*scale.
            scale = long_edge / page_long
            matrix = fitz.Matrix(scale, scale)
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            try:
                pil = PILImage.frombytes(
                    "RGB", (pix.width, pix.height), pix.samples
                )
                buf = io.BytesIO()
                pil.save(buf, format="WEBP", quality=quality, method=6)
                data = buf.getvalue()
            finally:
                pix = None  # type: ignore[assignment]
            pages.append(
                RenderedPage(
                    bytes=data,
                    mime="image/webp",
                    page=page_no,
                    width=pil.width,
                    height=pil.height,
                )
            )
    return pages
