from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
from neuroday_contacts import list_contacts, update_contact
from staging.migrate_legacy_contacts import apply_fixture, plan
from staging.migrate_legacy_google_tasks import LEGACY_TASK_FIXTURE_ID


class ContactMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.source = root / "legacy.sqlite"
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript(f"""
                PRAGMA application_id={LEGACY_TASK_FIXTURE_ID};
                PRAGMA user_version=1;
                CREATE TABLE users(telegram_id INTEGER PRIMARY KEY);
                CREATE TABLE contacts(telegram_id INTEGER, name_lower TEXT, display_name TEXT, email TEXT, custom TEXT);
                INSERT INTO users VALUES (25);
                INSERT INTO contacts VALUES (25,'имя фамилия','Имя Фамилия','fixture@example.test','архив');
            """)
        self.target = Workspace(root / "target.sqlite")
        self.target.initialize(allow_fixtures=True)
        self.mapping = {25: 1}

    def apply(self, mapping=None):
        mapping = mapping or self.mapping
        return apply_fixture(self.target, self.source, mapping, plan(self.source, mapping)["fingerprint"])

    def test_roundtrip_keeps_name_without_guessing_and_retains_manual_edits(self):
        original = self.source.read_bytes()
        self.assertEqual(self.apply(), {"created": 1})
        contact, = list_contacts(self.target, 1)
        self.assertEqual((contact["first_name"], contact["last_name"]), ("Имя Фамилия", ""))
        self.assertEqual(list_contacts(self.target, 2), [])
        update_contact(self.target, 1, contact["id"], contact["version"],
                       {"first_name": "Уточнённое имя", "email": contact["email"]})
        self.assertEqual(self.apply(), {"created": 0})
        self.assertEqual(list_contacts(self.target, 1)[0]["first_name"], "Уточнённое имя")
        with self.target.connect() as db:
            self.assertIn("custom", db.execute("SELECT payload FROM web_legacy_contact_archive").fetchone()[0])
        self.assertEqual(self.source.read_bytes(), original)

    def test_wrong_space_stale_plan_and_unmarked_destination_are_rejected(self):
        fingerprint = plan(self.source, self.mapping)["fingerprint"]
        ordinary = Workspace(self.target.path.with_name("ordinary.sqlite"))
        ordinary.initialize()
        with self.assertRaises(Rejected):
            apply_fixture(ordinary, self.source, self.mapping, fingerprint)
        self.apply()
        with self.assertRaises(Rejected):
            self.apply({25: 2})
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE contacts SET custom='изменено'")
        with self.assertRaises(Rejected):
            apply_fixture(self.target, self.source, self.mapping, fingerprint)
        self.assertEqual(list_contacts(self.target, 2), [])
