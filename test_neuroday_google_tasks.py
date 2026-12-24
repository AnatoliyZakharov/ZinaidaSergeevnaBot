from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import demo_workflows as flow
from demo_core import Rejected, Workspace
from my_tasks import ST_CANCELLED, ST_DONE, ST_IN_WORK
from neuroday_google_tasks import MAX_CANCELLATIONS, plan_status_changes, prepare, project


class GoogleTasksProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize(allow_fixtures=True)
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

    def test_complete_reconciliation_moves_without_changing_local_id(self):
        self.import_page(self.item)
        task = self.tasks()[0]
        flow.task(self.workspace, 1, "edit", {"id": task["id"], "version": task["version"],
                  "title": "Сохранить ручную правку", "due": task["due"]})
        moved = dict(self.item, _listId="other-list", parent="other-parent",
                     updated="2026-12-03T10:00:00Z")
        deleted = dict(self.item, deleted=True, updated="2026-12-02T10:00:00Z")
        result = project(self.workspace, 1, "synthetic-subject", [deleted, moved], complete=True)
        self.assertEqual(result, {"created": 0, "updated": 0, "moved": 1, "cancelled": 0})
        current, = self.tasks()
        self.assertEqual((current["id"], current["title"]), (task["id"], "Сохранить ручную правку"))
        self.assertEqual(self.import_page(self.item), {"created": 0, "updated": 0})
        with self.workspace.connect() as db:
            meta = db.execute("SELECT list_id,parent_id FROM web_google_task_source WHERE task=?",
                              (task["id"],)).fetchone()
            self.assertEqual(tuple(meta), ("other-list", "other-parent"))

    def test_explicit_cancellation_only_in_complete_feed_and_fresh_tombstone(self):
        self.import_page(self.item)
        task, = self.tasks()
        complete = lambda items: project(self.workspace, 1, "synthetic-subject", items, complete=True)
        self.assertEqual(complete([])["cancelled"], 0)
        self.assertEqual(complete([dict(self.item, deleted=True)])["cancelled"], 0)
        tombstone = dict(self.item, deleted=True, updated="2026-12-02T10:00:00Z")
        self.import_page(tombstone)
        self.assertEqual(self.tasks(), [task])
        self.assertEqual(complete([tombstone])["cancelled"], 1)
        self.assertEqual(complete([tombstone])["cancelled"], 0)
        row, = self.tasks()
        self.assertEqual((row["id"], row["status"], row["version"]),
                         (task["id"], ST_CANCELLED, task["version"] + 1))

    def test_bulk_cancellation_rolls_back_complete_batch(self):
        items = [dict(self.item, id=f"test-item-{i}") for i in range(MAX_CANCELLATIONS + 1)]
        self.import_page(*items)
        tasks = self.tasks()
        with self.assertRaises(Rejected) as error:
            project(self.workspace, 1, "synthetic-subject",
                    [dict(item, deleted=True, updated="2026-12-03T10:00:00Z") for item in items],
                    complete=True)
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.tasks(), tasks)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM web_google_task_tombstone").fetchone()[0], 0)

    def test_manual_edit_survives_remote_temporarily_matching_value(self):
        self.import_page(self.item)
        task, = self.tasks()
        flow.task(self.workspace, 1, "edit", {"id": task["id"], "version": task["version"],
                  "title": "Ручной текст", "due": "2026-12-07"})
        self.import_page(dict(self.item, title="Ручной текст", due="2026-12-07",
                              updated="2026-12-02T10:00:00Z"))
        self.import_page(dict(self.item, title="Удалённый текст", due="2026-12-10",
                              updated="2026-12-03T10:00:00Z"))
        row, = self.tasks()
        self.assertEqual((row["title"], row["due"]), ("Ручной текст", "2026-12-07"))

    def test_status_plan_scopes_uses_baseline_and_respects_tombstone(self):
        self.import_page(self.item)
        task, = self.tasks()
        flow.task(self.workspace, 1, "status", {"id": task["id"], "version": task["version"], "status": ST_DONE})
        self.assertEqual(plan_status_changes(self.workspace, 2, "another"), [])
        with self.assertRaises(Rejected):
            plan_status_changes(self.workspace, 1, "another")
        status, = plan_status_changes(self.workspace, 1, "synthetic-subject")
        self.assertEqual(status, {"id": task["id"], "version": 2, "list_id": "test-list",
                                  "provider_id": "test-task", "updated": "2026-12-01T10:00:00.000000+00:00",
                                  "status": "completed", "expected": "needsAction"})
        self.import_page(dict(self.item, deleted=True, updated="2026-12-02T10:00:00Z"))
        self.assertEqual(plan_status_changes(self.workspace, 1, "synthetic-subject"), [])

    def test_guard_runs_in_writer_and_rejection_rolls_back_all_rows(self):
        def guard(db):
            self.assertTrue(db.in_transaction)
            raise Rejected(409, "Подключение изменилось.")

        for payload in ([self.item], []):
            with self.assertRaises(Rejected):
                project(self.workspace, 1, "synthetic-subject", payload, complete=True, guard=guard)
        self.assertEqual(self.tasks(), [])
        with self.workspace.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM web_google_task_owner").fetchone())

    def test_empty_snapshot_cannot_change_existing_subject(self):
        self.import_page(self.item)
        with self.assertRaises(Rejected):
            self.import_page(subject="another-subject")
        self.assertEqual(len(self.tasks()), 1)
