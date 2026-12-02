"""File management inside regular (managed) folders.

Every operation here changes the disk and the ``files`` rows together, so
the API can answer with real file ids and the watcher only has to notice
changes made by someone else. Routes stay thin: they authorize, then call
into this package, which raises :class:`FileOpError` with an HTTP status.

Modules:

* ``paths``     — normalisation + containment checks for user paths
* ``registry``  — register a path on disk as a ``files`` row + extract job
* ``expected``  — paths we just produced, so the watcher can skip them
* ``locks``     — per-folder lock for structural operations
* ``move``, ``copy``, ``delete``, ``archive``, ``listing`` — the operations
"""

from __future__ import annotations


class FileOpError(Exception):
    """A user-facing failure of a file operation.

    ``status`` is the HTTP status the route should answer with; ``detail``
    is safe to show to the caller.
    """

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


__all__ = ["FileOpError"]
