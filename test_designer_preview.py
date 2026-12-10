from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
import demo_workflows as flow
from neuroday_contacts import birthdays, prepare
from staging.designer_preview import provision, revoke


class DesignerPreviewTests(unittest.TestCase):
    def test_isolated_seed_and_revoke_preserves_other_and_design_data(self):
        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "preview.sqlite")
            workspace.initialize()
            workspace.prepare_email_auth()
            flow.prepare(workspace)
            prepare(workspace)
            before = flow.snapshot(workspace, 1)
            email = "design-review@example.test"
            password = "test-fixture-only-password-123"
            counts = provision(workspace, email, password, now=datetime(2026, 12, 6, 8))
            self.assertEqual(counts, {"schedule": 6, "tasks": 7, "protocols": 3})
            token = workspace.email_auth(email, password)
            account, *_ = workspace.session(token)
            self.assertEqual(len(birthdays(workspace, account)), 2)
            snapshot = flow.snapshot(workspace, account)
            revoke(workspace, email)
            with self.assertRaises(Rejected):
                workspace.session(token)
            with self.assertRaises(Rejected):
                workspace.email_auth(email, password)
            self.assertEqual(flow.snapshot(workspace, account), snapshot)
            self.assertEqual(flow.snapshot(workspace, 1), before)
            with self.assertRaises(ValueError):
                revoke(workspace, "owner@example.test")
