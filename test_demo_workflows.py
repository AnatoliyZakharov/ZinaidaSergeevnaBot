import sqlite3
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

    def test_move_preserves_elapsed_duration_and_cancel_preserves_history(self):
        item_id = flow.meeting(self.workspace, 1, {
            "title": "Встреча", "starts_at": "2027-11-01T10:00", "ends_at": "2027-11-01T11:00",
            "attendees": "Анна", "description": "Сохранить",
        }, display_timezone="Europe/Paris")
        request = {"id": item_id, "version": 1, "starts_at": "2027-10-31T01:45"}
        with self.assertRaises(Rejected):
            flow.move_meeting(self.workspace, 2, request, display_timezone="Europe/Paris")
        flow.move_meeting(self.workspace, 1, request, display_timezone="Europe/Paris")
        with self.assertRaises(Rejected):
            flow.move_meeting(self.workspace, 1, request, display_timezone="Europe/Paris")
        moved = next(row for row in flow.snapshot(self.workspace, 1, display_timezone="Europe/Paris")["schedule"]
                     if row["id"] == item_id)
        self.assertEqual((moved["ends_at"], moved["canonical_end"], moved["attendees"]),
                         ("2027-10-31T02:45", "2027-10-31T00:45:00+00:00", "Анна"))
        with self.assertRaises(Rejected):
            flow.cancel_meeting(self.workspace, 1, {"id": item_id, "version": 2, "confirmed": False})
        flow.cancel_meeting(self.workspace, 1, {"id": item_id, "version": 2, "confirmed": True})
        result = flow.snapshot(self.workspace, 1, display_timezone="Europe/Paris")
        self.assertNotIn(item_id, [row["id"] for row in result["schedule"]])
        cancelled, = result["cancelledSchedule"]
        self.assertEqual((cancelled["id"], cancelled["version"], cancelled["canonical_end"],
                          cancelled["read_only"], cancelled["description"]),
                         (item_id, 3, moved["canonical_end"], True, "Сохранить"))
        self.assertEqual(flow.snapshot(self.workspace, 2)["cancelledSchedule"], [])
        with self.assertRaises(Rejected):
            flow.move_meeting(self.workspace, 1, {**request, "version": 3}, display_timezone="Europe/Paris")

    def test_default_end_adds_elapsed_hour_during_gap_and_fold(self):
        for start, expected in (("2027-03-28T01:45", "2027-03-28T03:45"),
                                ("2027-10-31T01:45", "2027-10-31T02:45")):
            end = flow.meeting_end(start, "Europe/Paris")
            self.assertEqual(end["end"], expected)
            item_id = flow.meeting(self.workspace, 1, {"title": "Час", "starts_at": start,
                "ends_at": expected, "defaultEnd": True}, display_timezone="Europe/Paris")
            row = next(item for item in flow.snapshot(self.workspace, 1)["schedule"] if item["id"] == item_id)
            self.assertEqual(row["canonical_end"], end["canonicalEnd"])


    def test_move_legacy_with_explicit_unambiguous_bounds(self):
        item_id = flow.meeting(self.workspace, 1, {
            "title": "Старая встреча", "starts_at": "2027-11-01T10:00", "ends_at": "2027-11-01T10:45",
        })
        flow.move_meeting(self.workspace, 1, {"id": item_id, "version": 1, "starts_at": "2027-11-02T10:00"},
                          display_timezone="Europe/Saratov")
        row = next(item for item in flow.snapshot(self.workspace, 1)["schedule"] if item["id"] == item_id)
        self.assertEqual(row["canonical_end"], "2027-11-02T06:45:00+00:00")

    def test_active_schedule_filters_without_deleting_history(self):
        original = self.workspace.items(1, "schedule")
        item_id = original[0]["id"]
        flow.cancel_meeting(self.workspace, 1, {"id": item_id, "version": original[0]["version"], "confirmed": True})
        rows = self.workspace.items(1, "schedule")
        self.assertEqual([row["id"] for row in rows], [row["id"] for row in original])
        self.assertNotIn(item_id, [row["id"] for row in flow.active_schedule(self.workspace, 1, rows)])



class DeletedIdReuseTest(unittest.TestCase):
    """Codex MAJOR-1 (PR #77): a stale delete must not remove a new task that got the same id."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Workspace(Path(self.tmp.name) / "w.sqlite")
        self.workspace.initialize()
        flow.prepare(self.workspace)

    def tearDown(self):
        self.tmp.cleanup()

    def _create(self, title):
        return flow.task(self.workspace, 1, "create", {"title": title})

    def test_stale_delete_does_not_hit_new_task(self):
        first = self._create("A")
        flow.task(self.workspace, 1, "delete", {"id": first, "version": 1})
        second = self._create("B")
        self.assertNotEqual(first, second)
        with self.assertRaises(Rejected):
            flow.task(self.workspace, 1, "delete", {"id": first, "version": 1})
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT title FROM tasks WHERE id=?", (second,)).fetchone()[0], "B")

    def test_raw_insert_reusing_deleted_id_is_aborted(self):
        first = self._create("A")
        flow.task(self.workspace, 1, "delete", {"id": first, "version": 1})
        with self.assertRaises(sqlite3.IntegrityError):
            with self.workspace.connect(write=True) as db:
                db.execute("INSERT INTO tasks(space,title,status,external_id) VALUES(1,'X','в работе','raw:x')")

    def test_prepare_is_idempotent_and_keeps_floor(self):
        first = self._create("A")
        flow.task(self.workspace, 1, "delete", {"id": first, "version": 1})
        flow.prepare(self.workspace)
        self.assertGreater(self._create("B"), first)


class IdFloorUpgradeTest(unittest.TestCase):
    """Codex на 50db250: старая база без web_id_floor, schedule, регистрация и копия."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "w.sqlite"
        self.workspace = Workspace(self.path)
        self.workspace.initialize()
        # Схема до PR #77: ни таблицы порога, ни триггеров.
        with sqlite3.connect(self.path) as db:
            for name in ("web_id_floor_tasks_delete", "web_id_floor_tasks_insert",
                         "web_id_floor_schedule_delete", "web_id_floor_schedule_insert"):
                db.execute(f"DROP TRIGGER {name}")
            db.execute("DROP TABLE web_id_floor")

    def tearDown(self):
        self.tmp.cleanup()

    def _old_insert_and_delete(self, table, values):
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA foreign_keys = ON")
            row_id = db.execute(f"INSERT INTO {table} VALUES (NULL, ?, ?, ?, ?, 1) RETURNING id",
                                values).fetchone()[0]
            db.execute(f"DELETE FROM {table} WHERE id=?", (row_id,))
        return row_id

    def test_task_deleted_before_upgrade_is_not_reused(self):
        old = self._old_insert_and_delete("tasks", (1, "A", ST_IN_WORK, "old:a"))
        flow.prepare(self.workspace)
        new = flow.task(self.workspace, 1, "create", {"title": "B"})
        self.assertNotEqual(old, new)
        with self.assertRaises(Rejected):
            flow.task(self.workspace, 1, "delete", {"id": old, "version": 1})
        self.assertIn(new, [item["id"] for item in self.workspace.items(1, "tasks")])

    def test_event_deleted_before_upgrade_is_not_reused(self):
        old = self._old_insert_and_delete("schedule", (1, "A", "2027-01-10T10:00", "old:e"))
        flow.prepare(self.workspace)
        soon = datetime.now() + timedelta(days=1)
        new = flow.meeting(self.workspace, 1, {
            "title": "B", "starts_at": soon.isoformat(timespec="minutes"),
            "ends_at": (soon + timedelta(hours=1)).isoformat(timespec="minutes"),
            "attendees": "", "venue": "", "description": ""})
        self.assertNotEqual(old, new)

    def test_registration_on_old_base_without_workflows_prepare(self):
        self.workspace.prepare_email_auth()
        self.workspace.email_auth("new@example.test", "long-enough-password-1", register=True)
        with self.workspace.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM web_id_floor WHERE tbl='tasks'").fetchone())

    def test_next_id_creates_floor_lazily(self):
        from demo_core import next_id
        with self.workspace.connect(write=True) as db:
            self.assertGreater(next_id(db, "tasks"), 1_000_000)

    def test_floor_survives_copy_and_restore(self):
        from staging.backup import copy_workspace
        flow.prepare(self.workspace)
        first = flow.task(self.workspace, 1, "create", {"title": "A"})
        flow.task(self.workspace, 1, "delete", {"id": first, "version": 1})
        backup = Path(self.tmp.name) / "b.sqlite"
        restored_path = Path(self.tmp.name) / "r.sqlite"
        copy_workspace(self.path, backup)
        copy_workspace(backup, restored_path, restore=True)
        restored = Workspace(restored_path)
        flow.prepare(restored)
        self.assertGreater(flow.task(restored, 1, "create", {"title": "B"}), first)

class IdFloorGenerationTest(unittest.TestCase):
    """Codex на 376993e: база с порогом без поколения, сессии, переполнение."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "w.sqlite"
        self.workspace = Workspace(self.path)
        self.workspace.initialize()
        flow.prepare(self.workspace)

    def tearDown(self):
        self.tmp.cleanup()

    def _session_count(self):
        with self.workspace.connect() as db:
            return db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]

    def _issue_session(self):
        with self.workspace.connect(write=True) as db:
            Workspace.issue_session(db, 1)

    def test_floor_without_generation_is_migrated(self):
        # Состояние, которое оставил бы промежуточный код без поколения: порог = MAX(id),
        # а удалённый ранее больший id не учтён.
        first = flow.task(self.workspace, 1, "create", {"title": "A"})
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("DROP TRIGGER web_id_floor_tasks_delete")
            db.execute("DELETE FROM tasks WHERE id=?", (first,))
            db.execute("DELETE FROM web_id_floor WHERE tbl='__generation'")
            db.execute("UPDATE web_id_floor SET last=(SELECT MAX(id) FROM tasks) WHERE tbl='tasks'")
        self._issue_session()
        flow.prepare(self.workspace)
        second = flow.task(self.workspace, 1, "create", {"title": "B"})
        self.assertGreater(second, first + 1_000_000 - 1)
        self.assertEqual(self._session_count(), 0)
        with self.assertRaises(Rejected):
            flow.task(self.workspace, 1, "delete", {"id": first, "version": 1})

    def test_current_generation_keeps_sessions_and_floor(self):
        self._issue_session()
        with self.workspace.connect() as db:
            before = dict(db.execute("SELECT tbl,last FROM web_id_floor").fetchall())
        flow.prepare(self.workspace)
        self.workspace.prepare_email_auth()
        with self.workspace.connect() as db:
            after = dict(db.execute("SELECT tbl,last FROM web_id_floor").fetchall())
        self.assertEqual(before, after)
        self.assertEqual(self._session_count(), 1)

    def test_exhausted_id_range_is_rejected(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE web_id_floor SET last=? WHERE tbl='tasks'", (2**63 - 1,))
        with self.assertRaises(RuntimeError):
            flow.task(self.workspace, 1, "create", {"title": "X"})


if __name__ == "__main__":
    unittest.main()
