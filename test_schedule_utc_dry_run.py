import hashlib
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
from demo_workflows import prepare, snapshot
from staging.schedule_utc_dry_run import apply_fixture, plan


class ScheduleUtcDryRunTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "workspace.sqlite"
        self.workspace = Workspace(self.path)
        self.workspace.initialize()
        prepare(self.workspace)
        with self.workspace.connect(write=True) as db:
            db.execute("DELETE FROM schedule")

    def add(self, starts_at, ends_at, space=1):
        with self.workspace.connect(write=True) as db:
            event = db.execute("""INSERT INTO schedule(space,title,starts_at,external_id)
                VALUES (?,'synthetic meeting',?,?) RETURNING id""",
                (space, starts_at, f"source:{space}:{starts_at}")).fetchone()[0]
            if ends_at is not None:
                db.execute("INSERT INTO demo_meeting_details VALUES (?,?,'','','')", (event, ends_at))
            return event

    def test_explicit_zones_convert_across_midnight_and_leave_bytes_intact(self):
        moscow = self.add("2026-12-05T00:15", "2026-12-05T01:15")
        chukotka = self.add("2026-12-05T00:15", "2026-12-05T01:15", 2)
        hash_before = hashlib.sha256(self.path.read_bytes()).digest()
        result = plan(self.path, {1: "Europe/Moscow", 2: "Asia/Anadyr"})
        self.assertEqual([(row["id"], row["starts_at_utc"], row["ends_at_utc"])
                          for row in result["planned"]],
                         [(moscow, "2026-12-04T21:15+00:00", "2026-12-04T22:15+00:00"),
                          (chukotka, "2026-12-04T12:15+00:00", "2026-12-04T13:15+00:00")])
        self.assertEqual(result["blocked"], [])
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), hash_before)
        self.assertEqual(plan(self.path, {1: "Europe/Moscow", 2: "Asia/Anadyr"}), result)

    def test_dst_gap_fold_invalid_and_undated_rows_fail_closed(self):
        gap = self.add("2026-03-08T02:30", "2026-03-08T03:30")
        fold = self.add("2026-11-01T00:30", "2026-11-01T01:30")
        no_end = self.add("2026-11-02T00:30", None)
        invalid = self.add("2026-11-03T00:30+00:00", "2026-11-03T01:30")
        duration = self.add("2026-11-04T00:30", "2026-11-04T00:15")
        no_zone = self.add("2026-11-05T00:30", "2026-11-05T01:30", 2)
        result = plan(self.path, {1: "America/New_York"})
        self.assertEqual(result["planned"], [])
        self.assertEqual({row["id"]: row["reason"] for row in result["blocked"]},
                         {gap: "dst_gap", fold: "dst_ambiguous", no_end: "end_missing",
                          invalid: "invalid_wall_time", duration: "nonpositive_duration",
                          no_zone: "historical_zone_missing"})

    def test_fingerprint_detects_changes_and_refuses_other_db(self):
        item = self.add("2026-12-05T10:00", "2026-12-05T11:00")
        zone = {1: "Europe/Saratov"}
        original = plan(self.path, zone)
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE demo_meeting_details SET ends_at=? WHERE event=?",
                       ("2026-12-05T13:00", item))
        self.assertNotEqual(plan(self.path, zone)["source_fingerprint"], original["source_fingerprint"])
        with self.assertRaises(ValueError):
            plan(self.path, {1: "../etc/passwd"})
        other = self.path.with_name("another.sqlite")
        with sqlite3.connect(other) as db:
            db.execute("CREATE TABLE schedule (id INTEGER)")
        with self.assertRaises(ValueError):
            plan(other, zone)

    def test_seconds_are_preserved_for_historical_offsets(self):
        item = self.add("1900-01-05T10:00", "1900-01-05T11:00")
        row, = plan(self.path, {1: "Europe/Paris"})["planned"]
        self.assertEqual((row["id"], row["starts_at_utc"], row["ends_at_utc"]),
                         (item, "1900-01-05T09:50:39+00:00", "1900-01-05T10:50:39+00:00"))

    def test_apply_requires_marked_copy_and_matching_plan_keeps_legacy_data(self):
        zones = {1: "Europe/Saratov"}
        with self.assertRaises(Rejected):
            apply_fixture(self.workspace, zones, plan(self.path, zones)["source_fingerprint"])
        self.path = self.path.with_name("marked.sqlite")
        self.workspace = Workspace(self.path)
        self.workspace.initialize(allow_fixtures=True)
        prepare(self.workspace)
        with self.workspace.connect(write=True) as db:
            db.execute("DELETE FROM schedule")
        item = self.add("2026-12-05T00:15", "2026-12-05T01:15")
        plan_hash = plan(self.path, zones)["source_fingerprint"]
        with self.assertRaises(Rejected):
            apply_fixture(self.workspace, {1: "Europe/Moscow"}, plan_hash)
        self.assertEqual(apply_fixture(self.workspace, zones, plan_hash), 1)
        self.assertEqual(apply_fixture(self.workspace, zones, plan_hash), 1)
        alternate = {1: "Europe/Moscow"}
        alternate_hash = plan(self.path, alternate)["source_fingerprint"]
        with self.assertRaises(Rejected):
            apply_fixture(self.workspace, alternate, alternate_hash)
        row, = snapshot(self.workspace, 1)["schedule"]
        self.assertEqual((row["id"], row["starts_at"], row["canonical_start"]),
                         (item, "2026-12-05T00:15", "2026-12-04T20:15+00:00"))
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE schedule SET version=version+1 WHERE id=?", (item,))
        with self.assertRaises(Rejected):
            apply_fixture(self.workspace, zones, plan_hash)
        row, = snapshot(self.workspace, 1)["schedule"]
        self.assertNotIn("canonical_start", row)
