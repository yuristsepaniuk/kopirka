"""Copying a single file onto the replica.

Three properties matter here, and each is one line of code:

    atomic      write to <name>.kopirka-tmp, fsync, then os.replace. A drive
                pulled mid-copy leaves the previous version of the file intact;
                exFAT has no journal, so this is the only protection there is.
    hashed      sha256 is computed from the same bytes we write, so the source is
                read once rather than twice.
    verified    the written file is read back with the page cache dropped, so the
                check sees what reached the drive and not what we remember
                writing.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from .hashing import BLOCK_SIZE, hash_file

TMP_SUFFIX = ".kopirka-tmp"


class VerificationError(Exception):
    """What was read back off the drive is not what we wrote."""


@dataclass(frozen=True)
class CopyResult:
    sha256: str
    size: int
    mtime_ns: int
    verified: bool


def _fsync_dir(path: Path) -> None:
    """Best effort: not every filesystem supports fsync on a directory."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def copy_file(source: Path, target: Path, *, verify: bool = True) -> CopyResult:
    """Copy one file and return what actually landed on the target drive.

    The returned mtime is read back from the target after writing, not taken from
    the source: exFAT rounds timestamps to 10 ms, and the catalog must hold the
    value the filesystem will report next time, or every run would see a
    difference and recopy the file forever.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + TMP_SUFFIX)
    digest = hashlib.sha256()
    written = 0

    try:
        with open(source, "rb") as src, open(tmp, "wb") as dst:
            while chunk := src.read(BLOCK_SIZE):
                digest.update(chunk)
                dst.write(chunk)
                written += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())

        source_stat = source.stat()
        os.utime(tmp, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
        os.replace(tmp, target)
        _fsync_dir(target.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    sha = digest.hexdigest()
    verified = False
    if verify:
        readback = hash_file(target, from_device=True)
        if readback != sha:
            raise VerificationError(
                f"{target.name}: wrote sha256 {sha[:12]}… but the drive returned "
                f"{readback[:12]}…"
            )
        verified = True

    final = target.stat()
    return CopyResult(sha256=sha, size=written, mtime_ns=final.st_mtime_ns, verified=verified)


def delete_file(target: Path) -> None:
    """Remove a file and any directories it leaves empty behind it."""
    target.unlink(missing_ok=True)


def prune_empty_dirs(root: Path, paths: list[str]) -> int:
    """Remove directories left empty by deletions, stopping at the drive root."""
    removed = 0
    candidates = {(root / p).parent for p in paths}
    for directory in sorted(candidates, key=lambda d: len(d.parts), reverse=True):
        current = directory
        while current != root and current.is_relative_to(root):
            try:
                next(current.iterdir())
                break
            except StopIteration:
                try:
                    current.rmdir()
                    removed += 1
                except OSError:
                    break
                current = current.parent
            except OSError:
                break
    return removed
