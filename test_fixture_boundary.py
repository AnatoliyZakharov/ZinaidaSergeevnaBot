import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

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

    def test_existing_staging_workspace_rejects_writers_without_mutation(self):
        workspace = Workspace(self.db)
        workspace.initialize()
        create_app(workspace, "https://preview.example.test", private_preview=True)
        before = self.db.read_bytes()
        cases = (
            ("telegram", "--actor", "1", "--text", "/forward_fixture 12 Fixture text"),
            ("telegram", "--actor", "1", "--text", "/add_contact Someone fixture@example.test"),
            ("telegram", "--actor", "1", "--text", "/task_status 101 1 Выполнено"),
            ("google-tasks-fixture", "--actor", "1", "--fixture", str(self.tasks)),
        )
        for command, *arguments in cases:
            with self.subTest(command=command, arguments=arguments[:3]):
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
        transfer = self.cli("telegram", "--actor", "1", "--text", "/forward_fixture 12 Fixture text")
        self.assertEqual(transfer.returncode, 0, transfer.stderr)
        self.assertTrue(json.loads(transfer.stdout)["created"])
        tasks = {item["title"] for item in snapshot(workspace, 1)["tasks"]}
        self.assertTrue({"Google fixture test", "Fixture text"} <= tasks)
        with self.assertRaises(Rejected):
            create_app(workspace, "https://preview.example.test", private_preview=True)
        self.assertEqual(self.cli("preview-account", "--email", "fixture@example.test").returncode, 1)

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
                copy_workspace(backup, restored, restore=True)
                self.assertEqual(Workspace(backup).fixture_writes_enabled(), allow_fixtures)
                self.assertEqual(Workspace(restored).fixture_writes_enabled(), allow_fixtures)
