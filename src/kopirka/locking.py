"""Single-instance locking.

Two syncs running at once would race on the same files and corrupt the catalog,
so every command that writes takes an exclusive, non-blocking lock. The lock is
advisory and tied to the file descriptor, so it is released even if the process
is killed.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .errors import Exit, KopirkaError


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on `path`, or raise with Exit.LOCKED."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise KopirkaError(
                "another kopirka instance is already running",
                Exit.LOCKED,
                f"lock held on {path}",
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
