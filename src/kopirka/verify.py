"""Full verification and catalog rebuilding.

A sync is deliberately fast: a file whose size and mtime match the catalog is not
reread, so silent corruption on a drive that never changed its metadata slips
past. `verify` is the answer to that - it reads every byte of both drives and
compares against the recorded hashes.

It is the only thing that can tell a drive starting to fail from a drive that is
merely out of date, so `status` reports how long it has been since the last one.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import catalog, config, watermark
from .db import SIDE_R, SIDE_W, Database
from .errors import Exit
from .report import Reporter, human_bytes, human_count
from .sync import Context, prepare


@dataclass
class VerifyReport:
    checked: int = 0
    total_bytes: int = 0
    corrupted: list[tuple[str, str]] = field(default_factory=list)
    missing: list[tuple[str, str]] = field(default_factory=list)
    divergent: list[str] = field(default_factory=list)
    foreign: int = 0
    unreadable: list[tuple[str, str]] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not (self.corrupted or self.missing or self.divergent or self.unreadable)


def full_verify(
    cfg: config.Config, db: Database, reporter: Reporter
) -> tuple[VerifyReport, int]:
    """Reread both drives in full and compare against the catalog."""
    ctx = prepare(cfg, db, need_write=False)
    db.mark_stale_runs()
    run_id = db.start_run(ctx.pair.id, "verify")

    known_w = db.load_side(ctx.pair.id, SIDE_W)
    known_r = db.load_side(ctx.pair.id, SIDE_R)
    report = VerifyReport()

    def progress(label: str):
        def fn(path: str, count: int, total: int) -> None:
            reporter.progress(
                f"verifying {label}: {human_count(count)} files, {human_bytes(total)}"
            )
        return fn

    # from_device: the whole point of a verification pass is to learn what is
    # actually on the drive, so the page cache must not answer for it.
    w_state, w_stats = catalog.scan(
        ctx.w_root, cfg.sync.excludes, known_w, hash_all=True, from_device=True,
        progress=progress("writable"),
    )
    r_state, r_stats = catalog.scan(
        ctx.r_root, cfg.sync.excludes, known_r, hash_all=True, from_device=True,
        progress=progress("replica"),
    )
    reporter.done_progress()

    report.checked = w_stats.files + r_stats.files
    report.total_bytes = w_stats.bytes + r_stats.bytes
    report.unreadable = [("writable", p) for p, _ in w_stats.skipped]
    report.unreadable += [("replica", p) for p, _ in r_stats.skipped]

    for label, states, known in (("writable", w_state, known_w), ("replica", r_state, known_r)):
        for path, state in states.items():
            if state.known and state.changed:
                report.corrupted.append((label, path))
        for path in known:
            if path not in states:
                report.missing.append((label, path))

    origins = catalog.resolve_origins(r_state, w_state, adopt=False)
    report.foreign = sum(1 for o in origins.values() if o == "foreign")
    for path, source in w_state.items():
        target = r_state.get(path)
        if target is not None and target.sha256 != source.sha256:
            report.divergent.append(path)
        elif target is None:
            report.divergent.append(path)

    # A file found corrupted keeps its previously recorded hash. The catalog holds
    # the last state kopirka *confirmed good*, not merely the last state it saw:
    # overwriting it here would erase the evidence, so the next verify would call
    # the damaged file healthy and the next sync would treat it as an ordinary
    # update instead of a repair.
    corrupted_w = {path for side, path in report.corrupted if side == "writable"}
    corrupted_r = {path for side, path in report.corrupted if side == "replica"}
    w_entries = [
        known_w[e.path] if e.path in corrupted_w else e
        for e in catalog.to_entries(w_state)
    ]
    r_entries = [
        known_r[e.path] if e.path in corrupted_r else e
        for e in catalog.to_entries(r_state, origins)
    ]
    db.replace_side(ctx.pair.id, SIDE_W, w_entries, run_id)
    db.replace_side(ctx.pair.id, SIDE_R, r_entries, run_id)

    code = int(Exit.OK) if report.clean else int(Exit.ERRORS)
    db.finish_run(
        run_id,
        "ok" if report.clean else "failed",
        code,
        errors=len(report.corrupted) + len(report.missing) + len(report.unreadable),
        note=None if report.clean else "verification found differences",
    )
    _print(report, reporter)
    return report, code


def _print(report: VerifyReport, reporter: Reporter) -> None:
    reporter.say()
    reporter.say(
        f"checked {human_count(report.checked)} files, {human_bytes(report.total_bytes)}"
    )
    if report.clean and not report.divergent:
        reporter.say("everything matches the catalog and both drives agree")
    for side, path in report.corrupted:
        reporter.error(f"{side}: {path} no longer matches its recorded hash")
    for side, path in report.missing:
        reporter.error(f"{side}: {path} is in the catalog but gone from the drive")
    for side, path in report.unreadable:
        reporter.error(f"{side}: {path} could not be read")
    if report.divergent:
        reporter.say(
            f"{human_count(len(report.divergent))} file(s) differ between the drives; "
            "run `kopirka sync` to bring the replica back in line"
        )
    if report.foreign:
        reporter.say(f"{human_count(report.foreign)} foreign file(s) on the replica (untouched)")
    if report.corrupted:
        reporter.say()
        reporter.say(
            "A file that changed without its mtime changing is either an edit made "
            "outside kopirka or the first sign of a failing drive. Check the drive "
            "before trusting the next sync."
        )


def rebuild_catalog(cfg: config.Config, db: Database, reporter: Reporter) -> int:
    """Throw the catalog away and build it again from the drives.

    This is what makes the database disposable: everything in it can be recomputed
    from the only thing that is authoritative, which is the drives themselves.
    """
    ctx = prepare(cfg, db, need_write=False)
    db.mark_stale_runs()
    run_id = db.start_run(ctx.pair.id, "scan")

    def progress(label: str):
        def fn(path: str, count: int, total: int) -> None:
            reporter.progress(
                f"hashing {label}: {human_count(count)} files, {human_bytes(total)}"
            )
        return fn

    w_state, w_stats = catalog.scan(
        ctx.w_root, cfg.sync.excludes, {}, hash_all=True, from_device=True,
        progress=progress("writable"),
    )
    r_state, r_stats = catalog.scan(
        ctx.r_root, cfg.sync.excludes, {}, hash_all=True, from_device=True,
        progress=progress("replica"),
    )
    reporter.done_progress()

    # With no catalog to consult, a replica file is ours if the working drive has
    # the same path with the same contents, and a stranger otherwise.
    origins = catalog.resolve_origins(r_state, w_state, adopt=False)
    db.replace_side(ctx.pair.id, SIDE_W, catalog.to_entries(w_state), run_id)
    db.replace_side(ctx.pair.id, SIDE_R, catalog.to_entries(r_state, origins), run_id)
    db.finish_run(
        run_id, "ok", int(Exit.OK),
        bytes=w_stats.bytes + r_stats.bytes,
        note="catalog rebuilt from the drives",
    )

    foreign = sum(1 for o in origins.values() if o == "foreign")
    reporter.say(
        f"catalog rebuilt: writable {human_count(w_stats.files)} files, "
        f"replica {human_count(r_stats.files)} files, {human_count(foreign)} foreign"
    )
    return int(Exit.OK)
