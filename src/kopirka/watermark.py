"""Watermarks: the small record each drive carries about itself.

The catalog database lives on one machine. On a second machine it is empty, and
the program would have no way to tell whether the replica is current. A watermark
fixes that by storing the generation counter on the hardware itself, where any
machine - and any text editor - can read it.

It also answers a question the serial number cannot: the serial says *which piece
of hardware this is*, the `pair_uuid` says *that these two work together*. A drive
restored from someone else's image, or a config pointed at the wrong drive, is
caught here.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from . import __version__
from .errors import Exit, KopirkaError

DIR_NAME = ".kopirka"
FILE_NAME = "watermark.json"

MARKER_NAMES = {
    "writable": "_WORKING_DRIVE.txt",
    "readable": "_REPLICA_DO_NOT_WRITE.txt",
}

MARKER_TEXT = {
    "writable": (
        "This is the WORKING drive (kopirka role: writable).\n"
        "\n"
        "Put your photos and documents here. Running `kopirka sync` copies\n"
        "everything from this drive onto the replica drive.\n"
    ),
    "readable": (
        "This is the REPLICA drive (kopirka role: readable).\n"
        "\n"
        "DO NOT WRITE HERE. It is maintained automatically by `kopirka sync`,\n"
        "which mirrors the working drive onto it: anything you add by hand is\n"
        "left alone but never backed up, and anything you change is overwritten\n"
        "on the next run.\n"
    ),
}


@dataclass(frozen=True)
class Watermark:
    role: str
    pair_uuid: str
    drive_serial: str
    generation: int = 0
    synced_at: str | None = None
    catalog_digest: str | None = None
    kopirka_version: str = __version__

    @property
    def synced_datetime(self) -> datetime | None:
        if not self.synced_at:
            return None
        try:
            return datetime.fromisoformat(self.synced_at)
        except ValueError:
            return None


def new_pair_uuid() -> str:
    return str(uuid.uuid4())


def path_for(root: Path) -> Path:
    return root / DIR_NAME / FILE_NAME


def read(root: Path) -> Watermark | None:
    """Read a drive's watermark, or None if it has none yet.

    A damaged watermark is treated as absent rather than fatal: the drives are the
    truth, and the next successful sync rewrites it.
    """
    path = path_for(root)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or "pair_uuid" not in raw or "role" not in raw:
        return None
    return Watermark(
        role=str(raw.get("role", "")),
        pair_uuid=str(raw["pair_uuid"]),
        drive_serial=str(raw.get("drive_serial", "")),
        generation=int(raw.get("generation", 0)),
        synced_at=raw.get("synced_at"),
        catalog_digest=raw.get("catalog_digest"),
        kopirka_version=str(raw.get("kopirka_version", "")),
    )


def write(root: Path, mark: Watermark) -> None:
    """Write a watermark atomically, so a pulled drive never leaves half a file."""
    directory = root / DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / FILE_NAME
    tmp = directory / (FILE_NAME + ".kopirka-tmp")
    payload = json.dumps(asdict(mark), indent=2, ensure_ascii=False) + "\n"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_marker(root: Path, role: str) -> None:
    """Drop the human-readable note in the drive root - a digital sticker."""
    name = MARKER_NAMES.get(role)
    if not name:
        return
    marker = root / name
    if marker.exists():
        # Written once, not on every sync: flash drives wear out.
        return
    try:
        marker.write_text(MARKER_TEXT[role], encoding="utf-8")
    except OSError:
        # A missing sticker is cosmetic; never fail a sync over it.
        pass


def catalog_digest(entries: Iterable[tuple[str, int, str | None]]) -> str:
    """Fingerprint of a whole tree, as (path, size, sha256) triples.

    Equal digests on both drives mean the mirrored contents are identical. Order
    is normalised so the digest does not depend on walk order.
    """
    digest = hashlib.sha256()
    for path, size, sha in sorted(entries):
        digest.update(f"{path}\0{size}\0{sha or ''}\n".encode())
    return "sha256:" + digest.hexdigest()


def resolve_pair_uuid(
    writable_mark: Watermark | None,
    readable_mark: Watermark | None,
) -> tuple[str, bool]:
    """Decide which pair these two drives belong to.

    Returns (pair_uuid, is_new). Mismatched watermarks stop the program: that is
    the whole point of having them.
    """
    if writable_mark and readable_mark:
        if writable_mark.pair_uuid != readable_mark.pair_uuid:
            raise KopirkaError(
                "these two drives are not from the same pair",
                Exit.PAIR_MISMATCH,
                f"writable pair {writable_mark.pair_uuid}, "
                f"readable pair {readable_mark.pair_uuid}. "
                "If this is intentional, delete .kopirka/watermark.json on the "
                "replica and run `kopirka sync --adopt`.",
            )
        return writable_mark.pair_uuid, False
    if writable_mark:
        return writable_mark.pair_uuid, False
    if readable_mark:
        return readable_mark.pair_uuid, False
    return new_pair_uuid(), True


def check_role(mark: Watermark | None, expected_role: str) -> None:
    """Catch a drive carrying the other role's watermark.

    This is how a drive that was once the working drive, and is now configured as
    the replica, gets noticed before anything is overwritten.
    """
    if mark is None or not mark.role:
        return
    if mark.role != expected_role:
        raise KopirkaError(
            f"the drive configured as {expected_role} carries a {mark.role} watermark",
            Exit.PAIR_MISMATCH,
            "check the serial numbers in the config, or delete "
            ".kopirka/watermark.json on that drive if the roles really did swap",
        )
