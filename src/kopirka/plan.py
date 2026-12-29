"""Turning two observed trees into a list of decisions.

Five outcomes, and every file on either drive lands in exactly one of them:

    copy     on writable, absent from the replica
    update   on both, contents differ, the replica's copy is as we left it
    repair   on both, contents differ, and the replica's copy changed behind our
             back - edited by hand, or the first sign of a failing drive
    delete   gone from writable, still on the replica, and we put it there
    foreign  on the replica only, and we did not put it there - untouchable

`update` and `repair` do the same work; the distinction exists so the report can
say which one happened, because "the replica changed on its own" is something you
want to know about.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .catalog import FileState, QuickEntry

COPY = "copy"
UPDATE = "update"
REPAIR = "repair"
DELETE = "delete"
FOREIGN = "foreign"


@dataclass(frozen=True)
class Item:
    kind: str
    path: str
    size: int
    sha256: str | None = None
    detail: str | None = None


@dataclass
class Plan:
    copies: list[Item] = field(default_factory=list)
    updates: list[Item] = field(default_factory=list)
    repairs: list[Item] = field(default_factory=list)
    deletes: list[Item] = field(default_factory=list)
    foreign: list[Item] = field(default_factory=list)

    @property
    def transfers(self) -> list[Item]:
        """Everything that means "write this file onto the replica"."""
        return self.copies + self.updates + self.repairs

    @property
    def bytes_to_write(self) -> int:
        return sum(item.size for item in self.transfers)

    @property
    def change_count(self) -> int:
        return len(self.transfers) + len(self.deletes)

    @property
    def is_empty(self) -> bool:
        return self.change_count == 0


def build(
    writable: dict[str, FileState],
    readable: dict[str, FileState],
    origins: dict[str, str],
) -> Plan:
    """Compare the two sides by content hash and produce the plan."""
    plan = Plan()

    for path, source in writable.items():
        target = readable.get(path)
        if target is None:
            plan.copies.append(Item(COPY, path, source.size, source.sha256))
        elif target.sha256 != source.sha256:
            # `changed` means the replica's file no longer matches what the
            # catalog recorded for it, i.e. it moved without us.
            kind = REPAIR if target.changed and target.known else UPDATE
            detail = "replica copy changed outside kopirka" if kind == REPAIR else None
            plan_list = plan.repairs if kind == REPAIR else plan.updates
            plan_list.append(Item(kind, path, source.size, source.sha256, detail))

    for path, target in readable.items():
        if path in writable:
            continue
        if origins.get(path) == "foreign":
            plan.foreign.append(
                Item(FOREIGN, path, target.size, target.sha256, "not placed by kopirka")
            )
        else:
            plan.deletes.append(Item(DELETE, path, target.size, target.sha256))

    for items in (plan.copies, plan.updates, plan.repairs, plan.deletes, plan.foreign):
        items.sort(key=lambda item: item.path)
    return plan


@dataclass(frozen=True)
class QuickDiff:
    """A contents-free estimate of what a sync would do.

    Honest about its own limits: `recheck` counts files that share a path and a
    size but not a timestamp, which cannot be resolved without hashing. A sync
    hashes them and usually finds nothing to do - a timestamp moves far more
    often than contents.
    """

    to_copy: int = 0
    copy_bytes: int = 0
    to_update: int = 0
    recheck: int = 0
    to_delete: int = 0
    foreign: int = 0

    @property
    def pending(self) -> int:
        return self.to_copy + self.to_update + self.recheck + self.to_delete

    @property
    def in_sync(self) -> bool:
        return self.pending == 0


def quick_compare(
    writable: dict[str, "QuickEntry"],
    readable: dict[str, "QuickEntry"],
    known_readable: dict[str, object],
) -> QuickDiff:
    """Compare two quick listings; `known_readable` is the replica's catalog."""
    to_copy = copy_bytes = to_update = recheck = to_delete = foreign = 0

    for path, source in writable.items():
        target = readable.get(path)
        if target is None:
            to_copy += 1
            copy_bytes += source.size
        elif target.size != source.size:
            to_update += 1
        elif target.mtime_ns != source.mtime_ns:
            recheck += 1

    for path in readable:
        if path in writable:
            continue
        # A replica-only file has no twin on the working drive, so a sync would
        # call it foreign unless the catalog already records it as ours.
        entry = known_readable.get(path)
        origin = getattr(entry, "origin", None)
        if origin == "kopirka":
            to_delete += 1
        else:
            foreign += 1

    return QuickDiff(to_copy, copy_bytes, to_update, recheck, to_delete, foreign)


@dataclass(frozen=True)
class DeletionVerdict:
    deferred: bool
    reason: str | None
    ratio: float


def judge_deletions(
    plan: Plan, replica_file_count: int, max_ratio: float, max_files: int
) -> DeletionVerdict:
    """Decide whether the deletions are too big to apply without being asked.

    This is protection against your own mistakes and against a corrupted source
    filesystem - not against malice. Deleting a hundred files at a time, over and
    over, never trips it, and is not meant to.
    """
    count = len(plan.deletes)
    if count == 0:
        return DeletionVerdict(False, None, 0.0)
    ratio = count / replica_file_count if replica_file_count else 1.0

    if count > max_files:
        return DeletionVerdict(
            True, f"{count:,} files scheduled for deletion, above the limit of {max_files:,}", ratio
        )
    if ratio > max_ratio:
        return DeletionVerdict(
            True,
            f"{count:,} files ({ratio:.0%} of the replica) scheduled for deletion, "
            f"above the limit of {max_ratio:.0%}",
            ratio,
        )
    return DeletionVerdict(False, None, ratio)
