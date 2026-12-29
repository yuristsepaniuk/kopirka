"""The catalog database.

What it is: a cache of what every file looked like last time we looked, plus a
journal of what was done. What it is not: the source of truth. The drives are the
truth. Every disagreement between this database and the drives is resolved in
favour of the drives, which is why deleting kopirka.db breaks nothing - it is
rebuilt by `kopirka scan` or by the next sync.

That rule is load-bearing. Without it, an empty database on a second machine would
mean "the replica contains nothing I know about", and the program would propose
deleting a perfectly good replica.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1

# Files per transaction. Committing once per file is unusably slow on a 20k-file
# tree; one big transaction would lose everything on an interrupted run.
BATCH = 200

SIDE_W = "w"
SIDE_R = "r"

ORIGIN_KOPIRKA = "kopirka"
ORIGIN_FOREIGN = "foreign"

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS pair (
    id          INTEGER PRIMARY KEY,
    pair_uuid   TEXT NOT NULL UNIQUE,
    w_serial    TEXT NOT NULL,
    r_serial    TEXT NOT NULL,
    generation  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file (
    pair_id   INTEGER NOT NULL REFERENCES pair(id) ON DELETE CASCADE,
    side      TEXT    NOT NULL CHECK (side IN ('w', 'r')),
    path      TEXT    NOT NULL,
    size      INTEGER NOT NULL,
    mtime_ns  INTEGER NOT NULL,
    sha256    TEXT,
    hashed_at TEXT,
    seen_at   TEXT    NOT NULL,
    seen_run  INTEGER,
    origin    TEXT    NOT NULL DEFAULT 'kopirka'
              CHECK (origin IN ('kopirka', 'foreign')),
    PRIMARY KEY (pair_id, side, path)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS file_by_hash ON file (pair_id, sha256);

CREATE TABLE IF NOT EXISTS run (
    id            INTEGER PRIMARY KEY,
    -- SET NULL, not CASCADE: runs are history. Re-pairing the drives discards
    -- the catalog, which describes files, but not the record of what was done.
    pair_id       INTEGER REFERENCES pair(id) ON DELETE SET NULL,
    command       TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,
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

CREATE TABLE IF NOT EXISTS action (
    id      INTEGER PRIMARY KEY,
    run_id  INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    kind    TEXT NOT NULL,
    path    TEXT NOT NULL,
    size    INTEGER,
    sha256  TEXT,
    done_at TEXT,
    detail  TEXT
);

CREATE INDEX IF NOT EXISTS action_pending ON action (run_id, kind);
"""


def now() -> str:
    """Timestamps are local time with an offset: these are read by humans."""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True)
class CatalogEntry:
    """What a file looked like the last time kopirka confirmed it."""

    path: str
    size: int
    mtime_ns: int
    sha256: str | None
    origin: str = ORIGIN_KOPIRKA


@dataclass(frozen=True)
class Pair:
    id: int
    pair_uuid: str
    w_serial: str
    r_serial: str
    generation: int
    created_at: str


class Database:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @classmethod
    def open(cls, path: Path) -> Database:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
        db = cls(conn)
        db.migrate()
        return db

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def migrate(self) -> None:
        # executescript() commits implicitly, so it cannot sit inside our own
        # transaction. CREATE TABLE IF NOT EXISTS makes it safe to repeat.
        self.conn.executescript(SCHEMA)
        row = self.conn.execute("SELECT version FROM schema_version").fetchone()
        if row is None:
            with self.transaction() as conn:
                conn.execute(
                    "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
                )

    # ---------------------------------------------------------------- pairs

    def pair_by_uuid(self, pair_uuid: str) -> Pair | None:
        row = self.conn.execute(
            "SELECT * FROM pair WHERE pair_uuid = ?", (pair_uuid,)
        ).fetchone()
        return Pair(**row) if row else None

    def pair_by_serials(self, w_serial: str, r_serial: str) -> Pair | None:
        row = self.conn.execute(
            "SELECT * FROM pair WHERE w_serial = ? AND r_serial = ?",
            (w_serial, r_serial),
        ).fetchone()
        return Pair(**row) if row else None

    def ensure_pair(self, pair_uuid: str, w_serial: str, r_serial: str) -> Pair:
        """Find or create the pair row for these drives.

        If the serials are known but under a different pair_uuid, the drives were
        reformatted or re-paired: the old catalog describes files that no longer
        exist, so it is dropped rather than carried forward.
        """
        existing = self.pair_by_uuid(pair_uuid)
        if existing:
            if (existing.w_serial, existing.r_serial) != (w_serial, r_serial):
                with self.transaction() as conn:
                    conn.execute(
                        "UPDATE pair SET w_serial = ?, r_serial = ? WHERE id = ?",
                        (w_serial, r_serial, existing.id),
                    )
                return Pair(existing.id, pair_uuid, w_serial, r_serial,
                            existing.generation, existing.created_at)
            return existing

        stale = self.pair_by_serials(w_serial, r_serial)
        with self.transaction() as conn:
            if stale:
                conn.execute("DELETE FROM pair WHERE id = ?", (stale.id,))
            cur = conn.execute(
                "INSERT INTO pair (pair_uuid, w_serial, r_serial, generation, created_at)"
                " VALUES (?, ?, ?, 0, ?)",
                (pair_uuid, w_serial, r_serial, now()),
            )
            pair_id = int(cur.lastrowid or 0)
        return Pair(pair_id, pair_uuid, w_serial, r_serial, 0, now())

    def bump_generation(self, pair_id: int) -> int:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE pair SET generation = generation + 1 WHERE id = ?", (pair_id,)
            )
            row = conn.execute(
                "SELECT generation FROM pair WHERE id = ?", (pair_id,)
            ).fetchone()
        return int(row["generation"]) if row else 0

    # -------------------------------------------------------------- catalog

    def load_side(self, pair_id: int, side: str) -> dict[str, CatalogEntry]:
        rows = self.conn.execute(
            "SELECT path, size, mtime_ns, sha256, origin FROM file"
            " WHERE pair_id = ? AND side = ?",
            (pair_id, side),
        )
        return {
            row["path"]: CatalogEntry(
                path=row["path"],
                size=row["size"],
                mtime_ns=row["mtime_ns"],
                sha256=row["sha256"],
                origin=row["origin"],
            )
            for row in rows
        }

    def replace_side(
        self,
        pair_id: int,
        side: str,
        entries: Iterable[CatalogEntry],
        run_id: int | None = None,
    ) -> None:
        """Make the catalog for one side match exactly what was observed.

        Paths absent from `entries` are dropped: the catalog mirrors reality, it
        does not accumulate history. History lives in `run` and `action`.
        """
        stamp = now()
        seen: list[str] = []
        batch: list[tuple] = []

        def flush() -> None:
            if not batch:
                return
            with self.transaction() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO file"
                    " (pair_id, side, path, size, mtime_ns, sha256, hashed_at,"
                    "  seen_at, seen_run, origin)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    batch,
                )
            batch.clear()

        for entry in entries:
            seen.append(entry.path)
            batch.append(
                (
                    pair_id, side, entry.path, entry.size, entry.mtime_ns,
                    entry.sha256, stamp if entry.sha256 else None,
                    stamp, run_id, entry.origin,
                )
            )
            if len(batch) >= BATCH:
                flush()
        flush()

        keep = set(seen)
        stale = [
            row["path"]
            for row in self.conn.execute(
                "SELECT path FROM file WHERE pair_id = ? AND side = ?", (pair_id, side)
            )
            if row["path"] not in keep
        ]
        for i in range(0, len(stale), BATCH):
            chunk = stale[i : i + BATCH]
            with self.transaction() as conn:
                conn.executemany(
                    "DELETE FROM file WHERE pair_id = ? AND side = ? AND path = ?",
                    [(pair_id, side, p) for p in chunk],
                )

    def forget_paths(self, pair_id: int, side: str, paths: Iterable[str]) -> None:
        rows = [(pair_id, side, p) for p in paths]
        for i in range(0, len(rows), BATCH):
            with self.transaction() as conn:
                conn.executemany(
                    "DELETE FROM file WHERE pair_id = ? AND side = ? AND path = ?",
                    rows[i : i + BATCH],
                )

    def count_files(self, pair_id: int, side: str) -> tuple[int, int]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS total FROM file"
            " WHERE pair_id = ? AND side = ?",
            (pair_id, side),
        ).fetchone()
        return int(row["n"]), int(row["total"])

    def count_foreign(self, pair_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM file"
            " WHERE pair_id = ? AND side = 'r' AND origin = 'foreign'",
            (pair_id,),
        ).fetchone()
        return int(row["n"])

    # ----------------------------------------------------------------- runs

    def mark_stale_runs(self) -> int:
        """Close out runs left `running` by a crash or a pulled drive."""
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE run SET status = 'aborted', finished_at = ?,"
                " note = COALESCE(note, 'interrupted; next run re-checked reality')"
                " WHERE status = 'running'",
                (now(),),
            )
        return cur.rowcount or 0

    def start_run(self, pair_id: int | None, command: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO run (pair_id, command, started_at, status)"
                " VALUES (?, ?, ?, 'running')",
                (pair_id, command, now()),
            )
        return int(cur.lastrowid or 0)

    def finish_run(self, run_id: int, status: str, exit_code: int = 0,
                   note: str | None = None, **counters: int) -> None:
        fields = ["status = ?", "finished_at = ?", "exit_code = ?"]
        values: list[object] = [status, now(), exit_code]
        if note is not None:
            fields.append("note = ?")
            values.append(note)
        for name, value in counters.items():
            fields.append(f"{name} = ?")
            values.append(value)
        values.append(run_id)
        with self.transaction() as conn:
            conn.execute(f"UPDATE run SET {', '.join(fields)} WHERE id = ?", values)

    def add_actions(self, run_id: int, actions: Iterable[tuple[str, str, int | None, str | None, str | None]]) -> None:
        """actions: (kind, path, size, sha256, detail)"""
        stamp = now()
        buf: list[tuple] = []

        def flush() -> None:
            if not buf:
                return
            with self.transaction() as conn:
                conn.executemany(
                    "INSERT INTO action (run_id, kind, path, size, sha256, done_at, detail)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    buf,
                )
            buf.clear()

        for kind, path, size, sha, detail in actions:
            buf.append((run_id, kind, path, size, sha, stamp, detail))
            if len(buf) >= BATCH:
                flush()
        flush()

    def clear_actions(self, run_id: int, kind: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM action WHERE run_id = ? AND kind = ?", (run_id, kind)
            )

    def actions(self, run_id: int, kind: str | None = None) -> list[sqlite3.Row]:
        if kind is None:
            return list(
                self.conn.execute(
                    "SELECT * FROM action WHERE run_id = ? ORDER BY id", (run_id,)
                )
            )
        return list(
            self.conn.execute(
                "SELECT * FROM action WHERE run_id = ? AND kind = ? ORDER BY id",
                (run_id, kind),
            )
        )

    def run(self, run_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()

    def recent_runs(self, limit: int = 10) -> list[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM run ORDER BY id DESC LIMIT ?", (limit,))
        )

    def last_run(self, command: str | None = None) -> sqlite3.Row | None:
        if command:
            return self.conn.execute(
                "SELECT * FROM run WHERE command = ? ORDER BY id DESC LIMIT 1",
                (command,),
            ).fetchone()
        return self.conn.execute("SELECT * FROM run ORDER BY id DESC LIMIT 1").fetchone()

    def last_successful(self, command: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM run WHERE command = ? AND status = 'ok'"
            " ORDER BY id DESC LIMIT 1",
            (command,),
        ).fetchone()

    def awaiting_confirm(self) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM run WHERE status = 'awaiting_confirm' ORDER BY id DESC LIMIT 1"
        ).fetchone()
