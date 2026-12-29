# kopirka — development plan

Mirrors a working USB flash drive (`writable`) onto a replica drive (`readable`),
using a SQLite catalog for state and watermark files on the drives themselves.

## 1. What it does

One drive is the working drive: photos and documents get written to it, organised in
folders. The second is a replica, plugged in from time to time. `kopirka sync` brings the
replica in line with the working drive: new files are copied, changed files overwritten,
deleted files removed. Every transferred file is confirmed by sha256, every run is
journaled, and bulk deletions require explicit confirmation.

## 2. Three levels of memory

This is the central design decision; everything else follows from it.

| Level | Where | Holds | Can it be lost? |
|---|---|---|---|
| **Truth** | The drives themselves | The files | No — this *is* the data |
| **Catalog** | SQLite on the machine, `~/.local/state/kopirka/kopirka.db` | Path, size, mtime and sha256 of every file on every side, plus run history | Yes. Rebuilt by `kopirka scan` |
| **Watermark** | `.kopirka/watermark.json` on each drive | Role, pair id, generation counter, when and by what it was last synced | Yes. Rewritten by the next sync |

**The catalog is a cache and a journal, not the source of truth.** Any disagreement
between catalog and reality is resolved in favour of the drives. The database can be
deleted at any time without breaking anything.

### Why a catalog

Without one there is nothing to compare a drive against except the other drive, which
forces you to trust size and mtime. The catalog stores sha256, so decisions are made on
content:

- **mtime stops being the truth.** It becomes only a cheap trigger meaning "look closer".
  If size and mtime match the catalog entry, the file has not changed since last time and
  its hash is taken from the catalog. If they do not match, the file is read and rehashed —
  and it may turn out the content is identical and only the timestamp moved (which happens
  after copying from a camera or editing tags), in which case nothing is copied.
- **Verification stops being self-confirming.** The hash lives in the database, so
  `kopirka verify` can reread the file a week later, in a different session, and compare
  against the recorded value. Every read that exists to find out what is *on the drive* -
  the read-back after a copy, and every read during `verify` or `scan` - issues
  `os.posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED)` first, so the kernel's copy of what we
  just wrote cannot answer on the drive's behalf. This is easy to get wrong and easy to
  miss: a verification pass that reads cached pages looks like it works, and is measurably
  faster than the hardware can possibly be.
- **"Foreign file" becomes expressible.** A file on the replica that is absent from the
  catalog was not put there by this program. That distinction is now computed rather than
  bookkept by hand.
- **"Corrupted" becomes expressible.** A file on the replica that *is* in the catalog but
  whose hash has changed was either edited by someone or is a sign of a failing drive. It
  is repaired by recopying. Note the exact wording of what a catalog row means: the last
  state kopirka *confirmed good*, not the last state it happened to see. So `verify` does
  not overwrite the recorded hash of a file it has just declared corrupted - that would
  erase the evidence, letting the next verification call the damaged file healthy.

### Why watermarks

The catalog lives on one particular machine. On a second machine it is empty, so the
program has no way to know whether the replica is current. Watermarks make the pair of
drives self-describing: the generation counter is recorded on the hardware itself and can
be read without any database.

`<drive>/.kopirka/watermark.json`:

```json
{
  "role": "readable",
  "pair_uuid": "6b1f…",
  "drive_serial": "1A2B3C…",
  "generation": 42,
  "synced_at": "2026-12-29T14:03:11+03:00",
  "catalog_digest": "sha256:9ac4…",
  "kopirka_version": "0.1.0"
}
```

`generation` counts successful syncs of the pair. After a sync it is equal on both drives;
if the working drive says 43 and the replica says 42, the replica is exactly one sync
behind. `catalog_digest` is the sha256 of the sorted `(path, size, sha256)` list — a
fingerprint of the whole tree. Equal digests on both drives mean the contents are
guaranteed identical.

What this buys:

- `kopirka status` on any machine, with an empty database, can still answer truthfully:
  "replica is current" or "replica is N syncs behind, as of <date>".
- **A check that these two drives are actually a pair.** If `pair_uuid` differs, the
  program stops. This guards against a third drive with a doctored config, or a drive
  restored from somebody else's image. The serial number answers "which piece of hardware
  is this"; the watermark answers "do these two work together".
- Diagnosis without the program: the watermark is plain JSON, readable in Notepad on any
  machine.

Plus human-readable markers in the drive root — the digital equivalent of a sticker on the
case:

```
_REPLICA_DO_NOT_WRITE.txt     on readable
_WORKING_DRIVE.txt            on writable
```

The `.kopirka/` directory and both of these files are **always excluded from mirroring** —
otherwise the working drive's watermark would overwrite the replica's.

## 3. Decisions taken

| Question | Decision | Why |
|---|---|---|
| Copy model | File-level mirror | Incremental: a repeat sync takes minutes, not two hours |
| State | SQLite on the machine + watermarks on the drives | See section 2 |
| Copying | Own code in Python | The file is read once and sha256 computed on the fly; written to a temporary file and renamed atomically. No scraping of another tool's text output, no dependency. rsync's delta transfer is useless for photos on USB anyway |
| Drive identification | USB serial number, cross-checked against `pair_uuid` in the watermark | A serial cannot be forged by copying files; the watermark confirms the two belong together |
| Filesystem | exFAT on both | Readable on Windows, macOS, cameras and TVs |
| Deletions | Applied automatically, but deferred for `kopirka confirm` once they cross a threshold | Guards against "deleted a folder, it vanished everywhere" and against syncing from a corrupted filesystem |
| Foreign files on readable | Left untouched, reported in the run summary and in `status` | Nothing foreign is ever lost |
| Verification | sha256 of every transferred file immediately, plus `kopirka verify` for a full pass | A full 115 GB verification is hours of reading; not needed every time |
| Invocation | CLI only | Consequence: **no udev rule and no root required at all** |
| Privileges | Everything runs as the ordinary user | Mounting via `udisksctl` (polkit), no sudo |
| Language | Python 3.11+, standard library only | `sqlite3`, `hashlib`, `tomllib` are built in. External calls: `udisksctl`, `notify-send` |

## 4. Commands

```
kopirka init        identify the drives, write the config, place watermarks
kopirka status      drive state, whether the replica is current, last run summary
kopirka sync        synchronise            [--dry-run] [--adopt] [--no-verify]
kopirka confirm     carry out deferred deletions           [--reject]
kopirka verify      full sha256 pass over both sides       [--fix]
kopirka scan        rebuild the catalog from scratch
kopirka history     recent runs
kopirka log [id]    details of one run
```

Exit codes: `0` success, `2` readable absent, `3` writable absent, `4` both absent,
`5` finished with errors, `6` another instance holds the lock, `7` deletions deferred and
awaiting `confirm`, `8` drives are not from the same pair, `9` not configured yet.
`status` returns the presence codes too, so a script can test for the replica without
parsing output.

### When readable is not plugged in

Checking for the drives is the first thing every command does, before any work:

```
$ kopirka sync
readable drive (serial 1A2B3C…) is not plugged in. Nothing to synchronise.
$ echo $?
2
```

### What `status` looks like

```
role      label     serial           state         mountpoint              space
writable  WRITABLE  E0D55EA5…108B    present       /run/media/yu/WRITABLE  48.2 / 115.0 GB
readable  READABLE  1A2B3C…          absent        —                       —

Replica: generation 42 from 2026-12-27 21:14 - up to date.
Pending: 15 to copy (1.0 GB), 2 to re-check, 3 foreign (untouched).
Catalog: 18,431 files, 48.2 GB. Last full verification 2026-12-01 (28 days ago).
Foreign files on the replica: 0.
Last run: #57 sync, 2026-12-27 21:14, 142 copied, 3 deleted, 0 errors.
```

The `Pending` line matters more than it looks. The generation counter records the state at
the last sync, so on its own it would call a replica "up to date" however much the working
drive has filled up since - the digests did agree, just not now. So when both drives are
present `status` walks both trees by name, size and timestamp - reading no file contents,
which keeps it instant even on a full drive - and reports what a sync would actually do.
It is honest about the one thing it cannot settle: files that share a path and a size but
not a timestamp are counted as `to re-check`, because only hashing can say whether the
bytes moved along with the clock.

## 5. Database schema

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE schema_version (version INTEGER NOT NULL);

CREATE TABLE pair (
    id          INTEGER PRIMARY KEY,
    pair_uuid   TEXT NOT NULL UNIQUE,
    w_serial    TEXT NOT NULL,
    r_serial    TEXT NOT NULL,
    generation  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

-- Catalog: the last confirmed state of every file on every side.
CREATE TABLE file (
    pair_id   INTEGER NOT NULL REFERENCES pair(id) ON DELETE CASCADE,
    side      TEXT    NOT NULL CHECK (side IN ('w', 'r')),
    path      TEXT    NOT NULL,            -- relative path, '/' as separator
    size      INTEGER NOT NULL,
    mtime_ns  INTEGER NOT NULL,
    sha256    TEXT,                        -- NULL = not hashed yet
    hashed_at TEXT,
    seen_at   TEXT    NOT NULL,
    seen_run  INTEGER,
    origin    TEXT    NOT NULL DEFAULT 'kopirka'
              CHECK (origin IN ('kopirka', 'foreign')),
    PRIMARY KEY (pair_id, side, path)
) WITHOUT ROWID;

CREATE INDEX file_by_hash ON file (pair_id, sha256);

CREATE TABLE run (
    id            INTEGER PRIMARY KEY,
    pair_id       INTEGER REFERENCES pair(id),
    command       TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,  -- running|ok|failed|aborted|awaiting_confirm|blocked
    copied        INTEGER NOT NULL DEFAULT 0,
    updated       INTEGER NOT NULL DEFAULT 0,
    deleted       INTEGER NOT NULL DEFAULT 0,
    repaired      INTEGER NOT NULL DEFAULT 0,
    foreign_seen  INTEGER NOT NULL DEFAULT 0,
    errors        INTEGER NOT NULL DEFAULT 0,
    bytes         INTEGER NOT NULL DEFAULT 0,
    exit_code     INTEGER,
    note          TEXT
);

-- Per-file audit trail: what was done, and what is deferred until confirm.
CREATE TABLE action (
    id      INTEGER PRIMARY KEY,
    run_id  INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    kind    TEXT NOT NULL,  -- copy|update|repair|delete|delete_pending|foreign|error|skip
    path    TEXT NOT NULL,
    size    INTEGER,
    sha256  TEXT,
    done_at TEXT,
    detail  TEXT
);

CREATE INDEX action_pending ON action (run_id, kind);
```

Catalog writes are batched at roughly 200 files per transaction: committing per file is far
too slow, and losing more than one batch on an interrupted run is not acceptable. An
interrupted run is left in state `running`; the next run marks it `aborted` and re-checks
the catalog against reality, which is cheap because size and mtime come from the directory
entries.

## 6. The `sync` algorithm

1. Read the config, locate devices by serial: `/dev/disk/by-id/usb-*<SERIAL>*-part1`.
2. A drive is missing → message, exit 2/3/4.
3. `flock` on `~/.local/state/kopirka/lock`; already held → exit 6.
4. Mount whatever is not mounted: `udisksctl mount -b /dev/sdX1`. The mountpoint is
   discovered with `findmnt`, never guessed from the label.
5. Read both watermarks. Mismatched `pair_uuid` → stop, exit 8. Check that readable is
   mounted read-write: after an unclean removal exFAT comes up read-only, in which case
   print a clear message and suggest `fsck.exfat`.
6. Open a `run` row with status `running`.
7. Walk writable. For each file compare `(size, mtime_ns)` against the catalog: a match
   means the hash is taken from the catalog; a mismatch means the file is read, sha256
   recomputed and the catalog updated.
8. Walk readable the same way. A file absent from the catalog is recorded as
   `origin='foreign'` and never enters the work plan.
9. Build the plan by comparing the two sides by hash:
   - on writable, absent on readable → **copy**
   - hashes differ → **update**
   - the replica's file is in the catalog but its on-disk hash changed → **repair**
   - absent on writable, present on readable with `origin='kopirka'` → **delete**
   - `origin='foreign'` → **foreign**: untouched, counted and reported
10. Check free space: total size of copies and updates against free space on readable. Not
    enough → stop before writing anything.
11. **Deletion threshold.** If deletions exceed `max_delete_ratio` (5% of the catalog by
    default) or `max_delete_files` (1000 by default), the copying still runs but deletions
    are recorded as `delete_pending`, the run ends in state `awaiting_confirm` and exits 7:
    ```
    4,812 files (26% of the replica) are scheduled for deletion — above the threshold.
    Deletions deferred.  Inspect: kopirka log 58
                         Apply:   kopirka confirm 58
                         Discard: kopirka confirm 58 --reject
    ```
12. Carry out copies, updates and repairs. For each file:
    - read in 1 MiB blocks, computing sha256 on the way;
    - write to `<name>.kopirka-tmp` next to the target, then `fsync`, then `os.replace`
      (atomic: pulling the drive mid-copy leaves the previous version intact);
    - apply the source mtime with `os.utime`;
    - if `verify_after_write`, issue `posix_fadvise(DONTNEED)`, reread what was written and
      compare sha256. On a mismatch the file is flagged as an error and the sync continues;
    - record in the catalog **the mtime that actually landed on exFAT after the write**
      (exFAT rounds timestamps to 10 ms). This is precisely why no `--modify-window` style
      fudge is needed any more: we compare a drive against our own catalog entry, not
      against the other drive.
13. Carry out deletions (or defer them, see 11).
14. Bump `generation`, compute `catalog_digest`, write watermarks to both drives, close the
    `run`, send `notify-send`, return the exit code.

### `confirm`

Deferred deletions are **re-checked against reality** before being carried out: the file
must still be absent from writable, and the file on readable must still match its recorded
hash. Time passes between `sync` and `confirm` and the drives may have changed, so blindly
replaying an old plan is not acceptable.

## 7. Repository layout

```
kopirka/
├── pyproject.toml              entry point: kopirka = kopirka.cli:main
├── README.md
├── LICENSE                     MIT
├── .gitignore
├── config.example.toml
├── docs/PLAN.md                this file
├── src/kopirka/
│   ├── cli.py                  argparse, subcommands, status output, exit codes
│   ├── config.py               ~/.config/kopirka/config.toml (tomllib)
│   ├── db.py                   schema, migrations, batched transactions
│   ├── devices.py              lookup by serial, mounting, free space
│   ├── watermark.py            read/write .kopirka/watermark.json, catalog_digest
│   ├── catalog.py              tree walk, catalog reconciliation, excludes
│   ├── plan.py                 plan building: copy/update/repair/delete/foreign
│   ├── copier.py               copy with on-the-fly hashing and read-back verification
│   ├── sync.py                 orchestration: sync and confirm
│   ├── verify.py               full verification pass, catalog rebuild
│   ├── hashing.py              sha256, and dropping the page cache before a read-back
│   ├── report.py               output formatting, progress, notify-send
│   ├── locking.py              flock
│   └── errors.py               exit codes
└── tests/
    └── test_kopirka.py         standard-library unittest, no hardware needed
```

### Config

```toml
[writable]
serial = "E0D55EA57491F85059C8108B"

[readable]
serial = "FILL-ME-IN"           # kopirka init fills this in

[sync]
verify_after_write = true
max_delete_ratio   = 0.05       # >5% of the catalog deleted → wait for confirm
max_delete_files   = 1000
excludes = [
  ".kopirka/", "_REPLICA_DO_NOT_WRITE.txt", "_WORKING_DRIVE.txt",
  "System Volume Information/",                           # Windows
  ".Trash-*/",                                            # GNOME
  ".fseventsd/", ".Spotlight-V100/", ".TemporaryItems/",  # macOS
  "lost+found/", "*.kopirka-tmp",
]
```

Serial numbers are a property of the drives, so one config works on any machine. The
database is not: on a new machine it starts empty, see section 10.

### Developing without the drives

Device lookup and mounting live only in `devices.py`. Setting `KOPIRKA_WRITABLE_PATH` and
`KOPIRKA_READABLE_PATH` bypasses the device layer and synchronises two ordinary
directories; `KOPIRKA_CONFIG` and `KOPIRKA_STATE_DIR` redirect the config and the catalog.
The whole test suite runs that way, with no hardware involved:

```bash
python3 -m unittest discover -s tests -t .
```

Tests use the standard library's `unittest` rather than pytest, so a fresh clone needs
nothing installed - the same reason the program itself has no dependencies.

## 8. Phases

| # | What | Done when |
|---|---|---|
| 0 | `git init`, package skeleton, `pyproject.toml`, `.gitignore`, MIT | `kopirka --help` works |
| 1 | `db.py`: schema, migrations, batched transactions | tests against a temporary database pass |
| 2 | `config.py`, `devices.py`, `watermark.py`, `kopirka init`, `kopirka status` | `status` correctly reports one drive present and the other absent; watermarks are written and read back |
| 3 | `catalog.py` and `kopirka scan` | the catalog builds from two stand-in directories; a second scan recomputes nothing |
| 4 | `plan.py` and `kopirka sync --dry-run` | all five decision kinds (copy/update/repair/delete/foreign) are reproduced by tests |
| 5 | `copier.py`, real `sync`, threshold and `confirm` | sync works between directories and then between drives; flipping a byte on the replica produces a repair; a bulk deletion is deferred |
| 6 | `verify`, `history`, `log`, `notify-send`, `--adopt` for an empty database | `verify` catches a flipped byte; on a machine with an empty database `--adopt` deletes nothing |
| 7 | README: drive preparation, installing on a second machine | everything installs from scratch by following the README |
|   | *Phases 0-7 are implemented and covered by the test suite.* | |
| 8 | *(optional)* catalog snapshot in `.kopirka/catalog.json.gz` on the drive, so a new machine need not rehash 115 GB | `scan --from-watermark` restores the catalog in seconds |
| 9 | *(optional)* `kopirka watch` — background watcher that notifies when both drives are present | — |

## 9. One-off drive preparation (manual, documented in the README)

Done once, destroys everything on the drive. Deliberately not built into the program: a
command that formats 128 GB is a grenade with the pin pulled lying next to the working
drive.

The current drive still carries the remains of a bootable image (GPT with a 200 MB EFI
partition plus exFAT). Reduce it to a single partition spanning the whole device:

```bash
# WARNING: /dev/sdX is wiped completely — check against lsblk first
sudo sgdisk --zap-all /dev/sdX
sudo sgdisk --new=1:0:0 --typecode=1:0700 /dev/sdX
sudo mkfs.exfat -L WRITABLE /dev/sdX1      # for the replica: -L READABLE
```

Labels are for human eyes and the file manager; sync direction is determined by the serial
number and the watermark, never by the label.

## 10. Installing on another machine

```bash
sudo apt install exfatprogs udisks2 libnotify-bin
git clone <repo> && cd kopirka
pip install --user .
kopirka init                 # finds the drives by serial, reads the watermarks
kopirka status               # reports whether the replica is current, from watermarks alone
kopirka sync --adopt         # first sync on a new machine: builds the catalog, deletes nothing
```

`--adopt` is required for the first run against an empty database. Without it the program
would see a full replica that is absent from the catalog and classify every file on it as
foreign.

## 11. Risks and limitations — stated plainly

- **Silent bit rot on writable is not caught in fast mode.** If size and mtime match the
  catalog, the file is not reread, and corruption slips through. That is what
  `kopirka verify` is for: it checks the contents of both sides against the recorded
  hashes. Worth running every couple of months; `status` shows how long it has been.
- **Nothing stops a human writing to the replica.** Read-only mounting and encryption were
  deliberately left out. Foreign files will not be deleted by the program, but neither can
  it protect them.
- **exFAT is not journaled.** A drive pulled during a write can come back read-only or with
  a damaged filesystem; `fsck.exfat` fixes it and the sync simply runs again. Atomic rename
  protects an individual file, not the filesystem itself.
- **The mirror is not byte-for-byte.** The replica may hold foreign files that are absent
  from writable — by decision, those are untouchable. `catalog_digest` covers only the
  files the program placed.
- **Files changing during a sync** can be copied half-written — but this will be noticed:
  the read-back verification will not match the hash computed during the write. The simple
  rule still applies: do not touch the drive while a sync is running.
- **The deletion threshold is not protection against malice**, only against your own
  mistakes and filesystem faults. Methodically deleting 100 files at a time never trips it.
