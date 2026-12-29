"""Finding, mounting and inspecting the two drives.

This is the only module that knows about block devices. Everything above it works
with a `Drive` that has a mountpoint, which is why setting KOPIRKA_WRITABLE_PATH
and KOPIRKA_READABLE_PATH is enough to run the whole program against two ordinary
directories.

Drives are located by USB serial number rather than by filesystem label, because a
label can be changed or duplicated by accident, while a serial identifies the piece
of hardware. Getting this wrong would mean syncing in the wrong direction.
"""

from __future__ import annotations

import glob
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import config
from .errors import Exit, KopirkaError

WRITABLE = "writable"
READABLE = "readable"
ROLES = (WRITABLE, READABLE)

BY_ID = Path("/dev/disk/by-id")

_BY_ID_RE = re.compile(r"^usb-(?P<model>.+)_(?P<serial>[^_]+)-\d+:\d+(?P<part>-part\d+)?$")


@dataclass(frozen=True)
class Drive:
    role: str
    serial: str
    device: Path | None
    mountpoint: Path | None
    read_only: bool
    label: str | None = None
    fake: bool = False

    @property
    def present(self) -> bool:
        return self.mountpoint is not None or self.device is not None

    @property
    def mounted(self) -> bool:
        return self.mountpoint is not None

    def require_mounted(self) -> Path:
        if self.mountpoint is None:
            raise KopirkaError(f"{self.role} drive is not mounted")
        return self.mountpoint

    def usage(self) -> tuple[int, int] | None:
        """(used, total) in bytes, or None when not mounted."""
        if self.mountpoint is None:
            return None
        du = shutil.disk_usage(self.mountpoint)
        return du.used, du.total

    def free_bytes(self) -> int:
        if self.mountpoint is None:
            return 0
        return shutil.disk_usage(self.mountpoint).free


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def list_usb_partitions() -> list[tuple[str, str, Path]]:
    """Every USB partition currently attached, as (serial, model, device)."""
    found: list[tuple[str, str, Path]] = []
    for link in sorted(glob.glob(str(BY_ID / "usb-*-part*"))):
        match = _BY_ID_RE.match(Path(link).name)
        if not match:
            continue
        device = Path(link).resolve()
        found.append(
            (match.group("serial"), match.group("model").replace("_", " "), device)
        )
    return found


def list_usb_drives() -> list[tuple[str, str, list[Path]]]:
    """Attached USB drives, one row per physical drive, as (serial, model, parts).

    Partitions are grouped because a role is assigned to a drive, not to a
    partition: a stick still carrying a leftover bootable layout would otherwise
    appear twice and invite picking the 200 MB EFI partition by mistake.
    """
    grouped: dict[str, tuple[str, list[Path]]] = {}
    for serial, model, device in list_usb_partitions():
        entry = grouped.setdefault(serial, (model, []))
        entry[1].append(device)
    return [(serial, model, parts) for serial, (model, parts) in grouped.items()]


def find_device(serial: str) -> Path | None:
    """The first partition of the drive with this serial, or None if absent.

    Drives prepared per the README have exactly one partition; if a drive still
    carries several (a leftover bootable image, say), the lowest-numbered one is
    taken, which is what `-part1` means in practice.
    """
    if not serial:
        return None
    matches = sorted(
        glob.glob(str(BY_ID / f"usb-*{serial}*-part*")),
        key=lambda p: (len(p), p),
    )
    for link in matches:
        return Path(link).resolve()
    return None


def mount_info(device: Path) -> tuple[Path | None, bool]:
    """(mountpoint, read_only) for a block device, via findmnt."""
    proc = _run(["findmnt", "-rn", "-o", "TARGET,OPTIONS", "--source", str(device)])
    if proc.returncode != 0 or not proc.stdout.strip():
        return None, False
    first = proc.stdout.strip().splitlines()[0]
    target, _, options = first.partition(" ")
    # findmnt escapes spaces in the target as \x20.
    target = target.replace("\\x20", " ")
    read_only = "ro" in options.strip().split(",")
    return Path(target), read_only


def device_label(device: Path) -> str | None:
    proc = _run(["lsblk", "-rno", "LABEL", str(device)])
    label = proc.stdout.strip()
    return label or None


def probe(role: str, serial: str) -> Drive:
    """Look up one drive without mounting anything."""
    fake = config.fake_roots()
    if fake is not None:
        root = fake[0] if role == WRITABLE else fake[1]
        exists = root.is_dir()
        return Drive(
            role=role,
            serial=serial or f"fake-{role}",
            device=None,
            mountpoint=root if exists else None,
            read_only=False,
            label=f"FAKE-{role.upper()}",
            fake=True,
        )

    device = find_device(serial)
    if device is None:
        return Drive(role=role, serial=serial, device=None, mountpoint=None, read_only=False)
    mountpoint, read_only = mount_info(device)
    return Drive(
        role=role,
        serial=serial,
        device=device,
        mountpoint=mountpoint,
        read_only=read_only,
        label=device_label(device),
    )


def probe_pair(cfg: config.Config) -> tuple[Drive, Drive]:
    return probe(WRITABLE, cfg.writable_serial), probe(READABLE, cfg.readable_serial)


def mount(drive: Drive) -> Drive:
    """Mount the drive if it is not mounted already.

    Uses udisksctl, which goes through polkit, so no sudo and no root is needed -
    the same mechanism the file manager uses when you click a drive.
    """
    if drive.mounted or drive.device is None or drive.fake:
        return drive
    proc = _run(["udisksctl", "mount", "--no-user-interaction", "-b", str(drive.device)])
    mountpoint, read_only = mount_info(drive.device)
    if mountpoint is None:
        detail = (proc.stderr or proc.stdout).strip() or "no error reported"
        raise KopirkaError(
            f"could not mount {drive.role} drive ({drive.device}): {detail}",
            Exit.ERRORS,
            "if the filesystem is damaged, try: sudo fsck.exfat " + str(drive.device),
        )
    return Drive(
        role=drive.role,
        serial=drive.serial,
        device=drive.device,
        mountpoint=mountpoint,
        read_only=read_only,
        label=drive.label,
    )


def require_pair(cfg: config.Config, *, need_write: bool = True) -> tuple[Drive, Drive]:
    """Both drives, mounted, or an error with the right exit code.

    Absence of a drive is the single most common situation this tool meets, so it
    is reported as a plain sentence and a specific exit code rather than as a
    failure of something else.
    """
    writable, readable = probe_pair(cfg)

    if not writable.present and not readable.present:
        raise KopirkaError(
            "neither drive is plugged in", Exit.NO_DRIVES,
            f"expected serials {cfg.writable_serial} (writable) "
            f"and {cfg.readable_serial} (readable)",
        )
    if not writable.present:
        raise KopirkaError(
            f"writable drive (serial {cfg.writable_serial}) is not plugged in",
            Exit.NO_WRITABLE,
        )
    if not readable.present:
        raise KopirkaError(
            f"readable drive (serial {cfg.readable_serial}) is not plugged in. "
            "Nothing to synchronise.",
            Exit.NO_READABLE,
        )

    writable = mount(writable)
    readable = mount(readable)

    if need_write and readable.read_only:
        raise KopirkaError(
            "readable drive is mounted read-only, so nothing can be written to it",
            Exit.ERRORS,
            "exFAT comes up read-only after an unclean removal; "
            f"try: sudo fsck.exfat {readable.device}",
        )
    return writable, readable
