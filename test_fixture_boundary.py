import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from demo_core import Rejected, Workspace
from demo_workflows import snapshot
from saas_demo import create_app
from staging.backup import copy_workspace


class FixtureBoundaryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "workspace.sqlite"
        self.tasks = self.root / "tasks.json"
        self.tasks.write_text(json.dumps({
            "data_class": "synthetic",
            "subject": "synthetic-test-owner",
            "items": [{
                "_listId": "fixture-list", "id": "fixture-task", "title": "Google fixture test",
                "status": "needsAction", "updated": "2026-12-01T10:00:00Z",
            }],
        }), encoding="utf-8")

    def cli(self, command, *args):
        return subprocess.run([sys.executable, "-B", "-m", "saas_demo", command, "--db",
                               str(self.db), *args], capture_output=True, encoding="utf-8",
                              timeout=10, check=False)

    def test_private_workspace_rejects_fixture_cli_without_mutation(self):
        workspace = Workspace(self.db)
        workspace.initialize()
        with patch.dict(os.environ, {"NEURODAY_WEB_PREVIEW_APPROVED": "1"}, clear=True):
            create_app(workspace, "https://preview.example.test", private_preview=True)
        before = self.db.read_bytes()
        cases = (
            ("google-tasks-fixture", "--actor", "1", "--fixture", str(self.tasks)),
            ("serve", "--cert", "absent", "--key", "absent", "--test-mailbox", str(self.root)),
        )
        for command, *arguments in cases:
            with self.subTest(command=command):
                rejected = self.cli(command, *arguments)
                self.assertEqual(rejected.returncode, 1)
                self.assertIn("--allow-fixtures", rejected.stderr)
                self.assertEqual(rejected.stdout, "")
                self.assertEqual(self.db.read_bytes(), before)
        self.assertNotEqual(self.cli("init", "--allow-fixtures").returncode, 0)
        self.assertEqual(self.db.read_bytes(), before)

    def test_opt_in_database_accepts_cli_projections_but_not_private_preview(self):
        self.assertEqual(self.cli("init", "--allow-fixtures").returncode, 0)
        workspace = Workspace(self.db)
        self.assertTrue(workspace.fixture_writes_enabled())
        transfer = self.cli("google-tasks-fixture", "--actor", "1", "--fixture", str(self.tasks))
        self.assertEqual(transfer.returncode, 0, transfer.stderr)
        self.assertEqual(json.loads(transfer.stdout)["created"], 1)
        self.assertIn("Google fixture test", {item["title"] for item in snapshot(workspace, 1)["tasks"]})
        with patch.dict(os.environ, {"NEURODAY_WEB_PREVIEW_APPROVED": "1"}, clear=True), self.assertRaises(Rejected):
            create_app(workspace, "https://preview.example.test", private_preview=True)

    def test_retired_and_production_commands_do_not_exist(self):
        for command in ("telegram", "preview-account"):
            self.assertEqual(self.cli(command).returncode, 2)
        self.assertEqual(self.cli("init", "--allow-fixtures").returncode, 0)
        refused = self.cli("serve", "--cert", "c", "--key", "k", "--test-mailbox", str(self.root),
                           "--preview-origin", "https://preview.example.test")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("unrecognized arguments", refused.stderr)

    def test_access_commands_work_on_a_working_database(self):
        self.assertEqual(self.cli("init").returncode, 0)
        workspace = Workspace(self.db)
        with workspace.connect(write=True) as db:
            account = workspace.create_account(db, "Ольга")
            token = workspace.issue_session(db, account)
        unknown = self.cli("close-access", "--account", "7")
        self.assertEqual((unknown.returncode, unknown.stderr), (1, "Аккаунт не найден.\n"))
        self.assertEqual(workspace.session(token)[0], account)
        self.assertEqual(self.cli("close-access", "--account", str(account)).returncode, 0)
        with self.assertRaises(Rejected):
            workspace.session(token)
        with workspace.connect(write=True) as db, self.assertRaises(Rejected):
            workspace.issue_session(db, account)
        self.assertEqual(self.cli("open-access", "--account", str(account)).returncode, 0)
        with workspace.connect(write=True) as db:
            workspace.issue_session(db, account)
        missing = subprocess.run([sys.executable, "-B", "-m", "saas_demo", "close-access", "--db",
                                  str(self.root / "missing.sqlite"), "--account", "1"],
                                 capture_output=True, encoding="utf-8", timeout=10, check=False)
        self.assertEqual((missing.returncode, missing.stderr), (1, "Не удалось открыть базу.\n"))
        self.assertFalse((self.root / "missing.sqlite").exists())

    def test_default_cli_init_does_not_authorize_fixture_writes(self):
        self.assertEqual(self.cli("init").returncode, 0)
        self.assertFalse(Workspace(self.db).fixture_writes_enabled())

    def test_backup_restore_preserves_fixture_capability_without_granting_it(self):
        for allow_fixtures in (False, True):
            with self.subTest(allow_fixtures=allow_fixtures):
                original = self.root / f"{allow_fixtures}-original.sqlite"
                backup = self.root / f"{allow_fixtures}-backup.sqlite"
                restored = self.root / f"{allow_fixtures}-restored.sqlite"
                Workspace(original).initialize(allow_fixtures=allow_fixtures)
                copy_workspace(original, backup)
                copy_workspace(backup, restored)
                self.assertEqual(Workspace(backup).fixture_writes_enabled(), allow_fixtures)
                self.assertEqual(Workspace(restored).fixture_writes_enabled(), allow_fixtures)
