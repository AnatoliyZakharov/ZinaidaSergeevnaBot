import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import demo_workflows as flow
from demo_core import Rejected, Workspace
from my_tasks import ST_DONE, ST_IN_WORK, ST_UNVERIFIED


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Workspace(Path(temp.name) / "fixture.sqlite")
        self.workspace.initialize()
        flow.prepare(self.workspace)

    def test_calendar_create_edit_conflict_past_read_only_and_tenant(self):
        soon = datetime.now() + timedelta(days=1)
        fields = {"title": "Синтетическая встреча", "starts_at": soon.isoformat(timespec="minutes"),
                  "ends_at": (soon + timedelta(hours=1)).isoformat(timespec="minutes"),
                  "attendees": "Анна", "venue": "Демо", "description": "Согласование"}
        item_id = flow.meeting(self.workspace, 1, fields)
        row = next(item for item in flow.snapshot(self.workspace, 1)["schedule"] if item["id"] == item_id)
        self.assertEqual(row["attendees"], "Анна")
        data = {**fields, "id": item_id, "version": row["version"], "title": "Обновление"}
        with self.assertRaises(Rejected) as denied:
            flow.meeting(self.workspace, 2, data)
        self.assertEqual(denied.exception.status, 404)
        flow.meeting(self.workspace, 1, data)
        with self.assertRaises(Rejected) as stale:
            flow.meeting(self.workspace, 1, data)
        self.assertEqual(stale.exception.status, 409)
        past = soon - timedelta(days=3)
        past_id = flow.meeting(self.workspace, 1, {**fields, "starts_at": past.isoformat(timespec="minutes"),
            "ends_at": (past + timedelta(hours=1)).isoformat(timespec="minutes")})
        with self.assertRaises(Rejected) as finished:
            flow.meeting(self.workspace, 1, {**fields, "id": past_id, "version": 1})
        self.assertEqual(finished.exception.status, 409)

    def test_assignee_migration_keeps_assigner_and_protocol(self):
        flow.seed(self.workspace, 1)
        before = flow.snapshot(self.workspace, 1)
        item = next(row for row in before["tasks"] if row["protocol"] is not None)
        task_id = item["id"]
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE demo_task_details SET assigner=? WHERE task=?", ("Поручитель", task_id))
            db.execute("DROP TABLE demo_task_assignees")
        flow.prepare(self.workspace)
        flow.prepare(self.workspace)

        def current():
            return next(row for row in flow.snapshot(self.workspace, 1)["tasks"] if row["id"] == task_id)

        migrated = current()
        self.assertEqual((migrated["protocol"], migrated["assigner"], migrated["assignee"]),
                         (item["protocol"], "Поручитель", ""))
        update = {"id": task_id, "version": migrated["version"], "title": migrated["title"],
                  "assignee": "Исполнитель", "due": "2026-12-10"}
        with self.assertRaises(Rejected) as denied:
            flow.task(self.workspace, 2, "edit", update)
        self.assertEqual(denied.exception.status, 404)
        flow.task(self.workspace, 1, "edit", update)
        with self.assertRaises(Rejected) as stale:
            flow.task(self.workspace, 1, "edit", {**update, "assignee": "Чужой черновик"})
        self.assertEqual(stale.exception.status, 409)
        changed = current()
        self.assertEqual((changed["assigner"], changed["assignee"], changed["protocol"], changed["due"]),
                         ("Поручитель", "Исполнитель", item["protocol"], "2026-12-10"))
        flow.task(self.workspace, 1, "edit", {"id": task_id, "version": changed["version"],
                  "title": "Новое название", "due": changed["due"]})
        self.assertEqual(current()["assignee"], "Исполнитель")
        self.assertEqual(flow.snapshot(self.workspace, 1)["protocols"], before["protocols"])

    def test_mymeet_verification_and_protocol_scope(self):
        flow.seed(self.workspace, 1)
        flow.seed(self.workspace, 1)
        scoped = flow.snapshot(self.workspace, 1)
        self.assertEqual(len(scoped["protocols"]), 3)
        self.assertEqual(flow.snapshot(self.workspace, 2)["protocols"], [])
        item = next(row for row in scoped["tasks"] if row["source"] == "MYmeet")
        self.assertEqual(item["status"], ST_UNVERIFIED)
        data = {"id": item["id"], "version": item["version"], "title": item["title"], "assigner": "Анна", "due": ""}
        with self.assertRaises(Rejected):
            flow.task(self.workspace, 1, "verify", data)
        with self.assertRaises(Rejected):
            self.workspace.edit(1, "tasks", item["id"], {"version": item["version"], "status": ST_DONE})
        with self.assertRaises(Rejected) as denied:
            flow.task(self.workspace, 2, "verify", {**data, "no_due": True})
        self.assertEqual(denied.exception.status, 404)
        flow.task(self.workspace, 1, "verify", {**data, "no_due": True})
        after = next(row for row in flow.snapshot(self.workspace, 1)["tasks"] if row["id"] == item["id"])
        self.assertEqual((after["status"], after["protocol"]), (ST_IN_WORK, item["protocol"]))
        self.assertEqual(after["source"], "MYmeet")
        flow.task(self.workspace, 1, "status", {"id": after["id"], "version": after["version"], "status": ST_DONE})
        after = next(row for row in flow.snapshot(self.workspace, 1)["tasks"] if row["id"] == item["id"])
        self.assertEqual(after["status"], ST_DONE)
        with self.assertRaises(Rejected):
            flow.task(self.workspace, 1, "delete", {"id": item["id"], "version": item["version"]})
        flow.task(self.workspace, 1, "delete", {"id": after["id"], "version": after["version"]})
        self.assertEqual(len(flow.snapshot(self.workspace, 1)["protocols"]), 3)


if __name__ == "__main__":
    unittest.main()
