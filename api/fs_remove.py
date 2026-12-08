"""Recursive deletes that actually delete, on Windows too.

``shutil.rmtree(path, ignore_errors=True)`` silently stops at the first file
it cannot unlink. Git marks every object and pack file under ``.git/objects``
read-only, and on Windows a read-only *file* cannot be deleted, so wiping a
clone that way removes the working tree but leaves ``.git`` behind. Callers
then saw a "non-empty" directory, skipped the re-clone and indexed zero
files -- surfacing as "No valid document embeddings found" on Refresh Wiki.

``remove_tree`` clears the read-only bit and retries each path that fails,
then verifies the directory is really gone and raises if it is not, so a
failed delete is reported instead of silently producing an empty repo.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys

_WRITABLE = stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO


def _make_writable_and_retry(func, path, _exc) -> None:
    try:
        os.chmod(path, _WRITABLE)
    except OSError:
        pass
    func(path)


def remove_tree(path: str) -> None:
    """Delete ``path`` recursively, including read-only files. No-op when it
    does not exist; raises ``OSError`` when it still exists afterwards."""
    if not os.path.lexists(path):
        return
    if os.path.isfile(path) or os.path.islink(path):
        _make_writable_and_retry(os.remove, path, None)
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_make_writable_and_retry)
    else:
        shutil.rmtree(path, onerror=_make_writable_and_retry)
    if os.path.lexists(path):
        raise OSError(f"Could not fully delete {path}")


def has_checkout(path: str) -> bool:
    """True when ``path`` holds a usable clone: something besides ``.git``.
    A directory with only ``.git`` (or nothing) is the remnant of an
    interrupted clone or a failed delete, and must be re-cloned."""
    try:
        return any(name != ".git" for name in os.listdir(path))
    except OSError:
        return False
