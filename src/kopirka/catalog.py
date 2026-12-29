"""Walking a drive and reconciling it with the catalog.

The reconciliation rule, which is the heart of the design:

    size and mtime match the catalog entry  ->  the file has not changed;
                                                reuse the recorded sha256
    anything else                           ->  read the file and rehash it

So mtime is only ever a cheap trigger meaning "look closer", never the answer.
A file whose timestamp moved but whose contents are identical - which happens
after copying from a camera or editing tags - is rehashed once and then found to
need no transfer at all.
"""

from __future__ import annotations

import os
import stat as stat_module
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from .db import CatalogEntry
from .hashing import hash_file

ProgressFn = Callable[[str, int, int], None]


@dataclass(frozen=True)
class FileState:
    """What a file looks like right now, plus how that relates to the catalog."""

    path: str
    size: int
    mtime_ns: int
    sha256: str
    origin: str | None  # catalog origin, or None when the catalog never saw it
    rehashed: bool      # contents were read during this walk
    changed: bool       # contents differ from what the catalog recorded

    @property
    def known(self) -> bool:
        return self.origin is not None


@dataclass
class ScanStats:
    files: int = 0
    bytes: int = 0
    hashed: int = 0
    hashed_bytes: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)


def is_excluded(rel_path: str, name: str, is_dir: bool, patterns: Iterable[str]) -> bool:
    """Match one entry against the exclude patterns.

    Three pattern shapes, chosen to be obvious in a config file:
      "name/"      a directory called `name`, pruned with everything under it
      "a/b/c"      a path, matched against the path relative to the drive root
      "*.tmp"      a filename, matched against the basename at any depth
    """
    for pattern in patterns:
        if pattern.endswith("/"):
            if is_dir and fnmatch(name, pattern[:-1]):
                return True
        elif "/" in pattern:
            if fnmatch(rel_path, pattern):
                return True
        elif fnmatch(name, pattern):
            return True
    return False


def walk(root: Path, excludes: Iterable[str]) -> Iterator[tuple[str, Path, os.stat_result | None, str | None]]:
    """Yield (relative_path, absolute_path, stat, skip_reason) for every file.

    Directories are pruned in place, so an excluded tree is never descended into.
    Anything that is not a regular file is yielded with a skip reason rather than
    silently dropped: a surprise on the drive should show up in the report.
    """
    patterns = tuple(excludes)
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        here = Path(dirpath)
        rel_dir = "" if here == root else here.relative_to(root).as_posix()

        kept: list[str] = []
        for name in sorted(dirnames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if not is_excluded(rel, name, True, patterns):
                kept.append(name)
        dirnames[:] = kept

        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if is_excluded(rel, name, False, patterns):
                continue
            absolute = here / name
            try:
                st = absolute.lstat()
            except OSError as exc:
                yield rel, absolute, None, f"cannot stat: {exc.strerror}"
                continue
            yield rel, absolute, st, None


def _is_regular(st: os.stat_result) -> bool:
    return stat_module.S_ISREG(st.st_mode)


def scan(
    root: Path,
    excludes: Iterable[str],
    known: dict[str, CatalogEntry],
    *,
    hash_all: bool = False,
    from_device: bool = False,
    progress: ProgressFn | None = None,
) -> tuple[dict[str, FileState], ScanStats]:
    """Build the current state of one drive.

    `hash_all` forces every file to be read, which is what `verify` wants and what
    a fast sync deliberately avoids.

    `from_device` drops the page cache before each read. Without it a
    verification run shortly after a sync reads back the kernel's copy of what we
    just wrote and finds, unsurprisingly, that it matches - which is exactly the
    self-confirming check the catalog exists to avoid. It costs nothing on a
    drive that was only just plugged in, where the cache is empty anyway.
    """
    states: dict[str, FileState] = {}
    stats = ScanStats()

    for rel, absolute, st, skip in walk(root, excludes):
        if skip is not None or st is None:
            stats.skipped.append((rel, skip or "unreadable"))
            continue
        if not _is_regular(st):
            stats.skipped.append((rel, "not a regular file"))
            continue

        entry = known.get(rel)
        unchanged_stat = (
            entry is not None
            and entry.sha256 is not None
            and entry.size == st.st_size
            and entry.mtime_ns == st.st_mtime_ns
        )

        if unchanged_stat and not hash_all:
            assert entry is not None and entry.sha256 is not None
            sha = entry.sha256
            rehashed = False
            changed = False
        else:
            try:
                sha = hash_file(absolute, from_device=from_device)
            except OSError as exc:
                stats.skipped.append((rel, f"cannot read: {exc.strerror}"))
                continue
            rehashed = True
            changed = entry is None or entry.sha256 != sha
            stats.hashed += 1
            stats.hashed_bytes += st.st_size

        states[rel] = FileState(
            path=rel,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            sha256=sha,
            origin=entry.origin if entry else None,
            rehashed=rehashed,
            changed=changed,
        )
        stats.files += 1
        stats.bytes += st.st_size
        if progress is not None:
            progress(rel, stats.files, stats.bytes)

    return states, stats


@dataclass(frozen=True)
class QuickEntry:
    """What a directory entry tells us without opening the file."""

    size: int
    mtime_ns: int


def quick_scan(
    root: Path, excludes: Iterable[str]
) -> tuple[dict[str, QuickEntry], int, list[tuple[str, str]]]:
    """List a drive by path, size and timestamp only - no contents are read.

    This is what `status` uses to answer "is there anything to do?" without the
    cost of hashing. It cannot tell whether two same-sized files hold the same
    bytes, so anything it reports is a lower bound on the work, never a verdict
    on content.
    """
    entries: dict[str, QuickEntry] = {}
    total = 0
    skipped: list[tuple[str, str]] = []
    for rel, _absolute, st, skip in walk(root, excludes):
        if skip is not None or st is None:
            skipped.append((rel, skip or "unreadable"))
            continue
        if not _is_regular(st):
            continue
        entries[rel] = QuickEntry(st.st_size, st.st_mtime_ns)
        total += st.st_size
    return entries, total, skipped


def resolve_origins(
    states: dict[str, FileState],
    writable: dict[str, FileState] | None = None,
    *,
    adopt: bool = False,
) -> dict[str, str]:
    """Decide, for each file on the replica, whether kopirka put it there.

    A file the catalog has never seen is foreign - someone copied it onto the
    replica by hand - and is left strictly alone. Two exceptions:

    - A file that matches the working drive by both path and content is
      self-evidently a mirrored copy, whoever made it. Claiming it keeps the
      first run on a fresh machine from marking an entire healthy replica as
      foreign, which would leave it permanently un-syncable.
    - `adopt` claims everything present, for the case where the replica holds
      files the working drive no longer has and you want them treated as ours
      (and therefore deletable) rather than as strangers.
    """
    origins: dict[str, str] = {}
    for path, state in states.items():
        if state.origin is not None:
            origins[path] = state.origin
            continue
        twin = (writable or {}).get(path)
        if twin is not None and twin.sha256 == state.sha256:
            origins[path] = "kopirka"
        else:
            origins[path] = "kopirka" if adopt else "foreign"
    return origins


def to_entries(
    states: dict[str, FileState], origins: dict[str, str] | None = None
) -> list[CatalogEntry]:
    """Turn observed state into catalog rows."""
    return [
        CatalogEntry(
            path=state.path,
            size=state.size,
            mtime_ns=state.mtime_ns,
            sha256=state.sha256,
            origin=(origins or {}).get(state.path, state.origin or "kopirka"),
        )
        for state in states.values()
    ]


def digest_entries(
    states: dict[str, FileState], origins: dict[str, str] | None = None
) -> list[tuple[str, int, str | None]]:
    """The (path, size, sha256) triples that go into the watermark digest.

    Foreign files are excluded: they exist on only one drive by design, so
    including them would make the two digests differ forever.
    """
    out = []
    for state in states.values():
        origin = (origins or {}).get(state.path, state.origin or "kopirka")
        if origin == "foreign":
            continue
        out.append((state.path, state.size, state.sha256))
    return out
