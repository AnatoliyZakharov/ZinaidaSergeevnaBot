from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from demo_core import Rejected, Workspace
import demo_workflows as flow
from my_tasks import DeferredMymeetModeError, ST_IN_WORK, ST_UNVERIFIED
from neuroday_mymeet_projection import prepare, project


class MymeetProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        flow.prepare(self.workspace)
        prepare(self.workspace)
        self.meeting = {"id": "test-meeting", "calendarEventId": "test-event", "name": "Тестовое совещание",
                        "startTime": "2026-12-04T10:00:00Z"}
        self.event = {"id": "test-event", "organizer": {"self": True}, "recurringEventId": "test-series"}
        self.tasks = [{"id": "test-task", "task": "Подготовить отчёт", "due_date": "2026-12-08",
                       "assigner": {"speaker": "Постановщик"}, "assignee": {"speaker": "Исполнитель"}}]
        self.fetch = Mock(return_value={"followup_v2": {"templates": [
            {"entities": [{"name": "tasks", "html_text": self.tasks}]}
        ]}})

    def sync(self, *, account=1, subject="google-test-subject", meeting=None, event=None, **options):
        return project(self.workspace, account, subject, self.meeting if meeting is None else meeting,
                       self.event if event is None else event, self.fetch, **options)

    def tasks_in_protocol(self, account, protocol):
        return [task for task in flow.snapshot(self.workspace, account)["tasks"] if task["protocol"] == protocol]

    def test_read_bridge_imports_only_exact_own_event_without_duplicate_rows(self):
        from neuroday_mymeet_read import sync

        calendar = Mock(subject="google-test-subject")
        other = {**self.meeting, "id": "other-meeting", "calendarEventId": "foreign"}
        calendar.owned_event.side_effect = lambda event: (
            self.event if event == "test-event" else {"id": event, "organizer": {"self": False}}
        )
        client = Mock()
        client.candidates.return_value = [("foreign", other), ("test-event", self.meeting)]
        client.protocol.side_effect = self.fetch
        result = sync(self.workspace, 1, calendar, client, guard=lambda db: None)
        self.assertEqual(result, {"protocols": 1, "tasks": 1})
        self.fetch.assert_called_once_with("test-meeting")
        self.assertEqual(sync(self.workspace, 1, calendar, client, guard=lambda db: None),
                         {"protocols": 0, "tasks": 0})
        self.assertEqual(flow.snapshot(self.workspace, 2)["protocols"], [])
        self.assertEqual(len(flow.snapshot(self.workspace, 1)["protocols"]), 1)

    def test_read_bridge_checks_binding_before_any_provider_read(self):
        from neuroday_mymeet_read import sync

        client = Mock()
        calendar = Mock()
        guard = Mock(side_effect=Rejected(409, "Сессия истекла."))
        with self.assertRaises(Rejected):
            sync(self.workspace, 1, calendar, client, guard=guard)
        self.assertEqual(client.mock_calls, [])
        self.assertEqual(calendar.mock_calls, [])

    def test_exact_ownership_required_before_fetch_and_no_foreign_mode(self):
        for event in ({"id": "other", "organizer": {"self": True}},
                      {"id": "test-event", "organizer": {"self": False}},
                      {"id": "test-event", "status": "cancelled", "organizer": {"self": True}}):
            self.assertIsNone(self.sync(event=event)["id"])
        with self.assertRaises(DeferredMymeetModeError):
            self.sync(assigned_only=True)
        self.fetch.assert_not_called()
        self.assertEqual(flow.snapshot(self.workspace, 1)["protocols"], [])

    def test_projection_is_scoped_and_replay_preserves_verified_edits(self):
        result = self.sync()
        protocol_id = result["id"]
        self.assertEqual(result, {"id": protocol_id, "created": True, "tasks_created": 1})
        original, = self.tasks_in_protocol(1, protocol_id)
        self.assertEqual((original["source"], original["assigner"], original["assignee"], original["status"]),
                         ("MYmeet", "Постановщик", "Исполнитель", ST_UNVERIFIED))
        self.assertEqual(self.tasks_in_protocol(2, protocol_id), [])
        flow.task(self.workspace, 1, "verify", {"id": original["id"], "version": original["version"],
                  "title": "Уточнённая задача", "due": "", "no_due": True, "assigner": "Уточнённый постановщик"})
        self.tasks[0]["task"] = "Новая версия текста из протокола"
        self.tasks.append({"id": "later-task", "task": "Проверить"})
        self.assertEqual(self.sync(), {"id": protocol_id, "created": False, "tasks_created": 1})
        edited, appended = self.tasks_in_protocol(1, protocol_id)
        self.assertEqual((edited["id"], edited["title"], edited["due"], edited["status"], edited["assigner"]),
                         (original["id"], "Уточнённая задача", "", ST_IN_WORK, "Уточнённый постановщик"))
        self.assertEqual((appended["title"], appended["assignee"]), ("Проверить", ""))

    def test_subject_change_and_source_collision_fail_without_writes(self):
        self.sync()
        self.fetch.reset_mock()
        baseline = flow.snapshot(self.workspace, 1)
        with self.assertRaises(Rejected):
            self.sync(subject="different-subject")
        self.fetch.assert_not_called()
        with self.assertRaises(Rejected):
            self.sync(meeting={**self.meeting, "id": "alternate-meeting"})
        self.assertEqual(flow.snapshot(self.workspace, 1), baseline)

    def test_guard_rejection_rolls_back_tables(self):
        def guard(db):
            self.assertTrue(db.in_transaction)
            raise Rejected(409, "Подключение изменилось.")

        with self.assertRaises(Rejected):
            self.sync(guard=guard)
        self.assertEqual(flow.snapshot(self.workspace, 1)["protocols"], [])
        with self.workspace.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM web_mymeet_owner").fetchone())

    def test_generic_and_conflicting_calendar_ids_cannot_prove_ownership(self):
        generic = {key: value for key, value in self.meeting.items() if key != "calendarEventId"}
        generic["eventId"] = self.event["id"]
        self.assertIsNone(self.sync(meeting=generic)["id"])
        self.assertIsNone(self.sync(meeting={**self.meeting, "googleEventId": "conflict"})["id"])
        self.fetch.assert_not_called()
