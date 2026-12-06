from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
import demo_workflows as flow
from my_tasks import ST_DONE, ST_IN_WORK, gt_key
from neuroday_google_tasks import prepare, project
from staging.migrate_legacy_google_tasks import LEGACY_TASK_FIXTURE_ID, apply_fixture, plan
from staging.migration_dry_run import InvalidBundle


class LegacyGoogleTasksMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.source = base / "legacy.sqlite"
        self.target = Workspace(base / "fixture.sqlite")
        self.target.initialize(allow_fixtures=True)
        flow.prepare(self.target)
        prepare(self.target)
        self.bindings = {51: (1, "verified-synthetic-subject")}
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute(f"PRAGMA application_id={LEGACY_TASK_FIXTURE_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("CREATE TABLE users(telegram_id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO users VALUES (51)")
            db.execute("""CREATE TABLE my_tasks(telegram_id INTEGER, source TEXT, source_key TEXT,
                title TEXT, origin TEXT, assignee TEXT, deadline TEXT, status TEXT, ext_status TEXT,
                gtasks_list_id TEXT, gtasks_task_id TEXT, gtasks_parent_id TEXT, gtasks_position TEXT,
                link TEXT, overrides TEXT, extra_metadata TEXT)""")
        self.legacy_key = gt_key("fixture-list", "fixture-task")
        self.put()

    def put(self, **overrides):
        row = dict(telegram_id=51, source="gtasks", source_key=self.legacy_key, title="Исходный заголовок",
                   origin="Список", assignee="", deadline="04.12.2026", status=ST_IN_WORK, ext_status="needsAction",
                   gtasks_list_id="fixture-list", gtasks_task_id="fixture-task", gtasks_parent_id="parent",
                   gtasks_position="0001", link="https://mail.google.com/mail/u/0/#inbox/test",
                   overrides='{"title":"Уточнение","assignee":"Исполнитель","deadline":"05.12.2026"}',
                   extra_metadata="Синтетическое примечание")
        row.update(overrides)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO my_tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))

    def test_composite_rehearsal_publishes_all_supported_sources_together(self):
        from neuroday_contacts import list_contacts
        from staging.migration_rehearsal import rehearse_legacy_workspace

        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("CREATE TABLE contacts(telegram_id, name_lower, display_name, email)")
            db.execute("INSERT INTO contacts VALUES (51,'tester','Tester','tester@example.test')")
        self.put(source="telegram", source_key="tg:" + "3" * 32, origin="Telegram — Tester")
        with self.target.connect(write=True) as db:
            db.execute("DELETE FROM schedule")
        flow.meeting(self.target, 1, {
            "title": "Синтетическая встреча", "starts_at": "2026-12-05T00:15", "ends_at": "2026-12-05T01:15",
        })
        candidate = self.source.with_name("candidate.sqlite")
        original = self.target.path.read_bytes()
        reports = rehearse_legacy_workspace(
            self.target, candidate, self.source, {51: 1}, {51: "verified-synthetic-subject"}, {},
            historical_zones={1: "Europe/Saratov"},
        )
        self.assertEqual(reports.pop("historicalSchedule"), 1)
        self.assertTrue(all(report["created"] == 1 for report in reports.values()))
        workspace = Workspace(candidate)
        self.assertEqual(list_contacts(workspace, 1)[0]["first_name"], "Tester")
        meeting, = flow.snapshot(workspace, 1)["schedule"]
        self.assertEqual(meeting["canonical_start"], "2026-12-04T20:15+00:00")
        self.assertTrue({"Telegram", "Google Tasks"} <= {row["source"] for row in flow.snapshot(workspace, 1)["tasks"]})
        self.assertEqual(self.target.path.read_bytes(), original)
        self.put(source="unrecognized")
        blocked = self.source.with_name("blocked.sqlite")
        with self.assertRaises(Rejected):
            rehearse_legacy_workspace(self.target, blocked, self.source, {51: 1},
                                      {51: "verified-synthetic-subject"}, {})
        self.assertFalse(blocked.exists())

    def listing(self):
        return [row for row in flow.snapshot(self.target, 1)["tasks"] if row["source"] == "Google Tasks"]

    def test_roundtrip_preserves_identity_archive_manual_fields_and_source_file(self):
        before = self.source.read_bytes()
        report = plan(self.source, self.bindings)
        self.assertEqual(report["planned"], 1)
        self.assertEqual(report["issues"], {})
        self.assertEqual(apply_fixture(self.target, self.source, self.bindings, report["fingerprint"]),
                         {"created": 1, "skipped_other_sources": 0})
        task, = self.listing()
        self.assertEqual((task["title"], task["due"], task["assignee"]),
                         ("Уточнение", "2026-12-05", "Исполнитель"))
        provider = {"_listId": "fixture-list", "id": "fixture-task", "title": "Из Google",
                    "updated": "2026-12-07T10:00:00Z", "status": "completed", "due": "2026-12-07"}
        project(self.target, 1, self.bindings[51][1], [provider])
        self.assertEqual(len(self.listing()), 1)
        refreshed, = self.listing()
        self.assertEqual((refreshed["id"], refreshed["title"], refreshed["due"], refreshed["status"]),
                         (task["id"], task["title"], task["due"], ST_DONE))
        with self.target.connect() as db:
            archive = db.execute("SELECT legacy_key,payload FROM web_legacy_gtask_archive").fetchone()
        self.assertEqual(archive["legacy_key"], self.legacy_key)
        self.assertIn("extra_metadata", archive["payload"])
        self.assertEqual(apply_fixture(self.target, self.source, self.bindings, report["fingerprint"])["created"], 0)
        self.assertEqual(self.source.read_bytes(), before)

    def test_markers_stale_fingerprint_omitted_and_bad_identity(self):
        report = plan(self.source, self.bindings)
        ordinary = Workspace(self.target.path.with_name("ordinary.sqlite"))
        ordinary.initialize()
        with self.assertRaises(Rejected):
            apply_fixture(ordinary, self.source, self.bindings, report["fingerprint"])
        self.put(source="telegram")
        with self.assertRaises(Rejected):
            apply_fixture(self.target, self.source, self.bindings, report["fingerprint"])
        after = plan(self.source, self.bindings)
        self.assertEqual(after["issues"], {"other_sources": 1})
        self.assertEqual(plan(self.source, {})["issues"]["missing_identity"], 1)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("PRAGMA application_id=0")
        with self.assertRaises(InvalidBundle):
            plan(self.source, self.bindings)
        self.assertEqual(self.listing(), [])

    def test_unverified_key_or_encrypted_fixture_blocks_the_whole_transaction(self):
        self.put(gtasks_task_id="another-id", source_key="unverified-key")
        self.put(gtasks_task_id="encrypted", source_key=gt_key("fixture-list", "encrypted"),
                 title="enc:v1:synthetic-placeholder")
        report = plan(self.source, self.bindings)
        self.assertEqual(report["issues"], {"invalid_google_task": 2})
        with self.assertRaises(Rejected):
            apply_fixture(self.target, self.source, self.bindings, report["fingerprint"])
        self.assertEqual(self.listing(), [])

    def test_replay_under_different_google_subject_is_rejected(self):
        initial = plan(self.source, self.bindings)
        apply_fixture(self.target, self.source, self.bindings, initial["fingerprint"])
        before = self.listing()
        other = {51: (1, "synthetic-other-google-subject")}
        candidate = plan(self.source, other)
        with self.assertRaises(Rejected):
            apply_fixture(self.target, self.source, other, candidate["fingerprint"])
        self.assertEqual(self.listing(), before)

    def test_isolated_restore_preserves_archives_and_replay_identity(self):
        from staging.backup import copy_workspace

        manifest = plan(self.source, self.bindings)
        apply_fixture(self.target, self.source, self.bindings, manifest["fingerprint"])
        backup = self.target.path.with_name("backup.sqlite")
        restored = self.target.path.with_name("restored.sqlite")
        copy_workspace(self.target.path, backup)
        copy_workspace(backup, restored, restore=True)
        recovered = Workspace(restored)
        self.assertEqual(flow.snapshot(self.target, 1), flow.snapshot(recovered, 1))
        self.assertEqual(apply_fixture(recovered, self.source, self.bindings, manifest["fingerprint"])["created"], 0)
