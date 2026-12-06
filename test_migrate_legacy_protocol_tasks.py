from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
import demo_workflows as flow
from my_tasks import ST_DONE, ST_IN_WORK, ST_UNVERIFIED
from staging.migrate_legacy_google_tasks import LEGACY_TASK_FIXTURE_ID
from staging.migrate_legacy_protocol_tasks import apply_fixture, plan


class LegacyIncomingMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.source = base / "legacy.sqlite"
        self.target = Workspace(base / "fixture.sqlite")
        self.target.initialize(allow_fixtures=True)
        flow.prepare(self.target)
        with self.target.connect(write=True) as db:
            db.execute("""INSERT INTO demo_protocols(id,space,series,title,organizer,meeting_date)
                VALUES (41,1,'','','','2026-12-01'), (42,2,'','','','2026-12-01')""")
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute(f"PRAGMA application_id={LEGACY_TASK_FIXTURE_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("CREATE TABLE users(telegram_id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO users VALUES (51)")
            db.execute("""CREATE TABLE my_tasks(telegram_id INTEGER, source TEXT, source_key TEXT,
                title TEXT, origin TEXT, assignee TEXT, deadline TEXT, status TEXT, overrides TEXT, extra TEXT)""")
        self.telegram = "tg:" + "3" * 32
        self.protocol = "p:fixture-meeting|01.12.2026|отправить|исполнитель"
        self.put("telegram", self.telegram, ST_DONE, "Telegram — Постановщик")
        self.put("protocol", self.protocol, ST_UNVERIFIED, "Название исходного совещания")
        self.bindings = {51: 1}
        self.targets = {(51, self.protocol): 41}

    def put(self, source, key, status, origin):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO my_tasks VALUES (51,?,?,?,?,?,?,?,?,?)", (
                source, key, "Исходное поручение", origin, "Исполнитель", "04.12.2026", status,
                '{"title":"Ручная правка","deadline":"05.12.2026"}', "Нестандартное поле",
            ))

    def imported(self, account=1):
        return [row for row in flow.snapshot(self.target, account)["tasks"] if row["source"] in ("Telegram", "MYmeet")]

    def test_scoped_exact_protocol_mapping_archive_and_repeat(self):
        original = self.source.read_bytes()
        report = plan(self.source, self.bindings, self.targets)
        self.assertEqual(report["planned"], 2)
        self.assertEqual(apply_fixture(self.target, self.source, self.bindings, self.targets,
                                       report["fingerprint"])["created"], 2)
        protocol, telegram = sorted(self.imported(), key=lambda row: row["source"])
        self.assertEqual((protocol["protocol"], protocol["status"], protocol["assignee"], protocol["assigner"]),
                         (41, ST_UNVERIFIED, "Исполнитель", ""))
        self.assertEqual((telegram["title"], telegram["status"], telegram["assigner"], telegram["due"]),
                         ("Ручная правка", ST_DONE, "Постановщик", "2026-12-05"))
        self.assertEqual(self.imported(2), [])
        flow.task(self.target, 1, "status", {"id": telegram["id"], "version": telegram["version"], "status": ST_IN_WORK})
        self.assertEqual(apply_fixture(self.target, self.source, self.bindings, self.targets,
                                       report["fingerprint"])["created"], 0)
        self.assertEqual(next(row for row in self.imported() if row["source"] == "Telegram")["status"], ST_IN_WORK)
        with self.target.connect() as db:
            original_keys = [row[0] for row in db.execute("SELECT legacy_key FROM web_legacy_incoming_task_archive")]
            self.assertCountEqual(original_keys, [self.telegram, self.protocol])
        self.assertEqual(self.source.read_bytes(), original)

    def test_missing_and_foreign_protocol_provenance_block_all_writes(self):
        expected = plan(self.source, self.bindings, {})
        self.assertEqual(expected["issues"], {"unverified_protocol": 1})
        with self.assertRaises(Rejected):
            apply_fixture(self.target, self.source, self.bindings, {}, expected["fingerprint"])
        foreign = {(51, self.protocol): 42}
        expected = plan(self.source, self.bindings, foreign)
        with self.assertRaises(Rejected):
            apply_fixture(self.target, self.source, self.bindings, foreign, expected["fingerprint"])
        self.assertEqual(self.imported(), [])

    def test_replay_cannot_rebind_legacy_owner_to_another_space(self):
        expected = plan(self.source, self.bindings, self.targets)
        apply_fixture(self.target, self.source, self.bindings, self.targets, expected["fingerprint"])
        original = self.imported()
        other_bindings = {51: 2}
        other_targets = {(51, self.protocol): 42}
        replay = plan(self.source, other_bindings, other_targets)
        with self.assertRaises(Rejected):
            apply_fixture(self.target, self.source, other_bindings, other_targets, replay["fingerprint"])
        self.assertEqual(self.imported(), original)
        self.assertEqual(self.imported(2), [])

    def test_fixture_marker_and_fingerprint_are_required(self):
        expected = plan(self.source, self.bindings, self.targets)
        self.put("mymeet_assigned", "mymeet_assigned:synthetic", ST_UNVERIFIED, "")
        with self.assertRaises(Rejected):
            apply_fixture(self.target, self.source, self.bindings, self.targets, expected["fingerprint"])
        updated = plan(self.source, self.bindings, self.targets)
        self.assertEqual(updated["issues"], {"other_sources": 1})
        ordinary = Workspace(self.target.path.with_name("ordinary.sqlite"))
        ordinary.initialize()
        with self.assertRaises(Rejected):
            apply_fixture(ordinary, self.source, self.bindings, self.targets, updated["fingerprint"])
