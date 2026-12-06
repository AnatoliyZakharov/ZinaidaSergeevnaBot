import copy
import unittest
from unittest.mock import Mock

from demo_core import Rejected
from my_tasks import ST_UNVERIFIED, DeferredMymeetModeError
from neuroday_imports import mymeet_protocol, telegram_task


class ImportNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.meeting = {"id": "meeting", "calendarEventId": "calendar", "name": "Совет",
                        "startTime": "2026-12-04T10:00:00Z"}
        self.event = {"id": "calendar", "organizer": {"self": True},
                      "recurringEventId": "series"}
        self.task = {"id": "task", "task": "Согласовать", "due_date": "2026-12-08",
                     "assigner": {"speaker": "Поручитель"}, "assignee": {"speaker": "Исполнитель"}}
        self.rows = [self.task]
        self.fetch = Mock(return_value={"followup_v2": {"templates": [
            {"entities": [{"name": "tasks", "html_text": self.rows}]}
        ]}})

    def test_mymeet_matches_exact_owner_before_fetch_and_preserves_task_fields(self):
        protocol = mymeet_protocol(self.meeting, self.event, self.fetch)
        self.fetch.assert_called_once_with("meeting")
        self.assertEqual(protocol["series_id"], "series")
        self.assertEqual(protocol["organizer"], "")
        self.assertEqual(protocol["meeting_date"], "2026-12-04")
        task = protocol["tasks"][0]
        self.assertEqual((task["assigner"], task["assignee"], task["due"], task["status"]),
                         ("Поручитель", "Исполнитель", "2026-12-08", ST_UNVERIFIED))
        self.task["task"] = "Новое название"
        refreshed = mymeet_protocol(self.meeting, self.event, self.fetch)
        self.assertEqual(refreshed["tasks"][0]["external_id"], task["external_id"])

    def test_foreign_missing_and_cancelled_calendar_evidence_is_rejected_before_fetch(self):
        for event in (None, {"id": "other", "organizer": {"self": True}},
                      {"id": "calendar", "organizer": {"self": False}},
                      {"id": "calendar", "organizer": {"self": 1}},
                      {**self.event, "status": "cancelled"}):
            with self.subTest(event=event):
                self.assertIsNone(mymeet_protocol(self.meeting, event, self.fetch))
        without_id = {key: value for key, value in self.meeting.items() if key != "calendarEventId"}
        self.assertIsNone(mymeet_protocol(without_id, self.event, self.fetch))
        with self.assertRaises(DeferredMymeetModeError):
            mymeet_protocol(self.meeting, self.event, self.fetch, assigned_only=True)
        self.fetch.assert_not_called()

    def test_duplicates_and_missing_fields(self):
        self.task.pop("assigner")
        self.task.pop("due_date")
        self.rows.extend([copy.deepcopy(self.task), {"task": "Без внешнего ID"}])
        tasks = mymeet_protocol(self.meeting, self.event, self.fetch)["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual((tasks[0]["assigner"], tasks[0]["due"]), ("", ""))
        self.rows[1]["task"] = "Другое поручение"
        with self.assertRaises(Rejected) as error:
            mymeet_protocol(self.meeting, self.event, self.fetch)
        self.assertEqual(error.exception.status, 502)

    def test_telegram_binding_and_stable_update_key(self):
        update = {"bot_id": 71, "bound_actor": 42, "private_chat": 42, "sender": 42,
                  "update_id": 13, "title": "Подготовить отчёт"}
        first = telegram_task(**update)
        self.assertEqual(first, telegram_task(**update))
        self.assertNotEqual(first["external_id"], telegram_task(**{**update, "update_id": 14})["external_id"])
        self.assertNotEqual(first["external_id"], telegram_task(**{**update, "bot_id": 72})["external_id"])
        for field, value in (("sender", 43), ("private_chat", -100), ("bound_actor", 99)):
            with self.subTest(field=field), self.assertRaises(Rejected) as error:
                telegram_task(**{**update, field: value})
            self.assertEqual(error.exception.status, 403)
