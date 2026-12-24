"""Dispatch, restart and isolation checks using only synthetic transports."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from demo_core import Rejected, Workspace
from neuroday_daily_jobs import LEASE_SECONDS, prepare
from neuroday_daily_runner import run_due
from test_neuroday_daily_jobs import utc


class DailyRunnerTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / "fixture.sqlite"
        self.workspace = Workspace(self.path)
        self.workspace.initialize(allow_fixtures=True)
        prepare(self.workspace)
        self.calls = []
        self.now = utc(7, 5)

    def run_job(self, job, transport=None, *, account=1, workspace=None):
        return run_due(workspace or self.workspace, account, job, "Europe/Moscow",
                       transport=transport or self.deliver, clock=lambda: self.now)

    def deliver(self, dispatch):
        self.calls.append(dispatch)
        return True

    def test_refuses_nonfixture_before_dispatch_or_claim(self):
        private = Workspace(self.directory / "private.sqlite")
        private.initialize()
        prepare(private)
        with self.assertRaises(Rejected):
            self.run_job("morning", workspace=private)
        self.assertEqual(self.calls, [])
        with private.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM web_daily_jobs").fetchone()[0], 0)

    def test_morning_concurrency_and_ambiguous_dispatch_never_replay(self):
        def ambiguous(dispatch):
            self.calls.append(dispatch)
            raise TimeoutError("Synthetic lost acknowledgment")

        with ThreadPoolExecutor(max_workers=4) as executor:
            outcomes = list(executor.map(lambda _: self.run_job("morning", ambiguous), range(4)))
        self.assertCountEqual(outcomes, ["consumed", "not_due", "not_due", "not_due"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual((self.calls[0].account, self.calls[0].day, self.calls[0].attempt),
                         (1, "2026-12-07", 1))
        self.now += timedelta(hours=5)
        self.assertEqual(self.run_job("morning", workspace=Workspace(self.path)), "not_due")
        self.assertEqual(self.run_job("morning", account=2), "done")
        self.assertNotEqual(self.calls[0].idempotency_key, self.calls[1].idempotency_key)

    def test_retry_uses_the_same_idempotency_key_and_honors_backoff(self):
        self.now = utc(7, 16)

        effects = {}

        def ambiguous_sync(dispatch):
            self.calls.append(dispatch)
            if dispatch.idempotency_key in effects:
                return True
            effects[dispatch.idempotency_key] = dispatch.attempt
            return None  # The first response is lost after the fixture effect.

        self.assertEqual(self.run_job("tasks", ambiguous_sync), "retry_scheduled")
        self.assertEqual(self.run_job("tasks"), "not_due")
        self.now += timedelta(hours=2)
        self.assertEqual(self.run_job("tasks", ambiguous_sync, workspace=Workspace(self.path)), "done")
        self.assertEqual([x.attempt for x in self.calls], [1, 2])
        self.assertEqual(len(effects), 1)
        self.assertEqual(self.calls[0].idempotency_key, self.calls[1].idempotency_key)
        self.assertEqual(self.run_job("mymeet"), "done")
        self.assertNotEqual(self.calls[0].idempotency_key, self.calls[2].idempotency_key)

    def test_expired_result_cannot_overwrite_recovered_lease(self):
        self.now = utc(7, 16)

        def slow(dispatch):
            self.calls.append(dispatch)
            self.now += timedelta(seconds=LEASE_SECONDS)
            self.assertEqual(self.run_job("tasks", workspace=Workspace(self.path)), "done")
            return True

        self.assertEqual(self.run_job("tasks", slow), "stale")
        self.assertEqual([x.attempt for x in self.calls], [1, 2])
        self.assertEqual(self.calls[0].idempotency_key, self.calls[1].idempotency_key)
        self.assertEqual(self.run_job("tasks"), "not_due")


class BackgroundSyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_retry_safe_jobs_and_no_duplicate_dispatch_after_restart(self):
        from neuroday_daily_runner import sync_due

        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "workspace.sqlite")
            workspace.initialize(allow_fixtures=True)
            prepare(workspace)
            clock = lambda: utc(7, 17)
            transport = AsyncMock(return_value=True)
            with self.assertRaises(ValueError):
                await sync_due(workspace, 1, "morning", "Europe/Moscow", transport=transport, clock=clock)
            self.assertEqual(await sync_due(workspace, 1, "mymeet", "Europe/Moscow",
                                             transport=transport, clock=clock), "done")
            self.assertEqual(await sync_due(Workspace(workspace.path), 1, "mymeet", "Europe/Moscow",
                                             transport=transport, clock=clock), "not_due")
            transport.assert_awaited_once()


    async def test_closed_access_ends_a_running_import_even_if_opened_again(self):
        from neuroday_daily_runner import sync_due

        for reopen in (False, True):
            with self.subTest(reopen=reopen), TemporaryDirectory() as directory:
                workspace = Workspace(Path(directory) / "workspace.sqlite")
                workspace.initialize(allow_fixtures=True)
                prepare(workspace)
                states, refused = [], []

                def job():
                    with workspace.connect() as db:
                        return tuple(db.execute("SELECT * FROM web_daily_jobs").fetchone())

                async def answer_late(_dispatch, guard):
                    workspace.close_access(1)
                    if reopen:
                        workspace.open_access(1)
                    states.append(job())
                    with workspace.connect() as db:
                        try:
                            guard(db)
                        except Rejected:
                            refused.append(True)
                            raise

                clock = lambda: utc(7, 17)
                self.assertEqual(await sync_due(workspace, 1, "mymeet", "Europe/Moscow",
                                                transport=answer_late, clock=clock), "stale")
                self.assertEqual((refused, job()), ([True], states[0]))
                if reopen:  # the slot is taken over once its lease ends
                    self.assertEqual(await sync_due(workspace, 1, "mymeet", "Europe/Moscow", clock=lambda: utc(7, 18),
                                                    transport=AsyncMock(return_value=True)), "done")

    async def test_closed_access_refuses_a_late_notification_result(self):
        from neuroday_daily_jobs import claim, finish

        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "workspace.sqlite")
            workspace.initialize(allow_fixtures=True)
            prepare(workspace)
            ticket = claim(workspace, 1, "evening", utc(7, 17), "Europe/Moscow")
            workspace.close_access(1)
            workspace.open_access(1)
            self.assertFalse(finish(workspace, ticket, utc(7, 17), success=True))
            self.assertIsNone(claim(workspace, 1, "evening", utc(7, 18), "Europe/Moscow"))  # and it is not sent twice

    async def test_old_lease_cannot_pass_import_guard_after_restart(self):
        from neuroday_daily_runner import sync_due

        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "workspace.sqlite")
            workspace.initialize(allow_fixtures=True)
            prepare(workspace)
            current = utc(7, 17)
            clock = lambda: current
            replacement = AsyncMock(return_value=True)

            async def stale(_dispatch, guard):
                nonlocal current
                with workspace.connect() as db:
                    guard(db)
                current += timedelta(seconds=LEASE_SECONDS)
                await sync_due(Workspace(workspace.path), 1, "mymeet", "Europe/Moscow",
                               transport=replacement, clock=clock)
                with workspace.connect() as db, self.assertRaises(Rejected):
                    guard(db)
                return True

            self.assertEqual(await sync_due(workspace, 1, "mymeet", "Europe/Moscow",
                                            transport=stale, clock=clock), "stale")
            replacement.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
