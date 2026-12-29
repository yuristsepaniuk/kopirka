"""Configuration file handling.

The config holds the two drive serial numbers and the sync policy. Serial numbers
are a property of the drives, so the same file works unchanged on every machine -
unlike the catalog database, which is per-machine and disposable.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from .errors import Exit, KopirkaError

PLACEHOLDER_SERIAL = "FILL-ME-IN"

# Patterns never mirrored. The first three are kopirka's own markers: mirroring
# them would overwrite the replica's watermark with the working drive's.
DEFAULT_EXCLUDES: tuple[str, ...] = (
    ".kopirka/",
    "_REPLICA_DO_NOT_WRITE.txt",
    "_WORKING_DRIVE.txt",
    "System Volume Information/",
    ".Trash-*/",
    ".fseventsd/",
    ".Spotlight-V100/",
    ".TemporaryItems/",
    "lost+found/",
    "*.kopirka-tmp",
)

# Markers that must never be mirrored even if the user edits `excludes`, because
# losing them breaks the ability to tell the two drives apart.
MANDATORY_EXCLUDES: tuple[str, ...] = (
    ".kopirka/",
    "_REPLICA_DO_NOT_WRITE.txt",
    "_WORKING_DRIVE.txt",
    "*.kopirka-tmp",
)


@dataclass(frozen=True)
class SyncSettings:
    verify_after_write: bool = True
    max_delete_ratio: float = 0.05
    max_delete_files: int = 1000
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES


@dataclass(frozen=True)
class Config:
    writable_serial: str
    readable_serial: str
    sync: SyncSettings = field(default_factory=SyncSettings)
    source: Path | None = None

    def serial(self, role: str) -> str:
        return self.writable_serial if role == "writable" else self.readable_serial

    @property
    def missing_roles(self) -> tuple[str, ...]:
        """Roles whose serial has not been filled in yet."""
        missing = []
        for role, serial in (
            ("writable", self.writable_serial),
            ("readable", self.readable_serial),
        ):
            if not serial or serial == PLACEHOLDER_SERIAL:
                missing.append(role)
        return tuple(missing)

    @property
    def complete(self) -> bool:
        """True once both serials have been filled in."""
        return not self.missing_roles


def config_path() -> Path:
    """Where the config lives. KOPIRKA_CONFIG overrides, for tests."""
    override = os.environ.get("KOPIRKA_CONFIG")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "kopirka" / "config.toml"


def state_dir() -> Path:
    """Where the catalog database, lock file and logs live."""
    override = os.environ.get("KOPIRKA_STATE_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "kopirka"


def db_path() -> Path:
    return state_dir() / "kopirka.db"


def lock_path() -> Path:
    return state_dir() / "lock"


def load_optional(path: Path | None = None) -> Config | None:
    """Read the config, or return None if there is no file yet."""
    path = path or config_path()
    if not path.exists():
        return None
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise KopirkaError(f"cannot read config {path}: {exc}") from exc

    sync_raw = raw.get("sync", {})
    excludes = sync_raw.get("excludes", list(DEFAULT_EXCLUDES))
    # Mandatory excludes are merged in rather than trusted to the file, so that an
    # edited config can never cause the markers to be mirrored.
    merged = list(dict.fromkeys(list(excludes) + list(MANDATORY_EXCLUDES)))
    sync = SyncSettings(
        verify_after_write=bool(sync_raw.get("verify_after_write", True)),
        max_delete_ratio=float(sync_raw.get("max_delete_ratio", 0.05)),
        max_delete_files=int(sync_raw.get("max_delete_files", 1000)),
        excludes=tuple(merged),
    )
    return Config(
        writable_serial=str(raw.get("writable", {}).get("serial", "")),
        readable_serial=str(raw.get("readable", {}).get("serial", "")),
        sync=sync,
        source=path,
    )


def load(path: Path | None = None) -> Config:
    """Read the config, or fail telling the user to run `kopirka init`."""
    path = path or config_path()
    cfg = load_optional(path)
    if cfg is None:
        raise KopirkaError(
            f"no config at {path}",
            Exit.NOT_CONFIGURED,
            "run `kopirka init` with both drives plugged in",
        )
    if not cfg.complete and not fake_roots():
        roles = " and ".join(cfg.missing_roles)
        raise KopirkaError(
            f"the {roles} drive is not registered yet in {path}",
            Exit.NOT_CONFIGURED,
            "plug it in and run `kopirka init`, or fill in its serial by hand "
            "(`kopirka init --list` shows the serials of attached drives)",
        )
    return cfg


def save(cfg: Config, path: Path | None = None) -> Path:
    """Write the config, preserving nothing: kopirka owns this file."""
    path = path or config_path()
    # Follow a symlink rather than replacing it: the config may well live
    # somewhere the user chose, with ~/.config/kopirka pointing at it.
    if path.is_symlink():
        path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    excludes = "\n".join(f'    "{p}",' for p in cfg.sync.excludes)
    text = f"""# Written by kopirka. Serial numbers identify the drives themselves,
# so this file is portable between machines.

[writable]
serial = "{cfg.writable_serial}"

[readable]
serial = "{cfg.readable_serial}"

[sync]
verify_after_write = {str(cfg.sync.verify_after_write).lower()}
max_delete_ratio = {cfg.sync.max_delete_ratio}
max_delete_files = {cfg.sync.max_delete_files}
excludes = [
{excludes}
]
"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return path


def with_serials(cfg: Config | None, writable: str, readable: str) -> Config:
    base = cfg or Config(PLACEHOLDER_SERIAL, PLACEHOLDER_SERIAL)
    return replace(base, writable_serial=writable, readable_serial=readable)


def fake_roots() -> tuple[Path, Path] | None:
    """Stand-in directories used instead of real drives, for tests and development.

    Both variables must be set; setting one alone is a mistake worth reporting
    rather than silently half-honouring.
    """
    w = os.environ.get("KOPIRKA_WRITABLE_PATH")
    r = os.environ.get("KOPIRKA_READABLE_PATH")
    if not w and not r:
        return None
    if not (w and r):
        raise KopirkaError(
            "KOPIRKA_WRITABLE_PATH and KOPIRKA_READABLE_PATH must both be set",
            Exit.USAGE,
        )
    return Path(w), Path(r)
