"""Command line interface.

Every command begins by establishing whether the drives are there, because that
is the single most common situation this tool meets. An absent replica is not an
error condition to be discovered three layers down - it is a plain sentence and a
specific exit code.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, catalog, config, devices, watermark
from . import plan as planning
from . import verify as verify_mod
from .db import Database
from .errors import Exit, KopirkaError
from .locking import exclusive
from .report import Reporter, human_age, human_bytes, human_count, table
from .sync import confirm as confirm_sync
from .sync import prepare, synchronise


def _load_config() -> config.Config:
    return config.load()


def _open_db() -> Database:
    return Database.open(config.db_path())


# --------------------------------------------------------------------- init


def _print_usb_table(reporter: Reporter) -> list[tuple[str, str, list[Path]]]:
    found = devices.list_usb_drives()
    if not found:
        reporter.say("no USB drives found")
        return found
    rows = [
        (str(i), serial, model, " ".join(p.name for p in parts))
        for i, (serial, model, parts) in enumerate(found, start=1)
    ]
    reporter.say(table(("#", "serial", "model", "partitions"), rows))
    return found


def cmd_init(args: argparse.Namespace, reporter: Reporter) -> int:
    existing = config.load_optional()

    if args.list:
        _print_usb_table(reporter)
        return int(Exit.OK)

    writable_serial = args.writable_serial
    readable_serial = args.readable_serial

    if not (writable_serial and readable_serial):
        found = _print_usb_table(reporter)
        if len(found) < 2:
            raise KopirkaError(
                "both drives must be plugged in to set kopirka up",
                Exit.NO_DRIVES,
                "plug in both drives, or pass --writable-serial and --readable-serial",
            )
        if not sys.stdin.isatty():
            raise KopirkaError(
                "cannot ask which drive is which without a terminal",
                Exit.USAGE,
                "pass --writable-serial and --readable-serial",
            )
        reporter.say()
        writable_serial = _ask_drive("working drive (the one you write to)", found)
        readable_serial = _ask_drive("replica drive", found, exclude=writable_serial)

    if writable_serial == readable_serial:
        raise KopirkaError("the two roles cannot be the same drive", Exit.USAGE)

    if existing and existing.complete and not args.force:
        same = (existing.writable_serial, existing.readable_serial) == (
            writable_serial,
            readable_serial,
        )
        if not same:
            raise KopirkaError(
                f"{config.config_path()} already names a different pair of drives",
                Exit.USAGE,
                "pass --force to replace it",
            )

    cfg = config.with_serials(existing, writable_serial, readable_serial)
    path = config.save(cfg)
    reporter.say(f"wrote {path}")

    # Stamp the drives now, so `status` on this or any other machine has
    # something to read even before the first sync.
    with _open_db() as db:
        try:
            ctx = prepare(cfg, db, need_write=True)
        except KopirkaError as exc:
            reporter.warn(f"{exc.message}; watermarks will be written by the first sync")
            return int(Exit.OK)
        for role, root, serial, mark in (
            (devices.WRITABLE, ctx.w_root, ctx.writable.serial, ctx.w_mark),
            (devices.READABLE, ctx.r_root, ctx.readable.serial, ctx.r_mark),
        ):
            if mark is None:
                watermark.write(
                    root,
                    watermark.Watermark(
                        role=role,
                        pair_uuid=ctx.pair.pair_uuid,
                        drive_serial=serial,
                        generation=ctx.pair.generation,
                    ),
                )
            watermark.write_marker(root, role)
        reporter.say(f"pair {ctx.pair.pair_uuid}, generation {ctx.pair.generation}")
    reporter.say("next: kopirka status, then kopirka sync --dry-run")
    return int(Exit.OK)


def _ask_drive(
    what: str, found: list[tuple[str, str, list[Path]]], exclude: str | None = None
) -> str:
    options = [f for f in found if f[0] != exclude]
    while True:
        answer = input(f"Which one is the {what}? [1-{len(found)}] ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(found):
            serial = found[int(answer) - 1][0]
            if serial == exclude:
                print("that is already the other role; pick a different drive")
                continue
            return serial
        print(f"enter a number between 1 and {len(found)}")
        if not options:
            raise KopirkaError("no drive left to choose", Exit.USAGE)


# ------------------------------------------------------------------- status


def _say_replica_state(
    reporter: Reporter,
    w_mark: watermark.Watermark | None,
    r_mark: watermark.Watermark | None,
    readable: devices.Drive,
    unregistered: tuple[str, ...],
    diff: planning.QuickDiff | None,
) -> None:
    if r_mark is None:
        if readable.mounted:
            reporter.say("Replica: no watermark yet - it has never been synced by kopirka.")
        elif not readable.present and devices.READABLE not in unregistered:
            reporter.say("Replica: not plugged in, so its state cannot be read.")
        return

    when = human_age(r_mark.synced_at)
    if w_mark is not None and w_mark.generation != r_mark.generation:
        behind = w_mark.generation - r_mark.generation
        reporter.say(
            f"Replica: generation {r_mark.generation} from {when}; working drive is at "
            f"{w_mark.generation} - {behind} sync(s) behind."
        )
        return

    if diff is not None and not diff.in_sync:
        # Deliberately not "up to date": the digests agreed when the sync ran,
        # and the working drive has changed since.
        reporter.say(
            f"Replica: generation {r_mark.generation} from {when}, and it matched the "
            "working drive at that point - but the working drive has changed since."
        )
        return

    if diff is not None:
        reporter.say(f"Replica: generation {r_mark.generation} from {when} - up to date.")
        return

    same_digest = (
        w_mark is not None
        and w_mark.catalog_digest is not None
        and w_mark.catalog_digest == r_mark.catalog_digest
    )
    detail = "digests agreed" if same_digest else "digests not cross-checked"
    reporter.say(
        f"Replica: generation {r_mark.generation} from {when} - up to date as of that "
        f"sync ({detail}); plug both drives in to check the current state."
    )


def _say_pending(reporter: Reporter, diff: planning.QuickDiff | None) -> None:
    if diff is None:
        return
    if diff.in_sync:
        extra = f" ({human_count(diff.foreign)} foreign)" if diff.foreign else ""
        reporter.say(f"Pending: nothing - names and sizes match on both drives{extra}.")
        return

    parts = []
    if diff.to_copy:
        parts.append(f"{human_count(diff.to_copy)} to copy ({human_bytes(diff.copy_bytes)})")
    if diff.to_update:
        parts.append(f"{human_count(diff.to_update)} to update")
    if diff.recheck:
        parts.append(f"{human_count(diff.recheck)} to re-check")
    if diff.to_delete:
        parts.append(f"{human_count(diff.to_delete)} to delete")
    if diff.foreign:
        parts.append(f"{human_count(diff.foreign)} foreign (untouched)")
    reporter.say("Pending: " + ", ".join(parts) + ".")
    if diff.recheck:
        reporter.say(
            "  File contents were not read, so `to re-check` only means a timestamp "
            "moved; whether the bytes moved too is settled by hashing during a sync."
        )
    reporter.say("  Run `kopirka sync --dry-run` for the exact list.")


def cmd_status(args: argparse.Namespace, reporter: Reporter) -> int:
    cfg = config.load_optional()
    if cfg is None:
        reporter.say(f"kopirka is not set up yet (no config at {config.config_path()})")
        reporter.say("run: kopirka init")
        return int(Exit.NOT_CONFIGURED)

    # A half-filled config is a normal state - you register the working drive
    # first and the replica when it turns up - so report what is known rather
    # than refusing to say anything.
    unregistered = () if config.fake_roots() else cfg.missing_roles

    writable, readable = devices.probe_pair(cfg)
    drives = []
    for drive in (writable, readable):
        if drive.present and not drive.mounted:
            try:
                drive = devices.mount(drive)
            except KopirkaError as exc:
                reporter.warn(exc.message)
        drives.append(drive)
    writable, readable = drives

    rows = []
    for drive in (writable, readable):
        usage = drive.usage()
        if drive.role in unregistered:
            state = "not registered"
        else:
            state = "present" if drive.present else "absent"
        rows.append(
            (
                drive.role,
                drive.label or "-",
                "-" if drive.role in unregistered else (drive.serial or "-"),
                state,
                str(drive.mountpoint) if drive.mountpoint else "-",
                f"{human_bytes(usage[0])} / {human_bytes(usage[1])}" if usage else "-",
            )
        )
    reporter.say(table(("role", "label", "serial", "state", "mountpoint", "space"), rows))
    reporter.say()

    marks = {}
    for drive in (writable, readable):
        marks[drive.role] = watermark.read(drive.mountpoint) if drive.mounted else None
    w_mark, r_mark = marks[devices.WRITABLE], marks[devices.READABLE]

    with _open_db() as db:
        pair = None
        for mark in (w_mark, r_mark):
            if mark is not None:
                pair = db.pair_by_uuid(mark.pair_uuid)
                if pair:
                    break
        if pair is None:
            pair = db.pair_by_serials(cfg.writable_serial, cfg.readable_serial)

        # The generation counter records the last sync, not the present moment,
        # so on its own it would claim a replica is current while the working
        # drive has filled up since. Walk both trees - names, sizes and
        # timestamps only, no file contents - to say what is actually pending.
        diff = None
        if writable.mounted and readable.mounted:
            reporter.progress("comparing the two drives...")
            try:
                w_quick, _w_bytes, _skipped = catalog.quick_scan(
                    writable.mountpoint, cfg.sync.excludes
                )
                r_quick, _r_bytes, _skipped = catalog.quick_scan(
                    readable.mountpoint, cfg.sync.excludes
                )
            except OSError as exc:
                reporter.done_progress()
                reporter.warn(f"could not compare the drives: {exc}")
            else:
                reporter.done_progress()
                known_r = db.load_side(pair.id, "r") if pair else {}
                diff = planning.quick_compare(w_quick, r_quick, known_r)

        _say_replica_state(reporter, w_mark, r_mark, readable, unregistered, diff)
        _say_pending(reporter, diff)

        if pair is None:
            reporter.say("Catalog: empty on this machine (it will be built by the first sync).")
        else:
            count, total = db.count_files(pair.id, "w")
            foreign = db.count_foreign(pair.id)
            reporter.say(
                f"Catalog: {human_count(count)} files, {human_bytes(total)} on the working drive."
            )
            last_verify = db.last_successful("verify")
            reporter.say(
                "Last full verification: "
                + (human_age(last_verify["finished_at"]) if last_verify else "never")
            )
            reporter.say(f"Foreign files on the replica: {human_count(foreign)}")

        last = db.last_run()
        if last is not None:
            reporter.say(
                f"Last run: #{last['id']} {last['command']}, "
                f"{human_age(last['finished_at'] or last['started_at'])}, "
                f"{last['copied']} copied, {last['deleted']} deleted, "
                f"{last['errors']} errors ({last['status']})"
            )
        pending = db.awaiting_confirm()
        if pending is not None:
            reporter.say()
            reporter.say(
                f"Run #{pending['id']} is waiting for you: {pending['note']}. "
                f"Apply with `kopirka confirm {pending['id']}`, "
                f"discard with `kopirka confirm {pending['id']} --reject`."
            )

    if unregistered:
        reporter.say()
        roles = " and ".join(unregistered)
        reporter.say(f"The {roles} drive has not been registered yet.")
        reporter.say("Plug it in and run `kopirka init` to bind it to this pair.")
        return int(Exit.NOT_CONFIGURED)

    if not writable.present and not readable.present:
        reporter.say()
        reporter.say("Neither drive is plugged in.")
        return int(Exit.NO_DRIVES)
    if not readable.present:
        reporter.say()
        reporter.say("Sync is not possible: the replica is not plugged in.")
        return int(Exit.NO_READABLE)
    if not writable.present:
        reporter.say()
        reporter.say("Sync is not possible: the working drive is not plugged in.")
        return int(Exit.NO_WRITABLE)
    return int(Exit.OK)


# --------------------------------------------------------------------- sync


def cmd_sync(args: argparse.Namespace, reporter: Reporter) -> int:
    cfg = _load_config()
    with exclusive(config.lock_path()), _open_db() as db:
        outcome = synchronise(
            cfg, db, reporter,
            dry_run=args.dry_run,
            adopt=args.adopt,
            verify_writes=False if args.no_verify else None,
        )
        return outcome.exit_code


def cmd_confirm(args: argparse.Namespace, reporter: Reporter) -> int:
    cfg = _load_config()
    with exclusive(config.lock_path()), _open_db() as db:
        outcome = confirm_sync(cfg, db, reporter, args.run_id, reject=args.reject)
        return outcome.exit_code


def cmd_verify(args: argparse.Namespace, reporter: Reporter) -> int:
    cfg = _load_config()
    with exclusive(config.lock_path()), _open_db() as db:
        report, code = verify_mod.full_verify(cfg, db, reporter)
        if args.fix and (report.divergent or report.corrupted):
            reporter.say()
            reporter.say("--fix: running a sync to bring the replica back in line")
            outcome = synchronise(cfg, db, reporter)
            return outcome.exit_code
        return code


def cmd_scan(args: argparse.Namespace, reporter: Reporter) -> int:
    cfg = _load_config()
    with exclusive(config.lock_path()), _open_db() as db:
        return verify_mod.rebuild_catalog(cfg, db, reporter)


# ------------------------------------------------------------------ history


def cmd_history(args: argparse.Namespace, reporter: Reporter) -> int:
    with _open_db() as db:
        runs = db.recent_runs(args.count)
        if not runs:
            reporter.say("no runs recorded yet")
            return int(Exit.OK)
        rows = [
            (
                f"#{run['id']}",
                run["command"],
                (run["finished_at"] or run["started_at"] or "")[:19].replace("T", " "),
                run["status"],
                str(run["copied"]),
                str(run["deleted"]),
                str(run["errors"]),
            )
            for run in runs
        ]
        reporter.say(
            table(("run", "command", "when", "status", "copied", "deleted", "errors"), rows)
        )
    return int(Exit.OK)


def cmd_log(args: argparse.Namespace, reporter: Reporter) -> int:
    with _open_db() as db:
        run = db.run(args.run_id) if args.run_id else db.last_run()
        if run is None:
            reporter.say("no such run")
            return int(Exit.USAGE)
        reporter.say(
            f"run #{run['id']}  {run['command']}  {run['status']}\n"
            f"started  {run['started_at']}\n"
            f"finished {run['finished_at'] or '-'}\n"
            f"copied {run['copied']}, updated {run['updated']}, repaired {run['repaired']}, "
            f"deleted {run['deleted']}, foreign {run['foreign_seen']}, errors {run['errors']}, "
            f"{human_bytes(run['bytes'])} written"
        )
        if run["note"]:
            reporter.say(f"note: {run['note']}")
        actions = db.actions(int(run["id"]))
        if actions:
            reporter.say()
            for action in actions:
                suffix = f"  ({action['detail']})" if action["detail"] else ""
                reporter.say(f"  {action['kind']:<14} {action['path']}{suffix}")
    return int(Exit.OK)


# --------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kopirka",
        description="Mirror a working USB flash drive onto a verified replica.",
    )
    parser.add_argument("--version", action="version", version=f"kopirka {__version__}")
    parser.add_argument("--quiet", action="store_true", help="only print warnings and errors")
    parser.add_argument("--no-notify", action="store_true", help="no desktop notifications")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_init = subparsers.add_parser("init", help="identify the drives and write the config")
    p_init.add_argument("--list", action="store_true", help="list attached USB partitions and exit")
    p_init.add_argument("--writable-serial", help="serial of the working drive")
    p_init.add_argument("--readable-serial", help="serial of the replica drive")
    p_init.add_argument("--force", action="store_true", help="replace an existing config")
    p_init.set_defaults(func=cmd_init)

    p_status = subparsers.add_parser("status", help="drive state and whether the replica is current")
    p_status.set_defaults(func=cmd_status)

    p_sync = subparsers.add_parser("sync", help="bring the replica in line with the working drive")
    p_sync.add_argument("--dry-run", action="store_true", help="show what would change, touch nothing")
    p_sync.add_argument(
        "--adopt", action="store_true",
        help="treat every file already on the replica as kopirka's own "
             "(first run against an empty catalog)",
    )
    p_sync.add_argument(
        "--no-verify", action="store_true",
        help="skip reading copied files back off the drive (faster, less certain)",
    )
    p_sync.set_defaults(func=cmd_sync)

    p_confirm = subparsers.add_parser("confirm", help="carry out deferred deletions")
    p_confirm.add_argument("run_id", nargs="?", type=int, help="run to confirm (default: the waiting one)")
    p_confirm.add_argument("--reject", action="store_true", help="discard the deletions instead")
    p_confirm.set_defaults(func=cmd_confirm)

    p_verify = subparsers.add_parser("verify", help="full sha256 pass over both drives")
    p_verify.add_argument("--fix", action="store_true", help="sync afterwards if the drives differ")
    p_verify.set_defaults(func=cmd_verify)

    p_scan = subparsers.add_parser("scan", help="rebuild the catalog from the drives")
    p_scan.set_defaults(func=cmd_scan)

    p_history = subparsers.add_parser("history", help="recent runs")
    p_history.add_argument("-n", "--count", type=int, default=10)
    p_history.set_defaults(func=cmd_history)

    p_log = subparsers.add_parser("log", help="details of one run")
    p_log.add_argument("run_id", nargs="?", type=int, help="run id (default: the last one)")
    p_log.set_defaults(func=cmd_log)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    reporter = Reporter(quiet=args.quiet, notify=not args.no_notify)
    try:
        return int(args.func(args, reporter))
    except KopirkaError as exc:
        reporter.done_progress()
        reporter.error(exc.message)
        if exc.hint:
            print(f"  {exc.hint}", file=sys.stderr)
        return int(exc.exit_code)
    except KeyboardInterrupt:
        reporter.done_progress()
        reporter.error("interrupted; the next run will re-check both drives")
        return int(Exit.ERRORS)


if __name__ == "__main__":
    raise SystemExit(main())
