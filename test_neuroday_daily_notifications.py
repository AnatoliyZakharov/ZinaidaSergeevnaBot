"""Account-scoped daily notification checks with a capturing transport."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
import demo_workflows
from my_tasks import ST_DONE
from neuroday_daily_jobs import prepare
from neuroday_daily_notifications import acknowledge_inbox, deliver_inbox, pending_inbox, prepare_inbox, run_notification
import neuroday_preferences
from test_neuroday_daily_jobs import utc


class DailyNotificationsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.workspace = Workspace(self.directory / "fixture.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        prepare(self.workspace)
        demo_workflows.prepare(self.workspace)
        neuroday_preferences.prepare(self.workspace)
        self.sent = []

    def deliver(self, message):
        self.sent.append(message)
        return True

    def run_job(self, job, now, transport=None, *, workspace=None):
        return run_notification(workspace or self.workspace, 1, job,
                                transport=transport or self.deliver, clock=lambda: now)

    def test_local_inbox_is_scoped_durable_and_acknowledgement_is_idempotent(self):
        prepare_inbox(self.workspace)
        demo_workflows.task(self.workspace, 1, "create", {"title": "Свой план"})
        demo_workflows.task(self.workspace, 2, "create", {"title": "Чужой план"})
        self.assertTrue(deliver_inbox(self.workspace, 1, "morning", now=utc(7, 8)))
        reopened = Workspace(self.workspace.path)
        self.assertFalse(deliver_inbox(reopened, 1, "morning", now=utc(7, 9)))
        self.assertTrue(deliver_inbox(reopened, 1, "evening", now=utc(7, 19)))
        plan, overview = pending_inbox(reopened, 1)
        self.assertEqual((plan["job"], overview["job"]), ("morning", "evening"))
        self.assertIn("Свой план", plan["text"])
        self.assertNotIn("Чужой план", plan["text"])
        self.assertFalse(pending_inbox(reopened, 2))
        with self.assertRaises(Rejected):
            acknowledge_inbox(reopened, 2, plan["receipt"])
        acknowledge_inbox(reopened, 1, plan["receipt"])
        acknowledge_inbox(reopened, 1, plan["receipt"])
        self.assertEqual(pending_inbox(reopened, 1), [overview])

    def test_inbox_and_consumed_slot_are_rolled_back_together(self):
        import sqlite3
        prepare_inbox(self.workspace)
        with self.workspace.connect(write=True) as db:
            db.execute("CREATE TRIGGER reject_notice BEFORE INSERT ON web_reminder_inbox "
                       "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            deliver_inbox(self.workspace, 1, "morning", now=utc(7, 8))
        with self.workspace.connect(write=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM web_daily_jobs").fetchone()[0], 0)
            db.execute("DROP TRIGGER reject_notice")
        self.assertTrue(deliver_inbox(self.workspace, 1, "morning", now=utc(7, 8)))

    def test_scoped_plan_uses_canonical_zone_and_legacy_wall_clock(self):
        neuroday_preferences.save(self.workspace, 1, {"browserTimezone": "Asia/Tokyo"}, "browser")
        # At 23:00 UTC on Sunday there is already a due Monday slot in Tokyo.
        meeting = demo_workflows.meeting(
            self.workspace, 1, {"title": "Каноническая встреча", "starts_at": "2026-12-06T16:30",
                                "ends_at": "2026-12-06T17:00"})
        demo_workflows.meeting(self.workspace, 1, {"title": "Локальная встреча",
                                                 "starts_at": "2026-12-07T10:20",
                                                 "ends_at": "2026-12-07T11:00"})
        demo_workflows.meeting(self.workspace, 2, {"title": "Чужая встреча",
                                                 "starts_at": "2026-12-07T08:37",
                                                 "ends_at": "2026-12-07T09:00"})
        demo_workflows.task(self.workspace, 1, "create", {"title": "Своя задача", "due": "2026-12-07"})
        demo_workflows.task(self.workspace, 2, "create", {"title": "Чужая задача"})
        with self.workspace.connect(write=True) as db:
            db.execute("""CREATE TABLE demo_schedule_utc (
                event INTEGER, source_version INTEGER, starts_at TEXT, ends_at TEXT)""")
            db.execute("INSERT INTO demo_schedule_utc VALUES (?,1,?,?)",
                       (meeting, "2026-12-06T23:30:00+00:00", "2026-12-07T00:00:00+00:00"))

        self.assertEqual(self.run_job("morning", utc(6, 22, 59)), "not_due")
        self.assertEqual(self.run_job("morning", utc(6, 23)), "done")
        notice, = self.sent
        self.assertEqual((notice.account, notice.day, notice.timezone_name),
                         (1, "2026-12-07", "Asia/Tokyo"))
        self.assertIn("08:30 · Каноническая встреча", notice.text)
        self.assertIn("10:20 · Локальная встреча", notice.text)
        self.assertIn("Своя задача · срок 2026-12-07", notice.text)
        self.assertNotIn("Чужая", notice.text)
        self.assertNotIn("Борис", notice.text)

    def test_evening_is_same_day_and_morning_ambiguity_is_not_replayed(self):
        done = demo_workflows.task(self.workspace, 1, "create", {"title": "Завершённая задача"})
        demo_workflows.task(self.workspace, 1, "status", {"id": done, "version": 1, "status": ST_DONE})

        def lost(notice):
            self.sent.append(notice)
            raise TimeoutError("Synthetic ambiguity")

        self.assertEqual(self.run_job("morning", utc(7, 5), lost), "consumed")
        self.assertEqual(self.run_job("morning", utc(7, 11), workspace=Workspace(self.workspace.path)),
                         "not_due")
        self.assertEqual(self.run_job("evening", utc(7, 15, 59)), "not_due")
        self.assertEqual(self.run_job("evening", utc(7, 16)), "done")
        self.assertEqual(self.run_job("evening", utc(8, 1)), "not_due")
        self.assertEqual([x.job for x in self.sent], ["morning", "evening"])
        self.assertIn("Выполнено в списке: 1", self.sent[-1].text)
        self.assertNotIn("Завершённая задача", self.sent[-1].text)
        self.assertNotEqual(self.sent[0].idempotency_key, self.sent[1].idempotency_key)

    def test_private_preview_and_non_notification_jobs_are_refused(self):
        private = Workspace(self.directory / "private.sqlite")
        private.initialize()
        with self.assertRaises(Rejected):
            self.run_job("morning", utc(7, 5), workspace=private)
        with self.assertRaises(Rejected):
            self.run_job("tasks", utc(7, 16))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()

    def test_delivery_is_pinned_to_the_verified_private_chat(self):
        import neuroday_telegram_link as links
        from neuroday_daily_notifications import run_linked_telegram_notification

        links.prepare(self.workspace)
        with self.workspace.connect(write=True) as db:
            session = self.workspace.issue_session(db, 2)
        code = links.start(self.workspace, 2, session, bot_id=1)["code"]
        links.confirm(self.workspace, bot_id=1, sender=42, private_chat=42, code=code)
        links.finish(self.workspace, 2, session, "42")
        demo_workflows.task(self.workspace, 1, "create", {"title": "Foreign task"})
        demo_workflows.task(self.workspace, 2, "create", {"title": "Bound task"})
        deliveries = []

        def capture(bot, chat, notification):
            deliveries.append((bot, chat, notification))
            return True

        def dispatch(job, now):
            return run_linked_telegram_notification(
                self.workspace, job, bot_id=1, private_chat=42, transport=capture, clock=lambda: now,
            )

        self.assertEqual(dispatch("morning", utc(7, 5)), "done")
        bot, chat, notification = deliveries[0]
        self.assertEqual((bot, chat, notification.account), (1, 42, 2))
        self.assertIn("Bound task", notification.text)
        self.assertNotIn("Foreign task", notification.text)
        links.disconnect(self.workspace, 2, session)
        with self.assertRaises(Rejected):
            dispatch("evening", utc(7, 16))
        self.assertEqual(len(deliveries), 1)
