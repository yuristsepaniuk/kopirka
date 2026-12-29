"""End-to-end tests for kopirka.

Everything here runs against two ordinary directories standing in for the drives,
via KOPIRKA_WRITABLE_PATH and KOPIRKA_READABLE_PATH, so no flash drive is needed
and nothing touches real hardware.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kopirka import catalog, config, copier, watermark  # noqa: E402
from kopirka.db import Database  # noqa: E402
from kopirka.errors import Exit, KopirkaError  # noqa: E402
from kopirka.plan import COPY, DELETE, FOREIGN, REPAIR, UPDATE, quick_compare  # noqa: E402
from kopirka.report import Reporter  # noqa: E402
from kopirka.sync import confirm, synchronise  # noqa: E402
from kopirka.verify import full_verify, rebuild_catalog  # noqa: E402


class DriveCase(unittest.TestCase):
    """Two stand-in drives, a scratch config and a scratch catalog per test."""

    # Thresholds are relaxed by default so that ordinary deletions apply without
    # confirmation; the tests that care about the threshold set it themselves.
    max_delete_ratio = 1.0
    max_delete_files = 10**9

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        root = Path(self._tmp.name)
        self.w = root / "writable"
        self.r = root / "readable"
        self.w.mkdir()
        self.r.mkdir()
        self.config_path = root / "config.toml"
        self._env = mock.patch.dict(
            os.environ,
            {
                "KOPIRKA_CONFIG": str(self.config_path),
                "KOPIRKA_STATE_DIR": str(root / "state"),
                "KOPIRKA_WRITABLE_PATH": str(self.w),
                "KOPIRKA_READABLE_PATH": str(self.r),
            },
        )
        self._env.start()
        self.write_config()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._tmp.cleanup)

        self.stderr = io.StringIO()
        redirect = contextlib.redirect_stderr(self.stderr)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def write_config(self, **overrides: object) -> None:
        settings = config.SyncSettings(
            max_delete_ratio=float(overrides.pop("max_delete_ratio", self.max_delete_ratio)),
            max_delete_files=int(overrides.pop("max_delete_files", self.max_delete_files)),
            verify_after_write=bool(overrides.pop("verify_after_write", True)),
        )
        config.save(
            config.Config("TEST-W", "TEST-R", sync=settings), self.config_path
        )

    # ------------------------------------------------------------- helpers

    def put(self, root: Path, rel: str, text: str) -> Path:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def sync(self, **kwargs: object):
        cfg = config.load()
        with Database.open(config.db_path()) as db:
            return synchronise(cfg, db, Reporter(quiet=True, notify=False), **kwargs)

    def confirm(self, run_id: int | None = None, *, reject: bool = False):
        cfg = config.load()
        with Database.open(config.db_path()) as db:
            return confirm(cfg, db, Reporter(quiet=True, notify=False), run_id, reject=reject)

    def verify(self):
        cfg = config.load()
        with Database.open(config.db_path()) as db:
            return full_verify(cfg, db, Reporter(quiet=True, notify=False))

    def tree(self, root: Path) -> dict[str, str]:
        """Every mirrored file under root, excluding kopirka's own markers."""
        out = {}
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if rel.startswith(".kopirka/") or rel.startswith("_"):
                continue
            out[rel] = path.read_text(encoding="utf-8")
        return out


class TestMirroring(DriveCase):
    def test_first_sync_copies_everything(self) -> None:
        self.put(self.w, "photos/2026/a.jpg", "alpha")
        self.put(self.w, "docs/b.txt", "bravo")

        outcome = self.sync()

        self.assertEqual(outcome.exit_code, int(Exit.OK))
        self.assertEqual(outcome.copied, 2)
        self.assertEqual(self.tree(self.r), self.tree(self.w))

    def test_changed_content_is_updated(self) -> None:
        self.put(self.w, "docs/b.txt", "bravo")
        self.sync()
        self.put(self.w, "docs/b.txt", "bravo revised")

        outcome = self.sync()

        self.assertEqual(outcome.updated, 1)
        self.assertEqual(outcome.copied, 0)
        self.assertEqual((self.r / "docs/b.txt").read_text(), "bravo revised")

    def test_timestamp_moving_alone_copies_nothing(self) -> None:
        """The point of storing hashes: a file that only looks new is not recopied."""
        path = self.put(self.w, "docs/b.txt", "bravo")
        self.sync()
        future = time.time() + 120
        os.utime(path, (future, future))

        outcome = self.sync()

        self.assertEqual(outcome.copied, 0)
        self.assertEqual(outcome.updated, 0)

    def test_deletion_propagates(self) -> None:
        self.put(self.w, "docs/b.txt", "bravo")
        self.put(self.w, "docs/c.txt", "charlie")
        self.sync()
        (self.w / "docs/b.txt").unlink()

        outcome = self.sync()

        self.assertEqual(outcome.deleted, 1)
        self.assertFalse((self.r / "docs/b.txt").exists())
        self.assertTrue((self.r / "docs/c.txt").exists())

    def test_empty_directories_are_pruned(self) -> None:
        self.put(self.w, "docs/old/b.txt", "bravo")
        self.sync()
        (self.w / "docs/old/b.txt").unlink()
        (self.w / "docs/old").rmdir()

        self.sync()

        self.assertFalse((self.r / "docs/old").exists())

    def test_markers_and_watermarks_are_not_mirrored(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()

        w_mark = watermark.read(self.w)
        r_mark = watermark.read(self.r)
        self.assertIsNotNone(w_mark)
        self.assertIsNotNone(r_mark)
        assert w_mark and r_mark
        self.assertEqual(w_mark.role, "writable")
        self.assertEqual(r_mark.role, "readable")
        self.assertEqual(w_mark.pair_uuid, r_mark.pair_uuid)
        self.assertTrue((self.r / "_REPLICA_DO_NOT_WRITE.txt").exists())
        self.assertFalse((self.r / "_WORKING_DRIVE.txt").exists())

    def test_generation_advances_and_digests_match(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        first = self.sync()
        self.put(self.w, "b.txt", "bravo")
        second = self.sync()

        self.assertEqual(first.generation, 1)
        self.assertEqual(second.generation, 2)
        w_mark, r_mark = watermark.read(self.w), watermark.read(self.r)
        assert w_mark and r_mark
        self.assertEqual(w_mark.generation, 2)
        self.assertEqual(w_mark.catalog_digest, r_mark.catalog_digest)


class TestForeignAndRepair(DriveCase):
    def test_foreign_file_is_left_alone(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        self.put(self.r, "someone-elses.txt", "not mine")

        outcome = self.sync()

        self.assertEqual(outcome.foreign, 1)
        self.assertEqual(outcome.deleted, 0)
        self.assertTrue((self.r / "someone-elses.txt").exists())

    def test_adopt_claims_foreign_files(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        self.put(self.r, "someone-elses.txt", "not mine")

        outcome = self.sync(adopt=True)

        self.assertEqual(outcome.foreign, 0)
        self.assertEqual(outcome.deleted, 1)
        self.assertFalse((self.r / "someone-elses.txt").exists())

    def test_replica_edited_by_hand_is_repaired(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        self.put(self.r, "a.txt", "tampered with")

        outcome = self.sync()

        self.assertEqual(outcome.repaired, 1)
        self.assertEqual(outcome.updated, 0)
        self.assertEqual((self.r / "a.txt").read_text(), "alpha")

    def test_matching_replica_file_is_claimed_not_called_foreign(self) -> None:
        """A replica file identical to the working drive's is self-evidently ours.

        Without this, the first run on a machine with an empty catalog would
        declare a healthy replica entirely foreign and never sync it again.
        """
        self.put(self.w, "a.txt", "alpha")
        self.put(self.r, "a.txt", "alpha")

        outcome = self.sync()

        self.assertEqual(outcome.foreign, 0)
        self.assertEqual(outcome.copied, 0)


class TestDeletionThreshold(DriveCase):
    max_delete_ratio = 0.05
    max_delete_files = 1000

    def _populate(self, count: int = 12) -> None:
        for i in range(count):
            self.put(self.w, f"f{i}.txt", f"file {i}")
        self.sync()

    def test_bulk_deletion_is_deferred(self) -> None:
        self._populate()
        for i in range(10):
            (self.w / f"f{i}.txt").unlink()

        outcome = self.sync()

        self.assertEqual(outcome.exit_code, int(Exit.AWAITING_CONFIRM))
        self.assertEqual(outcome.status, "awaiting_confirm")
        self.assertEqual(outcome.deleted, 0)
        self.assertEqual(outcome.deferred, 10)
        self.assertTrue((self.r / "f0.txt").exists())

    def test_confirm_applies_deferred_deletions(self) -> None:
        self._populate()
        for i in range(10):
            (self.w / f"f{i}.txt").unlink()
        deferred = self.sync()

        outcome = self.confirm(deferred.run_id)

        self.assertEqual(outcome.deleted, 10)
        self.assertFalse((self.r / "f0.txt").exists())
        self.assertTrue((self.r / "f11.txt").exists())

    def test_reject_discards_deferred_deletions(self) -> None:
        self._populate()
        for i in range(10):
            (self.w / f"f{i}.txt").unlink()
        deferred = self.sync()

        self.confirm(deferred.run_id, reject=True)

        self.assertTrue((self.r / "f0.txt").exists())
        with Database.open(config.db_path()) as db:
            self.assertIsNone(db.awaiting_confirm())

    def test_confirm_skips_a_file_that_came_back(self) -> None:
        """A stale plan must not be replayed blindly over changed drives."""
        self._populate()
        for i in range(10):
            (self.w / f"f{i}.txt").unlink()
        deferred = self.sync()
        self.put(self.w, "f0.txt", "file 0")  # changed my mind

        outcome = self.confirm(deferred.run_id)

        self.assertEqual(outcome.deleted, 9)
        self.assertTrue((self.r / "f0.txt").exists())

    def test_confirm_skips_a_replica_file_that_changed(self) -> None:
        self._populate()
        for i in range(10):
            (self.w / f"f{i}.txt").unlink()
        deferred = self.sync()
        self.put(self.r, "f0.txt", "edited after the sync")

        outcome = self.confirm(deferred.run_id)

        self.assertEqual(outcome.deleted, 9)
        self.assertTrue((self.r / "f0.txt").exists())


class TestQuickDiff(DriveCase):
    """The contents-free comparison `status` uses to answer "anything to do?".

    Without it, `status` reported a replica as up to date whenever the generation
    counters matched - which they do right up until the next sync, however much
    the working drive has changed meanwhile.
    """

    def diff(self):
        cfg = config.load()
        with Database.open(config.db_path()) as db:
            pair = db.pair_by_serials(cfg.writable_serial, cfg.readable_serial)
            known_r = db.load_side(pair.id, "r") if pair else {}
            w, _wb, _ws = catalog.quick_scan(self.w, cfg.sync.excludes)
            r, _rb, _rs = catalog.quick_scan(self.r, cfg.sync.excludes)
        return quick_compare(w, r, known_r)

    def test_in_sync_right_after_a_sync(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()

        self.assertTrue(self.diff().in_sync)

    def test_new_file_shows_as_pending(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        self.put(self.w, "b.txt", "bravo!!")

        diff = self.diff()

        self.assertFalse(diff.in_sync)
        self.assertEqual(diff.to_copy, 1)
        self.assertEqual(diff.copy_bytes, 7)

    def test_markers_do_not_count_as_pending(self) -> None:
        """The watermark and the sticker live on both drives and differ by design."""
        self.put(self.w, "a.txt", "alpha")
        self.sync()

        diff = self.diff()

        self.assertEqual(diff.to_copy, 0)
        self.assertEqual(diff.foreign, 0)

    def test_deletion_and_foreign_are_told_apart(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.put(self.w, "gone.txt", "bye")
        self.sync()
        (self.w / "gone.txt").unlink()
        self.put(self.r, "stranger.txt", "not mine")

        diff = self.diff()

        self.assertEqual(diff.to_delete, 1)
        self.assertEqual(diff.foreign, 1)


class TestQuickCompare(unittest.TestCase):
    def test_every_outcome(self) -> None:
        from kopirka.catalog import QuickEntry
        from kopirka.db import CatalogEntry

        writable = {
            "new.txt": QuickEntry(10, 1000),
            "same.txt": QuickEntry(20, 2000),
            "resized.txt": QuickEntry(30, 3000),
            "touched.txt": QuickEntry(40, 4000),
        }
        readable = {
            "same.txt": QuickEntry(20, 2000),
            "resized.txt": QuickEntry(31, 3000),
            "touched.txt": QuickEntry(40, 4444),
            "ours-but-gone.txt": QuickEntry(50, 5000),
            "stranger.txt": QuickEntry(60, 6000),
        }
        known = {
            "ours-but-gone.txt": CatalogEntry("ours-but-gone.txt", 50, 5000, "a", "kopirka"),
            "stranger.txt": CatalogEntry("stranger.txt", 60, 6000, "b", "foreign"),
        }

        diff = quick_compare(writable, readable, known)

        self.assertEqual(diff.to_copy, 1)
        self.assertEqual(diff.copy_bytes, 10)
        self.assertEqual(diff.to_update, 1)
        self.assertEqual(diff.recheck, 1)
        self.assertEqual(diff.to_delete, 1)
        self.assertEqual(diff.foreign, 1)
        self.assertEqual(diff.pending, 4)
        self.assertFalse(diff.in_sync)

    def test_a_replica_only_file_the_catalog_never_saw_is_foreign(self) -> None:
        from kopirka.catalog import QuickEntry

        diff = quick_compare({}, {"x.txt": QuickEntry(1, 1)}, {})

        self.assertEqual(diff.foreign, 1)
        self.assertEqual(diff.to_delete, 0)
        self.assertTrue(diff.in_sync)


class TestDryRun(DriveCase):
    def test_dry_run_then_real_sync_works(self) -> None:
        """Regression: a dry run must not make the next run look like a new pair.

        Before the first sync neither drive has a watermark, so the pair identity
        has to come from the database; inventing a fresh one per run discarded
        the catalog and broke the run that followed.
        """
        self.put(self.w, "a.txt", "alpha")
        self.sync(dry_run=True)

        outcome = self.sync()

        self.assertEqual(outcome.exit_code, int(Exit.OK))
        self.assertEqual(outcome.copied, 1)
        self.assertEqual(self.tree(self.r), self.tree(self.w))

    def test_dry_run_touches_nothing(self) -> None:
        self.put(self.w, "a.txt", "alpha")

        outcome = self.sync(dry_run=True)

        self.assertEqual(outcome.copied, 1)
        self.assertEqual(self.tree(self.r), {})
        self.assertFalse((self.r / ".kopirka").exists())


class TestVerify(DriveCase):
    def test_verify_is_clean_after_a_sync(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()

        report, code = self.verify()

        self.assertEqual(code, int(Exit.OK))
        self.assertTrue(report.clean)

    def test_verify_catches_a_changed_file(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        self.put(self.r, "a.txt", "rot")

        report, code = self.verify()

        self.assertEqual(code, int(Exit.ERRORS))
        self.assertIn(("replica", "a.txt"), report.corrupted)

    def test_verify_reads_from_the_drive_not_the_page_cache(self) -> None:
        """A verification that reads cached pages verifies our own memory.

        Caught on real hardware: a full pass over 38 MB finished in 0.1 s right
        after a sync, which no USB drive can do.
        """
        self.put(self.w, "a.txt", "alpha")
        self.sync()

        with mock.patch("kopirka.catalog.hash_file", return_value="x" * 64) as hashed:
            self.verify()

        self.assertTrue(hashed.call_args_list)
        for call in hashed.call_args_list:
            self.assertTrue(call.kwargs.get("from_device"), call)

    def test_corruption_is_still_reported_by_a_second_verify(self) -> None:
        """Verification must not quietly accept damage as the new normal."""
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        self.put(self.r, "a.txt", "rot")

        self.verify()
        report, code = self.verify()

        self.assertEqual(code, int(Exit.ERRORS))
        self.assertIn(("replica", "a.txt"), report.corrupted)

    def test_sync_after_verify_repairs_rather_than_updates(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        self.put(self.r, "a.txt", "rot")
        self.verify()

        outcome = self.sync()

        self.assertEqual(outcome.repaired, 1)
        self.assertEqual(outcome.updated, 0)
        self.assertEqual((self.r / "a.txt").read_text(), "alpha")

    def test_rebuild_catalog_restores_a_deleted_database(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        config.db_path().unlink()

        cfg = config.load()
        with Database.open(config.db_path()) as db:
            rebuild_catalog(cfg, db, Reporter(quiet=True, notify=False))

        outcome = self.sync()
        self.assertEqual(outcome.copied, 0)
        self.assertEqual(outcome.deleted, 0)
        self.assertEqual(outcome.foreign, 0)


class TestPairSafety(DriveCase):
    def test_mismatched_pair_uuid_stops_the_sync(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        mark = watermark.read(self.r)
        assert mark
        watermark.write(self.r, replace(mark, pair_uuid=watermark.new_pair_uuid()))

        with self.assertRaises(KopirkaError) as caught:
            self.sync()

        self.assertEqual(caught.exception.exit_code, Exit.PAIR_MISMATCH)

    def test_swapped_role_watermark_stops_the_sync(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.sync()
        mark = watermark.read(self.r)
        assert mark
        watermark.write(self.r, replace(mark, role="writable"))

        with self.assertRaises(KopirkaError) as caught:
            self.sync()

        self.assertEqual(caught.exception.exit_code, Exit.PAIR_MISMATCH)


class TestMissingDrives(DriveCase):
    def test_absent_replica_reports_itself(self) -> None:
        self.put(self.w, "a.txt", "alpha")
        self.r.rmdir()

        with self.assertRaises(KopirkaError) as caught:
            self.sync()

        self.assertEqual(caught.exception.exit_code, Exit.NO_READABLE)
        self.assertIn("not plugged in", caught.exception.message)

    def test_absent_working_drive_reports_itself(self) -> None:
        self.w.rmdir()

        with self.assertRaises(KopirkaError) as caught:
            self.sync()

        self.assertEqual(caught.exception.exit_code, Exit.NO_WRITABLE)


class TestExcludes(unittest.TestCase):
    def test_pattern_shapes(self) -> None:
        patterns = (".kopirka/", "*.tmp", "docs/private.txt")
        self.assertTrue(catalog.is_excluded(".kopirka", ".kopirka", True, patterns))
        self.assertFalse(catalog.is_excluded(".kopirka", ".kopirka", False, patterns))
        self.assertTrue(catalog.is_excluded("deep/x.tmp", "x.tmp", False, patterns))
        self.assertTrue(catalog.is_excluded("docs/private.txt", "private.txt", False, patterns))
        self.assertFalse(catalog.is_excluded("other/private.txt", "private.txt", False, patterns))

    def test_mandatory_excludes_survive_an_edited_config(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                '[writable]\nserial = "A"\n[readable]\nserial = "B"\n'
                '[sync]\nexcludes = ["only-this"]\n',
                encoding="utf-8",
            )
            cfg = config.load_optional(path)
            assert cfg
            self.assertIn("only-this", cfg.sync.excludes)
            for mandatory in config.MANDATORY_EXCLUDES:
                self.assertIn(mandatory, cfg.sync.excludes)


class TestCopier(unittest.TestCase):
    def test_copy_is_atomic_and_leaves_no_temporary(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src.bin"
            source.write_bytes(b"x" * (3 * 1024 * 1024 + 7))
            target = root / "nested" / "dst.bin"

            result = copier.copy_file(source, target, verify=True)

            self.assertTrue(result.verified)
            self.assertEqual(target.read_bytes(), source.read_bytes())
            self.assertEqual(result.size, source.stat().st_size)
            self.assertEqual(list(root.glob("**/*.kopirka-tmp")), [])

    def test_failed_copy_leaves_the_previous_version_intact(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src.bin"
            source.write_bytes(b"new")
            target = root / "dst.bin"
            target.write_bytes(b"previous")

            with mock.patch("kopirka.copier.os.replace", side_effect=OSError("drive pulled")):
                with self.assertRaises(OSError):
                    copier.copy_file(source, target)

            self.assertEqual(target.read_bytes(), b"previous")
            self.assertEqual(list(root.glob("*.kopirka-tmp")), [])


class TestDatabase(unittest.TestCase):
    def test_reformatted_pair_drops_the_stale_catalog(self) -> None:
        with TemporaryDirectory() as tmp:
            db = Database.open(Path(tmp) / "k.db")
            first = db.ensure_pair("uuid-one", "W", "R")
            db.replace_side(
                first.id, "w",
                [catalog.CatalogEntry("a.txt", 5, 1, "deadbeef")],
            )
            self.assertEqual(db.count_files(first.id, "w")[0], 1)

            second = db.ensure_pair("uuid-two", "W", "R")

            self.assertEqual(second.pair_uuid, "uuid-two")
            self.assertIsNone(db.pair_by_uuid("uuid-one"))
            self.assertEqual(db.count_files(second.id, "w")[0], 0)
            db.close()


if __name__ == "__main__":
    unittest.main()
