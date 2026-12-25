"""The checks of the stand must notice failures and leave no processes behind."""
import importlib
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from unittest import mock

import neuroday_preferences
import demo_otp
from demo_core import Rejected, Workspace
from staging import supervise
from staging.backup import copy_workspace
from staging.check_restore import problems

ROOT = Path(__file__).resolve().parent

# A worker with a helper in a session of its own, like a browser. Both ignore polite requests.
STUBBORN = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
if sys.argv[1:]:
    helper = subprocess.Popen([sys.executable, "-c", "import signal, time\\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
                               "print('ready', flush=True)\\ntime.sleep(60)"], start_new_session=True, stdout=subprocess.PIPE)
    helper.stdout.readline()
    open(sys.argv[1] + ".new", "w").write(f"{os.getpid()} {helper.pid}")
    os.rename(sys.argv[1] + ".new", sys.argv[1])
time.sleep(60)
"""


def running(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


class SuperviseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.pids = Path(temporary.name) / "pids"

    def check_stopped(self):
        pids = [int(pid) for pid in self.pids.read_text().split()]
        self.assertEqual(len(pids), 2)
        self.assertEqual([pid for pid in pids if running(pid)], [])

    def test_exit_code_is_passed_on(self):
        for code in (0, 1, 7):
            self.assertEqual(supervise.run([sys.executable, "-c", f"raise SystemExit({code})"], 30), code)

    def test_time_limit_stops_the_whole_tree(self):
        real, supervise.stop_tree = supervise.stop_tree, lambda child: real(child, grace=0.5)
        self.addCleanup(setattr, supervise, "stop_tree", real)
        self.assertEqual(supervise.run([sys.executable, "-c", STUBBORN, str(self.pids)], 3), supervise.TIMED_OUT)
        self.check_stopped()

    def test_interrupted_supervisor_stops_the_whole_tree(self):
        code = ("import sys\nfrom staging import supervise\nreal = supervise.stop_tree\n"
                "supervise.stop_tree = lambda child: real(child, grace=0.5)\nsupervise.run(sys.argv[1:], 60)")
        parent = subprocess.Popen([sys.executable, "-c", code, sys.executable, "-c", STUBBORN, str(self.pids)], cwd=ROOT)
        self.addCleanup(parent.kill)
        for _ in range(200):
            if self.pids.exists():
                break
            time.sleep(0.05)
        parent.send_signal(signal.SIGTERM)
        self.assertEqual(parent.wait(timeout=20), 128 + signal.SIGTERM)
        self.check_stopped()

    def test_reused_process_ids_are_not_touched(self):
        """Our worker 21 and helper 22 end; the system gives id 21 to a stranger with a child 23."""
        ours = {21: (1, "10:00"), 22: (21, "10:01")}
        for reused in ({21: (1, "10:05"), 23: (21, "10:06")}, {21: (1, "10:05"), 22: (21, "10:06")}):
            states = [ours, ours, ours, ours]  # found; checked before the signals
            sent = []
            child = mock.Mock(pid=21)

            def snapshot():
                return states.pop(0) if states else reused

            with mock.patch.object(supervise, "snapshot", snapshot), \
                    mock.patch.object(os, "pidfd_open", side_effect=lambda pid: os.open(os.devnull, os.O_RDONLY),
                                      create=True), \
                    mock.patch.object(signal, "pidfd_send_signal", side_effect=lambda fd, number: sent.append(number),
                                      create=True):
                supervise.stop_tree(child, grace=0.3)
            self.assertEqual(sent, [signal.SIGTERM, signal.SIGTERM])

    def test_reused_id_between_the_list_and_the_signal_is_not_touched(self):
        states = [{21: (1, "10:00")}, {21: (1, "10:05")}]
        with mock.patch.object(supervise, "snapshot", lambda: states.pop(0)), \
                mock.patch.object(os, "pidfd_open", side_effect=lambda pid: os.open(os.devnull, os.O_RDONLY),
                                  create=True), \
                mock.patch.object(signal, "pidfd_send_signal", create=True) as by_descriptor, \
                mock.patch.object(os, "kill") as by_id:
            supervise.send({21: "10:00"}, signal.SIGKILL)
        by_descriptor.assert_not_called()
        by_id.assert_not_called()

    def test_refused_signal_does_not_stop_the_cleanup(self):
        running = {21: (1, "10:00"), 22: (1, "10:01")}
        with mock.patch.object(supervise, "snapshot", lambda: running), \
                mock.patch.object(os, "pidfd_open", side_effect=lambda pid: os.open(os.devnull, os.O_RDONLY),
                                  create=True), \
                mock.patch.object(signal, "pidfd_send_signal", side_effect=[PermissionError, None], create=True) as send:
            supervise.send({21: "10:00", 22: "10:01"}, signal.SIGKILL)
        self.assertEqual(send.call_count, 2)

    def test_late_helpers_are_found(self):
        known = {21: "10:00"}
        supervise.extend(known, {21: (1, "10:00"), 24: (21, "10:02"), 25: (24, "10:03"), 30: (1, "09:00")})
        self.assertEqual(set(known), {21, 24, 25})


class BrowserCheckTests(unittest.TestCase):
    def test_scenarios_refuse_to_run_without_assert(self):
        for command, environment in ((["-O"], {}), ([], {"PYTHONOPTIMIZE": "1"})):
            result = subprocess.run([sys.executable, *command, "-m", "staging.check_browser", "timezone"], cwd=ROOT,
                                    capture_output=True, text=True, env={**os.environ, **environment})
            self.assertEqual(result.returncode, 1)
            self.assertIn("run without -O", result.stderr)

    def test_worker_runs_the_given_scenarios_itself_and_never_none(self):
        # The unit tests run without Playwright.
        with mock.patch.dict(sys.modules, {"playwright": mock.Mock(), "playwright.sync_api": mock.Mock()}):
            sys.modules.pop("staging.check_browser", None)
            check_browser = importlib.import_module("staging.check_browser")
        with mock.patch.object(check_browser, "run_scenarios", return_value=0) as scenarios, \
                mock.patch.object(check_browser.supervise, "run", return_value=0) as supervised:
            for arguments, message in (([check_browser.WORKER], "No scenario"),
                                       ([check_browser.WORKER, "nosuch"], "Unknown scenario")):
                with mock.patch.object(sys, "argv", ["check_browser", *arguments]), \
                        self.assertRaisesRegex(SystemExit, message):
                    check_browser.main()
            scenarios.assert_not_called()
            with mock.patch.object(sys, "argv", ["check_browser", check_browser.WORKER, "timezone"]), \
                    self.assertRaises(SystemExit) as finished:
                check_browser.main()
            self.assertEqual(finished.exception.code, 0)
            scenarios.assert_called_once_with(["timezone"])
            supervised.assert_not_called()


class RestoreCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.original, self.restored = (Path(temporary.name) / name for name in ("live.sqlite", "restored.sqlite"))
        workspace = Workspace(self.original)
        workspace.initialize(allow_fixtures=True)
        demo_otp.prepare(workspace)
        demo_otp.start(workspace, "anna@neuroday.test", lambda *_: None, b"key")
        with workspace.connect(write=True) as db:
            self.token = workspace.issue_session(db, 1)
        copy_workspace(self.original, self.restored)

    def change(self, path, statement):
        with closing(sqlite3.connect(path)) as db, db:
            self.assertGreater(db.execute(statement).rowcount, 0)

    def test_restored_copy_passes_and_old_session_is_gone(self):
        self.assertEqual(problems(self.original, self.restored), [])
        self.assertTrue(Workspace(self.original).session(self.token))
        with self.assertRaises(Rejected):
            Workspace(self.restored).session(self.token)

    def test_lost_or_changed_rows_are_noticed(self):
        self.change(self.restored, "UPDATE tasks SET title='other' WHERE id=(SELECT min(id) FROM tasks)")
        self.assertEqual(problems(self.original, self.restored), ["tasks: rows differ"])
        self.change(self.restored, "DELETE FROM schedule")
        self.assertIn("schedule: rows differ", problems(self.original, self.restored))

    def test_kept_session_is_noticed(self):
        with Workspace(self.restored).connect(write=True) as db:
            Workspace.issue_session(db, 1)
        self.assertEqual(problems(self.original, self.restored), ["sessions: sign-in state is kept"])

    def test_kept_sign_in_code_is_noticed(self):
        demo_otp.start(Workspace(self.restored), "anna@neuroday.test", lambda *_: None, b"key")
        self.assertEqual(problems(self.original, self.restored), ["demo_otp: sign-in state is kept"])

    def test_damage_is_noticed(self):
        with closing(sqlite3.connect(self.restored)) as db, db:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("UPDATE tasks SET space=999 WHERE id=(SELECT min(id) FROM tasks)")
        self.assertIn("foreign key check failed", problems(self.original, self.restored))
        with closing(sqlite3.connect(self.restored)) as db, db:
            db.execute("CREATE TABLE extra (id INTEGER)")
        self.assertIn("schema differs", problems(self.original, self.restored))
        with closing(sqlite3.connect(self.restored)) as db, db:
            # A row that breaks its own table: the file opens, only the integrity check sees it.
            db.execute("CREATE TABLE numbers (value INTEGER CHECK (value > 1))")
            db.execute("PRAGMA ignore_check_constraints = ON")
            db.execute("INSERT INTO numbers VALUES (1)")
        self.assertIn("integrity check failed", problems(self.original, self.restored))

    def test_changed_format_mark_is_noticed(self):
        for mark in ("application_id", "user_version"):
            with self.subTest(mark):
                with closing(sqlite3.connect(self.original)) as db:
                    kept = db.execute(f"PRAGMA {mark}").fetchone()[0]
                for value, expected in ((kept + 1, [f"{mark} differs"]), (kept, [])):
                    with closing(sqlite3.connect(self.restored)) as db:
                        db.execute(f"PRAGMA {mark} = {value}")
                    self.assertEqual(problems(self.original, self.restored), expected)

    def test_original_without_tasks_proves_nothing(self):
        self.change(self.original, "DELETE FROM tasks")
        self.assertIn("the original has no tasks, nothing is proved", problems(self.original, self.restored))

    def test_kept_device_is_noticed(self):
        for path in (self.original, self.restored):
            neuroday_preferences.prepare(Workspace(path))
        with closing(sqlite3.connect(self.restored)) as db, db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(web_preferences)")]
            required = [row[1] for row in db.execute("PRAGMA table_info(web_preferences)")
                        if row[3] and row[4] is None and row[1] not in ("account", "device", "device_until")]
        self.assertIn("device", columns)
        for path, device, until in ((self.original, "tablet", 99), (self.restored, "tablet", 99)):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("DELETE FROM web_preferences")
                names = ["account", "device", "device_until", *required]
                db.execute(f"INSERT INTO web_preferences ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                           (1, device, until, *("" for _ in required)))
        self.assertEqual(problems(self.original, self.restored),
                         ["web_preferences: device is kept", "web_preferences: device_until is kept"])
        self.change(self.restored, "UPDATE web_preferences SET device=NULL, device_until=0")
        self.assertEqual(problems(self.original, self.restored), [])

    def test_empty_original_proves_nothing(self):
        self.change(self.original, "DELETE FROM sessions")
        self.assertIn("the original has no session, nothing is proved", problems(self.original, self.restored))


if __name__ == "__main__":
    unittest.main()
