"""Normalise and check user-supplied relative paths.

One helper for every route that takes a path inside a folder, replacing the
per-handler checks that had drifted apart. Paths are POSIX, relative to the
folder root, NFC-normalised (macOS hands us NFD names from the filesystem;
the SPA and API clients send NFC).
"""

from __future__ import annotations

import unicodedata
from pathlib import Path, PurePosixPath

from ..ignore import IgnoreMatcher
from . import FileOpError

# Characters SQLite's LIKE treats specially, plus the escape char itself.
_LIKE_ESCAPE = "\\"


def normalize_rel(raw: str | None, *, allow_root: bool = False) -> str:
    """Return a clean relative POSIX path, or raise 400.

    Leading/trailing slashes are stripped (a leading ``/`` means "from the
    folder root", as the existing mkdir route already treats it). ``.``
    segments are dropped; ``..`` and empty names are rejected. ``""`` is the
    folder root and is only accepted when ``allow_root``.
    """
    text = unicodedata.normalize("NFC", (raw or "").replace("\\", "/"))
    if "\x00" in text:
        raise FileOpError(400, "Invalid path: NUL byte")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise FileOpError(400, f"Invalid path: {raw!r}")
    rel = "/".join(parts)
    if not rel and not allow_root:
        raise FileOpError(400, "Path must not be the folder root")
    return rel


def normalize_name(raw: str | None) -> str:
    """A single path component (a new file or directory name)."""
    name = unicodedata.normalize("NFC", (raw or "").strip())
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise FileOpError(400, f"Invalid name: {raw!r}")
    return name


def check_writable_name(rel: str, ignore: IgnoreMatcher) -> None:
    """Reject destinations the scanner would silently skip.

    A hidden component (``.foo``) is how uploads stage temp files and how
    sync connectors store sidecars; an ignored one (``*.zip``, ``.git``)
    would land on disk but never become a ``files`` row.
    """
    for part in PurePosixPath(rel).parts:
        if part.startswith("."):
            raise FileOpError(400, f"Hidden names are not allowed: {part!r}")
    if ignore.matches(rel):
        raise FileOpError(
            400, f"{rel!r} matches an ignore pattern and would not be indexed"
        )


def resolve_in_folder(folder_root: Path, rel: str) -> Path:
    """Absolute path for ``rel`` under ``folder_root``, checked for escapes.

    The parent directory is resolved (so a symlinked directory pointing
    outside the root is caught) but the final component is not — moving or
    deleting a symlink must act on the link itself, not on its target.
    """
    root = folder_root.resolve()
    target = root / rel if rel else root
    if not rel:
        return root
    try:
        parent = target.parent.resolve()
    except OSError as e:
        raise FileOpError(400, f"Cannot resolve {rel!r}: {e}") from e
    if parent != root and root not in parent.parents:
        raise FileOpError(400, f"Path escapes the folder: {rel!r}")
    if target.is_symlink():
        try:
            pointee = target.resolve()
        except OSError as e:
            raise FileOpError(400, f"Cannot resolve {rel!r}: {e}") from e
        if pointee != root and root not in pointee.parents:
            raise FileOpError(400, f"Symlink points outside the folder: {rel!r}")
    return parent / target.name


def like_escape(value: str) -> str:
    """Escape ``value`` for use inside a LIKE pattern with ``ESCAPE '\\'``."""
    return (
        value.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", _LIKE_ESCAPE + "%")
        .replace("_", _LIKE_ESCAPE + "_")
    )


def under_prefix(column, rel_dir: str):
    """SQL condition: ``column`` is a path strictly below directory ``rel_dir``.

    ``rel_dir=""`` matches everything. The LIKE wildcards in the directory
    name are escaped — an unescaped ``a_b/%`` also matched ``aXb/…``.
    """
    from sqlalchemy import true

    if not rel_dir:
        return true()
    return column.like(like_escape(rel_dir) + "/%", escape=_LIKE_ESCAPE)


def nfc_nfd_variants(rel: str) -> list[str]:
    """Both normalisation forms of ``rel`` (deduplicated), NFC first."""
    out = [unicodedata.normalize("NFC", rel)]
    nfd = unicodedata.normalize("NFD", rel)
    if nfd not in out:
        out.append(nfd)
    return out


def split_rel(rel: str) -> tuple[str, str]:
    """``("a/b", "c.pdf")`` for ``"a/b/c.pdf"``; ``("", "x")`` at the root."""
    p = PurePosixPath(rel)
    parent = p.parent.as_posix()
    return ("" if parent == "." else parent), p.name


def join_rel(rel_dir: str, name: str) -> str:
    return f"{rel_dir}/{name}" if rel_dir else name


def numbered_name(name: str, n: int) -> str:
    """``report (2).pdf`` for ``report.pdf``; keeps compound suffixes whole
    only for the last dot (``a.tar.gz`` → ``a.tar (2).gz``), like Finder."""
    p = PurePosixPath(name)
    if p.suffix and p.stem:
        return f"{p.stem} ({n}){p.suffix}"
    return f"{name} ({n})"
