"""Content hashing.

sha256 is the only thing kopirka ever trusts about a file's contents. Size and
mtime are hints that tell us when to compute it; they are never the answer.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

BLOCK_SIZE = 1024 * 1024

HASH_PREFIX = "sha256:"


def drop_cache(fd: int) -> None:
    """Ask the kernel to forget this file's pages.

    Without this, reading a file back right after writing it returns the page
    cache, so the "verification" verifies our own memory rather than what reached
    the drive. Best-effort: not every filesystem honours the advice, and failure
    here must never abort a copy.
    """
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (AttributeError, OSError):
        pass


def hash_file(path: Path, *, from_device: bool = False) -> str:
    """Return the hex sha256 of a file's contents.

    With `from_device`, the page cache is dropped first so the bytes really come
    off the drive. Use it when checking what was just written.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        if from_device:
            fh.flush()
            drop_cache(fh.fileno())
        while chunk := fh.read(BLOCK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()
