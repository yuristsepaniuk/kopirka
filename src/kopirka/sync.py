"""Orchestration: the sequence that turns two drives into a mirror.

Order matters here, and the reasons are not all obvious:

  * the drives are located and mounted before anything is read, so an absent
    drive is reported as itself rather than as a failure of something later;
  * watermarks are checked before a single byte is written, because "these two
    drives are not a pair" is a question you want answered early;
  * free space is checked after the plan is built and before the first write, so
    a drive that cannot hold the result is never left half-filled;
  * deletions happen last, after every copy has succeeded. If a copy fails, the
    old file on the replica is still the best thing we have.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import catalog, config, copier, devices, watermark
from . import plan as planning
from .catalog import FileState
from .copier import VerificationError
from .db import SIDE_R, SIDE_W, Database, Pair, now
from .devices import Drive
from .errors import Exit, KopirkaError
from .hashing import hash_file
from .report import Reporter, human_bytes, human_count


@dataclass
class Context:
    """Everything a command needs after the drives have been found and mounted."""

    cfg: config.Config
    db: Database
    pair: Pair
    writable: Drive
    readable: Drive
    w_root: Path
    r_root: Path
    w_mark: watermark.Watermark | None
    r_mark: watermark.Watermark | None
    pair_is_new: bool


@dataclass
class Outcome:
    run_id: int
    status: str
    exit_code: int
    copied: int = 0
    updated: int = 0
    repaired: int = 0
    deleted: int = 0
    deferred: int = 0
    foreign: int = 0
    errors: int = 0
    bytes: int = 0
    generation: int = 0
    plan: planning.Plan = field(default_factory=planning.Plan)

    def summary(self) -> str:
        parts = [
            f"{human_count(self.copied)} copied",
            f"{human_count(self.updated)} updated",
        ]
        if self.repaired:
            parts.append(f"{human_count(self.repaired)} repaired")
        if self.deferred:
            parts.append(f"{human_count(self.deferred)} deletions deferred")
        else:
            parts.append(f"{human_count(self.deleted)} deleted")
        if self.foreign:
            parts.append(f"{human_count(self.foreign)} foreign")
        parts.append(f"{human_count(self.errors)} errors")
        return ", ".join(parts)


def prepare(cfg: config.Config, db: Database, *, need_write: bool) -> Context:
    """Find, mount and vouch for both drives."""
    writable, readable = devices.require_pair(cfg, need_write=need_write)
    w_root = writable.require_mounted()
    r_root = readable.require_mounted()

    w_mark = watermark.read(w_root)
    r_mark = watermark.read(r_root)
    watermark.check_role(w_mark, devices.WRITABLE)
    watermark.check_role(r_mark, devices.READABLE)
    pair_uuid, is_new = watermark.resolve_pair_uuid(w_mark, r_mark)
    if is_new:
        # Neither drive carries a watermark yet - which is the normal state
        # before the first successful sync, and after a `--dry-run` that
        # deliberately wrote nothing. Minting a fresh uuid every time would make
        # each run look like a different pair of drives and throw the catalog
        # away, so an existing row for these serials wins.
        known = db.pair_by_serials(writable.serial, readable.serial)
        if known is not None:
            pair_uuid, is_new = known.pair_uuid, False
    pair = db.ensure_pair(pair_uuid, writable.serial, readable.serial)

    return Context(
        cfg=cfg, db=db, pair=pair,
        writable=writable, readable=readable,
        w_root=w_root, r_root=r_root,
        w_mark=w_mark, r_mark=r_mark,
        pair_is_new=is_new,
    )


def _scan_both(
    ctx: Context, reporter: Reporter, *, hash_all: bool = False
) -> tuple[dict[str, FileState], dict[str, FileState], list[tuple[str, str]]]:
    known_w = ctx.db.load_side(ctx.pair.id, SIDE_W)
    known_r = ctx.db.load_side(ctx.pair.id, SIDE_R)

    def make_progress(label: str):
        def report(path: str, count: int, total_bytes: int) -> None:
            reporter.progress(f"scanning {label}: {human_count(count)} files, {human_bytes(total_bytes)}")
        return report

    w_state, w_stats = catalog.scan(
        ctx.w_root, ctx.cfg.sync.excludes, known_w, hash_all=hash_all,
        progress=make_progress("writable"),
    )
    r_state, r_stats = catalog.scan(
        ctx.r_root, ctx.cfg.sync.excludes, known_r, hash_all=hash_all,
        progress=make_progress("readable"),
    )
    reporter.done_progress()
    reporter.say(
        f"scanned: writable {human_count(w_stats.files)} files "
        f"({human_bytes(w_stats.bytes)}), replica {human_count(r_stats.files)} files "
        f"({human_bytes(r_stats.bytes)}); "
        f"{human_count(w_stats.hashed + r_stats.hashed)} hashed this pass"
    )
    return w_state, r_state, w_stats.skipped + r_stats.skipped


def _digest(states: dict[str, FileState], origins: dict[str, str] | None = None) -> str:
    return watermark.catalog_digest(catalog.digest_entries(states, origins))


def _stamp(ctx: Context, generation: int, w_digest: str, r_digest: str, reporter: Reporter) -> None:
    """Record the generation on both drives so any machine can read it."""
    stamp = now()
    for role, root, serial, digest in (
        (devices.WRITABLE, ctx.w_root, ctx.writable.serial, w_digest),
        (devices.READABLE, ctx.r_root, ctx.readable.serial, r_digest),
    ):
        mark = watermark.Watermark(
            role=role,
            pair_uuid=ctx.pair.pair_uuid,
            drive_serial=serial,
            generation=generation,
            synced_at=stamp,
            catalog_digest=digest,
        )
        try:
            watermark.write(root, mark)
            watermark.write_marker(root, role)
        except OSError as exc:
            reporter.warn(f"could not write the watermark on the {role} drive: {exc}")


def synchronise(
    cfg: config.Config,
    db: Database,
    reporter: Reporter,
    *,
    dry_run: bool = False,
    adopt: bool = False,
    verify_writes: bool | None = None,
) -> Outcome:
    verify_writes = cfg.sync.verify_after_write if verify_writes is None else verify_writes

    ctx = prepare(cfg, db, need_write=not dry_run)
    db.mark_stale_runs()
    run_id = db.start_run(ctx.pair.id, "sync --dry-run" if dry_run else "sync")

    w_state, r_state, skipped = _scan_both(ctx, reporter)
    for path, reason in skipped:
        reporter.warn(f"skipped {path}: {reason}")

    origins = catalog.resolve_origins(r_state, w_state, adopt=adopt)
    work = planning.build(w_state, r_state, origins)
    owned = sum(1 for p in r_state if origins.get(p) == "kopirka")

    reporter.say(
        f"plan: {human_count(len(work.copies))} to copy, "
        f"{human_count(len(work.updates))} to update, "
        f"{human_count(len(work.repairs))} to repair, "
        f"{human_count(len(work.deletes))} to delete, "
        f"{human_count(len(work.foreign))} foreign "
        f"({human_bytes(work.bytes_to_write)} to write)"
    )
    for item in work.repairs:
        reporter.warn(f"replica copy of {item.path} changed outside kopirka; recopying")

    # Space check: overwriting a file releases its old blocks, so count those.
    reclaimed = sum(
        r_state[item.path].size
        for item in work.updates + work.repairs
        if item.path in r_state
    )
    available = ctx.readable.free_bytes() + reclaimed
    if work.bytes_to_write > available:
        db.finish_run(run_id, "failed", int(Exit.ERRORS), note="not enough space")
        raise KopirkaError(
            f"the replica needs {human_bytes(work.bytes_to_write)} but only "
            f"{human_bytes(available)} is available",
            Exit.ERRORS,
            "nothing was written; free space on the replica or remove files "
            "from the working drive",
        )

    verdict = planning.judge_deletions(
        work, owned, cfg.sync.max_delete_ratio, cfg.sync.max_delete_files
    )

    if dry_run:
        _report_dry_run(work, verdict, reporter)
        # The catalog is a cache, not part of the drives: recording the hashes we
        # just computed costs nothing and saves rereading everything for real.
        db.replace_side(ctx.pair.id, SIDE_W, catalog.to_entries(w_state), run_id)
        db.replace_side(ctx.pair.id, SIDE_R, catalog.to_entries(r_state, origins), run_id)
        db.finish_run(
            run_id, "ok", int(Exit.OK), note="dry run; drives untouched",
            copied=len(work.copies), updated=len(work.updates),
            repaired=len(work.repairs), deleted=len(work.deletes),
            foreign_seen=len(work.foreign), bytes=work.bytes_to_write,
        )
        return Outcome(
            run_id=run_id, status="ok", exit_code=int(Exit.OK),
            copied=len(work.copies), updated=len(work.updates),
            repaired=len(work.repairs), deleted=len(work.deletes),
            deferred=len(work.deletes) if verdict.deferred else 0,
            foreign=len(work.foreign), bytes=work.bytes_to_write,
            generation=ctx.pair.generation, plan=work,
        )

    final_r = dict(r_state)
    final_origins = dict(origins)
    actions: list[tuple[str, str, int | None, str | None, str | None]] = []
    counts = {"copy": 0, "update": 0, "repair": 0, "delete": 0}
    errors = 0
    written_bytes = 0

    transfers = work.transfers
    for index, item in enumerate(transfers, start=1):
        reporter.progress(
            f"{item.kind} {index}/{len(transfers)} "
            f"({index * 100 // max(len(transfers), 1)}%) {item.path}"
        )
        try:
            result = copier.copy_file(
                ctx.w_root / item.path, ctx.r_root / item.path, verify=verify_writes
            )
        except (OSError, VerificationError) as exc:
            errors += 1
            actions.append(("error", item.path, item.size, None, str(exc)))
            reporter.done_progress()
            reporter.error(f"{item.path}: {exc}")
            continue

        counts[item.kind] += 1
        written_bytes += result.size
        final_r[item.path] = FileState(
            path=item.path,
            size=result.size,
            mtime_ns=result.mtime_ns,
            sha256=result.sha256,
            origin="kopirka",
            rehashed=True,
            changed=False,
        )
        final_origins[item.path] = "kopirka"
        actions.append((item.kind, item.path, result.size, result.sha256, None))
    reporter.done_progress()

    deferred = 0
    if verdict.deferred:
        deferred = len(work.deletes)
        actions.extend(
            ("delete_pending", item.path, item.size, item.sha256, verdict.reason)
            for item in work.deletes
        )
    else:
        for item in work.deletes:
            try:
                copier.delete_file(ctx.r_root / item.path)
            except OSError as exc:
                errors += 1
                actions.append(("error", item.path, item.size, None, f"delete failed: {exc}"))
                continue
            counts["delete"] += 1
            final_r.pop(item.path, None)
            final_origins.pop(item.path, None)
            actions.append(("delete", item.path, item.size, item.sha256, None))
        if work.deletes:
            copier.prune_empty_dirs(ctx.r_root, [i.path for i in work.deletes])

    db.replace_side(ctx.pair.id, SIDE_W, catalog.to_entries(w_state), run_id)
    db.replace_side(ctx.pair.id, SIDE_R, catalog.to_entries(final_r, final_origins), run_id)
    db.add_actions(run_id, actions)

    clean = errors == 0 and not verdict.deferred
    generation = ctx.pair.generation
    if clean:
        generation = db.bump_generation(ctx.pair.id)
        _stamp(ctx, generation, _digest(w_state), _digest(final_r, final_origins), reporter)
    else:
        # The replica is not in its final state, so the generation stays put:
        # `status` must keep saying the replica is behind until it really is not.
        _ensure_watermarks(ctx, reporter)

    if errors:
        status, code = "failed", int(Exit.ERRORS)
    elif verdict.deferred:
        status, code = "awaiting_confirm", int(Exit.AWAITING_CONFIRM)
    else:
        status, code = "ok", int(Exit.OK)

    db.finish_run(
        run_id, status, code, note=verdict.reason,
        copied=counts["copy"], updated=counts["update"], repaired=counts["repair"],
        deleted=counts["delete"], foreign_seen=len(work.foreign), errors=errors,
        bytes=written_bytes,
    )

    outcome = Outcome(
        run_id=run_id, status=status, exit_code=code,
        copied=counts["copy"], updated=counts["update"], repaired=counts["repair"],
        deleted=counts["delete"], deferred=deferred, foreign=len(work.foreign),
        errors=errors, bytes=written_bytes, generation=generation, plan=work,
    )
    _report_outcome(outcome, verdict, reporter)
    return outcome


def _ensure_watermarks(ctx: Context, reporter: Reporter) -> None:
    """Make sure both drives carry a watermark, without claiming a new generation."""
    for role, root, serial, mark in (
        (devices.WRITABLE, ctx.w_root, ctx.writable.serial, ctx.w_mark),
        (devices.READABLE, ctx.r_root, ctx.readable.serial, ctx.r_mark),
    ):
        if mark is not None:
            continue
        try:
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
        except OSError as exc:
            reporter.warn(f"could not write the watermark on the {role} drive: {exc}")


def _report_dry_run(work: planning.Plan, verdict: planning.DeletionVerdict, reporter: Reporter) -> None:
    reporter.say()
    if work.is_empty:
        reporter.say("the replica is already identical; nothing to do")
    for item in work.transfers:
        reporter.say(f"  {item.kind:<7} {item.path}  ({human_bytes(item.size)})")
    for item in work.deletes:
        reporter.say(f"  delete  {item.path}  ({human_bytes(item.size)})")
    for item in work.foreign:
        reporter.say(f"  foreign {item.path}  (left untouched)")
    if verdict.deferred:
        reporter.say()
        reporter.say(f"note: {verdict.reason} - a real run would defer them for `kopirka confirm`")
    reporter.say()
    reporter.say("dry run: the drives were not touched (the catalog was updated)")


def _report_outcome(outcome: Outcome, verdict: planning.DeletionVerdict, reporter: Reporter) -> None:
    reporter.say()
    reporter.say(outcome.summary())
    if outcome.foreign:
        reporter.say(
            f"{human_count(outcome.foreign)} file(s) on the replica were not placed by "
            "kopirka and were left untouched"
        )
    if verdict.deferred:
        reporter.say()
        reporter.say(f"{verdict.reason}.")
        reporter.say("Deletions deferred. Nothing was removed.")
        reporter.say(f"  inspect: kopirka log {outcome.run_id}")
        reporter.say(f"  apply:   kopirka confirm {outcome.run_id}")
        reporter.say(f"  discard: kopirka confirm {outcome.run_id} --reject")
        reporter.notify(
            "kopirka: deletions deferred",
            f"{outcome.deferred} deletions await confirmation (run {outcome.run_id})",
            urgency="critical",
        )
    elif outcome.errors:
        reporter.notify("kopirka: finished with errors", outcome.summary(), urgency="critical")
    else:
        reporter.notify(f"kopirka: replica up to date (generation {outcome.generation})", outcome.summary())


def confirm(
    cfg: config.Config,
    db: Database,
    reporter: Reporter,
    run_id: int | None = None,
    *,
    reject: bool = False,
) -> Outcome:
    """Carry out, or discard, deletions that a previous sync deferred.

    Every deferred deletion is re-checked against the drives before it is carried
    out: the file must still be gone from the working drive, and the file on the
    replica must still be exactly what we recorded. Time passes between `sync` and
    `confirm`, and replaying a stale plan over changed drives is precisely the
    kind of mistake the threshold existed to prevent.
    """
    row = db.run(run_id) if run_id else db.awaiting_confirm()
    if row is None:
        raise KopirkaError(
            "no run is awaiting confirmation", Exit.USAGE, "see `kopirka history`"
        )
    if row["status"] != "awaiting_confirm":
        raise KopirkaError(
            f"run {row['id']} is not awaiting confirmation (status: {row['status']})",
            Exit.USAGE,
        )
    run_id = int(row["id"])
    pending = db.actions(run_id, "delete_pending")

    if reject:
        db.clear_actions(run_id, "delete_pending")
        db.finish_run(run_id, "ok", int(Exit.OK), note="deletions discarded by the user")
        reporter.say(f"discarded {human_count(len(pending))} deferred deletions from run {run_id}")
        return Outcome(run_id=run_id, status="ok", exit_code=int(Exit.OK))

    ctx = prepare(cfg, db, need_write=True)
    confirm_run = db.start_run(ctx.pair.id, f"confirm {run_id}")

    deleted: list[str] = []
    actions: list[tuple[str, str, int | None, str | None, str | None]] = []
    errors = 0

    for index, action in enumerate(pending, start=1):
        path = action["path"]
        reporter.progress(f"deleting {index}/{len(pending)} {path}")
        source = ctx.w_root / path
        target = ctx.r_root / path

        if source.exists():
            actions.append(("skip", path, action["size"], None, "reappeared on the working drive"))
            continue
        if not target.exists():
            deleted.append(path)  # already gone; drop it from the catalog anyway
            actions.append(("skip", path, action["size"], None, "already absent from the replica"))
            continue
        recorded = action["sha256"]
        if recorded:
            try:
                current = hash_file(target)
            except OSError as exc:
                errors += 1
                actions.append(("error", path, action["size"], None, f"cannot read: {exc}"))
                continue
            if current != recorded:
                actions.append(
                    ("skip", path, action["size"], current, "replica copy changed since the sync")
                )
                continue
        try:
            copier.delete_file(target)
        except OSError as exc:
            errors += 1
            actions.append(("error", path, action["size"], None, f"delete failed: {exc}"))
            continue
        deleted.append(path)
        actions.append(("delete", path, action["size"], recorded, None))
    reporter.done_progress()

    if deleted:
        copier.prune_empty_dirs(ctx.r_root, deleted)
        db.forget_paths(ctx.pair.id, SIDE_R, deleted)

    skipped = sum(1 for a in actions if a[0] == "skip")
    db.add_actions(confirm_run, actions)
    db.clear_actions(run_id, "delete_pending")
    db.finish_run(
        run_id, "ok", int(Exit.OK),
        note=f"deletions confirmed by run {confirm_run}",
    )

    status = "failed" if errors else "ok"
    code = int(Exit.ERRORS) if errors else int(Exit.OK)
    generation = ctx.pair.generation
    if not errors:
        w_entries = db.load_side(ctx.pair.id, SIDE_W)
        r_entries = db.load_side(ctx.pair.id, SIDE_R)
        generation = db.bump_generation(ctx.pair.id)
        _stamp(
            ctx, generation,
            watermark.catalog_digest((e.path, e.size, e.sha256) for e in w_entries.values()),
            watermark.catalog_digest(
                (e.path, e.size, e.sha256)
                for e in r_entries.values()
                if e.origin != "foreign"
            ),
            reporter,
        )
    db.finish_run(confirm_run, status, code, deleted=len(deleted), errors=errors)

    reporter.say(
        f"deleted {human_count(len(deleted))}, skipped {human_count(skipped)}, "
        f"errors {human_count(errors)}"
    )
    if skipped:
        reporter.say("skipped entries are listed in: kopirka log " + str(confirm_run))
    return Outcome(
        run_id=confirm_run, status=status, exit_code=code,
        deleted=len(deleted), errors=errors, generation=generation,
    )
