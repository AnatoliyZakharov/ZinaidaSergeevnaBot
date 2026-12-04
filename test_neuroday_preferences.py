import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import demo_workflows
from demo_core import Rejected, Workspace
from neuroday_preferences import DEVICE_LEASE, get, prepare, save
from neuroday_contacts import list_contacts
from saas_demo import demo_telegram
from staging.backup import copy_workspace


class PreferenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Workspace(Path(temporary.name) / "workspace.sqlite")
        self.workspace.initialize()
        prepare(self.workspace)

    def settings(self, timezone="Asia/Anadyr", mode="manual"):
        return {"revision": get(self.workspace, 1)["revision"], "name": "Тестовый профиль",
                "workStart": "08:30", "workEnd": "16:40",
                "timezoneMode": mode, "timezone": timezone}

    def test_device_lease_manual_priority_and_account_isolation(self):
        before = self.workspace.snapshot(1)["schedule"]
        first = save(self.workspace, 1, {"browserTimezone": "Europe/Saratov"}, "device-1", now=100)
        blocked = save(self.workspace, 1, {"browserTimezone": "Asia/Anadyr"}, "device-2", now=101)
        self.assertEqual(first, blocked)
        changed = save(self.workspace, 1, {"browserTimezone": "Asia/Anadyr"}, "device-2",
                       now=100 + DEVICE_LEASE)
        self.assertEqual(changed["timezone"], "Asia/Anadyr")
        manual = save(self.workspace, 1, self.settings("Europe/Moscow"), "device-1", now=250)
        self.assertEqual(save(self.workspace, 1, {"browserTimezone": "Asia/Yekaterinburg"},
                              "device-2", now=1000), manual)
        self.assertEqual(get(self.workspace, 2)["timezone"], "Europe/Moscow")
        self.assertEqual(self.workspace.snapshot(1)["schedule"], before)
        save(self.workspace, 1, self.settings(mode="auto"), "device-1", now=1100)
        automatic = save(self.workspace, 1, {"browserTimezone": "Asia/Yekaterinburg"}, "device-1", now=1101)
        self.assertEqual(automatic["timezone"], "Asia/Yekaterinburg")

    def test_validation_revision_and_panel_persistence(self):
        with self.assertRaises(Rejected):
            save(self.workspace, 1, self.settings("../zone"), "device-1")
        with self.assertRaises(Rejected):
            save(self.workspace, 1, {**self.settings(), "workEnd": "07:00"}, "device-1")
        value = save(self.workspace, 1, {"navCollapsed": True, "revision": 0}, "device-1")
        self.assertEqual(value, get(Workspace(self.workspace.path), 1))
        self.assertFalse(get(self.workspace, 2)["navCollapsed"])
        with self.assertRaises(Rejected) as stale:
            save(self.workspace, 1, {"navCollapsed": False, "revision": 0}, "device-2")
        self.assertEqual(stale.exception.status, 409)

    async def test_offline_telegram_and_web_service_share_contacts(self):
        await demo_telegram(self.workspace, 1, "/add_contact Анна Тестовая anna@example.test")
        entries = list_contacts(self.workspace, 1, "Тестовая")
        self.assertEqual(entries[0]["email"], "anna@example.test")
        self.assertEqual(json.loads(await demo_telegram(self.workspace, 2, "/contacts")), [])
        self.assertEqual(json.loads(await demo_telegram(self.workspace, 1, "/contacts")), entries)

    async def test_offline_telegram_fixture_lands_in_workspace_tasks(self):
        result = json.loads(await demo_telegram(self.workspace, 1, "/forward_fixture 12 Тестовое поручение"))
        replay = json.loads(await demo_telegram(self.workspace, 1, "/forward_fixture 12 Повтор"))
        self.assertTrue(result["created"])
        self.assertEqual(replay, {"id": result["id"], "created": False})
        items = demo_workflows.snapshot(self.workspace, 1)["tasks"]
        item = next(row for row in items if row["id"] == result["id"])
        self.assertEqual((item["title"], item["source"]), ("Тестовое поручение", "Telegram"))
        self.assertFalse(any(row["id"] == result["id"] for row in demo_workflows.snapshot(self.workspace, 2)["tasks"]))

    def test_restore_keeps_preferences_and_releases_device_lease(self):
        initial = save(self.workspace, 1, {"browserTimezone": "Asia/Anadyr"}, "old-device", now=100)
        backup = self.workspace.path.with_name("backup.sqlite")
        restored = self.workspace.path.with_name("restored.sqlite")
        copy_workspace(self.workspace.path, backup)
        copy_workspace(backup, restored, restore=True)
        recovered = Workspace(restored)
        self.assertEqual(get(recovered, 1), initial)
        chosen = save(recovered, 1, {"browserTimezone": "Europe/Saratov"}, "new-device", now=101)
        self.assertEqual(chosen["timezone"], "Europe/Saratov")
