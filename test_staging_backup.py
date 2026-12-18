"""Backup and restore checks against temporary synthetic workspaces."""
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from demo_core import Rejected, Workspace
from staging.backup import copy_workspace


class StagingBackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_roundtrip_keeps_committed_rows_and_invalidates_sessions_and_links(self):
        source = Workspace(self.directory / "live.sqlite")
        source.initialize()
        challenge = source.start_link(1)
        source.confirm_link(1, challenge["code"])
        token = source.finish_link(challenge["code"], challenge["browser_secret"])
        pending_link = source.start_link(2)
        source.confirm_link(2, pending_link["code"])

        backup = self.directory / "backup.sqlite"
        restored_path = self.directory / "restored.sqlite"
        # Keep WAL open to make the latest committed edit depend on SQLite's
        # backup API, rather than a copy of the main file alone.
        with closing(sqlite3.connect(source.path)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("BEGIN")
            writer.execute("SELECT count(*) FROM tasks").fetchone()
            edited = source.edit(1, "tasks", 101, {"title": "Сохранённое изменение", "version": 1})
            self.assertTrue(Path(str(source.path) + "-wal").is_file())
            copy_workspace(source.path, backup)
        copy_workspace(backup, restored_path, restore=True)

        restored = Workspace(restored_path)
        self.assertIn(edited, restored.items(1, "tasks"))
        self.assertEqual(restored.items(2, "tasks"), source.items(2, "tasks"))
        self.assertEqual(restored.items(1, "schedule"), source.items(1, "schedule"))
        with self.assertRaises(Rejected):
            restored.session(token)
        with self.assertRaises(Rejected):
            restored.finish_link(pending_link["code"], pending_link["browser_secret"])
        self.assertEqual(source.session(token)[0], 1)
        self.assertEqual(Workspace(backup).session(token)[0], 1)
        with restored.connect() as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertIsNone(connection.execute("PRAGMA foreign_key_check").fetchone())
            for table in ("links", "sessions"):
                self.assertEqual(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        for file in (backup, restored_path):
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertEqual(set(self.directory.iterdir()), {source.path, backup, restored_path})

    def test_legacy_and_foreign_key_damage_are_refused(self):
        legacy = self.directory / "legacy.sqlite"
        destination = self.directory / "never.sqlite"
        with closing(sqlite3.connect(legacy)) as connection, connection:
            connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        before = legacy.read_bytes()
        for restore in (False, True):
            with self.assertRaises(ValueError):
                copy_workspace(legacy, destination, restore=restore)
        self.assertEqual(legacy.read_bytes(), before)
        self.assertFalse(destination.exists())

        workspace = Workspace(self.directory / "demo.sqlite")
        workspace.initialize()
        with closing(sqlite3.connect(workspace.path)) as connection, connection:
            connection.execute("UPDATE tasks SET space = -1 WHERE id = 101")
        with self.assertRaisesRegex(ValueError, "foreign key"):
            copy_workspace(workspace.path, destination)
        self.assertFalse(destination.exists())

    def test_existing_destination_file_and_dangling_symlink_are_preserved(self):
        source = Workspace(self.directory / "demo.sqlite")
        source.initialize()
        existing = self.directory / "existing.sqlite"
        existing.write_bytes(b"retain this")
        dangling = self.directory / "dangling.sqlite"
        dangling.symlink_to(self.directory / "missing.sqlite")
        for destination in (existing, dangling, source.path):
            for restore in (False, True):
                with self.assertRaises(FileExistsError):
                    copy_workspace(source.path, destination, restore=restore)
        self.assertEqual(existing.read_bytes(), b"retain this")
        self.assertTrue(dangling.is_symlink())
        self.assertFalse(os.path.exists(dangling))
        self.assertTrue(source.items(1, "tasks"))


if __name__ == "__main__":
    unittest.main()
