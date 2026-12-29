# kopirka

Mirror a working USB flash drive onto a replica drive, verified by sha256.

You keep photos and documents on one flash drive. Now and then you plug in a
second one and run `kopirka sync`: the replica is brought in line with the
working drive - new files copied, changed files overwritten, deleted files
removed. Every transferred file is read back off the drive and checked against
the hash computed while writing it, every run is journaled, and a deletion large
enough to look like an accident is held back until you confirm it.

Runs entirely as your ordinary user: no root, no sudo, no udev rules, no daemon.

## How it decides what to do

Every file on either drive falls into exactly one of five outcomes:

| Outcome | Situation |
|---|---|
| **copy** | on the working drive, absent from the replica |
| **update** | on both, contents differ, the replica's copy is as kopirka left it |
| **repair** | on both, contents differ, and the replica's copy changed behind kopirka's back - edited by hand, or the first sign of a failing drive |
| **delete** | gone from the working drive, still on the replica, and kopirka put it there |
| **foreign** | on the replica only, and kopirka did not put it there - left strictly alone |

Decisions are made on content, never on timestamps. A catalog of sha256 hashes
lets kopirka tell "this file changed" from "this file's clock moved", so a photo
whose timestamp shifted after a tag edit is hashed once and then not copied at
all.

## State: three levels

| Level | Where | Can it be lost? |
|---|---|---|
| **Truth** - the files | the drives themselves | no, this *is* the data |
| **Catalog** - size, mtime and sha256 of every file, plus run history | `~/.local/state/kopirka/kopirka.db` | yes; rebuilt by `kopirka scan` |
| **Watermark** - role, pair id, generation counter | `.kopirka/watermark.json` on each drive | yes; rewritten by the next sync |

The catalog is a cache and a journal, not the source of truth. Every
disagreement between it and the drives is resolved in favour of the drives, so
deleting the database breaks nothing.

The watermark is what makes the pair self-describing. Because the generation
counter lives on the hardware, `kopirka status` can tell you whether the replica
is current on a machine that has never seen these drives before - and a drive
whose `pair_uuid` does not match stops the program before anything is written.

## Requirements

Linux, Python 3.11 or newer, and:

```bash
sudo apt install exfatprogs udisks2 libnotify-bin
```

`udisks2` is what lets kopirka mount the drives without root; `libnotify-bin`
provides the desktop notification and is optional.

## Install

kopirka is pure standard library, so there is nothing that actually needs
installing - the package only has to be importable. Pick whichever suits you.

**A launcher script**, if you would rather not install anything at all:

```bash
git clone https://github.com/yuristsepaniuk/kopirka.git ~/kopirka
install -Dm755 /dev/stdin ~/.local/bin/kopirka <<'EOF'
#!/bin/sh
export PYTHONPATH="$HOME/kopirka/src${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m kopirka.cli "$@"
EOF
```

**pipx**, for a proper isolated install:

```bash
sudo apt install pipx
git clone https://github.com/yuristsepaniuk/kopirka.git
sudo apt install pipx && pipx install ./kopirka
```

**A virtual environment**, if you prefer to manage it yourself:

```bash
sudo apt install python3-venv
python3 -m venv ~/.venv/kopirka && ~/.venv/kopirka/bin/pip install ./kopirka
```

The repository lives at <https://github.com/yuristsepaniuk/kopirka>.

Note that `pip install --user .` fails on current Debian and Ubuntu with
`externally-managed-environment`: PEP 668 reserves the system Python for
distribution packages. That is expected, not a fault in this package.

## One-off: preparing the drives

This destroys everything on the drive and is deliberately **not** built into the
program - a command that formats 128 GB has no business sitting next to your
working drive.

Find the device with `lsblk` and check it twice. Then, for each drive:

```bash
sudo sgdisk --zap-all /dev/sdX
sudo sgdisk --new=1:0:0 --typecode=1:0700 /dev/sdX
sudo mkfs.exfat -L WRITABLE /dev/sdX1     # on the replica: -L READABLE
```

exFAT keeps the drives readable on Windows, macOS, cameras and TVs. Labels are
for your eyes and your file manager only: sync direction is decided by the serial
number and the watermark, never by the label.

Put a physical sticker on each drive too. kopirka writes a matching note in the
root of each (`_WORKING_DRIVE.txt`, `_REPLICA_DO_NOT_WRITE.txt`).

## Setup

With both drives plugged in:

```bash
kopirka init        # pick which drive is which; writes ~/.config/kopirka/config.toml
kopirka status
kopirka sync --dry-run
kopirka sync
```

`kopirka init --list` prints the serial numbers of attached USB drives if you
would rather fill the config in by hand.

## Everyday use

```
kopirka status      drive state, what is pending, last run summary
kopirka sync        synchronise         [--dry-run] [--adopt] [--no-verify]
kopirka confirm     carry out deferred deletions         [--reject]
kopirka verify      full sha256 pass over both drives    [--fix]
kopirka scan        rebuild the catalog from the drives
kopirka history     recent runs
kopirka log [id]    details of one run
```

With both drives plugged in, `status` also reports what a sync would do, by walking both
trees by name, size and timestamp. It reads no file contents, so it stays instant on a full
drive - and it is the only thing that can tell you the replica has fallen behind, since the
generation counter only records how things stood at the last sync.

Run `kopirka verify` every month or two. A sync is deliberately fast and does not
reread files whose size and mtime are unchanged, so silent corruption on a drive
that never touched its own metadata is invisible to it. `verify` reads every byte
of both drives and is the only thing that can tell a failing drive from one that
is merely out of date; `status` shows how long it has been since the last one.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | success |
| 2 | the replica is not plugged in |
| 3 | the working drive is not plugged in |
| 4 | neither drive is plugged in |
| 5 | finished with errors |
| 6 | another instance is running |
| 7 | deletions deferred, awaiting `kopirka confirm` |
| 8 | the two drives are not from the same pair |
| 9 | not set up yet; run `kopirka init` |

## On a second machine

Serial numbers identify the drives themselves, so the config is portable; the
catalog is not, and starts empty.

```bash
git clone https://github.com/yuristsepaniuk/kopirka.git ~/kopirka      # then install, see above
kopirka init          # or copy ~/.config/kopirka/config.toml across
kopirka status        # reads the generation straight off the drives
kopirka sync          # builds the catalog: hours on a full drive, and copies nothing
```

A replica file that matches the working drive by path and content is recognised
as kopirka's own even with an empty catalog, so an ordinary first run on a new
machine does the right thing. Use `kopirka sync --adopt` if the replica also
holds files the working drive no longer has and you want them treated as
kopirka's - and therefore deletable - rather than as strangers.

## What this does not protect you from

- **Your own deletions.** The replica guards against a dying drive and against
  file corruption, not against your mistakes. The deletion threshold catches a
  wiped folder; it will not catch a hundred files deleted at a time, and is not
  meant to.
- **Anyone writing to the replica.** Read-only mounting and encryption were
  deliberately left out. Foreign files will not be deleted, but they cannot be
  protected either, and anything you change on a mirrored file is overwritten on
  the next run.
- **exFAT having no journal.** A drive pulled mid-write can come back read-only
  or damaged; `fsck.exfat` fixes it and the sync simply runs again. Copies are
  written to a temporary file and renamed atomically, which protects an
  individual file but not the filesystem itself.

## Development

No dependencies, standard library only.

```bash
python3 -m unittest discover -s tests -t .
```

The tests run against two ordinary directories standing in for the drives, via
`KOPIRKA_WRITABLE_PATH` and `KOPIRKA_READABLE_PATH`, so no hardware is involved.
The same variables are handy for trying things out by hand:

```bash
export KOPIRKA_WRITABLE_PATH=/tmp/w KOPIRKA_READABLE_PATH=/tmp/r
export KOPIRKA_CONFIG=/tmp/kopirka.toml KOPIRKA_STATE_DIR=/tmp/kopirka-state
```

The design and the reasoning behind it are in [docs/PLAN.md](docs/PLAN.md).

## License

MIT
