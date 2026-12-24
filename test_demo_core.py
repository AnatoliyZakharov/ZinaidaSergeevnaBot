"""Rules of the Web core that hold without HTTP: accounts, access, sign-in, editing."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import demo_core
import demo_otp
import demo_workflows
from demo_core import RESERVED_ACCOUNTS, SCHEMA_ID, Rejected, Workspace
from saas_demo import create_app


class CoreCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = Workspace(self.root / "fixture.sqlite")
        self.fixture.initialize(allow_fixtures=True)
        self.working = Workspace(self.root / "working.sqlite")
        self.working.initialize()
        for workspace in (self.fixture, self.working):
            demo_otp.prepare(workspace)
            demo_workflows.prepare(workspace)

    def account(self, name="Ольга"):
        with self.working.connect(write=True) as db:
            return self.working.create_account(db, name)

    def session(self, workspace, account):
        with workspace.connect(write=True) as db:
            return workspace.issue_session(db, account)

    def dump(self, workspace):
        with workspace.connect() as db:
            return "\n".join(db.iterdump())

    def refused(self, status, call, *args, **options):
        with self.assertRaises(Rejected) as error:
            call(*args, **options)
        self.assertEqual(error.exception.status, status)


class WorkingDatabaseTests(CoreCase):
    def test_it_starts_empty_and_never_gives_out_a_synthetic_id(self):
        with self.working.connect() as db:
            for table in ("accounts", "spaces", "tasks", "schedule"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        first, second = self.account(), self.account("Пётр")
        self.assertEqual((first, second), (RESERVED_ACCOUNTS + 1, RESERVED_ACCOUNTS + 2))
        self.assertEqual(self.working.snapshot(first), {"tasks": [], "schedule": []})
        with self.working.connect(write=True) as db:
            db.execute("INSERT INTO accounts VALUES (5000, 'x')")  # without a space nothing else holds its id
        for statement in ("INSERT INTO accounts VALUES (1, 'x')", "INSERT INTO accounts VALUES (1000, 'x')",
                          "UPDATE accounts SET id=1 WHERE id=5000"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "reserved"), self.working.connect(write=True) as db:
                db.execute(statement)
        self.working.require_private_preview()

    def test_older_database_with_synthetic_accounts_is_not_served(self):
        with sqlite3.connect(self.fixture.path) as db:
            db.execute(f"PRAGMA application_id = {SCHEMA_ID}")
            db.execute("DROP TABLE web_closed_accounts")
        self.fixture.prepare()
        self.refused(403, self.fixture.require_private_preview)
        with self.assertRaises(sqlite3.IntegrityError), self.fixture.connect(write=True) as db:
            db.execute("INSERT INTO accounts VALUES (3, 'x')")

    def test_the_application_brings_an_older_database_up_to_date(self):
        with sqlite3.connect(self.fixture.path) as db:
            db.execute("DROP TABLE web_closed_accounts")
        create_app(self.fixture, "https://127.0.0.1", deliver_code=mock.Mock())
        self.assertTrue(self.fixture.items(1, "tasks"))

    def test_synthetic_data_and_test_sign_in_are_refused(self):
        account = self.account()
        before = self.dump(self.working)
        deliver = mock.Mock()
        self.refused(403, demo_workflows.seed, self.working, account)
        self.refused(403, demo_otp.start, self.working, "anna@neuroday.test", deliver, b"key")
        self.refused(403, demo_otp.verify, self.working, "anna@neuroday.test", "a" * 32, "000000", b"key")
        self.refused(403, self.working.start_link, 1)
        deliver.assert_not_called()
        self.assertEqual(self.dump(self.working), before)

    def test_test_sign_in_needs_the_marker_even_where_its_data_exists(self):
        codes = []
        with self.fixture.connect(write=True) as db:
            db.execute("INSERT INTO demo_otp_accounts VALUES ('anna@neuroday.test', 1)")
        challenge = demo_otp.start(self.fixture, "anna@neuroday.test", lambda email, code: codes.append(code), b"key")
        with sqlite3.connect(self.fixture.path) as db:
            db.execute(f"PRAGMA application_id = {SCHEMA_ID}")
        before = self.dump(self.fixture)
        self.refused(403, demo_otp.verify, self.fixture, "anna@neuroday.test", challenge, codes[0], b"key")
        self.refused(403, self.fixture.start_link, 1)
        self.assertEqual(self.dump(self.fixture), before)

    def test_password_sign_in_is_gone(self):
        self.assertFalse(hasattr(self.working, "email_auth"))
        with self.working.connect() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='demo_email_credentials'").fetchone())


class AccessTests(CoreCase):
    def test_closing_ends_sessions_links_and_sign_in_of_that_account_only(self):
        mine, other = self.session(self.fixture, 1), self.session(self.fixture, 2)
        link = self.fixture.start_link(1)
        self.fixture.confirm_link(1, link["code"])
        tasks = self.fixture.items(1, "tasks")
        for _ in range(2):  # closing twice changes nothing more
            self.fixture.close_access(1)
        self.refused(401, self.fixture.session, mine)
        self.refused(403, self.fixture.finish_link, link["code"], link["browser_secret"])
        self.refused(403, self.fixture.start_link, 1)
        self.refused(403, self.session, self.fixture, 1)
        self.refused(403, self.fixture.items, 1, "tasks")
        self.assertEqual(self.fixture.session(other)[0], 2)
        self.fixture.open_access(1)
        self.refused(401, self.fixture.session, mine)
        self.refused(403, self.fixture.finish_link, link["code"], link["browser_secret"])
        self.assertEqual(self.fixture.session(self.session(self.fixture, 1))[0], 1)
        self.assertEqual(self.fixture.items(1, "tasks"), tasks)  # the data was kept

    def test_test_code_does_not_open_a_closed_account(self):
        codes = []
        with self.fixture.connect(write=True) as db:
            db.execute("INSERT INTO demo_otp_accounts VALUES ('anna@neuroday.test', 1)")
        challenge = demo_otp.start(self.fixture, "anna@neuroday.test", lambda email, code: codes.append(code), b"key")
        self.fixture.close_access(1)
        self.refused(403, demo_otp.verify, self.fixture, "anna@neuroday.test", challenge, codes[0], b"key")
        deliver = mock.Mock()
        self.refused(403, demo_otp.start, self.fixture, "anna@neuroday.test", deliver, b"key")
        deliver.assert_not_called()
        self.fixture.open_access(1)
        self.refused(403, demo_otp.verify, self.fixture, "anna@neuroday.test", challenge, codes[0], b"key")
        with self.fixture.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

    def test_unknown_account_is_refused(self):
        self.refused(404, self.working.close_access, 1)
        self.refused(404, self.working.open_access, 1)

    def test_logout_ends_only_this_session(self):
        phone, laptop = self.session(self.fixture, 1), self.session(self.fixture, 1)
        self.fixture.logout(phone)
        self.refused(401, self.fixture.session, phone)
        self.assertEqual(self.fixture.session(laptop)[0], 1)

    @contextmanager
    def slow_lock(self, seconds):
        """Every transaction starts only `seconds` after it was asked for."""
        clock = {"now": int(time.time())}
        original = Workspace.connect

        def busy(workspace, **options):
            clock["now"] += seconds
            return original(workspace, **options)

        with mock.patch.object(time, "time", lambda: clock["now"]), mock.patch.object(Workspace, "connect", busy):
            yield clock

    def test_link_expires_while_the_database_is_busy(self):
        link = self.fixture.start_link(1)
        self.fixture.confirm_link(1, link["code"])
        with self.slow_lock(demo_core.LINK_SECONDS + 1):
            self.refused(403, self.fixture.finish_link, link["code"], link["browser_secret"])

    def test_a_wait_for_the_lock_does_not_shorten_a_new_code_or_link(self):
        with self.slow_lock(1000) as clock:
            self.fixture.start_link(1)
            linked = clock["now"]
            demo_otp.start(self.fixture, "anna@neuroday.test", lambda *_: None, b"key")
            coded = clock["now"]
        with self.fixture.connect() as db:
            self.assertEqual(db.execute("SELECT expires FROM links").fetchone()[0], linked + demo_core.LINK_SECONDS)
            self.assertEqual(tuple(db.execute("SELECT requested, expires FROM demo_otp").fetchone()),
                             (coded, coded + 300))


class EditingTests(CoreCase):
    def test_general_edit_cannot_touch_a_meeting(self):
        event = self.fixture.items(1, "schedule")[0]
        before = self.dump(self.fixture)
        for values in ({"title": "x"}, {"starts_at": "2030-01-01T10:00"}):
            self.refused(400, self.fixture.edit, 1, "schedule", event["id"], {**values, "version": 1})
        self.refused(400, self.fixture.edit, 1, "sessions", 1, {"title": "x", "version": 1})
        self.assertEqual(self.dump(self.fixture), before)

    def test_unknown_list_and_filter_types_are_client_errors(self):
        for table, options in (("sessions", {}), ([], {}), (None, {}), ("tasks", {"query": None}), ("tasks", {"query": 1}),
                               ("tasks", {"status": None}), ("schedule", {"status": "В работе"})):
            with self.subTest(table=table, **options):
                self.refused(400, lambda: self.fixture.items(1, table, **options))

    def test_due_date_changes_only_when_it_is_sent(self):
        def due():
            return next(row for row in demo_workflows.snapshot(self.fixture, 1)["tasks"] if row["id"] == task)

        task = demo_workflows.task(self.fixture, 1, "create", {"title": "Отчёт", "due": "2026-12-30"})
        demo_workflows.task(self.fixture, 1, "edit", {"id": task, "version": 1, "title": "Отчёт за год"})
        self.assertEqual((due()["title"], due()["due"]), ("Отчёт за год", "2026-12-30"))
        self.refused(400, demo_workflows.task, self.fixture, 1, "edit",
                     {"id": task, "version": 2, "title": "Отчёт", "due": None})
        demo_workflows.task(self.fixture, 1, "edit", {"id": task, "version": 2, "title": "Отчёт", "due": ""})
        self.assertEqual(due()["due"], "")

    def test_import_is_confirmed_only_with_a_date_or_its_explicit_absence(self):
        demo_workflows.seed(self.fixture, 1)
        rows = [row for row in demo_workflows.snapshot(self.fixture, 1)["tasks"] if row["source"] == "MYmeet"]
        with self.fixture.connect(write=True) as db:
            db.execute("UPDATE demo_task_details SET due='2026-12-30' WHERE task IN (?, ?)", (rows[1]["id"], rows[2]["id"]))

        def verify(row, **values):
            demo_workflows.task(self.fixture, 1, "verify", {
                "id": row["id"], "version": 1, "title": row["title"], "assigner": "Организатор", **values})
            return next(new["due"] for new in demo_workflows.snapshot(self.fixture, 1)["tasks"] if new["id"] == row["id"])

        self.refused(400, verify, rows[0])
        self.assertEqual(verify(rows[0], no_due=True), "")
        self.assertEqual(verify(rows[1]), "2026-12-30")
        self.assertEqual(verify(rows[2], no_due=True), "")

    def test_repeated_request_creates_one_record_and_a_changed_one_is_refused(self):
        soon = {"starts_at": "2030-01-10T10:00", "ends_at": "2030-01-10T11:00"}
        for create, data in ((lambda data, receipt: demo_workflows.task(self.fixture, 1, "create", data, receipt=receipt),
                              {"title": "Одна задача"}),
                             (lambda data, receipt: demo_workflows.meeting(self.fixture, 1, data, receipt=receipt),
                              {"title": "Одна встреча", **soon})):
            first = create(data, ("request", "hash"))
            before = self.dump(self.fixture)
            self.assertEqual(create(data, ("request", "hash")), first)
            self.refused(409, create, data, ("request", "another"))
            self.assertEqual(self.dump(self.fixture), before)

    def test_export_holds_only_the_own_space(self):
        self.assertEqual(self.fixture.export(1), {table: self.fixture.items(1, table) for table in ("tasks", "schedule")})
        titles = {row["title"] for rows in self.fixture.export(1).values() for row in rows}
        self.assertTrue(titles and all(title.endswith("Анна") for title in titles))


if __name__ == "__main__":
    unittest.main()
