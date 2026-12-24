from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
from neuroday_daily_jobs import LEASE_SECONDS, claim, finish, prepare


def utc(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


class DailyJobsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "workspace.sqlite"
        self.workspace = Workspace(self.path)
        self.workspace.initialize(allow_fixtures=True)
        prepare(self.workspace)

    def test_isolated_slots_and_atomic_claim(self):
        instant = utc(7, 16)
        with ThreadPoolExecutor(max_workers=4) as executor:
            tickets = list(executor.map(
                lambda _: claim(self.workspace, 1, "tasks", instant, "Europe/Moscow"), range(4)))
        succeeded = [ticket for ticket in tickets if ticket]
        self.assertEqual(len(succeeded), 1)
        self.assertTrue(finish(self.workspace, succeeded[0], instant, success=True))
        self.assertIsNone(claim(self.workspace, 1, "tasks", instant, "Europe/Moscow"))
        self.assertIsNotNone(claim(self.workspace, 2, "tasks", instant, "Europe/Moscow"))
        self.assertIsNotNone(claim(self.workspace, 1, "mymeet", instant, "Europe/Moscow"))
        with self.assertRaises(Rejected):
            claim(self.workspace, 999, "tasks", instant, "Europe/Moscow")

    def test_local_times_and_rapid_zone_change(self):
        self.assertIsNone(claim(self.workspace, 1, "tasks", utc(7, 15, 59), "Europe/Moscow"))
        moscow = claim(self.workspace, 1, "tasks", utc(7, 16), "Europe/Moscow")
        self.assertEqual(moscow.day, "2026-12-07")
        self.assertTrue(finish(self.workspace, moscow, utc(7, 16), success=True))
        self.assertIsNone(claim(self.workspace, 1, "tasks", utc(7, 16), "Europe/Saratov"))
        self.assertIsNone(claim(self.workspace, 1, "tasks", utc(7, 16), "Europe/Moscow"))
        self.assertIsNone(claim(self.workspace, 1, "tasks", utc(8, 7), "Asia/Anadyr"))
        self.assertIsNone(claim(self.workspace, 1, "tasks", utc(8, 11, 59), "Asia/Krasnoyarsk"))
        next_slot = claim(self.workspace, 1, "tasks", utc(8, 12), "Asia/Anadyr")
        self.assertEqual(next_slot.day, "2026-12-08")
        self.assertTrue(finish(self.workspace, next_slot, utc(8, 12), success=True))
        self.assertIsNone(claim(self.workspace, 1, "tasks", utc(8, 16), "Europe/Moscow"))

    def test_retry_backoff_restart_and_fencing(self):
        started = utc(7, 16)
        first = claim(self.workspace, 1, "tasks", started, "Europe/Moscow")
        restarted = Workspace(self.path)
        self.assertIsNone(claim(restarted, 1, "tasks", started, "Europe/Moscow"))
        lease_expires = started + timedelta(seconds=LEASE_SECONDS)
        self.assertFalse(finish(restarted, first, lease_expires, success=True))
        second = claim(restarted, 1, "tasks", lease_expires, "Europe/Moscow")
        self.assertEqual(second.attempt, 2)
        self.assertFalse(finish(restarted, first, lease_expires, success=True))
        self.assertTrue(finish(restarted, second, lease_expires, success=False))
        self.assertIsNone(claim(restarted, 1, "tasks", utc(7, 16, 39), "Europe/Moscow"))
        third = claim(restarted, 1, "tasks", utc(7, 16, 40), "Europe/Moscow")
        self.assertEqual(third.attempt, 3)
        self.assertTrue(finish(restarted, third, utc(7, 16, 41), success=True))
        self.assertIsNone(claim(restarted, 1, "tasks", utc(7, 19), "Europe/Moscow"))

    def test_missed_days_coalesce_and_previous_worker_cannot_write(self):
        first = claim(self.workspace, 1, "mymeet", utc(7, 16), "Europe/Moscow")
        newest = claim(self.workspace, 1, "mymeet", utc(10, 4), "Europe/Moscow")
        self.assertEqual(newest.day, "2026-12-09")
        self.assertFalse(finish(self.workspace, first, utc(7, 16, 5), success=True))
        self.assertTrue(finish(self.workspace, newest, utc(10, 4), success=True))
        self.assertIsNone(claim(self.workspace, 1, "mymeet", utc(10, 15, 59), "Europe/Moscow"))

    def test_morning_claim_is_consumed_even_on_crash(self):
        monday = utc(7, 5)
        self.assertIsNone(claim(self.workspace, 1, "morning", utc(6, 9), "Europe/Moscow"))
        self.assertIsNone(claim(self.workspace, 1, "morning", utc(7, 4, 59), "Europe/Moscow"))
        ticket = claim(self.workspace, 1, "morning", monday, "Europe/Moscow")
        self.assertFalse(finish(self.workspace, ticket, monday, success=False))
        self.assertIsNone(claim(Workspace(self.path), 1, "morning", utc(7, 12), "Europe/Moscow"))
        self.assertIsNotNone(claim(self.workspace, 1, "morning", utc(8, 5), "Europe/Moscow"))

    def test_invalid_time_or_job_fails_closed(self):
        with self.assertRaises(ValueError):
            claim(self.workspace, 1, "tasks", datetime(2026, 12, 7), "Europe/Moscow")
        for job, zone in (("invented", "Europe/Moscow"), ("tasks", "not-a-zone")):
            with self.assertRaises(Rejected):
                claim(self.workspace, 1, job, utc(7, 16), zone)
