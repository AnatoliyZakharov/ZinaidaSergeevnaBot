from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import demo_workflows as flow
from demo_core import Rejected, Workspace
from my_tasks import ST_DONE, ST_IN_WORK
from neuroday_google_tasks import prepare, project


class GoogleTasksProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize()
        flow.prepare(self.workspace)
        prepare(self.workspace)
        self.item = {"_listId": "test-list", "id": "test-task", "title": "Из источника",
                     "status": "needsAction", "updated": "2026-12-01T10:00:00Z",
                     "due": "2026-12-05T00:00:00Z", "parent": "parent-task", "position": "0001",
                     "links": [{"type": "email", "link": "https://mail.google.com/mail/u/0/#inbox/test"}]}

    def import_page(self, *items, account=1, subject="synthetic-subject"):
        return project(self.workspace, account, subject, items)

    def tasks(self, account=1):
        return [row for row in flow.snapshot(self.workspace, account)["tasks"] if row["source"] == "Google Tasks"]

    def test_project_visible_tasks_with_scoped_identity_and_metadata(self):
        self.assertEqual(self.import_page(self.item, self.item), {"created": 1, "updated": 0})
        task = self.tasks()[0]
        self.assertEqual((task["status"], task["due"]), (ST_IN_WORK, "2026-12-05"))
        self.assertEqual(self.tasks(2), [])
        with self.assertRaises(Rejected):
            self.import_page(self.item, subject="other-principal")
        self.assertEqual(self.tasks(), [task])
        self.assertEqual(self.import_page(self.item, account=2, subject="other-principal")["created"], 1)
        with self.workspace.connect() as db:
            row = db.execute("SELECT list_id,parent_id,position,email_link FROM web_google_task_source WHERE task=?",
                             (task["id"],)).fetchone()
            self.assertEqual(tuple(row), ("test-list", "parent-task", "0001", self.item["links"][0]["link"]))

    def test_three_way_merge_and_stale_replay(self):
        self.import_page(self.item)
        task = self.tasks()[0]
        flow.task(self.workspace, 1, "edit", {"id": task["id"], "version": task["version"],
                  "title": "Ручное уточнение", "due": task["due"], "assigner": "Пользователь"})
        self.import_page(dict(self.item, title="Удалённая правка", due="2026-12-09T00:00:00Z",
                              status="completed", updated="2026-12-02T10:00:00Z"))
        changed = self.tasks()[0]
        self.assertEqual((changed["id"], changed["title"], changed["due"], changed["status"], changed["assigner"]),
                         (task["id"], "Ручное уточнение", "2026-12-09", ST_DONE, "Пользователь"))
        self.assertEqual(self.import_page(self.item)["updated"], 0)
        self.assertEqual(self.tasks()[0], changed)

    def test_missing_deleted_partial_and_local_delete(self):
        self.import_page(self.item)
        task = self.tasks()[0]
        self.import_page(dict(self.item, deleted=True))
        self.import_page()
        self.assertEqual(self.tasks(), [task])
        with self.assertRaises(Rejected):
            self.import_page(dict(self.item, id="valid-new"), {"id": "incomplete"})
        self.assertEqual(self.tasks(), [task])
        flow.task(self.workspace, 1, "delete", {"id": task["id"], "version": task["version"]})
        self.assertEqual(self.import_page(dict(self.item, updated="2026-12-02T10:00:00Z"))["created"], 0)
        self.assertEqual(self.tasks(), [])

    def test_conflicting_duplicates_and_unsafe_links(self):
        with self.assertRaises(Rejected):
            self.import_page(self.item, dict(self.item, title="Другое название"))
        self.assertEqual(self.tasks(), [])
        self.import_page(dict(self.item, links=[{"type": "email", "link": "https://mail.google.com@else.test/mail/"}]))
        with self.workspace.connect() as db:
            self.assertIsNone(db.execute("SELECT email_link FROM web_google_task_source").fetchone()[0])

    def test_tombstones_prevent_out_of_order_creation_and_update(self):
        tombstone = dict(self.item, deleted=True, updated="2026-12-03T10:00:00Z")
        self.import_page(tombstone)
        self.import_page(self.item)
        self.assertEqual(self.tasks(), [])

        self.import_page(self.item, account=2)
        original = self.tasks(2)
        self.import_page(tombstone, account=2)
        self.import_page(dict(self.item, title="Устаревшее", updated="2026-12-02T10:00:00Z"), account=2)
        self.assertEqual(self.tasks(2), original)

    def test_partial_page_list_move_stops_without_a_duplicate(self):
        self.import_page(self.item)
        original = self.tasks()
        with self.assertRaises(Rejected) as conflict:
            self.import_page(dict(self.item, _listId="other-list", updated="2026-12-02T10:00:00Z"))
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(self.tasks(), original)
