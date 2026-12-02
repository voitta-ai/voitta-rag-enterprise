"""Put a finished temp file at its final path, honouring a conflict policy.

Shared by upload and copy. Both write to a hidden temp file next to the
target first, then call :func:`place`.

``replace`` uses ``os.replace`` (atomic overwrite — the upload default,
unchanged). Every other policy uses ``os.link(tmp, target)``, which fails
atomically if the target exists, so two concurrent uploads of the same
name can't both "win". Filesystems without hard links (some network and
FUSE mounts) fall back to an existence check plus rename, which has a small
race window.
"""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path

from . import FileOpError
from .paths import numbered_name

POLICIES = ("replace", "skip", "rename", "fail")


def place(tmp: Path, target: Path, policy: str) -> tuple[Path | None, str]:
    """Return ``(final_path, outcome)``.

    ``outcome`` is ``created`` / ``replaced`` / ``renamed`` / ``skipped``;
    ``final_path`` is None when skipped. ``fail`` raises 409 when taken.
    The temp file is always consumed (renamed, linked-then-removed, or
    deleted).
    """
    if policy not in POLICIES:
        raise FileOpError(400, f"on_conflict must be one of {', '.join(POLICIES)}")
    if policy == "replace":
        existed = os.path.lexists(target)
        os.replace(tmp, target)
        return target, ("replaced" if existed else "created")

    candidate = target
    n = 1
    while True:
        if _link_no_clobber(tmp, candidate):
            with contextlib.suppress(OSError):
                tmp.unlink()
            return candidate, ("created" if n == 1 else "renamed")
        if policy == "skip":
            with contextlib.suppress(OSError):
                tmp.unlink()
            return None, "skipped"
        if policy == "fail":
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise FileOpError(409, f"File exists: {target.name!r}")
        n += 1
        if n > 9999:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise FileOpError(409, f"No free name for {target.name!r}")
        candidate = target.with_name(numbered_name(target.name, n))


def _link_no_clobber(tmp: Path, target: Path) -> bool:
    """True when ``tmp`` now also lives at ``target``; False if taken."""
    try:
        os.link(tmp, target)
        return True
    except FileExistsError:
        return False
    except OSError as e:
        if e.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK):
            raise
    # No hard links here: check-then-rename (small race window).
    if os.path.lexists(target):
        return False
    os.rename(tmp, target)
    # tmp is gone now; the caller's suppressed unlink is a no-op.
    return True
